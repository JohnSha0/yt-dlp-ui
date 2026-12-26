#!/usr/bin/env python3
"""Lightweight native GTK 3 UI for yt-dlp."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, GdkPixbuf, GLib, Gtk, Pango  # noqa: E402

APP_ID = "mediagrab"
APP_TITLE = "MediaGrab"
CONFIG_DIR = Path.home() / ".config" / APP_ID
SETTINGS_FILE = CONFIG_DIR / "settings.json"
DEFAULT_DOWNLOAD_DIR = str(Path.home() / "Downloads")

PROGRESS_RE = re.compile(
    r"\[download\]\s+(\d+(?:\.\d+)?)%(?:\s+of\s+~?\s*([^\s]+))?(?:\s+at\s+([^\s]+))?(?:\s+ETA\s+([^\s]+))?"
)

CSS = b"""
.main-header {
    font-weight: 700;
    font-size: 15px;
}
.muted {
    opacity: 0.72;
    font-size: 12px;
}
.status-ok {
    color: #2ecc71;
    font-weight: 600;
}
.status-err {
    color: #e74c3c;
    font-weight: 600;
}
.queue-row {
    padding: 8px 10px;
    border-bottom: 1px solid alpha(@theme_fg_color, 0.10);
}
paned separator {
    min-height: 8px;
    background-color: alpha(@theme_fg_color, 0.18);
    border-radius: 3px;
}
paned separator:hover {
    background-color: alpha(@theme_fg_color, 0.35);
}
"""


def find_ytdlp() -> str:
    local_bin = Path.home() / ".local" / "bin" / "yt-dlp"
    if local_bin.is_file() and os.access(local_bin, os.X_OK):
        return str(local_bin)
    return shutil.which("yt-dlp") or ""


def format_bytes(num: Optional[float]) -> str:
    if not num or num <= 0:
        return ""
    val = float(num)
    for unit in ("B", "KB", "MB", "GB"):
        if val < 1024.0 or unit == "GB":
            return f"{val:.1f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return ""


def format_seconds(sec: float) -> str:
    total = max(0, int(round(sec)))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def parse_seconds(text: str) -> Optional[float]:
    t = text.strip()
    if not t:
        return None
    parts = t.split(":")
    try:
        if len(parts) == 1:
            return max(0.0, float(parts[0]))
        if len(parts) == 2:
            return max(0.0, int(parts[0]) * 60 + float(parts[1]))
        if len(parts) == 3:
            return max(0.0, int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2]))
    except ValueError:
        return None
    return None


def pick_preview_url(data: dict) -> str:
    formats = data.get("formats") or []
    best_url = ""
    best_score = -1
    for fmt in formats:
        url = fmt.get("url") or ""
        if not url or fmt.get("vcodec") in (None, "none"):
            continue
        h = fmt.get("height") or 0
        proto = fmt.get("protocol") or ""
        if proto.startswith("m3u8"):
            continue
        score = h if h <= 480 else (480 - (h - 480) // 10)
        if fmt.get("acodec") not in (None, "none"):
            score += 1000
        if score > best_score:
            best_score = score
            best_url = url
    return best_url or (data.get("url") or "")


def estimate_size_bytes(data: dict) -> Optional[float]:
    if data.get("filesize"):
        return float(data["filesize"])
    if data.get("filesize_approx"):
        return float(data["filesize_approx"])
    req = data.get("requested_formats")
    if isinstance(req, list):
        total = sum(float(f.get("filesize") or f.get("filesize_approx") or 0) for f in req)
        if total > 0:
            return total
    return None


def load_settings() -> dict:
    defaults = {
        "save_dir": DEFAULT_DOWNLOAD_DIR,
        "mode": "video_audio",
        "quality": "1080",
        "audio_quality": "0",
        "video_ext": "mp4",
        "audio_ext": "m4a",
        "playlist": False,
        "subtitles": False,
        "audio_langs": "",
        "sub_langs": "en.*,en",
        "embed_meta": True,
        "cookies_browser": "none",
    }
    try:
        if SETTINGS_FILE.is_file():
            data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                defaults.update(data)
    except Exception:
        pass
    if not os.path.isdir(defaults["save_dir"]):
        defaults["save_dir"] = DEFAULT_DOWNLOAD_DIR
    return defaults


def save_settings(data: dict) -> None:
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        SETTINGS_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except Exception:
        pass


@dataclass
class DownloadJob:
    job_id: str
    url: str
    mode: str
    quality: str
    audio_quality: str
    video_ext: str
    audio_ext: str
    save_dir: str
    playlist: bool
    subtitles: bool
    audio_langs: str
    sub_langs: str
    embed_meta: bool
    cookies_browser: str
    trim_start: str = ""
    trim_end: str = ""
    title: str = ""
    status: str = "Queued"
    progress: float = 0.0
    done: bool = False
    failed: bool = False
    cancelled: bool = False
    proc: Optional[subprocess.Popen] = field(default=None, repr=False)
    row_widgets: dict = field(default_factory=dict, repr=False)


class YtDlpWindow(Gtk.ApplicationWindow):
    def __init__(self, app: Gtk.Application) -> None:
        super().__init__(application=app, title=APP_TITLE)
        self.set_default_size(780, 740)
        self.set_border_width(12)

        self.settings = load_settings()
        self.ytdlp_bin = find_ytdlp()
        self.ffmpeg_bin = shutil.which("ffmpeg") or ""
        self.jobs: dict[str, DownloadJob] = {}
        self.executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="ytdlp")
        self._closing = False
        self._preview_stream_url = ""
        self._preview_duration = 0.0
        self._preview_timer_id: Optional[int] = None
        self._preview_gen = 0
        self._syncing_trim = False

        self._apply_css()
        self._build_ui()
        self.connect("delete-event", self._on_delete)

    def _apply_css(self) -> None:
        provider = Gtk.CssProvider()
        provider.load_from_data(CSS)
        screen = Gdk.Screen.get_default()
        if screen is not None:
            Gtk.StyleContext.add_provider_for_screen(
                screen, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
            )

    def _build_ui(self) -> None:
        notebook = Gtk.Notebook()
        self.add(notebook)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin=10)
        notebook.append_page(root, Gtk.Label(label="Downloader"))
        notebook.append_page(self._build_compress_tab(), Gtk.Label(label="Compress"))
        notebook.append_page(self._build_help_tab(), Gtk.Label(label="Help"))

        # Header
        hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        title_lbl = Gtk.Label(label=APP_TITLE)
        title_lbl.get_style_context().add_class("main-header")
        title_lbl.set_xalign(0)
        hdr.pack_start(title_lbl, True, True, 0)

        self.update_btn = Gtk.Button(label="Update yt-dlp")
        self.update_btn.set_tooltip_text("Update ~/.local/bin/yt-dlp to latest release")
        self.update_btn.connect("clicked", self._on_update_ytdlp)
        hdr.pack_end(self.update_btn, False, False, 0)

        ver_text = "yt-dlp ready" if self.ytdlp_bin else "yt-dlp NOT found"
        self.bin_lbl = Gtk.Label(label=ver_text)
        self.bin_lbl.get_style_context().add_class("status-ok" if self.ytdlp_bin else "status-err")
        hdr.pack_end(self.bin_lbl, False, False, 0)
        root.pack_start(hdr, False, False, 0)

        # URL Input Row
        url_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.url_entry = Gtk.Entry()
        self.url_entry.set_placeholder_text("Paste video or playlist URL (http:// or https://)…")
        self.url_entry.connect("activate", lambda _w: self._on_add_download())
        url_box.pack_start(self.url_entry, True, True, 0)

        paste_btn = Gtk.Button(label="Paste")
        paste_btn.connect("clicked", self._on_paste)
        url_box.pack_start(paste_btn, False, False, 0)

        inspect_btn = Gtk.Button(label="Inspect")
        inspect_btn.set_tooltip_text("Fetch title and info without downloading")
        inspect_btn.connect("clicked", self._on_inspect)
        url_box.pack_start(inspect_btn, False, False, 0)

        add_btn = Gtk.Button(label="Download")
        add_btn.get_style_context().add_class("suggested-action")
        add_btn.set_sensitive(bool(self.ytdlp_bin))
        add_btn.connect("clicked", lambda _w: self._on_add_download())
        url_box.pack_start(add_btn, False, False, 0)
        root.pack_start(url_box, False, False, 0)

        # Info preview label
        self.info_lbl = Gtk.Label(label="")
        self.info_lbl.get_style_context().add_class("muted")
        self.info_lbl.set_xalign(0)
        self.info_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        root.pack_start(self.info_lbl, False, False, 0)

        # Resizable Paned split: Top (Options + Trim + Save to) <-> Bottom (Downloads)
        vpaned = Gtk.Paned(orientation=Gtk.Orientation.VERTICAL)
        vpaned.set_wide_handle(True)
        root.pack_start(vpaned, True, True, 0)

        top_scroll = Gtk.ScrolledWindow()
        top_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        top_scroll.set_min_content_height(90)
        top_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        top_scroll.add(top_box)
        vpaned.pack1(top_scroll, resize=True, shrink=True)

        # Format / Quality / Options Grid
        opts_frame = Gtk.Frame(label="Options")
        opts_grid = Gtk.Grid(column_spacing=12, row_spacing=8, margin=10)
        opts_frame.add(opts_grid)
        top_box.pack_start(opts_frame, False, False, 0)

        # Mode
        opts_grid.attach(Gtk.Label(label="Mode:", xalign=0), 0, 0, 1, 1)
        self.mode_combo = Gtk.ComboBoxText()
        self.mode_combo.append("video_audio", "Video + Audio")
        self.mode_combo.append("audio_only", "Audio Only")
        self.mode_combo.append("video_only", "Video Only")
        self.mode_combo.set_active_id(self.settings["mode"])
        self.mode_combo.connect("changed", self._on_mode_changed)
        opts_grid.attach(self.mode_combo, 1, 0, 1, 1)

        # Max Quality (Video resolution or Audio bitrate)
        opts_grid.attach(Gtk.Label(label="Quality:", xalign=0), 2, 0, 1, 1)
        self.qual_combo = Gtk.ComboBoxText()
        self._populate_quality_combo()
        self.qual_combo.connect("changed", lambda _w: self._save_ui_settings())
        opts_grid.attach(self.qual_combo, 3, 0, 1, 1)

        # Format / Container
        opts_grid.attach(Gtk.Label(label="Format:", xalign=0), 4, 0, 1, 1)
        self.ext_combo = Gtk.ComboBoxText()
        self._populate_ext_combo()
        self.ext_combo.connect("changed", lambda _w: self._save_ui_settings())
        opts_grid.attach(self.ext_combo, 5, 0, 1, 1)

        # Checkboxes + Cookies
        chk_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14)
        self.playlist_chk = Gtk.CheckButton(label="Allow Playlist")
        self.playlist_chk.set_active(bool(self.settings["playlist"]))
        self.playlist_chk.connect("toggled", lambda _w: self._save_ui_settings())
        chk_box.pack_start(self.playlist_chk, False, False, 0)

        self.subs_chk = Gtk.CheckButton(label="Subtitles")
        self.subs_chk.set_active(bool(self.settings["subtitles"]))
        self.subs_chk.connect("toggled", lambda _w: self._save_ui_settings())
        chk_box.pack_start(self.subs_chk, False, False, 0)

        self.meta_chk = Gtk.CheckButton(label="Embed Thumbnail & Metadata")
        self.meta_chk.set_active(bool(self.settings["embed_meta"]))
        self.meta_chk.connect("toggled", lambda _w: self._save_ui_settings())
        chk_box.pack_start(self.meta_chk, False, False, 0)

        opts_grid.attach(chk_box, 0, 1, 4, 1)

        opts_grid.attach(Gtk.Label(label="Cookies:", xalign=0), 4, 1, 1, 1)
        self.cookies_combo = Gtk.ComboBoxText()
        for cid, clabel in [
            ("none", "None"),
            ("chrome", "Chrome"),
            ("firefox", "Firefox"),
            ("chromium", "Chromium"),
            ("brave", "Brave"),
            ("edge", "Edge"),
        ]:
            self.cookies_combo.append(cid, clabel)
        self.cookies_combo.set_active_id(self.settings["cookies_browser"])
        self.cookies_combo.connect("changed", lambda _w: self._save_ui_settings())
        opts_grid.attach(self.cookies_combo, 5, 1, 1, 1)

        # Preferred Audio & Subtitle Languages (comma-separated, e.g. en,hi)
        lang_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        lang_box.pack_start(Gtk.Label(label="Audio Langs:", xalign=0), False, False, 0)
        self.audio_langs_entry = Gtk.Entry()
        self.audio_langs_entry.set_placeholder_text("e.g. en,hi (blank=default)")
        self.audio_langs_entry.set_width_chars(18)
        self.audio_langs_entry.set_text(self.settings.get("audio_langs", ""))
        self.audio_langs_entry.connect("changed", lambda _w: self._save_ui_settings())
        lang_box.pack_start(self.audio_langs_entry, True, True, 0)

        lang_box.pack_start(Gtk.Label(label="Sub Langs:", xalign=0), False, False, 0)
        self.sub_langs_entry = Gtk.Entry()
        self.sub_langs_entry.set_placeholder_text("e.g. en.*,hi,es")
        self.sub_langs_entry.set_width_chars(18)
        self.sub_langs_entry.set_text(self.settings.get("sub_langs", "en.*,en"))
        self.sub_langs_entry.connect("changed", lambda _w: self._save_ui_settings())
        lang_box.pack_start(self.sub_langs_entry, True, True, 0)
        opts_grid.attach(lang_box, 0, 2, 6, 1)

        codec_hint = Gtk.Label(
            label="Tip: Video -> MP4 (all devices) or MKV (multi-audio/subs)  |  Audio -> OPUS (best quality/MB) or M4A (compatible)"
        )
        codec_hint.get_style_context().add_class("muted")
        codec_hint.set_xalign(0)
        opts_grid.attach(codec_hint, 0, 3, 6, 1)

        # Trim (sliders + timestamps + frame preview)
        trim_frame = Gtk.Frame(label="Trim (Optional — click Inspect to load slider & frame preview)")
        trim_outer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12, margin=10)
        trim_frame.add(trim_outer)
        top_box.pack_start(trim_frame, False, False, 0)

        trim_controls = Gtk.Grid(column_spacing=8, row_spacing=6)
        trim_outer.pack_start(trim_controls, True, True, 0)

        trim_controls.attach(Gtk.Label(label="Start:", xalign=0), 0, 0, 1, 1)
        self.start_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 1)
        self.start_scale.set_draw_value(False)
        self.start_scale.set_hexpand(True)
        self.start_scale.set_sensitive(False)
        self.start_scale.connect("value-changed", lambda _w: self._on_trim_slider_changed("start"))
        trim_controls.attach(self.start_scale, 1, 0, 1, 1)

        self.trim_start_entry = Gtk.Entry()
        self.trim_start_entry.set_placeholder_text("00:00:00")
        self.trim_start_entry.set_width_chars(10)
        self.trim_start_entry.connect("changed", lambda _w: self._on_trim_entry_changed("start"))
        trim_controls.attach(self.trim_start_entry, 2, 0, 1, 1)

        trim_controls.attach(Gtk.Label(label="End:", xalign=0), 0, 1, 1, 1)
        self.end_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 1)
        self.end_scale.set_draw_value(False)
        self.end_scale.set_hexpand(True)
        self.end_scale.set_sensitive(False)
        self.end_scale.connect("value-changed", lambda _w: self._on_trim_slider_changed("end"))
        trim_controls.attach(self.end_scale, 1, 1, 1, 1)

        self.trim_end_entry = Gtk.Entry()
        self.trim_end_entry.set_placeholder_text("Full")
        self.trim_end_entry.set_width_chars(10)
        self.trim_end_entry.connect("changed", lambda _w: self._on_trim_entry_changed("end"))
        trim_controls.attach(self.trim_end_entry, 2, 1, 1, 1)

        trim_reset_btn = Gtk.Button(label="Reset Trim")
        trim_reset_btn.connect("clicked", self._on_reset_trim)
        trim_controls.attach(trim_reset_btn, 2, 2, 1, 1)

        preview_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.frame_img = Gtk.Image()
        self.frame_img.set_size_request(213, 120)
        img_frame = Gtk.Frame()
        img_frame.add(self.frame_img)
        preview_box.pack_start(img_frame, False, False, 0)
        self.frame_lbl = Gtk.Label(label="No frame loaded")
        self.frame_lbl.get_style_context().add_class("muted")
        preview_box.pack_start(self.frame_lbl, False, False, 0)
        trim_outer.pack_end(preview_box, False, False, 0)

        # Save Directory
        dir_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        dir_box.pack_start(Gtk.Label(label="Save to:"), False, False, 0)
        self.dir_btn = Gtk.FileChooserButton(
            title="Select Download Folder",
            action=Gtk.FileChooserAction.SELECT_FOLDER,
        )
        self.dir_btn.set_filename(self.settings["save_dir"])
        self.dir_btn.connect("file-set", lambda _w: self._save_ui_settings())
        dir_box.pack_start(self.dir_btn, True, True, 0)

        open_dir_btn = Gtk.Button(label="Open Folder")
        open_dir_btn.connect("clicked", self._on_open_folder)
        dir_box.pack_start(open_dir_btn, False, False, 0)
        top_box.pack_start(dir_box, False, False, 0)

        bottom_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        vpaned.pack2(bottom_box, resize=True, shrink=True)
        vpaned.set_position(330)

        # Queue Header
        q_hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        q_lbl = Gtk.Label(label="Downloads")
        q_lbl.get_style_context().add_class("main-header")
        q_lbl.set_xalign(0)
        q_hdr.pack_start(q_lbl, True, True, 0)

        clear_btn = Gtk.Button(label="Clear Finished")
        clear_btn.connect("clicked", self._on_clear_finished)
        q_hdr.pack_end(clear_btn, False, False, 0)
        bottom_box.pack_start(q_hdr, False, False, 0)

        # Queue Scrolled List
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_min_content_height(80)
        scroll.set_vexpand(True)
        self.queue_list = Gtk.ListBox()
        self.queue_list.set_selection_mode(Gtk.SelectionMode.NONE)
        scroll.add(self.queue_list)
        bottom_box.pack_start(scroll, True, True, 0)

        # Log Expander
        log_exp = Gtk.Expander(label="yt-dlp Log")
        log_scroll = Gtk.ScrolledWindow()
        log_scroll.set_min_content_height(110)
        self.log_view = Gtk.TextView()
        self.log_view.set_editable(False)
        self.log_view.set_monospace(True)
        self.log_buf = self.log_view.get_buffer()
        log_scroll.add(self.log_view)
        log_exp.add(log_scroll)
        root.pack_start(log_exp, False, False, 0)

        self._sync_mode_sensitivity()

    def _build_compress_tab(self) -> Gtk.Widget:
        self._comp_proc: Optional[subprocess.Popen[str]] = None
        self._comp_cancelled = False
        self._comp_meta: dict[str, float | int | str] = {}

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin=12)

        # Header
        hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        title_lbl = Gtk.Label(label="Video Compressor")
        title_lbl.get_style_context().add_class("main-header")
        title_lbl.set_xalign(0)
        hdr.pack_start(title_lbl, True, True, 0)

        ffmpeg_path = shutil.which("ffmpeg") or ""
        vaapi_ok = os.path.exists("/dev/dri/renderD128")
        hw_text = "ffmpeg + Intel VA-API ready" if (ffmpeg_path and vaapi_ok) else ("ffmpeg ready" if ffmpeg_path else "ffmpeg NOT found")
        hw_lbl = Gtk.Label(label=hw_text)
        hw_lbl.get_style_context().add_class("status-ok" if ffmpeg_path else "status-err")
        hdr.pack_end(hw_lbl, False, False, 0)
        box.pack_start(hdr, False, False, 0)

        # Input file row
        in_frame = Gtk.Frame(label="Source Video")
        in_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, margin=10)
        in_frame.add(in_box)

        file_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.comp_file_btn = Gtk.FileChooserButton(
            title="Select Video File", action=Gtk.FileChooserAction.OPEN
        )
        vfilt = Gtk.FileFilter()
        vfilt.set_name("Video files")
        for pat in ("*.mp4", "*.mkv", "*.mov", "*.avi", "*.webm", "*.m4v", "*.flv", "*.ts"):
            vfilt.add_pattern(pat)
            vfilt.add_pattern(pat.upper())
        self.comp_file_btn.add_filter(vfilt)
        all_filt = Gtk.FileFilter()
        all_filt.set_name("All files")
        all_filt.add_pattern("*")
        self.comp_file_btn.add_filter(all_filt)
        self.comp_file_btn.connect("file-set", self._on_comp_file_selected)
        file_row.pack_start(self.comp_file_btn, True, True, 0)
        in_box.pack_start(file_row, False, False, 0)

        self.comp_src_lbl = Gtk.Label(label="Pick a video to inspect resolution, duration, bitrate, and suggested settings.")
        self.comp_src_lbl.get_style_context().add_class("muted")
        self.comp_src_lbl.set_xalign(0)
        self.comp_src_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        in_box.pack_start(self.comp_src_lbl, False, False, 0)
        box.pack_start(in_frame, False, False, 0)

        # Compression Options
        opt_frame = Gtk.Frame(label="Compression Settings")
        grid = Gtk.Grid(column_spacing=12, row_spacing=8, margin=10)
        opt_frame.add(grid)

        # Row 0: Encoder Preset
        grid.attach(Gtk.Label(label="Encoder:", xalign=0), 0, 0, 1, 1)
        self.comp_preset_combo = Gtk.ComboBoxText()
        if vaapi_ok:
            self.comp_preset_combo.append("vaapi", "Fast (Hardware H.264 VA-API)")
        self.comp_preset_combo.append("x264_fast", "Balanced (Software H.264 Fast)")
        self.comp_preset_combo.append("x264_med", "Quality (Software H.264 Medium)")
        self.comp_preset_combo.append("x265_fast", "Smallest (Software H.265 / HEVC)")
        self.comp_preset_combo.set_active(0)
        self.comp_preset_combo.connect("changed", lambda _w: self._update_comp_estimate())
        grid.attach(self.comp_preset_combo, 1, 0, 2, 1)

        # Row 1: Resolution
        grid.attach(Gtk.Label(label="Resolution:", xalign=0), 0, 1, 1, 1)
        self.comp_res_combo = Gtk.ComboBoxText()
        for rid, rlbl in [
            ("orig", "Original"),
            ("1080", "1080p (1920x1080 max)"),
            ("720", "720p (1280x720 max)"),
            ("480", "480p (854x480 max)"),
            ("360", "360p (640x360 max)"),
        ]:
            self.comp_res_combo.append(rid, rlbl)
        self.comp_res_combo.set_active(0)
        self.comp_res_combo.connect("changed", self._on_comp_res_changed)
        grid.attach(self.comp_res_combo, 1, 1, 2, 1)

        # Row 2: Rate Control Mode
        grid.attach(Gtk.Label(label="Control Mode:", xalign=0), 0, 2, 1, 1)
        self.comp_mode_combo = Gtk.ComboBoxText()
        self.comp_mode_combo.append("bitrate", "Target Bitrate (predictable size)")
        self.comp_mode_combo.append("crf", "Constant Quality (CRF / QP)")
        self.comp_mode_combo.set_active(0)
        self.comp_mode_combo.connect("changed", self._on_comp_mode_changed)
        grid.attach(self.comp_mode_combo, 1, 2, 2, 1)

        # Row 3: Bitrate + Suggested button
        grid.attach(Gtk.Label(label="Video Bitrate (kbps):", xalign=0), 0, 3, 1, 1)
        self.comp_bitrate_spin = Gtk.SpinButton.new_with_range(150, 50000, 100)
        self.comp_bitrate_spin.set_value(1400)
        self.comp_bitrate_spin.connect("value-changed", lambda _w: self._update_comp_estimate())
        grid.attach(self.comp_bitrate_spin, 1, 3, 1, 1)

        self.comp_suggest_btn = Gtk.Button(label="Use Suggested")
        self.comp_suggest_btn.connect("clicked", lambda _w: self._apply_suggested_bitrate())
        grid.attach(self.comp_suggest_btn, 2, 3, 1, 1)

        # Row 4: CRF / QP
        grid.attach(Gtk.Label(label="Quality (CRF / QP):", xalign=0), 0, 4, 1, 1)
        self.comp_crf_spin = Gtk.SpinButton.new_with_range(16, 36, 1)
        self.comp_crf_spin.set_value(24)
        self.comp_crf_spin.set_sensitive(False)
        self.comp_crf_spin.connect("value-changed", lambda _w: self._update_comp_estimate())
        grid.attach(self.comp_crf_spin, 1, 4, 1, 1)

        crf_hint = Gtk.Label(label="Lower = sharper & larger (23–26 typical)")
        crf_hint.get_style_context().add_class("muted")
        crf_hint.set_xalign(0)
        grid.attach(crf_hint, 2, 4, 1, 1)

        # Row 5: Audio
        grid.attach(Gtk.Label(label="Audio:", xalign=0), 0, 5, 1, 1)
        self.comp_audio_combo = Gtk.ComboBoxText()
        self.comp_audio_combo.append("128", "AAC 128 kbps (Standard)")
        self.comp_audio_combo.append("96", "AAC 96 kbps (Smaller)")
        self.comp_audio_combo.append("copy", "Copy Original Audio")
        self.comp_audio_combo.set_active(0)
        self.comp_audio_combo.connect("changed", lambda _w: self._update_comp_estimate())
        grid.attach(self.comp_audio_combo, 1, 5, 2, 1)

        box.pack_start(opt_frame, False, False, 0)

        # Output path + Estimate
        out_frame = Gtk.Frame(label="Output & Estimate")
        out_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin=10)
        out_frame.add(out_box)

        out_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.comp_out_entry = Gtk.Entry()
        self.comp_out_entry.set_placeholder_text("Output .mp4 path…")
        out_row.pack_start(self.comp_out_entry, True, True, 0)

        browse_out = Gtk.Button(label="Save As…")
        browse_out.connect("clicked", self._on_comp_browse_out)
        out_row.pack_start(browse_out, False, False, 0)
        out_box.pack_start(out_row, False, False, 0)

        self.comp_est_lbl = Gtk.Label(label="Estimated final size: —")
        self.comp_est_lbl.set_xalign(0)
        out_box.pack_start(self.comp_est_lbl, False, False, 0)
        box.pack_start(out_frame, False, False, 0)

        # Action & Progress
        act_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.comp_start_btn = Gtk.Button(label="Compress Video")
        self.comp_start_btn.get_style_context().add_class("suggested-action")
        self.comp_start_btn.set_sensitive(bool(ffmpeg_path))
        self.comp_start_btn.connect("clicked", self._on_comp_start)
        act_row.pack_start(self.comp_start_btn, False, False, 0)

        self.comp_cancel_btn = Gtk.Button(label="Cancel")
        self.comp_cancel_btn.set_sensitive(False)
        self.comp_cancel_btn.connect("clicked", self._on_comp_cancel)
        act_row.pack_start(self.comp_cancel_btn, False, False, 0)

        self.comp_status_lbl = Gtk.Label(label="Ready")
        self.comp_status_lbl.get_style_context().add_class("muted")
        self.comp_status_lbl.set_xalign(0)
        self.comp_status_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        act_row.pack_start(self.comp_status_lbl, True, True, 0)
        box.pack_start(act_row, False, False, 0)

        self.comp_progress = Gtk.ProgressBar()
        self.comp_progress.set_show_text(True)
        self.comp_progress.set_text("0%")
        box.pack_start(self.comp_progress, False, False, 0)

        return box

    def _on_comp_file_selected(self, btn: Gtk.FileChooserButton) -> None:
        path = btn.get_filename()
        if not path or not os.path.isfile(path):
            return
        p = Path(path)
        self.comp_out_entry.set_text(str(p.with_name(f"{p.stem}_compressed.mp4")))
        self.comp_src_lbl.set_text("Inspecting video with ffprobe…")
        threading.Thread(target=self._probe_video_worker, args=(path,), daemon=True).start()

    def _probe_video_worker(self, path: str) -> None:
        ffprobe = shutil.which("ffprobe") or "ffprobe"
        meta: dict[str, float | int | str] = {"size": os.path.getsize(path)}
        try:
            res = subprocess.run(
                [ffprobe, "-v", "quiet", "-print_format", "json", "-show_format", "-show_streams", path],
                capture_output=True, text=True, timeout=15,
            )
            if res.returncode == 0 and res.stdout.strip():
                data = json.loads(res.stdout)
                fmt = data.get("format") or {}
                meta["duration"] = float(fmt.get("duration") or 0.0)
                meta["bitrate"] = int(float(fmt.get("bit_rate") or 0))
                for st in data.get("streams") or []:
                    if st.get("codec_type") == "video":
                        meta["width"] = int(st.get("width") or 0)
                        meta["height"] = int(st.get("height") or 0)
                        meta["vcodec"] = st.get("codec_name") or ""
                        break
        except Exception:
            pass
        GLib.idle_add(self._on_probe_done, meta)

    def _on_probe_done(self, meta: dict[str, float | int | str]) -> None:
        self._comp_meta = meta
        dur = float(meta.get("duration") or 0.0)
        w = int(meta.get("width") or 0)
        h = int(meta.get("height") or 0)
        br_kbps = int(meta.get("bitrate") or 0) // 1000
        sz = format_bytes(float(meta.get("size") or 0))
        vcodec = str(meta.get("vcodec") or "unknown")
        self.comp_src_lbl.set_text(
            f"{w}x{h} • {vcodec} • {format_seconds(dur)} • {br_kbps} kbps • {sz}"
        )
        self._apply_suggested_bitrate()

    def _suggested_bitrate_kbps(self) -> int:
        res_id = self.comp_res_combo.get_active_id() or "orig"
        src_h = int(self._comp_meta.get("height") or 720)
        target_h = src_h if res_id == "orig" else min(src_h or int(res_id), int(res_id))
        if target_h >= 1080:
            base = 2400
        elif target_h >= 720:
            base = 1200
        elif target_h >= 480:
            base = 700
        else:
            base = 450
        src_br = int(self._comp_meta.get("bitrate") or 0) // 1000
        if src_br > 0:
            base = min(base, max(300, int(src_br * 0.55)))
        if self.comp_preset_combo.get_active_id() == "x265_fast":
            base = max(250, int(base * 0.72))
        return base

    def _apply_suggested_bitrate(self) -> None:
        self.comp_bitrate_spin.set_value(self._suggested_bitrate_kbps())
        self._update_comp_estimate()

    def _on_comp_res_changed(self, _w: Gtk.Widget) -> None:
        self._apply_suggested_bitrate()

    def _on_comp_mode_changed(self, _w: Gtk.Widget) -> None:
        is_br = (self.comp_mode_combo.get_active_id() or "bitrate") == "bitrate"
        self.comp_bitrate_spin.set_sensitive(is_br)
        self.comp_suggest_btn.set_sensitive(is_br)
        self.comp_crf_spin.set_sensitive(not is_br)
        self._update_comp_estimate()

    def _update_comp_estimate(self) -> None:
        dur = float(self._comp_meta.get("duration") or 0.0)
        src_sz = float(self._comp_meta.get("size") or 0.0)
        if dur <= 0:
            self.comp_est_lbl.set_text("Estimated final size: select a video to calculate")
            return
        audio_id = self.comp_audio_combo.get_active_id() or "128"
        audio_kbps = 128 if audio_id == "copy" else int(audio_id)
        mode = self.comp_mode_combo.get_active_id() or "bitrate"
        if mode == "bitrate":
            v_kbps = int(self.comp_bitrate_spin.get_value())
            est_bytes = ((v_kbps + audio_kbps) * 1000.0 / 8.0) * dur
            pct = max(0.0, (1.0 - est_bytes / src_sz) * 100.0) if src_sz > 0 else 0.0
            self.comp_est_lbl.set_text(
                f"Estimated final size: ~{format_bytes(est_bytes)} ({pct:.0f}% smaller • suggested {self._suggested_bitrate_kbps()} kbps)"
            )
        else:
            crf = int(self.comp_crf_spin.get_value())
            # Rough heuristic relative to CRF 23
            factor = 0.55 * (0.88 ** (crf - 23))
            if self.comp_preset_combo.get_active_id() == "x265_fast":
                factor *= 0.72
            est_bytes = max(src_sz * min(0.95, max(0.08, factor)), 1024.0)
            self.comp_est_lbl.set_text(
                f"Estimated final size (CRF {crf}): ~{format_bytes(est_bytes)} (exact size varies with motion)"
            )

    def _on_comp_browse_out(self, _w: Gtk.Widget) -> None:
        dlg = Gtk.FileChooserDialog(
            title="Save Compressed Video",
            parent=self,
            action=Gtk.FileChooserAction.SAVE,
        )
        dlg.add_buttons(Gtk.STOCK_CANCEL, Gtk.ResponseType.CANCEL, Gtk.STOCK_SAVE, Gtk.ResponseType.OK)
        dlg.set_do_overwrite_confirmation(True)
        cur = self.comp_out_entry.get_text().strip()
        if cur:
            dlg.set_current_name(os.path.basename(cur))
            if os.path.isdir(os.path.dirname(cur)):
                dlg.set_current_folder(os.path.dirname(cur))
        if dlg.run() == Gtk.ResponseType.OK:
            self.comp_out_entry.set_text(dlg.get_filename())
        dlg.destroy()

    def _on_comp_start(self, _w: Gtk.Widget) -> None:
        in_path = self.comp_file_btn.get_filename() or ""
        out_path = self.comp_out_entry.get_text().strip()
        if not in_path or not os.path.isfile(in_path):
            self.comp_status_lbl.set_text("Select a source video first.")
            return
        if not out_path:
            self.comp_status_lbl.set_text("Specify an output path.")
            return
        if os.path.abspath(in_path) == os.path.abspath(out_path):
            self.comp_status_lbl.set_text("Output path must differ from input file.")
            return

        preset_id = self.comp_preset_combo.get_active_id() or "x264_fast"
        res_id = self.comp_res_combo.get_active_id() or "orig"
        mode = self.comp_mode_combo.get_active_id() or "bitrate"
        v_kbps = int(self.comp_bitrate_spin.get_value())
        crf = int(self.comp_crf_spin.get_value())
        audio_id = self.comp_audio_combo.get_active_id() or "128"

        cmd = ["ffmpeg", "-y", "-hide_banner", "-progress", "pipe:1", "-nostats"]
        vf_parts: list[str] = []
        if res_id != "orig":
            vf_parts.append(f"scale=-2:{res_id}")

        if preset_id == "vaapi":
            cmd += ["-vaapi_device", "/dev/dri/renderD128", "-i", in_path]
            vf_parts.extend(["format=nv12", "hwupload"])
            cmd += ["-vf", ",".join(vf_parts), "-c:v", "h264_vaapi"]
            if mode == "bitrate":
                cmd += ["-b:v", f"{v_kbps}k", "-maxrate", f"{int(v_kbps * 1.25)}k", "-bufsize", f"{v_kbps * 2}k"]
            else:
                cmd += ["-qp", str(crf)]
        else:
            cmd += ["-i", in_path]
            if vf_parts:
                cmd += ["-vf", ",".join(vf_parts)]
            if preset_id == "x265_fast":
                cmd += ["-c:v", "libx265", "-preset", "fast", "-tag:v", "hvc1"]
            elif preset_id == "x264_med":
                cmd += ["-c:v", "libx264", "-preset", "medium"]
            else:
                cmd += ["-c:v", "libx264", "-preset", "fast"]
            if mode == "bitrate":
                cmd += ["-b:v", f"{v_kbps}k", "-maxrate", f"{int(v_kbps * 1.25)}k", "-bufsize", f"{v_kbps * 2}k"]
            else:
                cmd += ["-crf", str(crf)]

        if audio_id == "copy":
            cmd += ["-c:a", "copy"]
        else:
            cmd += ["-c:a", "aac", "-b:a", f"{audio_id}k"]
        cmd += ["-movflags", "+faststart", out_path]

        self._comp_cancelled = False
        self.comp_start_btn.set_sensitive(False)
        self.comp_cancel_btn.set_sensitive(True)
        self.comp_progress.set_fraction(0.0)
        self.comp_progress.set_text("Starting…")
        self.comp_status_lbl.set_text("Compressing…")
        dur = float(self._comp_meta.get("duration") or 0.0)
        src_sz = float(self._comp_meta.get("size") or 0.0)
        threading.Thread(
            target=self._run_compress_worker, args=(cmd, out_path, dur, src_sz), daemon=True
        ).start()

    def _on_comp_cancel(self, _w: Gtk.Widget) -> None:
        self._comp_cancelled = True
        if self._comp_proc and self._comp_proc.poll() is None:
            try:
                self._comp_proc.terminate()
            except OSError:
                pass

    def _run_compress_worker(self, cmd: list[str], out_path: str, dur: float, src_sz: float) -> None:
        try:
            proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1
            )
            self._comp_proc = proc
        except Exception as exc:
            GLib.idle_add(self._on_comp_finished, -1, out_path, src_sz, str(exc))
            return

        out_time_s = 0.0
        speed_txt = ""
        last_line = ""
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = raw.strip()
            if not line:
                continue
            if line.startswith("out_time_ms="):
                try:
                    out_time_s = int(line.split("=", 1)[1]) / 1_000_000.0
                except ValueError:
                    pass
            elif line.startswith("speed="):
                speed_txt = line.split("=", 1)[1].strip()
                if dur > 0:
                    frac = min(1.0, max(0.0, out_time_s / dur))
                    eta_str = ""
                    try:
                        spd = float(speed_txt.rstrip("x"))
                        if spd > 0:
                            eta_str = f" • ETA {format_seconds((dur - out_time_s) / spd)}"
                    except ValueError:
                        pass
                    GLib.idle_add(
                        self._on_comp_progress,
                        frac,
                        f"{frac * 100:.1f}% • {speed_txt}{eta_str}",
                    )
            elif not line.startswith(("frame=", "fps=", "stream_", "bitrate=", "total_size=", "out_time=", "dup_frames=", "drop_frames=", "progress=")):
                last_line = line

        rc = proc.wait()
        self._comp_proc = None
        GLib.idle_add(self._on_comp_finished, rc, out_path, src_sz, last_line)

    def _on_comp_progress(self, frac: float, text: str) -> None:
        self.comp_progress.set_fraction(frac)
        self.comp_progress.set_text(text)

    def _on_comp_finished(self, rc: int, out_path: str, src_sz: float, last_line: str) -> None:
        self.comp_start_btn.set_sensitive(True)
        self.comp_cancel_btn.set_sensitive(False)
        if self._comp_cancelled:
            self.comp_progress.set_fraction(0.0)
            self.comp_progress.set_text("Cancelled")
            self.comp_status_lbl.set_text("Cancelled")
            if os.path.isfile(out_path):
                try:
                    os.remove(out_path)
                except OSError:
                    pass
        elif rc == 0 and os.path.isfile(out_path):
            out_sz = float(os.path.getsize(out_path))
            saved = max(0.0, (1.0 - out_sz / src_sz) * 100.0) if src_sz > 0 else 0.0
            self.comp_progress.set_fraction(1.0)
            self.comp_progress.set_text("100% • Done")
            self.comp_status_lbl.set_text(
                f"Done: {format_bytes(src_sz)} → {format_bytes(out_sz)} ({saved:.0f}% smaller)"
            )
        else:
            self.comp_status_lbl.set_text(f"Error: {last_line[:70] or f'Exit code {rc}'}")

    def _build_help_tab(self) -> Gtk.Widget:
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, margin=14)
        scroll.add(box)

        help_sections = [
            (
                "Quick Start",
                "• Paste one or more URLs (separated by spaces or newlines) and click Download.\n"
                "• Click Inspect first to preview title, duration, estimated sizes, available languages, and load the Trim sliders.\n"
                "• Allow Playlist: when unchecked (default), a video link with '&list=...' downloads only that single video. Check it to download the entire playlist into a subfolder. (Note: YouTube's 'youtu.be/...' Share links strip '&list=...'; copy the full browser URL for playlists.)\n"
                "• Up to 2 downloads run at the same time; extra URLs stay queued and start automatically.",
            ),
            (
                "Formats & Codecs",
                "• Video -> MP4 (best compatibility across phones, TVs, LiveSlate, WhatsApp), MKV (best for embedding multiple audio/subtitle tracks), WEBM (smallest size via VP9/AV1).\n"
                "• Audio -> OPUS (best quality per MB; YouTube's native audio), M4A (best modern compatibility + native YouTube AAC), MP3 (most universal for older stereos/players), FLAC/WAV (lossless/uncompressed).",
            ),
            (
                "Trimming & Frame Preview",
                "• Click Inspect on a video URL to unlock the Start / End sliders and live frame preview.\n"
                "• You can also type timestamps directly (e.g. 00:01:15) or leave Start/End blank for the full video.",
            ),
            (
                "Audio & Subtitle Languages",
                "• Audio Langs: enter comma-separated codes (e.g. en,hi). In Video + Audio mode, multiple tracks are merged when available.\n"
                "• Sub Langs: enter comma-separated subtitle codes (e.g. en.*,hi,es) and enable Subtitles.",
            ),
            (
                "Browser Cookies",
                "• Needed only for age-restricted, members-only, private playlists, or 'Sign in to confirm you're not a bot' errors.\n"
                "• Pick the browser where you are logged in (e.g. Chrome or Firefox); leave on None for normal public videos.",
            ),
        ]

        for heading, body in help_sections:
            frame = Gtk.Frame(label=heading)
            lbl = Gtk.Label(label=body, margin=10)
            lbl.set_xalign(0)
            lbl.set_line_wrap(True)
            lbl.set_selectable(True)
            frame.add(lbl)
            box.pack_start(frame, False, False, 0)

        return scroll

    def _populate_quality_combo(self) -> None:
        self.qual_combo.remove_all()
        mode = self.mode_combo.get_active_id() or "video_audio"
        if mode == "audio_only":
            for qid, qlabel in [
                ("0", "Best (VBR 0)"),
                ("320K", "320 kbps"),
                ("256K", "256 kbps"),
                ("192K", "192 kbps"),
                ("128K", "128 kbps"),
                ("96K", "96 kbps"),
            ]:
                self.qual_combo.append(qid, qlabel)
            self.qual_combo.set_active_id(str(self.settings.get("audio_quality", "0")))
        else:
            for qid, qlabel in [
                ("0", "Best Available"),
                ("2160", "2160p (4K)"),
                ("1440", "1440p (2K)"),
                ("1080", "1080p (Full HD)"),
                ("720", "720p (HD)"),
                ("480", "480p"),
                ("360", "360p"),
            ]:
                self.qual_combo.append(qid, qlabel)
            self.qual_combo.set_active_id(str(self.settings.get("quality", "1080")))

    def _populate_ext_combo(self) -> None:
        self.ext_combo.remove_all()
        mode = self.mode_combo.get_active_id() or "video_audio"
        if mode == "audio_only":
            for eid, elabel in [
                ("m4a", "M4A (Best compat)"),
                ("opus", "OPUS (Best quality/MB)"),
                ("mp3", "MP3 (Universal)"),
                ("flac", "FLAC (Lossless)"),
                ("wav", "WAV (Uncompressed)"),
            ]:
                self.ext_combo.append(eid, elabel)
            self.ext_combo.set_active_id(self.settings.get("audio_ext", "m4a"))
        else:
            for eid, elabel in [
                ("mp4", "MP4 (Best compat)"),
                ("mkv", "MKV (Multi-track)"),
                ("webm", "WEBM (Smallest/VP9)"),
                ("auto", "Auto"),
            ]:
                self.ext_combo.append(eid, elabel)
            self.ext_combo.set_active_id(self.settings.get("video_ext", "mp4"))

    def _sync_mode_sensitivity(self) -> None:
        mode = self.mode_combo.get_active_id() or "video_audio"
        is_audio = mode == "audio_only"
        self.qual_combo.set_sensitive(True)
        self.subs_chk.set_sensitive(not is_audio)

    def _on_mode_changed(self, _w: Gtk.Widget) -> None:
        self._populate_quality_combo()
        self._populate_ext_combo()
        self._sync_mode_sensitivity()

    def _build_help_tab(self) -> Gtk.Widget:
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, margin=14)
        scroll.add(box)

        help_sections = [
            (
                "Quick Start",
                "• Paste one or more URLs (separated by spaces or newlines) and click Download.\n"
                "• Click Inspect first to preview title, duration, estimated sizes, available languages, and load the Trim sliders.\n"
                "• Allow Playlist: when unchecked (default), a video link with '&list=...' downloads only that single video. Check it to download the entire playlist into a subfolder. (Note: YouTube's 'youtu.be/...' Share links strip '&list=...'; copy the full browser URL for playlists.)\n"
                "• Up to 2 downloads run at the same time; extra URLs stay queued and start automatically.",
            ),
            (
                "Formats & Codecs",
                "• Video -> MP4 (best compatibility across phones, TVs, LiveSlate, WhatsApp), MKV (best for embedding multiple audio/subtitle tracks), WEBM (smallest size via VP9/AV1).\n"
                "• Audio -> OPUS (best quality per MB; YouTube's native audio), M4A (best modern compatibility + native YouTube AAC), MP3 (most universal for older stereos/players), FLAC/WAV (lossless/uncompressed).",
            ),
            (
                "Trimming & Frame Preview",
                "• Click Inspect on a video URL to unlock the Start / End sliders and live frame preview.\n"
                "• You can also type timestamps directly (e.g. 00:01:15) or leave Start/End blank for the full video.",
            ),
            (
                "Audio & Subtitle Languages",
                "• Audio Langs: enter comma-separated codes (e.g. en,hi). In Video + Audio mode, multiple tracks are merged when available.\n"
                "• Sub Langs: enter comma-separated subtitle codes (e.g. en.*,hi,es) and enable Subtitles.",
            ),
            (
                "Browser Cookies",
                "• Needed only for age-restricted, members-only, private playlists, or 'Sign in to confirm you're not a bot' errors.\n"
                "• Pick the browser where you are logged in (e.g. Chrome or Firefox); leave on None for normal public videos.",
            ),
        ]

        for heading, body in help_sections:
            frame = Gtk.Frame(label=heading)
            lbl = Gtk.Label(label=body, margin=10)
            lbl.set_xalign(0)
            lbl.set_line_wrap(True)
            lbl.set_selectable(True)
            frame.add(lbl)
            box.pack_start(frame, False, False, 0)

        return scroll
        self._save_ui_settings()

    def _save_ui_settings(self) -> None:
        mode = self.mode_combo.get_active_id() or "video_audio"
        ext = self.ext_combo.get_active_id()
        qual = self.qual_combo.get_active_id()
        if mode == "audio_only":
            if ext:
                self.settings["audio_ext"] = ext
            if qual:
                self.settings["audio_quality"] = qual
        else:
            if ext:
                self.settings["video_ext"] = ext
            if qual:
                self.settings["quality"] = qual
        self.settings.update(
            {
                "save_dir": self.dir_btn.get_filename() or DEFAULT_DOWNLOAD_DIR,
                "mode": mode,
                "playlist": self.playlist_chk.get_active(),
                "subtitles": self.subs_chk.get_active(),
                "audio_langs": self.audio_langs_entry.get_text().strip(),
                "sub_langs": self.sub_langs_entry.get_text().strip(),
                "embed_meta": self.meta_chk.get_active(),
                "cookies_browser": self.cookies_combo.get_active_id() or "none",
            }
        )
        save_settings(self.settings)

    def _append_log(self, text: str) -> None:
        def _do() -> bool:
            end = self.log_buf.get_end_iter()
            self.log_buf.insert(end, text.rstrip() + "\n")
            return False

        GLib.idle_add(_do)

    def _on_update_ytdlp(self, _w: Gtk.Widget) -> None:
        self.update_btn.set_sensitive(False)
        self.info_lbl.set_text("Updating yt-dlp…")

        def _worker() -> None:
            local_bin = Path.home() / ".local" / "bin" / "yt-dlp"
            try:
                if local_bin.is_file() and os.access(local_bin, os.W_OK):
                    res = subprocess.run([str(local_bin), "-U"], capture_output=True, text=True, timeout=60)
                    out = (res.stdout or res.stderr or "").strip()
                    last_line = out.splitlines()[-1] if out else f"Exited with code {res.returncode}"
                    ok = res.returncode == 0
                else:
                    local_bin.parent.mkdir(parents=True, exist_ok=True)
                    import urllib.request

                    url = "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp"
                    urllib.request.urlretrieve(url, str(local_bin))
                    os.chmod(local_bin, 0o755)
                    ver = subprocess.run([str(local_bin), "--version"], capture_output=True, text=True, timeout=10)
                    last_line = f"Installed latest yt-dlp ({ver.stdout.strip()}) to ~/.local/bin/yt-dlp"
                    ok = True

                if ok:
                    self.ytdlp_bin = str(local_bin)

                def _done() -> bool:
                    self.update_btn.set_sensitive(True)
                    self.info_lbl.set_text(last_line)
                    if ok:
                        self.bin_lbl.set_text("yt-dlp ready")
                        ctx = self.bin_lbl.get_style_context()
                        ctx.remove_class("status-err")
                        ctx.add_class("status-ok")
                    return False

                GLib.idle_add(_done)
            except Exception as exc:
                GLib.idle_add(self.info_lbl.set_text, f"Update error: {exc}")
                GLib.idle_add(self.update_btn.set_sensitive, True)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_paste(self, _w: Gtk.Widget) -> None:
        cb = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
        txt = cb.wait_for_text()
        if txt:
            self.url_entry.set_text(txt.strip())

    def _on_open_folder(self, _w: Gtk.Widget) -> None:
        folder = self.dir_btn.get_filename() or DEFAULT_DOWNLOAD_DIR
        subprocess.Popen(["xdg-open", folder])

    def _on_inspect(self, _w: Gtk.Widget) -> None:
        url = self.url_entry.get_text().strip()
        if not url.startswith(("http://", "https://")):
            self.info_lbl.set_text("Enter a valid http:// or https:// URL first.")
            return
        if not self.ytdlp_bin:
            self.info_lbl.set_text("yt-dlp is not installed on PATH.")
            return

        self.info_lbl.set_text("Inspecting URL…")
        cookies = self.cookies_combo.get_active_id() or "none"

        def _worker() -> None:
            cmd = [self.ytdlp_bin, "--dump-single-json", "--flat-playlist", "--no-warnings"]
            if cookies != "none":
                cmd += ["--cookies-from-browser", cookies]
            cmd.append(url)
            try:
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
                if res.returncode != 0:
                    msg = (res.stderr or res.stdout or "Inspect failed").strip().splitlines()[-1]
                    GLib.idle_add(self.info_lbl.set_text, f"Error: {msg}")
                    return
                data = json.loads(res.stdout)
                title = data.get("title") or "Untitled"
                entries = data.get("entries")
                if isinstance(entries, list):
                    summary = f"Playlist: {title} ({len(entries)} items)"
                    GLib.idle_add(self._set_inspect_preview, "", 0.0)
                else:
                    dur = data.get("duration_string") or ""
                    dur_sec = float(data.get("duration") or 0.0)
                    uploader = data.get("uploader") or ""
                    size_str = format_bytes(estimate_size_bytes(data))
                    parts = [title]
                    if uploader:
                        parts.append(uploader)
                    if dur:
                        parts.append(dur)
                    if size_str:
                        parts.append(f"~{size_str}")
                    # Collect available resolutions, audio languages, and subtitle languages
                    fmts = data.get("formats") or []
                    res_sizes: dict[int, float] = {}
                    aud_langs: list[str] = []
                    for f in fmts:
                        h = f.get("height")
                        if h and f.get("vcodec") not in (None, "none"):
                            sz = float(f.get("filesize") or f.get("filesize_approx") or 0)
                            if h not in res_sizes or sz > res_sizes[h]:
                                res_sizes[h] = sz
                        al = f.get("language")
                        if al and f.get("acodec") not in (None, "none") and al not in aud_langs:
                            aud_langs.append(al)
                    if res_sizes:
                        top_res = sorted(res_sizes.keys(), reverse=True)[:4]
                        res_str = ", ".join(
                            f"{h}p({format_bytes(res_sizes[h])})" if res_sizes[h] > 0 else f"{h}p"
                            for h in top_res
                        )
                        parts.append(f"Res: {res_str}")
                    if aud_langs:
                        parts.append(f"Aud: {','.join(aud_langs[:5])}")
                    subs = list((data.get("subtitles") or {}).keys())
                    if subs:
                        parts.append(f"Subs: {','.join(subs[:5])}")
                    summary = "  •  ".join(parts)
                    self._append_log(f"[Inspect] {summary}")
                    stream_url = pick_preview_url(data) if dur_sec > 0 else ""
                    GLib.idle_add(self._set_inspect_preview, stream_url, dur_sec)
                GLib.idle_add(self.info_lbl.set_text, summary)
            except Exception as exc:
                GLib.idle_add(self.info_lbl.set_text, f"Inspect error: {exc}")

        threading.Thread(target=_worker, daemon=True).start()

    def _set_inspect_preview(self, stream_url: str, duration: float) -> bool:
        self._preview_stream_url = stream_url
        self._preview_duration = duration
        self._syncing_trim = True
        try:
            if duration > 0:
                self.start_scale.set_range(0, duration)
                self.end_scale.set_range(0, duration)
                self.start_scale.set_value(0)
                self.end_scale.set_value(duration)
                self.start_scale.set_sensitive(True)
                self.end_scale.set_sensitive(True)
                self.trim_start_entry.set_text("")
                self.trim_end_entry.set_text("")
                if stream_url and self.ffmpeg_bin:
                    self._schedule_frame_preview(0.0)
                else:
                    self.frame_lbl.set_text("Preview unavailable")
            else:
                self.start_scale.set_sensitive(False)
                self.end_scale.set_sensitive(False)
                self.frame_img.clear()
                self.frame_lbl.set_text("No frame loaded")
        finally:
            self._syncing_trim = False
        return False

    def _on_reset_trim(self, _w: Gtk.Widget) -> None:
        self._syncing_trim = True
        try:
            self.trim_start_entry.set_text("")
            self.trim_end_entry.set_text("")
            if self._preview_duration > 0:
                self.start_scale.set_value(0)
                self.end_scale.set_value(self._preview_duration)
                if self._preview_stream_url and self.ffmpeg_bin:
                    self._schedule_frame_preview(0.0)
        finally:
            self._syncing_trim = False

    def _on_trim_slider_changed(self, which: str) -> None:
        if self._syncing_trim or self._preview_duration <= 0:
            return
        self._syncing_trim = True
        try:
            s_val = self.start_scale.get_value()
            e_val = self.end_scale.get_value()
            if which == "start" and s_val > e_val:
                e_val = s_val
                self.end_scale.set_value(e_val)
            elif which == "end" and e_val < s_val:
                s_val = e_val
                self.start_scale.set_value(s_val)

            self.trim_start_entry.set_text("" if s_val <= 0.5 else format_seconds(s_val))
            self.trim_end_entry.set_text(
                "" if e_val >= self._preview_duration - 0.5 else format_seconds(e_val)
            )
            target = s_val if which == "start" else e_val
            self._schedule_frame_preview(target)
        finally:
            self._syncing_trim = False

    def _on_trim_entry_changed(self, which: str) -> None:
        if self._syncing_trim or self._preview_duration <= 0:
            return
        text = self.trim_start_entry.get_text() if which == "start" else self.trim_end_entry.get_text()
        sec = parse_seconds(text)
        if sec is None:
            return
        sec = min(sec, self._preview_duration)
        self._syncing_trim = True
        try:
            if which == "start":
                self.start_scale.set_value(sec)
            else:
                self.end_scale.set_value(sec)
            self._schedule_frame_preview(sec)
        finally:
            self._syncing_trim = False

    def _schedule_frame_preview(self, sec: float) -> None:
        if not self._preview_stream_url or not self.ffmpeg_bin:
            return
        if self._preview_timer_id is not None:
            GLib.source_remove(self._preview_timer_id)
        self._preview_gen += 1
        gen = self._preview_gen
        self.frame_lbl.set_text(f"Loading @ {format_seconds(sec)}…")

        def _fire() -> bool:
            self._preview_timer_id = None
            threading.Thread(target=self._fetch_frame_worker, args=(sec, gen), daemon=True).start()
            return False

        self._preview_timer_id = GLib.timeout_add(250, _fire)

    def _fetch_frame_worker(self, sec: float, gen: int) -> None:
        if gen != self._preview_gen or self._closing:
            return
        cmd = [
            self.ffmpeg_bin,
            "-ss",
            f"{sec:.2f}",
            "-i",
            self._preview_stream_url,
            "-frames:v",
            "1",
            "-vf",
            "scale=213:-1",
            "-f",
            "image2pipe",
            "-vcodec",
            "png",
            "-",
        ]
        try:
            res = subprocess.run(cmd, capture_output=True, timeout=12)
            if gen != self._preview_gen:
                return
            if res.returncode != 0 or not res.stdout:
                GLib.idle_add(self.frame_lbl.set_text, "Preview unavailable")
                return
            loader = GdkPixbuf.PixbufLoader.new_with_type("png")
            loader.write(res.stdout)
            loader.close()
            pixbuf = loader.get_pixbuf()
            if pixbuf is not None:
                GLib.idle_add(self._apply_frame_pixbuf, pixbuf, sec, gen)
        except Exception:
            if gen == self._preview_gen:
                GLib.idle_add(self.frame_lbl.set_text, "Preview unavailable")

    def _apply_frame_pixbuf(self, pixbuf: GdkPixbuf.Pixbuf, sec: float, gen: int) -> bool:
        if gen == self._preview_gen:
            self.frame_img.set_from_pixbuf(pixbuf)
            self.frame_lbl.set_text(f"Frame @ {format_seconds(sec)}")
        return False

    def _on_add_download(self) -> None:
        raw = self.url_entry.get_text().strip()
        urls = [u.strip() for u in raw.split() if u.strip()]
        if not urls:
            self.info_lbl.set_text("Paste a URL first.")
            return
        if not self.ytdlp_bin:
            self.info_lbl.set_text("yt-dlp is not installed on PATH.")
            return

        self._save_ui_settings()
        trim_start = self.trim_start_entry.get_text().strip()
        trim_end = self.trim_end_entry.get_text().strip()
        for url in urls:
            if not url.startswith(("http://", "https://")):
                self.info_lbl.set_text(f"Invalid URL: {url}")
                continue
            job = DownloadJob(
                job_id=uuid.uuid4().hex[:8],
                url=url,
                mode=self.mode_combo.get_active_id() or "video_audio",
                quality=self.settings.get("quality", "1080"),
                audio_quality=self.settings.get("audio_quality", "0"),
                video_ext=self.settings.get("video_ext", "mp4"),
                audio_ext=self.settings.get("audio_ext", "m4a"),
                save_dir=self.dir_btn.get_filename() or DEFAULT_DOWNLOAD_DIR,
                playlist=self.playlist_chk.get_active(),
                subtitles=self.subs_chk.get_active(),
                audio_langs=self.audio_langs_entry.get_text().strip(),
                sub_langs=self.sub_langs_entry.get_text().strip(),
                embed_meta=self.meta_chk.get_active(),
                cookies_browser=self.cookies_combo.get_active_id() or "none",
                trim_start=trim_start,
                trim_end=trim_end,
            )
            self.jobs[job.job_id] = job
            self._add_job_row(job)
            self.executor.submit(self._run_job, job)

        self.url_entry.set_text("")

    def _add_job_row(self, job: DownloadJob) -> None:
        row = Gtk.ListBoxRow()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        box.get_style_context().add_class("queue-row")

        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        title_lbl = Gtk.Label(label=job.url)
        title_lbl.set_xalign(0)
        title_lbl.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        top.pack_start(title_lbl, True, True, 0)

        if job.mode == "audio_only":
            mode_tag = f"Audio {job.audio_quality}" if job.audio_quality != "0" else "Audio Best"
        else:
            mode_tag = f"{job.quality}p" if job.quality != "0" else "Best"
        ext_tag = job.audio_ext if job.mode == "audio_only" else job.video_ext
        trim_tag = ""
        if job.trim_start or job.trim_end:
            trim_tag = f" • {job.trim_start or '0'}–{job.trim_end or 'end'}"
        badge = Gtk.Label(label=f"[{mode_tag} • {ext_tag.upper()}{trim_tag}]")
        badge.get_style_context().add_class("muted")
        top.pack_start(badge, False, False, 0)

        cancel_btn = Gtk.Button(label="Cancel")
        cancel_btn.connect("clicked", lambda _w: self._cancel_job(job))
        top.pack_end(cancel_btn, False, False, 0)
        box.pack_start(top, False, False, 0)

        pbar = Gtk.ProgressBar()
        pbar.set_show_text(True)
        pbar.set_text("Queued")
        box.pack_start(pbar, False, False, 0)

        row.add(box)
        self.queue_list.prepend(row)
        row.show_all()

        job.row_widgets = {
            "row": row,
            "title_lbl": title_lbl,
            "pbar": pbar,
            "cancel_btn": cancel_btn,
        }

    def _update_job_ui(self, job: DownloadJob, text: str, frac: Optional[float] = None) -> None:
        def _do() -> bool:
            w = job.row_widgets
            if not w:
                return False
            if job.title:
                w["title_lbl"].set_text(job.title)
            w["pbar"].set_text(text)
            if frac is not None:
                w["pbar"].set_fraction(max(0.0, min(1.0, frac)))
            if job.done or job.failed or job.cancelled:
                w["cancel_btn"].set_label("Remove")
            return False

        GLib.idle_add(_do)

    def _cancel_job(self, job: DownloadJob) -> None:
        if job.done or job.failed or job.cancelled:
            row = job.row_widgets.get("row")
            if row is not None:
                self.queue_list.remove(row)
            self.jobs.pop(job.job_id, None)
            return
        job.cancelled = True
        if job.proc and job.proc.poll() is None:
            try:
                job.proc.terminate()
            except OSError:
                pass
        self._update_job_ui(job, "Cancelled")

    def _on_clear_finished(self, _w: Gtk.Widget) -> None:
        for job_id, job in list(self.jobs.items()):
            if job.done or job.failed or job.cancelled:
                row = job.row_widgets.get("row")
                if row is not None:
                    self.queue_list.remove(row)
                self.jobs.pop(job_id, None)

    def _build_command(self, job: DownloadJob) -> list[str]:
        out_dir = Path(job.save_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        tpl = (
            "%(playlist_title)s/%(playlist_index)02d - %(title).90B [%(id)s].%(ext)s"
            if job.playlist
            else "%(title).90B [%(id)s].%(ext)s"
        )
        cmd = [
            self.ytdlp_bin,
            "--newline",
            "--progress",
            "--no-warnings",
            "--no-mtime",
            "--yes-playlist" if job.playlist else "--no-playlist",
            "-o",
            str(out_dir / tpl),
            "--print",
            "before_dl:TITLE:%(title)s",
            "--print",
            "after_move:FILEPATH:%(filepath)s",
        ]

        if job.cookies_browser != "none":
            cmd += ["--cookies-from-browser", job.cookies_browser]

        langs = [l.strip() for l in job.audio_langs.split(",") if l.strip()]
        if job.mode == "audio_only":
            if langs:
                cmd += ["-f", f"ba[language={langs[0]}]/ba"]
            cmd += ["-x", "--audio-format", job.audio_ext, "--audio-quality", job.audio_quality]
        elif job.mode == "video_only":
            if job.quality != "0":
                cmd += ["-f", f"bv*[height<={job.quality}]/bv*"]
            else:
                cmd += ["-f", "bv*"]
            if job.video_ext != "auto":
                cmd += ["--remux-video", job.video_ext]
        else:
            v_sel = f"bv*[height<={job.quality}]" if job.quality != "0" else "bv*"
            if len(langs) > 1:
                a_sel = "+".join(f"ba[language={l}]" for l in langs)
                cmd += ["--audio-multistreams", "-f", f"{v_sel}+{a_sel}/{v_sel}+ba/b"]
            elif len(langs) == 1:
                cmd += ["-f", f"{v_sel}+ba[language={langs[0]}]/{v_sel}+ba/b"]
            else:
                if job.quality != "0":
                    cmd += ["-f", f"bv*[height<={job.quality}]+ba/b[height<={job.quality}]/b"]
                else:
                    cmd += ["-f", "bv*+ba/b"]
            if job.video_ext != "auto":
                cmd += ["--merge-output-format", job.video_ext]

        if job.subtitles and job.mode != "audio_only":
            sub_langs = job.sub_langs or "en.*,en"
            cmd += ["--write-subs", "--write-auto-subs", "--sub-langs", sub_langs]
            if job.video_ext in ("mp4", "mkv"):
                cmd += ["--embed-subs"]

        if job.embed_meta:
            cmd += ["--add-metadata"]
            if job.mode == "audio_only" and job.audio_ext in ("mp3", "m4a", "opus", "flac"):
                cmd += ["--embed-thumbnail"]
            elif job.mode == "video_audio" and job.video_ext in ("mp4", "mkv"):
                cmd += ["--embed-thumbnail"]

        if job.trim_start or job.trim_end:
            start = job.trim_start or "0"
            end = job.trim_end or "inf"
            cmd += ["--download-sections", f"*{start}-{end}", "--force-keyframes-at-cuts"]

        cmd.append(job.url)
        return cmd

    def _run_job(self, job: DownloadJob) -> None:
        if job.cancelled or self._closing:
            return
        self._update_job_ui(job, "Starting…", 0.0)
        cmd = self._build_command(job)
        self._append_log(f"$ {' '.join(cmd)}")

        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
            job.proc = proc
        except OSError as exc:
            job.failed = True
            self._update_job_ui(job, f"Failed: {exc}", 0.0)
            return

        last_err = ""
        final_path = ""
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith("TITLE:"):
                job.title = line[6:].strip()
                self._update_job_ui(job, "Downloading…")
                continue
            if line.startswith("FILEPATH:"):
                final_path = line[9:].strip()
                continue

            self._append_log(line)
            m = PROGRESS_RE.search(line)
            if m:
                pct = float(m.group(1))
                size = m.group(2) or ""
                speed = m.group(3) or ""
                eta = m.group(4) or ""
                parts = [f"{pct:.1f}%"]
                if size:
                    parts.append(size)
                if speed:
                    parts.append(speed)
                if eta:
                    parts.append(f"ETA {eta}")
                self._update_job_ui(job, " • ".join(parts), pct / 100.0)
            elif line.startswith(("[Merger]", "[ExtractAudio]", "[EmbedThumbnail]", "[Metadata]")):
                self._update_job_ui(job, "Post-processing…", 0.99)
            elif "ERROR:" in line:
                last_err = line

        rc = proc.wait()
        if job.cancelled:
            self._update_job_ui(job, "Cancelled", 0.0)
        elif rc == 0:
            job.done = True
            size_text = ""
            if final_path and os.path.isfile(final_path):
                size_text = format_bytes(os.path.getsize(final_path))
            done_lbl = f"Done • {size_text}" if size_text else "Done"
            self._update_job_ui(job, done_lbl, 1.0)
        else:
            job.failed = True
            err_msg = last_err.replace("ERROR:", "").strip() or f"Exited with code {rc}"
            self._update_job_ui(job, f"Error: {err_msg[:70]}")

    def _on_delete(self, _w: Gtk.Widget, _ev: Gdk.Event) -> bool:
        self._closing = True
        if getattr(self, "_comp_proc", None) and self._comp_proc.poll() is None:
            try:
                self._comp_proc.terminate()
            except OSError:
                pass
        for job in self.jobs.values():
            if job.proc and job.proc.poll() is None:
                try:
                    job.proc.terminate()
                except OSError:
                    pass
        self.executor.shutdown(wait=False)
        return False


class YtDlpApp(Gtk.Application):
    def __init__(self) -> None:
        super().__init__(application_id="local.jo.mediagrab")

    def do_activate(self) -> None:
        win = self.props.active_window
        if not win:
            win = YtDlpWindow(self)
        win.show_all()
        win.present()


if __name__ == "__main__":
    app = YtDlpApp()
    raise SystemExit(app.run(None))
