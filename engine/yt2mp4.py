#!/usr/bin/env python3
"""
yt2mp4: download a YouTube video as an .mp4, and optionally turn it straight
into the website's ASCII video.

    yt2mp4 URL                               -> data/downloads/<title>.mp4
    yt2mp4 URL --start 12 --end 20           just that part of the video
    yt2mp4 URL --name tulip --ascii          ... then assets/video/tulip.mp4 (ASCII)
    yt2mp4 URL --ascii --install --sparkles 120
                                             any extra options go to asciify

Only download videos you own, that are licensed for reuse (e.g. Creative
Commons), or that you have the creator's permission to use, especially since
the result is published on the website.

Safety: only https YouTube links are accepted, playlists are ignored, no
browser cookies or logins are used, and yt-dlp is run directly (no shell), so
a link can't inject commands or options.
"""
from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlparse

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
DOWNLOADS = ROOT / "data" / "downloads"
ASCIIFY = HERE / "asciify.py"
YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}
MAX_SIZE = "2G"


def die(msg: str):
    sys.exit(f"yt2mp4: {msg}")


def check_url(url: str) -> str:
    u = urlparse(url.strip())
    if u.scheme != "https" or (u.hostname or "").lower() not in YOUTUBE_HOSTS:
        die(f"not an https YouTube link: {url!r}")
    return u.geturl()


def slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60].strip("-")
    return s or "video"


def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, check=True, **kw)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("url", help="https YouTube link (youtube.com/watch?v=..., youtu.be/..., /shorts/...)")
    p.add_argument("--name", help="output name (default: from the video title)")
    p.add_argument("--start", type=float, help="start time in seconds")
    p.add_argument("--end", type=float, help="end time in seconds")
    p.add_argument("--max-height", type=int, default=1080,
                   help="highest resolution to fetch (default 1080; the ASCII render is 1080p)")
    p.add_argument("--ascii", action="store_true",
                   help="also run asciify on the download; any options yt2mp4 doesn't know go to it")
    p.add_argument("--force", action="store_true", help="re-download even if the file exists")
    a, rest = p.parse_known_args(argv)
    if rest and not a.ascii:
        die(f"unknown option(s) {' '.join(rest)} (asciify options need --ascii)")
    if a.start is not None and a.end is not None and a.end <= a.start:
        die("--end must be after --start")

    ytdlp = shutil.which("yt-dlp")
    if not ytdlp:
        die("yt-dlp not found. Install it with:  brew install yt-dlp")
    if not shutil.which("ffmpeg"):
        die("ffmpeg not found. Install it with:  brew install ffmpeg")

    url = check_url(a.url)
    base = [ytdlp, "--no-playlist", "--no-cookies-from-browser", "--ignore-config", "--no-exec"]

    name = a.name
    if not name:
        title = run([*base, "--skip-download", "--print", "%(title)s", "--", url],
                    capture_output=True, text=True).stdout.strip().splitlines()
        name = slug(title[0] if title else "")
    else:
        name = slug(name)

    DOWNLOADS.mkdir(parents=True, exist_ok=True)
    dst = DOWNLOADS / f"{name}.mp4"
    if dst.exists() and not a.force:
        print(f"already downloaded: {dst}  (use --force to fetch again)", file=sys.stderr)
    else:
        cmd = [*base,
               "-S", f"res:{a.max_height},vcodec:h264,acodec:aac,ext:mp4:m4a",   # plays everywhere
               "--merge-output-format", "mp4",
               "--max-filesize", MAX_SIZE,
               "--force-overwrites",
               "-o", str(dst)]
        if a.start is not None or a.end is not None:
            s = a.start or 0
            e = "inf" if a.end is None else a.end
            cmd += ["--download-sections", f"*{s}-{e}", "--force-keyframes-at-cuts"]
        run([*cmd, "--", url])
        if not dst.exists():
            die("download finished but no mp4 was written (too large, or not available?)")
        print(f"saved {dst}  {dst.stat().st_size / 1e6:.1f} MB", file=sys.stderr)

    if a.ascii:
        run([sys.executable, str(ASCIIFY), str(dst), "--name", name, "--out", str(ROOT / "data" / "renders"), *rest], cwd=ROOT)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as e:
        sys.exit(e.returncode or 1)
    except KeyboardInterrupt:
        sys.exit(130)
