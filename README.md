# MediaGrab

Lightweight native desktop UI for **yt-dlp** on **Linux (GTK 3)** and **Windows (`.exe`)**.

## Features
- Single URL, multi-URL batch queue (2 concurrent downloads), and **Allow Playlist** toggle
- **Inspect** mode: preview title, duration, estimated file sizes, available resolutions, audio/subtitle languages, and live **Trim** sliders with `ffmpeg` frame preview
- **Video + Audio**, **Audio Only** (`OPUS`, `M4A`, `MP3`, `FLAC`, `WAV` with bitrate picker), and **Video Only**
- Preferred **Audio Langs** (`--audio-multistreams`) and **Sub Langs**
- **Browser Cookies** support (`Chrome`, `Firefox`, `Chromium`, `Brave`, `Edge`)
- Built-in **Update yt-dlp** button to stay ahead of YouTube `403` / extractor changes

## Windows Standalone
Download `MediaGrab.exe` from the [Releases](https://github.com/JohnSha0/MediaGrab/releases) page (`yt-dlp.exe` and `ffmpeg.exe` are bundled inside). Click **Update yt-dlp** in the app anytime to fetch a newer `yt-dlp.exe` into `%APPDATA%\MediaGrab\bin\`.

## Linux (Ubuntu / Debian)
1. Ensure prerequisites are installed:
   ```bash
   sudo apt install python3-gi gir1.2-gtk-3.0 ffmpeg
   ```
2. Install the latest standalone `yt-dlp` binary into `~/.local/bin/yt-dlp` (Ubuntu's `apt` version is often outdated and can cause `HTTP 403` errors):
   ```bash
   mkdir -p ~/.local/bin
   curl -L https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp -o ~/.local/bin/yt-dlp
   chmod a+rx ~/.local/bin/yt-dlp
   ```
3. Run `./mediagrab.sh` (or use the **Update yt-dlp** button inside MediaGrab anytime).
