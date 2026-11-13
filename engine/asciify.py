#!/usr/bin/env python3
"""
asciify: turn any video into one ASCII video for the website.

    asciify path/to/clip.mp4

produces ONE file in data/renders/ (or --out):

    <name>.mp4                  landscape 1080p, 96x37 characters

With --install it also writes <name>-poster.webp (the page's placeholder still)
and points the page's hero <video> at it; without, the <video> markup is printed.
Extra cuts are opt-in with --formats 1080p,4k,portrait:

    <name>-4k.mp4               same grid at 4K (sharper, same letter size on screen)
    <name>-portrait.mp4         phone cut framed on the subject, 44 columns

Automatic steps
  * auto-crop: trims borders that never change (letterbox bars, the coloured side
    bars of phone screen recordings). Disable with --crop none, or pass w:h:x:y.
  * portrait framing: centres the phone cut on where the brightness is across the clip.
  * poster / reduced-motion still: taken at --still (fraction of the clip), when the
    subject is at its fullest, before the loop fade-out.

Anything the pipeline does not know (e.g. an on-screen pop-up to avoid) is handled
with --start/--duration/--crop. Look options are passed straight to the renderer:

    asciify clip.mp4 --start 6.85 --duration 8.2 --sparkles 120 --cols 80
    (run `ascii_video.py -h` for every look option)
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ascii_video as av  # noqa: E402

PORTRAIT = dict(width=1080, height=1276, cols=44)   # ~0.85 aspect; page shows it contained
CODECS = {"1080p": "avc1.64002a", "2160p": "avc1.640033", "portrait": "avc1.64002a"}


def log(*a):
    print(*a, file=sys.stderr, flush=True)


# ------------------------------------------------------------------ analysis
def sample_gray(src: str, start: float, duration: float | None, width: int = 960, n: int = 48):
    """~n evenly spaced grayscale frames (auto-rotated), downscaled to `width`."""
    info = av.probe(src)
    dur = duration or max(0.1, info["duration"] - start)
    h = int(round(info["height"] * width / info["width"] / 2) * 2)
    cmd = ["ffmpeg", "-v", "error", "-ss", str(start), "-t", str(dur), "-i", src, "-an",
           "-vf", f"fps={n / dur:.6f},scale={width}:{h}:flags=area,format=gray",
           "-f", "rawvideo", "-"]
    raw = subprocess.run(cmd, check=True, capture_output=True).stdout
    k = len(raw) // (width * h)
    frames = np.frombuffer(raw, np.uint8)[: k * width * h].reshape(k, h, width).astype(np.float32) / 255
    return frames, info


def _live_span(dead: np.ndarray, max_trim: float) -> tuple[int, int]:
    """First/last index after trimming dead entries from both ends (never past max_trim)."""
    n = len(dead)
    lo, hi = 0, n
    while lo < n * max_trim and dead[lo]:
        lo += 1
    while hi > n * (1 - max_trim) and dead[hi - 1]:
        hi -= 1
    return lo, hi


def _fixed_edge(frames: np.ndarray, side: str, max_trim: float = 0.3):
    """Find a border line that sits at the same place in every frame: the hard edge
    between a picture and its surround (e.g. a phone recording's blurred side bars).
    frames: (t, lines_across, positions). Returns the first content position."""
    d = np.abs(np.diff(frames, axis=2)).mean(axis=1)        # (t, positions-1) edge energy
    prof = np.median(d, axis=0)                              # persistent edges only
    n = prof.size
    lim = int(n * max_trim)
    seg = prof[:lim] if side == "lo" else prof[n - lim:]
    k = int(np.argmax(seg))
    base = np.median(prof) + 1e-4
    if seg[k] < max(8 * base, 0.02):
        return None
    return (k + 1 if side == "lo" else n - lim + k + 1), float(seg[k])


def _edges(frames: np.ndarray) -> tuple[int | None, int | None]:
    """Both persistent edges along the last axis. Borders from screen recordings and
    letterboxing are centred, so a weak or missing side mirrors the stronger one."""
    n = frames.shape[2]
    lo, hi = _fixed_edge(frames, "lo"), _fixed_edge(frames, "hi")
    if not lo and not hi:
        return None, None
    if lo and hi:
        if abs(lo[0] - (n - hi[0])) <= 0.01 * n:
            return lo[0], hi[0]
        return (lo[0], n - lo[0]) if lo[1] >= hi[1] else (n - hi[0], hi[0])
    return (lo[0], n - lo[0]) if lo else (n - hi[0], hi[0])


def auto_crop(frames: np.ndarray, info: dict) -> tuple[int, int, int, int] | None:
    """Trim borders: persistent hard edges or static (non-black) bars."""
    def dead_along(axis_frames):
        peak = axis_frames.max(axis=(0, 2))
        mean = axis_frames.mean(axis=(0, 2))
        tstd = axis_frames.std(axis=0).mean(axis=1)
        # black borders are left alone: the output background is black anyway
        return (tstd < 0.012) & (mean > 0.03) & (peak > 0.06)

    H, W = frames.shape[1], frames.shape[2]
    x0, x1 = _live_span(dead_along(frames.transpose(0, 2, 1)), 0.3)
    y0, y1 = _live_span(dead_along(frames), 0.3)
    # persistent edges (columns: frames as (t, rows, cols); rows: transpose)
    lo, hi = _edges(frames)
    if lo is not None:
        x0, x1 = max(x0, lo), min(x1, hi)
    lo, hi = _edges(frames.transpose(0, 2, 1))
    if lo is not None:
        y0, y1 = max(y0, lo), min(y1, hi)
    if (x0, x1, y0, y1) == (0, W, 0, H):
        return None
    sx, sy = info["width"] / W, info["height"] / H
    inset = 4  # source px, clears the soft edge line
    x = int(x0 * sx) + (inset if x0 else 0)
    y = int(y0 * sy) + (inset if y0 else 0)
    w = int(x1 * sx) - (inset if x1 < W else 0) - x
    h = int(y1 * sy) - (inset if y1 < H else 0) - y
    return w - w % 2, h - h % 2, x, y


def subject_center_x(frames: np.ndarray, info: dict, crop, thr: float = 0.25, grid_w: int = 160) -> float:
    """Horizontal centre of the subject, in source pixels: the largest connected bright
    region in the last 30% of the clip (when the subject is at its fullest), so a
    secondary object at the edge doesn't drag the framing off."""
    sx = info["width"] / frames.shape[2]
    cw, ch, cx, cy = crop
    x0, x1 = int(cx / sx), int((cx + cw) / sx)
    m = frames[int(len(frames) * 0.7):, :, x0:x1].mean(axis=0)
    f = max(1, m.shape[1] // grid_w)
    h, w = m.shape[0] // f, m.shape[1] // f
    m = m[: h * f, : w * f].reshape(h, f, w, f).mean(axis=(1, 3))
    mask = m > thr
    if not mask.any():
        return cx + cw / 2
    label = np.zeros(mask.shape, np.int32)
    best_mass, best = 0.0, None
    n = 0
    for y, x in zip(*np.nonzero(mask)):
        if label[y, x]:
            continue
        n += 1
        label[y, x] = n
        stack, pts = [(y, x)], []
        while stack:
            a, b = stack.pop()
            pts.append((a, b))
            for u, v in ((a + 1, b), (a - 1, b), (a, b + 1), (a, b - 1)):
                if 0 <= u < h and 0 <= v < w and mask[u, v] and not label[u, v]:
                    label[u, v] = n
                    stack.append((u, v))
        ys, xs = np.array(pts).T
        mass = m[ys, xs].sum()
        if mass > best_mass:
            best_mass, best = mass, (xs, m[ys, xs])
    xs, ws = best
    return cx + ((xs + 0.5) * f * sx) @ ws / ws.sum()


def portrait_crop(crop, center_x: float) -> tuple[int, int, int, int]:
    cw, ch, cx, cy = crop
    aspect = PORTRAIT["width"] / PORTRAIT["height"]
    pw = int(ch * aspect)
    if pw >= cw:                       # content already narrow: use it whole, trim height
        ph = int(cw / aspect)
        return cw, ph - ph % 2, cx, cy + (ch - ph) // 2
    x = int(round(center_x - pw / 2))
    x = max(cx, min(x, cx + cw - pw))
    return pw - pw % 2, ch, x, cy


# --------------------------------------------------------------------- output
def snippet(name: str, rel: str, still: float, formats: list[str], focus_x: float) -> str:
    srcs = []
    if "portrait" in formats:
        srcs.append(f'''      <source
        src="{rel}/{name}-portrait.mp4"
        type='video/mp4; codecs="{CODECS["portrait"]}"'
        media="(orientation: portrait) and (max-aspect-ratio: 3/4)">''')
    if "4k" in formats:
        srcs.append(f'''      <source
        src="{rel}/{name}-4k.mp4"
        type='video/mp4; codecs="{CODECS["2160p"]}"'
        media="(min-width: 1600px) and (min-resolution: 2dppx), (min-width: 2560px)">''')
    if "1080p" in formats:
        srcs.append(f'''      <source
        src="{rel}/{name}.mp4"
        type='video/mp4; codecs="{CODECS["1080p"]}"'>''')
    return f'''    <video
      class="ascii-hero__video"
      autoplay muted loop playsinline
      preload="metadata"
      poster="{rel}/{name}-poster.webp"
      data-still="{still:.2f}"
      style="object-position: {focus_x * 100:.0f}% 50%"
      disablepictureinpicture
      aria-hidden="true">
{chr(10).join(srcs)}
    </video>
'''


def install(page: Path, html: str):
    """Swap the page's hero <video class="ascii-hero__video"> ... </video> for `html`."""
    text = page.read_text()
    pat = re.compile(r'[ \t]*<video\b[^>]*class="ascii-hero__video"[\s\S]*?</video>\n?')
    if not pat.search(text):
        sys.exit(f'no <video class="ascii-hero__video"> found in {page}')
    page.write_text(pat.sub(lambda _: html, text, count=1))


def without_option(args: list[str], opt: str) -> list[str]:
    """Drop `opt value` / `opt=value` (the portrait cut keeps its own column count)."""
    out, skip = [], False
    for x in args:
        if skip:
            skip = False
        elif x == opt:
            skip = True
        elif not x.startswith(opt + "="):
            out.append(x)
    return out


def slug(path: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", Path(path).stem.lower()).strip("-")
    return s or "clip"


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("input")
    p.add_argument("--name", help="output base name (default: from the input file name)")
    p.add_argument("--out", default=str(Path(__file__).resolve().parent.parent / "data" / "renders"), help="output folder")
    p.add_argument("--web-path", help="folder as referenced from the HTML (default: --out)")
    p.add_argument("--formats", default="1080p",
                   help="comma list of 1080p, 4k, portrait (default: just 1080p)")
    p.add_argument("--start", type=float, default=0.0)
    p.add_argument("--duration", type=float, help="default: to the end of the video")
    p.add_argument("--crop", default="auto", help="auto, none, or w:h:x:y (landscape crop)")
    p.add_argument("--portrait-crop", help="w:h:x:y to override the automatic phone framing")
    p.add_argument("--install", nargs="?", const="index.html", metavar="PAGE",
                   help="also replace the hero <video> in PAGE (default index.html)")
    p.add_argument("--still", type=float, default=0.85,
                   help="fraction of the clip for the poster and reduced-motion still")
    a, look = p.parse_known_args(argv)

    t0 = time.time()
    formats = [f.strip() for f in a.formats.split(",") if f.strip()]
    bad = set(formats) - {"1080p", "4k", "portrait"}
    if bad:
        sys.exit(f"unknown format(s): {', '.join(bad)}")
    if not Path(a.input).exists():
        sys.exit(f"input not found: {a.input}")
    name = a.name or slug(a.input)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)

    frames, info = sample_gray(a.input, a.start, a.duration)
    duration = a.duration or max(0.1, info["duration"] - a.start)
    log(f"input   {a.input}\n        {info['width']}x{info['height']}, using {a.start:.2f}s + {duration:.2f}s")

    if a.crop == "auto":
        crop = auto_crop(frames, info) or (info["width"], info["height"], 0, 0)
        log(f"crop    auto -> {crop[0]}:{crop[1]}:{crop[2]}:{crop[3]}")
    elif a.crop == "none":
        crop = (info["width"], info["height"], 0, 0)
    else:
        crop = tuple(int(v) for v in a.crop.split(":"))
    crop_s = "{}:{}:{}:{}".format(*crop)

    common = ["--crop", crop_s, "--start", str(a.start), "--duration", f"{duration:.3f}"]
    still_t = a.still * duration
    made = []
    # Only the page's video needs a poster; skip it otherwise to keep the folder tidy.
    poster = out / f"{name}-poster.webp"
    want_poster = bool(a.install)
    # Where the subject sits, so a phone's cover-crop of the landscape video keeps it in view.
    center_x = subject_center_x(frames, info, crop)
    focus_x = min(1.0, max(0.0, (center_x - crop[2]) / crop[0]))

    if "1080p" in formats:
        dst = out / f"{name}.mp4"
        log(f"\n== 1080p -> {dst}")
        pp = ["--poster", str(poster), "--poster-at", f"{still_t:.2f}"] if want_poster else []
        av.main([a.input, str(dst), *common, "--preset", "1080p", *pp, *look])
        made.append(dst)
    if "4k" in formats:
        dst = out / f"{name}-4k.mp4"
        log(f"\n== 4K -> {dst}")
        av.main([a.input, str(dst), *common, "--preset", "4k", *look])
        made.append(dst)
    if "portrait" in formats:
        if a.portrait_crop:
            pc = tuple(int(v) for v in a.portrait_crop.split(":"))
        else:
            pc = portrait_crop(crop, center_x)
        dst = out / f"{name}-portrait.mp4"
        log(f"\n== portrait (crop {pc[0]}:{pc[1]}:{pc[2]}:{pc[3]}) -> {dst}")
        pargs = ["--crop", "{}:{}:{}:{}".format(*pc), "--start", str(a.start), "--duration", f"{duration:.3f}",
                 "--width", str(PORTRAIT["width"]), "--height", str(PORTRAIT["height"]),
                 "--cols", str(PORTRAIT["cols"])]
        if want_poster and "1080p" not in formats:
            pargs += ["--poster", str(poster), "--poster-at", f"{still_t:.2f}"]
        av.main([a.input, str(dst), *pargs, *without_option(look, "--cols")])
        made.append(dst)

    html = snippet(name, a.web_path or a.out.rstrip("/"), still_t, formats, focus_x)

    log(f"\ndone in {time.time() - t0:.0f}s")
    for f in made + ([poster] if want_poster else []):
        if f.exists():
            log(f"  {f}  {f.stat().st_size / 1e6:.2f} MB")
    if a.install:
        install(Path(a.install), html)
        log(f"\ninstalled into {a.install}")
    else:
        log("\nTo show it on the page, rerun with --install (or paste this over the hero <video>):\n")
        print(html)


if __name__ == "__main__":
    main()
