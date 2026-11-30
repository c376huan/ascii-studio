#!/usr/bin/env python3
"""
ASCII Studio: a local web tool for turning a YouTube clip into the website's
ASCII video.

    ./studio                       -> http://127.0.0.1:8765

  1. paste a YouTube link        (engine/yt2mp4.py)
  2. trim it on the timeline     (start / end handles, frame stepping, loop)
  3. tune the look               (single-frame ASCII previews)
  4. render                      (engine/asciify.py -> engine/ascii_video.py)

It only listens on 127.0.0.1, so nothing outside this Mac can reach it.
A local .mp4/.m4v/.mov can be used instead of a link: it is copied into
data/downloads/ first, so your original file is never changed or deleted.
Downloads land in data/downloads/ and, by default, are deleted once a render
succeeds, so only the ASCII video is kept. Renders go to data/renders/.
Optional: point config.json's "website" at a site folder (one with index.html and
an ascii-hero <video>) to enable "copy to website" and "make homepage video".
"""
from __future__ import annotations

import argparse
import hashlib
import json
import mimetypes
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

HERE = Path(__file__).resolve().parent
ROOT = HERE
STATIC = HERE / "static"
ENGINE = HERE / "engine"
WORK = HERE / "data"
RENDERS = WORK / "renders"
PREVIEWS = WORK / "previews"
THUMBS = WORK / "thumbs"
DOWNLOADS = WORK / "downloads"
YT2MP4 = ENGINE / "yt2mp4.py"
ASCIIFY = ENGINE / "asciify.py"
RENDERER = ENGINE / "ascii_video.py"
PY = sys.executable  # launched from .venv by ./studio


def load_site() -> Path | None:
    """The website folder from config.json, if it looks like the ascii-hero site."""
    try:
        cfg = json.loads((HERE / "config.json").read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return None
    site = Path(os.path.expanduser(cfg.get("website") or "")) if cfg.get("website") else None
    return site if site and (site / "index.html").is_file() else None


SITE = load_site()
SITE_VIDEO = SITE / "assets" / "video" if SITE else HERE / "data" / "_no_site"


def shown(p: Path) -> str:
    """A short path for the UI."""
    for base, label in ((SITE, SITE.name if SITE else ""), (HERE, "")):
        if base:
            try:
                rel = p.relative_to(base)
                return f"{label}/{rel}" if label else str(rel)
            except ValueError:
                pass
    return str(p)

sys.path.insert(0, str(YT2MP4.parent))
import yt2mp4  # noqa: E402  (reuse its URL rules and slug)

# Look options the UI may send. Everything else is rejected, and values are
# range-checked, so a request can never smuggle extra flags into the renderer.
# Defaults mirror engine/ascii_video.py.
LOOK = [
    dict(key="cols", flag="--cols", label="Columns", type="int", min=24, max=200, step=1, default=96,
         help="Characters across. Fewer = chunkier, more = finer detail."),
    dict(key="ramp", flag="--ramp", label="Characters", type="select", default="text",
         options=[["text", "Letters (reads as text)"], ["classic", "Classic  .:-=+*#%@"]]),
    dict(key="saturation", flag="--saturation", label="Color", type="float", min=0, max=4, step=0.1, default=2.2,
         help="0 = greyscale."),
    dict(key="brightness", flag="--brightness", label="Brightness", type="float", min=0.2, max=3, step=0.05, default=1.0),
    dict(key="gamma", flag="--gamma", label="Mid-tones", type="float", min=0.3, max=2, step=0.05, default=0.85,
         help="Lower lifts the darker parts."),
    dict(key="edges", flag="--edges", label="Outline strokes", type="float", min=0, max=2, step=0.05, default=0.6,
         help="Threshold for | / \\ - outline glyphs. Lower = more outlines, 0 = off."),
    dict(key="dither", flag="--dither", label="Dither", type="float", min=0, max=1, step=0.05, default=0.6),
    dict(key="glow", flag="--glow", label="Glow", type="float", min=0, max=1, step=0.01, default=0.12),
    dict(key="sparkles", flag="--sparkles", label="Sparkles", type="float", min=0, max=400, step=5, default=110,
         help="Twinkles in the bright areas, late in the clip. Only visible in the render."),
    dict(key="temporal", flag="--temporal", label="Smoothing", type="float", min=0, max=0.9, step=0.05, default=0.3,
         help="Calms letter flicker between frames. Only visible in the render."),
    dict(key="fade_in", flag="--fade-in", label="Fade in (s)", type="float", min=0, max=5, step=0.05, default=0.5),
    dict(key="fade_out", flag="--fade-out", label="Fade out (s)", type="float", min=0, max=5, step=0.05, default=0.7),
]
LOOK_BY_KEY = {o["key"]: o for o in LOOK}
FORMATS = {"1080p": "{n}.mp4", "4k": "{n}-4k.mp4", "portrait": "{n}-portrait.mp4"}
SAFE_FILE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._ -]*$")


class BadRequest(Exception):
    pass


def look_args(look: dict | None) -> list[str]:
    out: list[str] = []
    for k, v in (look or {}).items():
        spec = LOOK_BY_KEY.get(k)
        if not spec:
            raise BadRequest(f"unknown look option {k!r}")
        if spec["type"] == "select":
            if v not in [o[0] for o in spec["options"]]:
                raise BadRequest(f"bad value for {k}")
            out += [spec["flag"], v]
            continue
        try:
            x = int(v) if spec["type"] == "int" else float(v)
        except (TypeError, ValueError):
            raise BadRequest(f"{k} must be a number")
        if not (spec["min"] <= x <= spec["max"]):
            raise BadRequest(f"{k} must be between {spec['min']} and {spec['max']}")
        out += [spec["flag"], str(x)]
    return out


def slug(text: str, fallback: str = "clip") -> str:
    s = re.sub(r"[^a-z0-9]+", "-", str(text).lower()).strip("-")[:60].strip("-")
    return s or fallback


def safe_path(base: Path, name: str) -> Path:
    name = unquote(name)
    if not SAFE_FILE.match(name) or ".." in name:
        raise BadRequest("bad file name")
    p = (base / name).resolve()
    if p.parent != base.resolve() or not p.is_file():
        raise FileNotFoundError(name)
    return p


_probe_cache: dict[tuple, dict] = {}


def probe(path: Path) -> dict:
    key = (str(path), path.stat().st_mtime)
    if key not in _probe_cache:
        r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                            "-show_entries", "stream=width,height,r_frame_rate:format=duration",
                            "-of", "json", str(path)], capture_output=True, text=True, timeout=30)
        j = json.loads(r.stdout or "{}")
        st = (j.get("streams") or [{}])[0]
        num, _, den = (st.get("r_frame_rate") or "30/1").partition("/")
        fps = float(num) / float(den or 1) if float(den or 1) else 30.0
        _probe_cache[key] = dict(duration=float((j.get("format") or {}).get("duration") or 0),
                                 width=st.get("width"), height=st.get("height"), fps=round(fps, 3))
    return _probe_cache[key]


def file_entry(p: Path, url: str) -> dict:
    st = p.stat()
    d = dict(name=p.name, url=url, size=st.st_size, mtime=st.st_mtime)
    try:
        d.update(probe(p))
    except Exception:
        pass
    return d


def list_sources() -> list[dict]:
    if not DOWNLOADS.exists():
        return []
    files = sorted(DOWNLOADS.glob("*.mp4"), key=lambda p: p.stat().st_mtime, reverse=True)
    return [file_entry(p, f"/media/source/{p.name}") for p in files if SAFE_FILE.match(p.name)]


def list_renders() -> list[dict]:
    if not RENDERS.exists():
        return []
    files = sorted(RENDERS.glob("*.mp4"), key=lambda p: p.stat().st_mtime, reverse=True)
    return [file_entry(p, f"/media/render/{p.name}") for p in files if SAFE_FILE.match(p.name)]


# ------------------------------------------------------------------------- jobs
class Cancelled(Exception):
    pass


class Job:
    def __init__(self, kind: str, title: str):
        self.id = uuid.uuid4().hex[:12]
        self.kind, self.title = kind, title
        self.status, self.stage = "running", "Starting"
        self.progress: float | None = None
        self.log: deque[str] = deque(maxlen=400)
        self.result: dict | None = None
        self.error: str | None = None
        self.proc: subprocess.Popen | None = None
        self.cancelled = False
        self.created = time.time()

    def to_dict(self, full: bool = False) -> dict:
        d = dict(id=self.id, kind=self.kind, title=self.title, status=self.status, stage=self.stage,
                 progress=self.progress, result=self.result, error=self.error, created=self.created)
        if full:
            d["log"] = list(self.log)
        return d

    def cancel(self):
        self.cancelled = True
        if self.proc and self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass


JOBS: dict[str, Job] = {}
JOBS_LOCK = threading.Lock()


def active(kind: str) -> Job | None:
    with JOBS_LOCK:
        return next((j for j in JOBS.values() if j.kind == kind and j.status == "running"), None)


def start_job(job: Job, fn, *args):
    with JOBS_LOCK:
        JOBS[job.id] = job
        # keep the list short
        for old in sorted(JOBS.values(), key=lambda j: j.created)[:-30]:
            if old.status != "running":
                JOBS.pop(old.id, None)

    def run():
        try:
            fn(job, *args)
            job.status, job.progress = "done", 1.0
            job.stage = "Done"
        except Cancelled:
            job.status, job.stage = "cancelled", "Cancelled"
        except Exception as e:  # noqa: BLE001
            job.status, job.error = "error", str(e) or e.__class__.__name__
            job.stage = "Failed"

    threading.Thread(target=run, daemon=True).start()
    return job


def run_proc(job: Job, cmd: list[str], on_line=None):
    """Run cmd, streaming its output (split on \\r too, for progress bars) into job.log."""
    env = dict(os.environ, PYTHONUNBUFFERED="1")
    job.proc = subprocess.Popen(cmd, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                env=env, start_new_session=True)
    buf = b""
    while True:
        chunk = job.proc.stdout.read1(4096)
        if not chunk:
            break
        buf += chunk
        *lines, buf = re.split(rb"[\r\n]", buf)
        for raw in lines:
            line = raw.decode("utf-8", "replace").rstrip()
            if line:
                job.log.append(line)
                if on_line:
                    on_line(line)
    rc = job.proc.wait()
    if job.cancelled:
        raise Cancelled()
    if rc != 0:
        tail = [l for l in list(job.log)[-6:] if l.strip()]
        raise RuntimeError(tail[-1] if tail else f"exited with code {rc}")


def do_download(job: Job, url: str, start: float | None, end: float | None):
    ytdlp = shutil.which("yt-dlp")
    if not ytdlp:
        raise RuntimeError("yt-dlp not found. Install it with: brew install yt-dlp")
    job.stage = "Looking up the video"
    r = subprocess.run([ytdlp, "--no-playlist", "--ignore-config", "--no-exec", "--skip-download",
                        "--print", "title", "--", url], capture_output=True, text=True, timeout=90)
    if r.returncode != 0:
        raise RuntimeError((r.stderr.strip().splitlines() or ["couldn't read that video"])[-1])
    title = (r.stdout.strip().splitlines() or ["video"])[0]
    job.title = title
    # The downloader slugs the name again and caps it at 60 characters, so build the
    # suffix first and leave room for it; otherwise a long title loses the "-0s-8s".
    suffix = f"-{int(start or 0)}s-{'end' if end is None else str(int(end)) + 's'}" if (start is not None or end is not None) else ""
    name = yt2mp4.slug(title)[:60 - len(suffix)].rstrip("-") + suffix
    cmd = [PY, str(YT2MP4), url, "--name", name]
    if start is not None:
        cmd += ["--start", str(start)]
    if end is not None:
        cmd += ["--end", str(end)]

    job.stage = "Downloading"
    part = {"n": 0}

    def on_line(line: str):
        if "Destination:" in line:
            part["n"] += 1
            job.stage = "Downloading" + (" audio" if part["n"] > 1 else "")
        m = re.search(r"\[download\]\s+([\d.]+)%", line)
        if m:
            job.progress = min(1.0, float(m[1]) / 100)
        if line.startswith("[Merger]") or line.startswith("[VideoConvertor]"):
            job.stage, job.progress = "Joining video and audio", None
        if "already downloaded" in line:
            job.stage = "Already downloaded"

    run_proc(job, cmd, on_line)
    dst = DOWNLOADS / f"{name}.mp4"
    if not dst.exists():
        raise RuntimeError("download finished but no mp4 was written")
    job.result = dict(source=dst.name)


VIDEO_EXTS = {".mp4", ".m4v", ".mov"}


def clean_local_path(raw: str) -> Path:
    """Accept what Finder's "Copy as Pathname" or a Terminal drag gives you."""
    s = str(raw or "").strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "'\"":
        s = s[1:-1]
    if s.startswith("file://"):
        s = unquote(urlparse(s).path)
    s = re.sub(r"\\(.)", r"\1", s)  # "My\ Video.mp4" -> "My Video.mp4"
    return Path(os.path.expanduser(s))


def do_import(job: Job, src: Path):
    """Copy a local video into data/downloads so the studio never touches the original."""
    job.stage = "Checking the file"
    info = probe(src)
    if not info.get("width") or not info.get("duration"):
        raise RuntimeError("That file has no readable video.")
    base = slug(src.stem, "video")
    dst, n = DOWNLOADS / f"{base}.mp4", 2
    while dst.exists():
        dst, n = DOWNLOADS / f"{base}-{n}.mp4", n + 1
    job.title = src.name
    job.stage = "Copying into the studio"
    total = src.stat().st_size or 1
    tmp = dst.with_name(dst.name + ".part")
    done = 0
    try:
        with open(src, "rb") as fi, open(tmp, "wb") as fo:
            while chunk := fi.read(8 << 20):
                if job.cancelled:
                    raise Cancelled()
                fo.write(chunk)
                done += len(chunk)
                job.progress = done / total
        tmp.rename(dst)
    finally:
        tmp.unlink(missing_ok=True)
    job.result = dict(source=dst.name)


def remove_source(src: Path) -> None:
    """Delete a downloaded original plus everything the studio derived from it."""
    stem = src.stem
    for p in [src, *DOWNLOADS.glob(f"{stem}.f*.*"), *DOWNLOADS.glob(f"{stem}.mp4.*"),
              *THUMBS.glob(f"{stem}--*"), *PREVIEWS.glob(f"{stem}--*")]:
        if p.is_file() and p.resolve().parent in (DOWNLOADS.resolve(), THUMBS.resolve(), PREVIEWS.resolve()):
            p.unlink(missing_ok=True)


def do_render(job: Job, src: Path, start: float, end: float, name: str, look: list[str],
              formats: list[str], draft: bool, publish: bool, delete_source: bool):
    if publish and not SITE:
        raise RuntimeError("No website folder set in config.json")
    out = SITE_VIDEO if publish else RENDERS
    cmd = [PY, str(ASCIIFY), str(src), "--name", name, "--out", str(out),
           "--start", f"{start:.3f}", "--duration", f"{end - start:.3f}",
           "--formats", ",".join(formats)]
    if publish:
        cmd += ["--install", str(SITE / "index.html"), "--web-path", "assets/video"]
    cmd += look
    if draft:
        cmd += ["--x264-preset", "veryfast"]
    labels = {"1080p": "1080p", "4K": "4K", "portrait": "phone cut"}
    state = {"i": -1}

    def on_line(line: str):
        if line.startswith("== "):
            state["i"] += 1
            fmt = line[3:].split(" ", 1)[0]
            job.stage = f"Analysing frames ({labels.get(fmt, fmt)})"
            job.progress = state["i"] / len(formats)
        elif line.startswith("decoded + analysed"):
            job.stage = job.stage.replace("Analysing frames", "Drawing ASCII")
        m = re.search(r"frame (\d+)/(\d+)", line)
        if m:
            done = int(m[1]) / int(m[2])
            job.progress = (max(0, state["i"]) + done) / len(formats)
        if line.startswith("installed into"):
            job.stage = "Added to the homepage"

    job.stage = "Checking the clip"
    run_proc(job, cmd, on_line)
    base = out
    prefix = "/media/site/" if publish else "/media/render/"
    files = []
    for f in formats:
        p = base / FORMATS[f].format(n=name)
        if p.exists():
            files.append(dict(format=f, name=p.name, url=prefix + p.name, size=p.stat().st_size,
                              path=shown(p)))
    if not files:
        raise RuntimeError("render finished but no video was written")
    deleted = None
    if delete_source:
        job.stage = "Deleting the original download"
        remove_source(src)
        deleted = src.name
    job.result = dict(files=files, published=publish, deleted_source=deleted)


# --------------------------------------------------------------- filmstrip/preview
def filmstrip(src: Path, count: int = 24) -> Path:
    from PIL import Image  # Pillow is in the project's .venv

    st = src.stat()
    key = hashlib.sha1(f"{src.name}|{st.st_mtime}|{st.st_size}|{count}".encode()).hexdigest()[:16]
    dst = THUMBS / f"{src.stem}--{key}.jpg"
    if dst.exists():
        return dst
    dur = probe(src)["duration"] or 1
    tw, th = 160, 90

    def grab(i: int):
        t = dur * (i + 0.5) / count
        r = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{t:.3f}", "-i", str(src), "-frames:v", "1",
                            "-vf", f"scale={tw}:{th}:force_original_aspect_ratio=increase,crop={tw}:{th}",
                            "-f", "image2pipe", "-vcodec", "mjpeg", "-"], capture_output=True, timeout=60)
        try:
            return Image.open(BytesIO(r.stdout)).convert("RGB")
        except Exception:
            return Image.new("RGB", (tw, th))

    with ThreadPoolExecutor(6) as ex:
        frames = list(ex.map(grab, range(count)))
    strip = Image.new("RGB", (tw * count, th))
    for i, im in enumerate(frames):
        strip.paste(im, (i * tw, 0))
    THUMBS.mkdir(parents=True, exist_ok=True)
    strip.save(dst, quality=78)
    return dst


def preview(src: Path, t: float, look: list[str]) -> Path:
    key = hashlib.sha1(json.dumps([src.name, src.stat().st_mtime, round(t, 3), look]).encode()).hexdigest()[:16]
    dst = PREVIEWS / f"{src.stem}--{key}.png"
    if dst.exists():
        return dst
    PREVIEWS.mkdir(parents=True, exist_ok=True)
    # tidy: keep the newest 60 previews
    old = sorted(PREVIEWS.glob("*.png"), key=lambda p: p.stat().st_mtime)[:-60]
    for p in old:
        p.unlink(missing_ok=True)
    r = subprocess.run([PY, str(RENDERER), str(src), str(dst), "--preview-at", f"{t:.3f}", *look],
                       cwd=ROOT, capture_output=True, text=True, timeout=180)
    if r.returncode != 0 or not dst.exists():
        raise RuntimeError((r.stderr.strip().splitlines() or ["preview failed"])[-1])
    return dst


# ----------------------------------------------------------------------- http
def num(v, name: str, lo: float = 0, hi: float = 1e7) -> float:
    try:
        x = float(v)
    except (TypeError, ValueError):
        raise BadRequest(f"{name} must be a number")
    if not (lo <= x <= hi):
        raise BadRequest(f"{name} is out of range")
    return x


class Handler(BaseHTTPRequestHandler):
    server_version = "ASCIIStudio/1"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # quiet: only errors
        if args and str(args[1] if len(args) > 1 else "").startswith(("4", "5")):
            sys.stderr.write("%s %s\n" % (self.command, fmt % args))

    # -- helpers
    def host_ok(self) -> bool:
        port = self.server.server_address[1]
        return self.headers.get("Host", "") in {f"127.0.0.1:{port}", f"localhost:{port}"}

    def send_json(self, obj, code: int = 200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, path: Path, download: bool = False):
        size = path.stat().st_size
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        start, end, code = 0, size - 1, 200
        m = re.match(r"bytes=(\d*)-(\d*)$", self.headers.get("Range", "").strip())
        if m and (m[1] or m[2]):
            if m[1]:
                start = int(m[1])
                end = min(int(m[2]), size - 1) if m[2] else size - 1
            else:
                start = max(0, size - int(m[2]))
            if start > end or start >= size:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            code = 206
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Cache-Control", "no-cache")
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        if download:
            self.send_header("Content-Disposition", f'attachment; filename="{path.name}"')
        self.end_headers()
        if self.command == "HEAD":
            return
        with open(path, "rb") as f:
            f.seek(start)
            left = end - start + 1
            try:
                while left > 0:
                    chunk = f.read(min(1 << 20, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def body(self) -> dict:
        if not self.headers.get("Content-Type", "").startswith("application/json"):
            raise BadRequest("expected JSON")
        n = int(self.headers.get("Content-Length") or 0)
        if n > 1_000_000:
            raise BadRequest("request too large")
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except json.JSONDecodeError:
            raise BadRequest("bad JSON")

    def dispatch(self, fn):
        if not self.host_ok():
            return self.send_json({"error": "forbidden"}, 403)
        try:
            fn()
        except BadRequest as e:
            self.send_json({"error": str(e)}, 400)
        except FileNotFoundError:
            self.send_json({"error": "not found"}, 404)
        except Exception as e:  # noqa: BLE001
            self.send_json({"error": str(e) or e.__class__.__name__}, 500)

    def do_HEAD(self):
        self.dispatch(self.route_get)

    def do_GET(self):
        self.dispatch(self.route_get)

    def do_POST(self):
        self.dispatch(self.route_post)

    # -- routes
    def route_get(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        path = u.path
        if path in ("/", "/index.html"):
            return self.send_file(STATIC / "index.html")
        if path.startswith("/static/"):
            return self.send_file(safe_path(STATIC, path[len("/static/"):]))
        media = {"/media/source/": DOWNLOADS, "/media/render/": RENDERS, "/media/preview/": PREVIEWS,
                 "/media/thumb/": THUMBS, "/media/site/": SITE_VIDEO}
        for prefix, base in media.items():
            if path.startswith(prefix):
                return self.send_file(safe_path(base, path[len(prefix):]), download="download" in q)
        if path == "/api/state":
            with JOBS_LOCK:
                jobs = [j.to_dict() for j in sorted(JOBS.values(), key=lambda j: j.created, reverse=True)]
            return self.send_json(dict(sources=list_sources(), renders=list_renders(), jobs=jobs,
                                       look=LOOK, formats=list(FORMATS),
                                       site=SITE.name if SITE else None))
        if path.startswith("/api/jobs/"):
            job = JOBS.get(path.rsplit("/", 1)[-1])
            if not job:
                raise FileNotFoundError()
            return self.send_json(job.to_dict(full=True))
        if path == "/api/filmstrip":
            src = safe_path(DOWNLOADS, (q.get("source") or [""])[0])
            strip = filmstrip(src)
            return self.send_json(dict(url=f"/media/thumb/{strip.name}", count=24))
        raise FileNotFoundError()

    def route_post(self):
        path = urlparse(self.path).path
        b = self.body()
        if path == "/api/download":
            url = str(b.get("url") or "").strip()
            try:
                url = yt2mp4.check_url(url)
            except SystemExit:
                raise BadRequest("That isn't an https YouTube link.")
            start = num(b["start"], "start") if b.get("start") not in (None, "") else None
            end = num(b["end"], "end") if b.get("end") not in (None, "") else None
            if start is not None and end is not None and end <= start:
                raise BadRequest("end must be after start")
            if active("download"):
                raise BadRequest("A download is already running.")
            job = start_job(Job("download", url), do_download, url, start, end)
            return self.send_json(job.to_dict())
        if path == "/api/import":
            src = clean_local_path(b.get("path"))
            if not src.is_absolute():
                raise BadRequest("Use the full path, e.g. /Users/you/Movies/clip.mp4")
            if not src.is_file():
                raise BadRequest(f"No file at {src}")
            if src.suffix.lower() not in VIDEO_EXTS:
                raise BadRequest("Use an .mp4, .m4v or .mov file.")
            if active("import"):
                raise BadRequest("A file is already being imported.")
            job = start_job(Job("import", src.name), do_import, src)
            return self.send_json(job.to_dict())
        if path == "/api/preview":
            src = safe_path(DOWNLOADS, str(b.get("source") or ""))
            t = num(b.get("t"), "t", 0, 1e6)
            img = preview(src, t, look_args(b.get("look")))
            return self.send_json(dict(url=f"/media/preview/{img.name}", t=t))
        if path == "/api/render":
            src = safe_path(DOWNLOADS, str(b.get("source") or ""))
            dur = probe(src)["duration"]
            start = num(b.get("start"), "start", 0, dur)
            end = num(b.get("end"), "end", 0, dur + 0.05)
            if end - start < 0.2:
                raise BadRequest("The clip must be at least 0.2 s long.")
            name = slug(b.get("name") or "", "clip")
            formats = [f for f in (b.get("formats") or ["1080p"]) if f in FORMATS]
            if not formats:
                raise BadRequest("Pick at least one format.")
            if active("render"):
                raise BadRequest("A render is already running. Wait for it or cancel it.")
            job = start_job(Job("render", name), do_render, src, start, end, name,
                            look_args(b.get("look")), formats, bool(b.get("draft")), bool(b.get("publish")),
                            bool(b.get("delete_source", True)))
            return self.send_json(job.to_dict())
        if path == "/api/copy-to-site":
            src = safe_path(RENDERS, str(b.get("render") or ""))
            name = slug(b.get("name") or Path(src.name).stem, "clip")
            if not SITE:
                raise BadRequest("No website folder set in config.json")
            SITE_VIDEO.mkdir(parents=True, exist_ok=True)
            dst = SITE_VIDEO / f"{name}.mp4"
            if dst.exists() and not b.get("overwrite"):
                return self.send_json({"error": f"{shown(dst)} already exists", "exists": True}, 409)
            shutil.copy2(src, dst)
            return self.send_json(dict(path=shown(dst)))
        if path.startswith("/api/jobs/") and path.endswith("/cancel"):
            job = JOBS.get(path.split("/")[3])
            if not job:
                raise FileNotFoundError()
            job.cancel()
            return self.send_json(job.to_dict())
        raise FileNotFoundError()


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--no-open", action="store_true", help="don't open the browser")
    a = p.parse_args()
    for d in (WORK, RENDERS, PREVIEWS, THUMBS, DOWNLOADS):
        d.mkdir(parents=True, exist_ok=True)
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
    srv.daemon_threads = True
    url = f"http://127.0.0.1:{a.port}/"
    print(f"ASCII Studio running at {url}  (Ctrl-C to stop)", flush=True)
    if not a.no_open:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        for j in list(JOBS.values()):
            j.cancel()


if __name__ == "__main__":
    main()
