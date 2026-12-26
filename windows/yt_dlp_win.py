#!/usr/bin/env python3
"""Standalone Windows GUI for yt-dlp (Tkinter + ttk + Pillow)."""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import tkinter as tk
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Optional

try:
    from PIL import Image, ImageTk
except ImportError:
    Image = None
    ImageTk = None

APP_TITLE = "MediaGrab"
CONFIG_DIR = Path(os.environ.get("APPDATA") or Path.home()) / "MediaGrab"
SETTINGS_FILE = CONFIG_DIR / "settings.json"
DEFAULT_DOWNLOAD_DIR = str(Path.home() / "Downloads")

PROGRESS_RE = re.compile(
    r"\[download\]\s+(\d+(?:\.\d+)?)%(?:\s+of\s+~?\s*([^\s]+))?(?:\s+at\s+([^\s]+))?(?:\s+ETA\s+([^\s]+))?"
)

NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0


def find_bundled_or_path(name: str) -> str:
    exe = f"{name}.exe" if sys.platform == "win32" and not name.endswith(".exe") else name
    candidates = [CONFIG_DIR / "bin" / exe]
    if getattr(sys, "frozen", False):
        candidates.append(Path(sys.executable).resolve().parent / exe)
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidates.append(Path(meipass) / exe)
    candidates.append(Path(__file__).resolve().parent / exe)
    for c in candidates:
        if c.is_file():
            return str(c)
    return shutil.which(name) or ""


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
    done: bool = False
    failed: bool = False
    cancelled: bool = False
    proc: Optional[subprocess.Popen] = field(default=None, repr=False)
    widgets: dict = field(default_factory=dict, repr=False)


VIDEO_QUALITY_MAP = [
    ("0", "Best Available"),
    ("2160", "2160p (4K)"),
    ("1440", "1440p (2K)"),
    ("1080", "1080p (Full HD)"),
    ("720", "720p (HD)"),
    ("480", "480p"),
    ("360", "360p"),
]
AUDIO_QUALITY_MAP = [
    ("0", "Best (VBR 0)"),
    ("320K", "320 kbps"),
    ("256K", "256 kbps"),
    ("192K", "192 kbps"),
    ("128K", "128 kbps"),
    ("96K", "96 kbps"),
]
VIDEO_EXT_MAP = [
    ("mp4", "MP4 (Best compat)"),
    ("mkv", "MKV (Multi-track)"),
    ("webm", "WEBM (Smallest/VP9)"),
    ("auto", "Auto"),
]
AUDIO_EXT_MAP = [
    ("m4a", "M4A (Best compat)"),
    ("opus", "OPUS (Best quality/MB)"),
    ("mp3", "MP3 (Universal)"),
    ("flac", "FLAC (Lossless)"),
    ("wav", "WAV (Uncompressed)"),
]
MODE_MAP = [
    ("video_audio", "Video + Audio"),
    ("audio_only", "Audio Only"),
    ("video_only", "Video Only"),
]
COOKIES_MAP = [
    ("none", "None"),
    ("chrome", "Chrome"),
    ("edge", "Edge"),
    ("firefox", "Firefox"),
    ("brave", "Brave"),
]


class YtDlpWinApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title(APP_TITLE)
        self.geometry("820x700")
        self.minsize(740, 600)

        self.settings = load_settings()
        self.ytdlp_bin = find_bundled_or_path("yt-dlp")
        self.ffmpeg_bin = find_bundled_or_path("ffmpeg")
        self.jobs: dict[str, DownloadJob] = {}
        self.executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="ytdlp")
        self._closing = False
        self._preview_stream_url = ""
        self._preview_duration = 0.0
        self._preview_after_id: Optional[str] = None
        self._preview_gen = 0
        self._syncing_trim = False
        self._photo_ref = None

        self._build_ui()
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _build_ui(self) -> None:
        nb = ttk.Notebook(self)
        nb.pack(fill=tk.BOTH, expand=True, padx=8, pady=8)

        main_tab = ttk.Frame(nb, padding=10)
        compress_tab = ttk.Frame(nb, padding=10)
        help_tab = ttk.Frame(nb, padding=10)
        nb.add(main_tab, text="Downloader")
        nb.add(compress_tab, text="Compress")
        nb.add(help_tab, text="Help")

        # Header
        hdr = ttk.Frame(main_tab)
        hdr.pack(fill=tk.X, pady=(0, 6))
        ttk.Label(hdr, text=APP_TITLE, font=("Segoe UI", 13, "bold")).pack(side=tk.LEFT)
        self.update_btn = ttk.Button(hdr, text="Update yt-dlp", command=self._on_update_ytdlp)
        self.update_btn.pack(side=tk.RIGHT, padx=(8, 0))
        status_txt = "yt-dlp ready" if self.ytdlp_bin else "yt-dlp NOT found"
        status_fg = "#1e8449" if self.ytdlp_bin else "#c0392b"
        self.status_lbl = tk.Label(hdr, text=status_txt, fg=status_fg, font=("Segoe UI", 9, "bold"))
        self.status_lbl.pack(side=tk.RIGHT)

        # URL Row
        url_row = ttk.Frame(main_tab)
        url_row.pack(fill=tk.X, pady=(0, 4))
        self.url_var = tk.StringVar()
        self.url_entry = ttk.Entry(url_row, textvariable=self.url_var)
        self.url_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))
        self.url_entry.bind("<Return>", lambda _e: self._on_add_download())

        ttk.Button(url_row, text="Paste", command=self._on_paste).pack(side=tk.LEFT, padx=(0, 4))
        ttk.Button(url_row, text="Inspect", command=self._on_inspect).pack(side=tk.LEFT, padx=(0, 4))
        dl_btn = ttk.Button(url_row, text="Download", command=self._on_add_download)
        dl_btn.pack(side=tk.LEFT)
        if not self.ytdlp_bin:
            dl_btn.state(["disabled"])

        self.info_var = tk.StringVar(value="")
        ttk.Label(main_tab, textvariable=self.info_var, foreground="#555555").pack(fill=tk.X, pady=(0, 6))

        # Resizable PanedWindow: Top (Options + Trim + Save to) <-> Bottom (Downloads)
        paned = ttk.PanedWindow(main_tab, orient=tk.VERTICAL)
        paned.pack(fill=tk.BOTH, expand=True)

        top_pane = ttk.Frame(paned)
        bot_pane = ttk.Frame(paned)
        paned.add(top_pane, weight=1)
        paned.add(bot_pane, weight=1)

        # Options Frame
        opts = ttk.LabelFrame(top_pane, text="Options", padding=8)
        opts.pack(fill=tk.X, pady=(0, 8))

        r0 = ttk.Frame(opts)
        r0.pack(fill=tk.X, pady=(0, 6))

        ttk.Label(r0, text="Mode:").pack(side=tk.LEFT)
        self.mode_var = tk.StringVar()
        self.mode_cb = ttk.Combobox(r0, textvariable=self.mode_var, state="readonly", width=15)
        self.mode_cb["values"] = [label for _, label in MODE_MAP]
        self._set_combo_by_id(self.mode_cb, MODE_MAP, self.settings["mode"])
        self.mode_cb.bind("<<ComboboxSelected>>", self._on_mode_changed)
        self.mode_cb.pack(side=tk.LEFT, padx=(4, 12))

        ttk.Label(r0, text="Quality:").pack(side=tk.LEFT)
        self.qual_var = tk.StringVar()
        self.qual_cb = ttk.Combobox(r0, textvariable=self.qual_var, state="readonly", width=16)
        self.qual_cb.bind("<<ComboboxSelected>>", lambda _e: self._save_ui_settings())
        self.qual_cb.pack(side=tk.LEFT, padx=(4, 12))

        ttk.Label(r0, text="Format:").pack(side=tk.LEFT)
        self.ext_var = tk.StringVar()
        self.ext_cb = ttk.Combobox(r0, textvariable=self.ext_var, state="readonly", width=22)
        self.ext_cb.bind("<<ComboboxSelected>>", lambda _e: self._save_ui_settings())
        self.ext_cb.pack(side=tk.LEFT, padx=(4, 0))

        self._populate_quality_and_ext()

        r1 = ttk.Frame(opts)
        r1.pack(fill=tk.X, pady=(0, 6))
        self.playlist_var = tk.BooleanVar(value=bool(self.settings["playlist"]))
        ttk.Checkbutton(r1, text="Allow Playlist", variable=self.playlist_var, command=self._save_ui_settings).pack(side=tk.LEFT, padx=(0, 12))

        self.subs_var = tk.BooleanVar(value=bool(self.settings["subtitles"]))
        self.subs_chk = ttk.Checkbutton(r1, text="Subtitles", variable=self.subs_var, command=self._save_ui_settings)
        self.subs_chk.pack(side=tk.LEFT, padx=(0, 12))

        self.meta_var = tk.BooleanVar(value=bool(self.settings["embed_meta"]))
        ttk.Checkbutton(r1, text="Embed Thumbnail & Metadata", variable=self.meta_var, command=self._save_ui_settings).pack(side=tk.LEFT, padx=(0, 12))

        ttk.Label(r1, text="Cookies:").pack(side=tk.LEFT)
        self.cookies_var = tk.StringVar()
        self.cookies_cb = ttk.Combobox(r1, textvariable=self.cookies_var, state="readonly", width=10)
        self.cookies_cb["values"] = [label for _, label in COOKIES_MAP]
        self._set_combo_by_id(self.cookies_cb, COOKIES_MAP, self.settings["cookies_browser"])
        self.cookies_cb.bind("<<ComboboxSelected>>", lambda _e: self._save_ui_settings())
        self.cookies_cb.pack(side=tk.LEFT, padx=(4, 0))

        r2 = ttk.Frame(opts)
        r2.pack(fill=tk.X, pady=(0, 4))
        ttk.Label(r2, text="Audio Langs:").pack(side=tk.LEFT)
        self.audio_langs_var = tk.StringVar(value=self.settings.get("audio_langs", ""))
        e_al = ttk.Entry(r2, textvariable=self.audio_langs_var, width=22)
        e_al.pack(side=tk.LEFT, padx=(4, 14))
        e_al.bind("<FocusOut>", lambda _e: self._save_ui_settings())

        ttk.Label(r2, text="Sub Langs:").pack(side=tk.LEFT)
        self.sub_langs_var = tk.StringVar(value=self.settings.get("sub_langs", "en.*,en"))
        e_sl = ttk.Entry(r2, textvariable=self.sub_langs_var, width=22)
        e_sl.pack(side=tk.LEFT, padx=(4, 0))
        e_sl.bind("<FocusOut>", lambda _e: self._save_ui_settings())

        ttk.Label(
            opts,
            text="Tip: Video -> MP4 (all devices) or MKV (multi-audio/subs)  |  Audio -> OPUS (best quality/MB) or M4A (compatible)",
            foreground="#555555",
        ).pack(anchor=tk.W)

        # Trim Frame
        trim_f = ttk.LabelFrame(top_pane, text="Trim (Optional — click Inspect to load slider & frame preview)", padding=8)
        trim_f.pack(fill=tk.X, pady=(0, 8))

        trim_left = ttk.Frame(trim_f)
        trim_left.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(0, 10))

        tr0 = ttk.Frame(trim_left)
        tr0.pack(fill=tk.X, pady=(0, 4))
        ttk.Label(tr0, text="Start:", width=6).pack(side=tk.LEFT)
        self.start_var = tk.DoubleVar(value=0.0)
        self.start_scale = ttk.Scale(tr0, from_=0, to=100, variable=self.start_var, command=lambda _v: self._on_trim_slider("start"))
        self.start_scale.state(["disabled"])
        self.start_scale.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(4, 6))
        self.trim_start_var = tk.StringVar()
        self.trim_start_entry = ttk.Entry(tr0, textvariable=self.trim_start_var, width=10)
        self.trim_start_entry.pack(side=tk.LEFT)
        self.trim_start_entry.bind("<FocusOut>", lambda _e: self._on_trim_entry("start"))

        tr1 = ttk.Frame(trim_left)
        tr1.pack(fill=tk.X, pady=(0, 4))
        ttk.Label(tr1, text="End:", width=6).pack(side=tk.LEFT)
        self.end_var = tk.DoubleVar(value=100.0)
        self.end_scale = ttk.Scale(tr1, from_=0, to=100, variable=self.end_var, command=lambda _v: self._on_trim_slider("end"))
        self.end_scale.state(["disabled"])
        self.end_scale.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(4, 6))
        self.trim_end_var = tk.StringVar()
        self.trim_end_entry = ttk.Entry(tr1, textvariable=self.trim_end_var, width=10)
        self.trim_end_entry.pack(side=tk.LEFT)
        self.trim_end_entry.bind("<FocusOut>", lambda _e: self._on_trim_entry("end"))

        ttk.Button(trim_left, text="Reset Trim", command=self._on_reset_trim).pack(anchor=tk.E)

        trim_right = ttk.Frame(trim_f)
        trim_right.pack(side=tk.RIGHT)
        self.frame_lbl_img = tk.Label(trim_right, text="No frame", width=28, height=7, bg="#1e1e1e", fg="#cccccc")
        self.frame_lbl_img.pack()
        self.frame_txt_var = tk.StringVar(value="No frame loaded")
        ttk.Label(trim_right, textvariable=self.frame_txt_var, foreground="#555555").pack()

        # Save Directory
        dir_row = ttk.Frame(top_pane)
        dir_row.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(dir_row, text="Save to:").pack(side=tk.LEFT)
        self.dir_var = tk.StringVar(value=self.settings["save_dir"])
        ttk.Entry(dir_row, textvariable=self.dir_var, state="readonly").pack(side=tk.LEFT, fill=tk.X, expand=True, padx=6)
        ttk.Button(dir_row, text="Browse…", command=self._on_browse_dir).pack(side=tk.LEFT, padx=(0, 4))
        ttk.Button(dir_row, text="Open Folder", command=self._on_open_folder).pack(side=tk.LEFT)

        # Queue Header + Scrollable Queue
        q_hdr = ttk.Frame(bot_pane)
        q_hdr.pack(fill=tk.X, pady=(0, 4))
        ttk.Label(q_hdr, text="Downloads", font=("Segoe UI", 11, "bold")).pack(side=tk.LEFT)
        ttk.Button(q_hdr, text="Clear Finished", command=self._on_clear_finished).pack(side=tk.RIGHT)

        q_wrap = ttk.Frame(bot_pane)
        q_wrap.pack(fill=tk.BOTH, expand=True)
        self.q_canvas = tk.Canvas(q_wrap, highlightthickness=0)
        q_scroll = ttk.Scrollbar(q_wrap, orient=tk.VERTICAL, command=self.q_canvas.yview)
        self.q_inner = ttk.Frame(self.q_canvas)
        self.q_inner.bind("<Configure>", lambda _e: self.q_canvas.configure(scrollregion=self.q_canvas.bbox("all")))
        self.q_win_id = self.q_canvas.create_window((0, 0), window=self.q_inner, anchor="nw")
        self.q_canvas.bind("<Configure>", lambda e: self.q_canvas.itemconfigure(self.q_win_id, width=e.width))
        self.q_canvas.configure(yscrollcommand=q_scroll.set)
        self.q_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        q_scroll.pack(side=tk.RIGHT, fill=tk.Y)

        # Help Tab
        self._build_compress_tab(compress_tab)
        self._build_help_tab(help_tab)

    def _build_compress_tab(self, parent: ttk.Frame) -> None:
        self._comp_proc: Optional[subprocess.Popen[str]] = None
        self._comp_cancelled = False
        self._comp_meta: dict[str, float | int | str] = {}
        self.ffmpeg_bin = find_bundled_or_path("ffmpeg")
        self.ffprobe_bin = find_bundled_or_path("ffprobe")

        hdr = ttk.Frame(parent)
        hdr.pack(fill=tk.X, pady=(0, 6))
        ttk.Label(hdr, text="Video Compressor", font=("Segoe UI", 12, "bold")).pack(side=tk.LEFT)
        ff_txt = "ffmpeg ready" if self.ffmpeg_bin else "ffmpeg NOT found"
        ff_fg = "#1e8449" if self.ffmpeg_bin else "#c0392b"
        tk.Label(hdr, text=ff_txt, fg=ff_fg, font=("Segoe UI", 9, "bold")).pack(side=tk.RIGHT)

        # Source file
        in_frm = ttk.LabelFrame(parent, text="Source Video", padding=8)
        in_frm.pack(fill=tk.X, pady=(0, 6))
        in_row = ttk.Frame(in_frm)
        in_row.pack(fill=tk.X)
        self.comp_in_var = tk.StringVar()
        ttk.Entry(in_row, textvariable=self.comp_in_var).pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Button(in_row, text="Browse…", command=self._on_comp_browse_in).pack(side=tk.LEFT, padx=(6, 0))
        self.comp_src_var = tk.StringVar(value="Pick a video to inspect resolution, duration, bitrate, and suggested settings.")
        ttk.Label(in_frm, textvariable=self.comp_src_var, foreground="#555").pack(anchor=tk.W, pady=(4, 0))

        # Options
        opt_frm = ttk.LabelFrame(parent, text="Compression Settings", padding=8)
        opt_frm.pack(fill=tk.X, pady=(0, 6))
        opt_frm.columnconfigure(1, weight=1)

        ttk.Label(opt_frm, text="Encoder:").grid(row=0, column=0, sticky=tk.W, pady=3, padx=(0, 8))
        self._comp_presets = [
            ("x264_veryfast", "Fastest (H.264 VeryFast)"),
            ("x264_fast", "Balanced (H.264 Fast)"),
            ("x264_med", "Quality (H.264 Medium)"),
            ("x265_fast", "Smallest (H.265 / HEVC Fast)"),
        ]
        self.comp_preset_cb = ttk.Combobox(opt_frm, state="readonly", values=[x[1] for x in self._comp_presets])
        self.comp_preset_cb.current(0)
        self.comp_preset_cb.bind("<<ComboboxSelected>>", lambda _e: self._update_comp_estimate())
        self.comp_preset_cb.grid(row=0, column=1, columnspan=2, sticky=tk.EW, pady=3)

        ttk.Label(opt_frm, text="Resolution:").grid(row=1, column=0, sticky=tk.W, pady=3, padx=(0, 8))
        self._comp_res_list = [
            ("orig", "Original"),
            ("1080", "1080p (1920x1080 max)"),
            ("720", "720p (1280x720 max)"),
            ("480", "480p (854x480 max)"),
            ("360", "360p (640x360 max)"),
        ]
        self.comp_res_cb = ttk.Combobox(opt_frm, state="readonly", values=[x[1] for x in self._comp_res_list])
        self.comp_res_cb.current(0)
        self.comp_res_cb.bind("<<ComboboxSelected>>", lambda _e: self._apply_suggested_bitrate())
        self.comp_res_cb.grid(row=1, column=1, columnspan=2, sticky=tk.EW, pady=3)

        ttk.Label(opt_frm, text="Control Mode:").grid(row=2, column=0, sticky=tk.W, pady=3, padx=(0, 8))
        self._comp_modes = [
            ("bitrate", "Target Bitrate (predictable size)"),
            ("crf", "Constant Quality (CRF)"),
        ]
        self.comp_mode_cb = ttk.Combobox(opt_frm, state="readonly", values=[x[1] for x in self._comp_modes])
        self.comp_mode_cb.current(0)
        self.comp_mode_cb.bind("<<ComboboxSelected>>", lambda _e: self._on_comp_mode_changed())
        self.comp_mode_cb.grid(row=2, column=1, columnspan=2, sticky=tk.EW, pady=3)

        ttk.Label(opt_frm, text="Video Bitrate (kbps):").grid(row=3, column=0, sticky=tk.W, pady=3, padx=(0, 8))
        self.comp_br_var = tk.IntVar(value=1400)
        self.comp_br_spin = ttk.Spinbox(opt_frm, from_=150, to=50000, increment=100, textvariable=self.comp_br_var, command=self._update_comp_estimate)
        self.comp_br_spin.bind("<KeyRelease>", lambda _e: self._update_comp_estimate())
        self.comp_br_spin.grid(row=3, column=1, sticky=tk.EW, pady=3)
        self.comp_suggest_btn = ttk.Button(opt_frm, text="Use Suggested", command=self._apply_suggested_bitrate)
        self.comp_suggest_btn.grid(row=3, column=2, padx=(6, 0), pady=3)

        ttk.Label(opt_frm, text="Quality (CRF):").grid(row=4, column=0, sticky=tk.W, pady=3, padx=(0, 8))
        self.comp_crf_var = tk.IntVar(value=24)
        self.comp_crf_spin = ttk.Spinbox(opt_frm, from_=16, to=36, increment=1, textvariable=self.comp_crf_var, state="disabled", command=self._update_comp_estimate)
        self.comp_crf_spin.grid(row=4, column=1, sticky=tk.EW, pady=3)
        ttk.Label(opt_frm, text="Lower = sharper & larger", foreground="#555").grid(row=4, column=2, sticky=tk.W, padx=(6, 0))

        ttk.Label(opt_frm, text="Audio:").grid(row=5, column=0, sticky=tk.W, pady=3, padx=(0, 8))
        self._comp_audios = [("128", "AAC 128 kbps"), ("96", "AAC 96 kbps"), ("copy", "Copy Original")]
        self.comp_audio_cb = ttk.Combobox(opt_frm, state="readonly", values=[x[1] for x in self._comp_audios])
        self.comp_audio_cb.current(0)
        self.comp_audio_cb.bind("<<ComboboxSelected>>", lambda _e: self._update_comp_estimate())
        self.comp_audio_cb.grid(row=5, column=1, columnspan=2, sticky=tk.EW, pady=3)

        # Output & Estimate
        out_frm = ttk.LabelFrame(parent, text="Output & Estimate", padding=8)
        out_frm.pack(fill=tk.X, pady=(0, 6))
        out_row = ttk.Frame(out_frm)
        out_row.pack(fill=tk.X)
        self.comp_out_var = tk.StringVar()
        ttk.Entry(out_row, textvariable=self.comp_out_var).pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Button(out_row, text="Save As…", command=self._on_comp_browse_out).pack(side=tk.LEFT, padx=(6, 0))
        self.comp_est_var = tk.StringVar(value="Estimated final size: —")
        ttk.Label(out_frm, textvariable=self.comp_est_var).pack(anchor=tk.W, pady=(4, 0))

        # Action & Progress
        act_row = ttk.Frame(parent)
        act_row.pack(fill=tk.X, pady=(0, 6))
        self.comp_start_btn = ttk.Button(act_row, text="Compress Video", command=self._on_comp_start)
        if not self.ffmpeg_bin:
            self.comp_start_btn.config(state="disabled")
        self.comp_start_btn.pack(side=tk.LEFT)
        self.comp_cancel_btn = ttk.Button(act_row, text="Cancel", command=self._on_comp_cancel, state="disabled")
        self.comp_cancel_btn.pack(side=tk.LEFT, padx=(6, 8))
        self.comp_status_var = tk.StringVar(value="Ready")
        ttk.Label(act_row, textvariable=self.comp_status_var, foreground="#555").pack(side=tk.LEFT, fill=tk.X, expand=True)

        self.comp_prog = ttk.Progressbar(parent, mode="determinate", maximum=100)
        self.comp_prog.pack(fill=tk.X)

    def _on_comp_browse_in(self) -> None:
        path = filedialog.askopenfilename(
            title="Select Video File",
            filetypes=[("Video files", "*.mp4 *.mkv *.mov *.avi *.webm *.m4v *.flv *.ts"), ("All files", "*.*")],
        )
        if not path or not os.path.isfile(path):
            return
        self.comp_in_var.set(path)
        p = Path(path)
        self.comp_out_var.set(str(p.with_name(f"{p.stem}_compressed.mp4")))
        self.comp_src_var.set("Inspecting video…")
        threading.Thread(target=self._probe_video_worker, args=(path,), daemon=True).start()

    def _probe_video_worker(self, path: str) -> None:
        meta: dict[str, float | int | str] = {"size": os.path.getsize(path)}
        kw = {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}
        try:
            if self.ffprobe_bin:
                res = subprocess.run(
                    [self.ffprobe_bin, "-v", "quiet", "-print_format", "json", "-show_format", "-show_streams", path],
                    capture_output=True, text=True, timeout=15, **kw,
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
            elif self.ffmpeg_bin:
                res = subprocess.run([self.ffmpeg_bin, "-i", path], capture_output=True, text=True, timeout=15, **kw)
                txt = res.stderr or ""
                m_dur = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", txt)
                if m_dur:
                    meta["duration"] = int(m_dur.group(1)) * 3600 + int(m_dur.group(2)) * 60 + float(m_dur.group(3))
                m_br = re.search(r"bitrate:\s*(\d+)\s*kb/s", txt)
                if m_br:
                    meta["bitrate"] = int(m_br.group(1)) * 1000
                m_res = re.search(r"Video:\s*([^\s,]+).*?(\d{2,5})x(\d{2,5})", txt)
                if m_res:
                    meta["vcodec"] = m_res.group(1)
                    meta["width"] = int(m_res.group(2))
                    meta["height"] = int(m_res.group(3))
        except Exception:
            pass
        self.after(0, self._on_probe_done, meta)

    def _on_probe_done(self, meta: dict[str, float | int | str]) -> None:
        self._comp_meta = meta
        dur = float(meta.get("duration") or 0.0)
        w = int(meta.get("width") or 0)
        h = int(meta.get("height") or 0)
        br_kbps = int(meta.get("bitrate") or 0) // 1000
        sz = format_bytes(float(meta.get("size") or 0))
        vcodec = str(meta.get("vcodec") or "unknown")
        self.comp_src_var.set(f"{w}x{h} • {vcodec} • {format_seconds(dur)} • {br_kbps} kbps • {sz}")
        self._apply_suggested_bitrate()

    def _suggested_bitrate_kbps(self) -> int:
        res_id = self._get_combo_id(self.comp_res_cb, self._comp_res_list)
        src_h = int(self._comp_meta.get("height") or 720)
        target_h = src_h if res_id == "orig" else min(src_h or int(res_id), int(res_id))
        base = 2400 if target_h >= 1080 else (1200 if target_h >= 720 else (700 if target_h >= 480 else 450))
        src_br = int(self._comp_meta.get("bitrate") or 0) // 1000
        if src_br > 0:
            base = min(base, max(300, int(src_br * 0.55)))
        if self._get_combo_id(self.comp_preset_cb, self._comp_presets) == "x265_fast":
            base = max(250, int(base * 0.72))
        return base

    def _apply_suggested_bitrate(self) -> None:
        self.comp_br_var.set(self._suggested_bitrate_kbps())
        self._update_comp_estimate()

    def _on_comp_mode_changed(self) -> None:
        is_br = self._get_combo_id(self.comp_mode_cb, self._comp_modes) == "bitrate"
        self.comp_br_spin.config(state="normal" if is_br else "disabled")
        self.comp_suggest_btn.config(state="normal" if is_br else "disabled")
        self.comp_crf_spin.config(state="disabled" if is_br else "normal")
        self._update_comp_estimate()

    def _update_comp_estimate(self) -> None:
        dur = float(self._comp_meta.get("duration") or 0.0)
        src_sz = float(self._comp_meta.get("size") or 0.0)
        if dur <= 0:
            self.comp_est_var.set("Estimated final size: select a video to calculate")
            return
        aud_id = self._get_combo_id(self.comp_audio_cb, self._comp_audios)
        aud_kbps = 128 if aud_id == "copy" else int(aud_id)
        mode = self._get_combo_id(self.comp_mode_cb, self._comp_modes)
        if mode == "bitrate":
            try:
                v_kbps = int(self.comp_br_var.get())
            except Exception:
                return
            est_bytes = ((v_kbps + aud_kbps) * 1000.0 / 8.0) * dur
            pct = max(0.0, (1.0 - est_bytes / src_sz) * 100.0) if src_sz > 0 else 0.0
            self.comp_est_var.set(f"Estimated final size: ~{format_bytes(est_bytes)} ({pct:.0f}% smaller • suggested {self._suggested_bitrate_kbps()} kbps)")
        else:
            crf = int(self.comp_crf_var.get())
            factor = 0.55 * (0.88 ** (crf - 23))
            if self._get_combo_id(self.comp_preset_cb, self._comp_presets) == "x265_fast":
                factor *= 0.72
            est_bytes = max(src_sz * min(0.95, max(0.08, factor)), 1024.0)
            self.comp_est_var.set(f"Estimated final size (CRF {crf}): ~{format_bytes(est_bytes)} (exact size varies with motion)")

    def _on_comp_browse_out(self) -> None:
        cur = self.comp_out_var.get().strip()
        path = filedialog.asksaveasfilename(
            title="Save Compressed Video",
            defaultextension=".mp4",
            initialdir=os.path.dirname(cur) if cur and os.path.isdir(os.path.dirname(cur)) else None,
            initialfile=os.path.basename(cur) if cur else "compressed.mp4",
            filetypes=[("MP4 Video", "*.mp4"), ("All files", "*.*")],
        )
        if path:
            self.comp_out_var.set(path)

    def _on_comp_start(self) -> None:
        in_path = self.comp_in_var.get().strip()
        out_path = self.comp_out_var.get().strip()
        if not in_path or not os.path.isfile(in_path):
            self.comp_status_var.set("Select a source video first.")
            return
        if not out_path:
            self.comp_status_var.set("Specify an output path.")
            return
        if os.path.abspath(in_path) == os.path.abspath(out_path):
            self.comp_status_var.set("Output path must differ from input file.")
            return

        preset_id = self._get_combo_id(self.comp_preset_cb, self._comp_presets)
        res_id = self._get_combo_id(self.comp_res_cb, self._comp_res_list)
        mode = self._get_combo_id(self.comp_mode_cb, self._comp_modes)
        v_kbps = int(self.comp_br_var.get())
        crf = int(self.comp_crf_var.get())
        aud_id = self._get_combo_id(self.comp_audio_cb, self._comp_audios)

        cmd = [self.ffmpeg_bin, "-y", "-hide_banner", "-progress", "pipe:1", "-nostats", "-i", in_path]
        if res_id != "orig":
            cmd += ["-vf", f"scale=-2:{res_id}"]
        if preset_id == "x265_fast":
            cmd += ["-c:v", "libx265", "-preset", "fast", "-tag:v", "hvc1"]
        elif preset_id == "x264_med":
            cmd += ["-c:v", "libx264", "-preset", "medium"]
        elif preset_id == "x264_fast":
            cmd += ["-c:v", "libx264", "-preset", "fast"]
        else:
            cmd += ["-c:v", "libx264", "-preset", "veryfast"]
        if mode == "bitrate":
            cmd += ["-b:v", f"{v_kbps}k", "-maxrate", f"{int(v_kbps * 1.25)}k", "-bufsize", f"{v_kbps * 2}k"]
        else:
            cmd += ["-crf", str(crf)]
        cmd += ["-c:a", "copy"] if aud_id == "copy" else ["-c:a", "aac", "-b:a", f"{aud_id}k"]
        cmd += ["-movflags", "+faststart", out_path]

        self._comp_cancelled = False
        self.comp_start_btn.config(state="disabled")
        self.comp_cancel_btn.config(state="normal")
        self.comp_prog["value"] = 0
        self.comp_status_var.set("Compressing…")
        dur = float(self._comp_meta.get("duration") or 0.0)
        src_sz = float(self._comp_meta.get("size") or 0.0)
        threading.Thread(target=self._run_compress_worker, args=(cmd, out_path, dur, src_sz), daemon=True).start()

    def _on_comp_cancel(self) -> None:
        self._comp_cancelled = True
        if self._comp_proc and self._comp_proc.poll() is None:
            try:
                self._comp_proc.terminate()
            except OSError:
                pass

    def _run_compress_worker(self, cmd: list[str], out_path: str, dur: float, src_sz: float) -> None:
        kw = {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1, **kw)
            self._comp_proc = proc
        except Exception as exc:
            self.after(0, self._on_comp_finished, -1, out_path, src_sz, str(exc))
            return

        out_time_s = 0.0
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
                    pct = min(100.0, max(0.0, (out_time_s / dur) * 100.0))
                    eta_str = ""
                    try:
                        spd = float(speed_txt.rstrip("x"))
                        if spd > 0:
                            eta_str = f" • ETA {format_seconds((dur - out_time_s) / spd)}"
                    except ValueError:
                        pass
                    self.after(0, self._on_comp_progress, pct, f"{pct:.1f}% • {speed_txt}{eta_str}")
            elif not line.startswith(("frame=", "fps=", "stream_", "bitrate=", "total_size=", "out_time=", "dup_frames=", "drop_frames=", "progress=")):
                last_line = line
        rc = proc.wait()
        self._comp_proc = None
        self.after(0, self._on_comp_finished, rc, out_path, src_sz, last_line)

    def _on_comp_progress(self, pct: float, status: str) -> None:
        self.comp_prog["value"] = pct
        self.comp_status_var.set(status)

    def _on_comp_finished(self, rc: int, out_path: str, src_sz: float, last_line: str) -> None:
        self.comp_start_btn.config(state="normal")
        self.comp_cancel_btn.config(state="disabled")
        if self._comp_cancelled:
            self.comp_prog["value"] = 0
            self.comp_status_var.set("Cancelled")
            if os.path.isfile(out_path):
                try:
                    os.remove(out_path)
                except OSError:
                    pass
        elif rc == 0 and os.path.isfile(out_path):
            out_sz = float(os.path.getsize(out_path))
            saved = max(0.0, (1.0 - out_sz / src_sz) * 100.0) if src_sz > 0 else 0.0
            self.comp_prog["value"] = 100
            self.comp_status_var.set(f"Done: {format_bytes(src_sz)} → {format_bytes(out_sz)} ({saved:.0f}% smaller)")
        else:
            self.comp_status_var.set(f"Error: {last_line[:60] or f'Exit {rc}'}")

    def _build_help_tab(self, parent: ttk.Frame) -> None:
        sections = [
            (
                "Quick Start",
                "• Paste one or more URLs (separated by spaces or newlines) and click Download.\n"
                "• Click Inspect first to preview title, duration, estimated sizes, available languages, and load the Trim sliders.\n"
                "• Allow Playlist: when unchecked (default), a video link with '&list=...' downloads only that single video. Check it to download the entire playlist into a subfolder. (Note: YouTube's 'youtu.be/...' Share links strip '&list=...'; copy the full browser URL for playlists.)\n"
                "• Up to 2 downloads run at the same time; extra URLs stay queued and start automatically.",
            ),
            (
                "Formats & Codecs",
                "• Video -> MP4 (best compatibility across phones, TVs, WhatsApp), MKV (best for multiple audio/subtitle tracks), WEBM (smallest size via VP9/AV1).\n"
                "• Audio -> OPUS (best quality per MB), M4A (best modern compatibility + native YouTube AAC), MP3 (most universal for older stereos/players), FLAC/WAV (lossless/uncompressed).",
            ),
            (
                "Trimming & Frame Preview",
                "• Click Inspect on a video URL to unlock the Start / End sliders and live frame preview.\n"
                "• You can also type timestamps directly (e.g. 00:01:15) or leave Start/End blank for the full video.",
            ),
            (
                "Audio & Subtitle Languages",
                "• Audio Langs: comma-separated codes (e.g. en,hi). In Video + Audio mode, multiple tracks are merged when available.\n"
                "• Sub Langs: comma-separated subtitle codes (e.g. en.*,hi,es) and enable Subtitles.",
            ),
            (
                "Browser Cookies",
                "• Needed only for age-restricted, members-only, private playlists, or bot-check errors.\n"
                "• Pick the browser where you are logged in; leave on None for normal public videos.",
            ),
        ]
        for title, body in sections:
            lf = ttk.LabelFrame(parent, text=title, padding=8)
            lf.pack(fill=tk.X, pady=(0, 8))
            ttk.Label(lf, text=body, justify=tk.LEFT, wraplength=740).pack(anchor=tk.W)

    @staticmethod
    def _set_combo_by_id(cb: ttk.Combobox, mapping: list[tuple[str, str]], target_id: str) -> None:
        for idx, (cid, _) in enumerate(mapping):
            if cid == target_id:
                cb.current(idx)
                return
        cb.current(0)

    @staticmethod
    def _get_combo_id(cb: ttk.Combobox, mapping: list[tuple[str, str]]) -> str:
        idx = cb.current()
        if 0 <= idx < len(mapping):
            return mapping[idx][0]
        return mapping[0][0]

    def _populate_quality_and_ext(self) -> None:
        mode = self._get_combo_id(self.mode_cb, MODE_MAP)
        if mode == "audio_only":
            self.qual_cb["values"] = [label for _, label in AUDIO_QUALITY_MAP]
            self._set_combo_by_id(self.qual_cb, AUDIO_QUALITY_MAP, self.settings.get("audio_quality", "0"))
            self.ext_cb["values"] = [label for _, label in AUDIO_EXT_MAP]
            self._set_combo_by_id(self.ext_cb, AUDIO_EXT_MAP, self.settings.get("audio_ext", "m4a"))
        else:
            self.qual_cb["values"] = [label for _, label in VIDEO_QUALITY_MAP]
            self._set_combo_by_id(self.qual_cb, VIDEO_QUALITY_MAP, self.settings.get("quality", "1080"))
            self.ext_cb["values"] = [label for _, label in VIDEO_EXT_MAP]
            self._set_combo_by_id(self.ext_cb, VIDEO_EXT_MAP, self.settings.get("video_ext", "mp4"))

    def _on_mode_changed(self, _e: object) -> None:
        self._populate_quality_and_ext()
        mode = self._get_combo_id(self.mode_cb, MODE_MAP)
        if mode == "audio_only":
            self.subs_chk.state(["disabled"])
        else:
            self.subs_chk.state(["!disabled"])
        self._save_ui_settings()

    def _save_ui_settings(self) -> None:
        mode = self._get_combo_id(self.mode_cb, MODE_MAP)
        if mode == "audio_only":
            self.settings["audio_quality"] = self._get_combo_id(self.qual_cb, AUDIO_QUALITY_MAP)
            self.settings["audio_ext"] = self._get_combo_id(self.ext_cb, AUDIO_EXT_MAP)
        else:
            self.settings["quality"] = self._get_combo_id(self.qual_cb, VIDEO_QUALITY_MAP)
            self.settings["video_ext"] = self._get_combo_id(self.ext_cb, VIDEO_EXT_MAP)
        self.settings.update(
            {
                "save_dir": self.dir_var.get() or DEFAULT_DOWNLOAD_DIR,
                "mode": mode,
                "playlist": self.playlist_var.get(),
                "subtitles": self.subs_var.get(),
                "audio_langs": self.audio_langs_var.get().strip(),
                "sub_langs": self.sub_langs_var.get().strip(),
                "embed_meta": self.meta_var.get(),
                "cookies_browser": self._get_combo_id(self.cookies_cb, COOKIES_MAP),
            }
        )
        save_settings(self.settings)

    def _on_update_ytdlp(self) -> None:
        self.update_btn.state(["disabled"])
        self.info_var.set("Updating yt-dlp.exe…")

        def _worker() -> None:
            bin_dir = CONFIG_DIR / "bin"
            target = bin_dir / ("yt-dlp.exe" if sys.platform == "win32" else "yt-dlp")
            try:
                if target.is_file():
                    res = subprocess.run([str(target), "-U"], capture_output=True, text=True, timeout=60, creationflags=NO_WINDOW)
                    out = (res.stdout or res.stderr or "").strip()
                    msg = out.splitlines()[-1] if out else f"Exited with code {res.returncode}"
                    ok = res.returncode == 0
                else:
                    bin_dir.mkdir(parents=True, exist_ok=True)
                    import urllib.request

                    dl_name = "yt-dlp.exe" if sys.platform == "win32" else "yt-dlp"
                    urllib.request.urlretrieve(f"https://github.com/yt-dlp/yt-dlp/releases/latest/download/{dl_name}", str(target))
                    if sys.platform != "win32":
                        os.chmod(target, 0o755)
                    ver = subprocess.run([str(target), "--version"], capture_output=True, text=True, timeout=10, creationflags=NO_WINDOW)
                    msg = f"Updated yt-dlp ({ver.stdout.strip()})"
                    ok = True
                if ok:
                    self.ytdlp_bin = str(target)

                def _done() -> None:
                    self.update_btn.state(["!disabled"])
                    self.info_var.set(msg)
                    if ok:
                        self.status_lbl.configure(text="yt-dlp ready", fg="#1e8449")

                self.after(0, _done)
            except Exception as exc:
                self.after(0, self.info_var.set, f"Update error: {exc}")
                self.after(0, lambda: self.update_btn.state(["!disabled"]))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_paste(self) -> None:
        try:
            txt = self.clipboard_get().strip()
            if txt:
                self.url_var.set(txt)
        except tk.TclError:
            pass

    def _on_browse_dir(self) -> None:
        chosen = filedialog.askdirectory(initialdir=self.dir_var.get() or DEFAULT_DOWNLOAD_DIR)
        if chosen:
            self.dir_var.set(chosen)
            self._save_ui_settings()

    def _on_open_folder(self) -> None:
        folder = self.dir_var.get() or DEFAULT_DOWNLOAD_DIR
        if sys.platform == "win32":
            os.startfile(folder)  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["xdg-open", folder])

    def _on_inspect(self) -> None:
        url = self.url_var.get().strip()
        if not url.startswith(("http://", "https://")):
            self.info_var.set("Enter a valid http:// or https:// URL first.")
            return
        if not self.ytdlp_bin:
            self.info_var.set("yt-dlp executable not found.")
            return
        self.info_var.set("Inspecting URL…")
        cookies = self._get_combo_id(self.cookies_cb, COOKIES_MAP)

        def _worker() -> None:
            cmd = [self.ytdlp_bin, "--dump-single-json", "--flat-playlist", "--no-warnings"]
            if cookies != "none":
                cmd += ["--cookies-from-browser", cookies]
            cmd.append(url)
            try:
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=25, creationflags=NO_WINDOW)
                if res.returncode != 0:
                    msg = (res.stderr or res.stdout or "Inspect failed").strip().splitlines()[-1]
                    self.after(0, self.info_var.set, f"Error: {msg}")
                    return
                data = json.loads(res.stdout)
                title = data.get("title") or "Untitled"
                entries = data.get("entries")
                if isinstance(entries, list):
                    summary = f"Playlist: {title} ({len(entries)} items)"
                    self.after(0, self._set_inspect_preview, "", 0.0)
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
                        parts.append(
                            "Res: "
                            + ", ".join(f"{h}p({format_bytes(res_sizes[h])})" if res_sizes[h] > 0 else f"{h}p" for h in top_res)
                        )
                    if aud_langs:
                        parts.append(f"Aud: {','.join(aud_langs[:5])}")
                    subs = list((data.get("subtitles") or {}).keys())
                    if subs:
                        parts.append(f"Subs: {','.join(subs[:5])}")
                    summary = "  •  ".join(parts)
                    stream_url = pick_preview_url(data) if dur_sec > 0 else ""
                    self.after(0, self._set_inspect_preview, stream_url, dur_sec)
                self.after(0, self.info_var.set, summary)
            except Exception as exc:
                self.after(0, self.info_var.set, f"Inspect error: {exc}")

        threading.Thread(target=_worker, daemon=True).start()

    def _set_inspect_preview(self, stream_url: str, duration: float) -> None:
        self._preview_stream_url = stream_url
        self._preview_duration = duration
        self._syncing_trim = True
        try:
            if duration > 0:
                self.start_scale.configure(from_=0, to=duration)
                self.end_scale.configure(from_=0, to=duration)
                self.start_var.set(0.0)
                self.end_var.set(duration)
                self.start_scale.state(["!disabled"])
                self.end_scale.state(["!disabled"])
                self.trim_start_var.set("")
                self.trim_end_var.set("")
                if stream_url and self.ffmpeg_bin and Image is not None:
                    self._schedule_frame_preview(0.0)
                else:
                    self.frame_txt_var.set("Preview unavailable")
            else:
                self.start_scale.state(["disabled"])
                self.end_scale.state(["disabled"])
                self.frame_txt_var.set("No frame loaded")
        finally:
            self._syncing_trim = False

    def _on_reset_trim(self) -> None:
        self._syncing_trim = True
        try:
            self.trim_start_var.set("")
            self.trim_end_var.set("")
            if self._preview_duration > 0:
                self.start_var.set(0.0)
                self.end_var.set(self._preview_duration)
                if self._preview_stream_url and self.ffmpeg_bin and Image is not None:
                    self._schedule_frame_preview(0.0)
        finally:
            self._syncing_trim = False

    def _on_trim_slider(self, which: str) -> None:
        if self._syncing_trim or self._preview_duration <= 0:
            return
        self._syncing_trim = True
        try:
            s_val = self.start_var.get()
            e_val = self.end_var.get()
            if which == "start" and s_val > e_val:
                e_val = s_val
                self.end_var.set(e_val)
            elif which == "end" and e_val < s_val:
                s_val = e_val
                self.start_var.set(s_val)
            self.trim_start_var.set("" if s_val <= 0.5 else format_seconds(s_val))
            self.trim_end_var.set("" if e_val >= self._preview_duration - 0.5 else format_seconds(e_val))
            self._schedule_frame_preview(s_val if which == "start" else e_val)
        finally:
            self._syncing_trim = False

    def _on_trim_entry(self, which: str) -> None:
        if self._syncing_trim or self._preview_duration <= 0:
            return
        sec = parse_seconds(self.trim_start_var.get() if which == "start" else self.trim_end_var.get())
        if sec is None:
            return
        sec = min(sec, self._preview_duration)
        self._syncing_trim = True
        try:
            if which == "start":
                self.start_var.set(sec)
            else:
                self.end_var.set(sec)
            self._schedule_frame_preview(sec)
        finally:
            self._syncing_trim = False

    def _schedule_frame_preview(self, sec: float) -> None:
        if not self._preview_stream_url or not self.ffmpeg_bin or Image is None:
            return
        if self._preview_after_id is not None:
            self.after_cancel(self._preview_after_id)
        self._preview_gen += 1
        gen = self._preview_gen
        self.frame_txt_var.set(f"Loading @ {format_seconds(sec)}…")
        self._preview_after_id = self.after(
            250, lambda: threading.Thread(target=self._fetch_frame_worker, args=(sec, gen), daemon=True).start()
        )

    def _fetch_frame_worker(self, sec: float, gen: int) -> None:
        if gen != self._preview_gen or self._closing:
            return
        cmd = [
            self.ffmpeg_bin,
            "-ss", f"{sec:.2f}",
            "-i", self._preview_stream_url,
            "-frames:v", "1",
            "-vf", "scale=213:-1",
            "-f", "image2pipe",
            "-vcodec", "png",
            "-",
        ]
        try:
            res = subprocess.run(cmd, capture_output=True, timeout=12, creationflags=NO_WINDOW)
            if gen != self._preview_gen or res.returncode != 0 or not res.stdout:
                return
            img = Image.open(io.BytesIO(res.stdout))
            self.after(0, self._apply_frame_image, img, sec, gen)
        except Exception:
            pass

    def _apply_frame_image(self, img: "Image.Image", sec: float, gen: int) -> None:
        if gen == self._preview_gen and ImageTk is not None:
            photo = ImageTk.PhotoImage(img)
            self._photo_ref = photo
            self.frame_lbl_img.configure(image=photo, text="", width=0, height=0)
            self.frame_txt_var.set(f"Frame @ {format_seconds(sec)}")

    def _on_add_download(self) -> None:
        raw = self.url_var.get().strip()
        urls = [u.strip() for u in raw.split() if u.strip()]
        if not urls:
            self.info_var.set("Paste a URL first.")
            return
        if not self.ytdlp_bin:
            self.info_var.set("yt-dlp executable not found.")
            return
        self._save_ui_settings()
        trim_s = self.trim_start_var.get().strip()
        trim_e = self.trim_end_var.get().strip()
        for url in urls:
            if not url.startswith(("http://", "https://")):
                self.info_var.set(f"Invalid URL: {url}")
                continue
            job = DownloadJob(
                job_id=uuid.uuid4().hex[:8],
                url=url,
                mode=self.settings["mode"],
                quality=self.settings["quality"],
                audio_quality=self.settings["audio_quality"],
                video_ext=self.settings["video_ext"],
                audio_ext=self.settings["audio_ext"],
                save_dir=self.settings["save_dir"],
                playlist=bool(self.settings["playlist"]),
                subtitles=bool(self.settings["subtitles"]),
                audio_langs=self.settings["audio_langs"],
                sub_langs=self.settings["sub_langs"],
                embed_meta=bool(self.settings["embed_meta"]),
                cookies_browser=self.settings["cookies_browser"],
                trim_start=trim_s,
                trim_end=trim_e,
            )
            self.jobs[job.job_id] = job
            self._add_job_row(job)
            self.executor.submit(self._run_job, job)
        self.url_var.set("")

    def _add_job_row(self, job: DownloadJob) -> None:
        card = ttk.Frame(self.q_inner, padding=6)
        card.pack(fill=tk.X, pady=2)

        top = ttk.Frame(card)
        top.pack(fill=tk.X)
        title_var = tk.StringVar(value=job.url)
        ttk.Label(top, textvariable=title_var).pack(side=tk.LEFT, fill=tk.X, expand=True)

        btn = ttk.Button(top, text="Cancel", command=lambda: self._cancel_job(job))
        btn.pack(side=tk.RIGHT)

        bot = ttk.Frame(card)
        bot.pack(fill=tk.X, pady=(4, 0))
        pbar = ttk.Progressbar(bot, mode="determinate", maximum=100)
        pbar.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))
        status_var = tk.StringVar(value="Queued")
        ttk.Label(bot, textvariable=status_var, width=28).pack(side=tk.RIGHT)

        ttk.Separator(card, orient=tk.HORIZONTAL).pack(fill=tk.X, pady=(6, 0))
        job.widgets = {"card": card, "title_var": title_var, "pbar": pbar, "status_var": status_var, "btn": btn}

    def _update_job_ui(self, job: DownloadJob, text: str, pct: Optional[float] = None) -> None:
        def _do() -> None:
            w = job.widgets
            if not w:
                return
            if job.title:
                w["title_var"].set(job.title)
            w["status_var"].set(text)
            if pct is not None:
                w["pbar"]["value"] = max(0.0, min(100.0, pct))
            if job.done or job.failed or job.cancelled:
                w["btn"].configure(text="Remove")

        self.after(0, _do)

    def _cancel_job(self, job: DownloadJob) -> None:
        if job.done or job.failed or job.cancelled:
            job.widgets["card"].destroy()
            self.jobs.pop(job.job_id, None)
            return
        job.cancelled = True
        if job.proc and job.proc.poll() is None:
            try:
                job.proc.terminate()
            except OSError:
                pass
        self._update_job_ui(job, "Cancelled", 0.0)

    def _on_clear_finished(self) -> None:
        for job_id, job in list(self.jobs.items()):
            if job.done or job.failed or job.cancelled:
                job.widgets["card"].destroy()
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
            "-o", str(out_dir / tpl),
            "--print", "before_dl:TITLE:%(title)s",
            "--print", "after_move:FILEPATH:%(filepath)s",
        ]
        if self.ffmpeg_bin:
            cmd += ["--ffmpeg-location", str(Path(self.ffmpeg_bin).parent)]
        if job.cookies_browser != "none":
            cmd += ["--cookies-from-browser", job.cookies_browser]

        langs = [l.strip() for l in job.audio_langs.split(",") if l.strip()]
        if job.mode == "audio_only":
            if langs:
                cmd += ["-f", f"ba[language={langs[0]}]/ba"]
            cmd += ["-x", "--audio-format", job.audio_ext, "--audio-quality", job.audio_quality]
        elif job.mode == "video_only":
            cmd += ["-f", f"bv*[height<={job.quality}]/bv*" if job.quality != "0" else "bv*"]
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
                cmd += ["-f", f"bv*[height<={job.quality}]+ba/b[height<={job.quality}]/b" if job.quality != "0" else "bv*+ba/b"]
            if job.video_ext != "auto":
                cmd += ["--merge-output-format", job.video_ext]

        if job.subtitles and job.mode != "audio_only":
            cmd += ["--write-subs", "--write-auto-subs", "--sub-langs", job.sub_langs or "en.*,en"]
            if job.video_ext in ("mp4", "mkv"):
                cmd += ["--embed-subs"]

        if job.embed_meta:
            cmd += ["--add-metadata"]
            if (job.mode == "audio_only" and job.audio_ext in ("mp3", "m4a", "opus", "flac")) or (
                job.mode == "video_audio" and job.video_ext in ("mp4", "mkv")
            ):
                cmd += ["--embed-thumbnail"]

        if job.trim_start or job.trim_end:
            cmd += ["--download-sections", f"*{job.trim_start or '0'}-{job.trim_end or 'inf'}", "--force-keyframes-at-cuts"]

        cmd.append(job.url)
        return cmd

    def _run_job(self, job: DownloadJob) -> None:
        if job.cancelled or self._closing:
            return
        self._update_job_ui(job, "Starting…", 0.0)
        cmd = self._build_command(job)
        try:
            proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1, creationflags=NO_WINDOW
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
            m = PROGRESS_RE.search(line)
            if m:
                pct = float(m.group(1))
                size = m.group(2) or ""
                speed = m.group(3) or ""
                parts = [f"{pct:.1f}%"]
                if size:
                    parts.append(size)
                if speed:
                    parts.append(speed)
                self._update_job_ui(job, " • ".join(parts), pct)
            elif line.startswith(("[Merger]", "[ExtractAudio]", "[EmbedThumbnail]", "[Metadata]")):
                self._update_job_ui(job, "Post-processing…", 99.0)
            elif "ERROR:" in line:
                last_err = line

        rc = proc.wait()
        if job.cancelled:
            self._update_job_ui(job, "Cancelled", 0.0)
        elif rc == 0:
            job.done = True
            size_text = format_bytes(os.path.getsize(final_path)) if final_path and os.path.isfile(final_path) else ""
            self._update_job_ui(job, f"Done • {size_text}" if size_text else "Done", 100.0)
        else:
            job.failed = True
            self._update_job_ui(job, f"Error: {last_err.replace('ERROR:', '').strip()[:36] or rc}")

    def _on_close(self) -> None:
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
        self.destroy()


if __name__ == "__main__":
    app = YtDlpWinApp()
    app.mainloop()
