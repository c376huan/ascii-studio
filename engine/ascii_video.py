#!/usr/bin/env python3
"""
Offline colored-ASCII video renderer.

    source.mp4 --ffmpeg--> RGB frames at 4x the character grid (streamed)
               --numpy---> per cell: mean color, brightness, edge orientation
               --numpy---> tone curve + Bayer dither -> density glyph,
                           strong coherent edges -> | / \\ - glyphs
               --numpy---> expand cached glyph-atlas masks to full resolution
               --Pillow--> optional hue-preserving glow
               --ffmpeg--> H.264 / yuv420p / BT.709 MP4 (+faststart)

All of the heavy lifting happens here, once. The website only plays an MP4.

Quick start:
    python ascii_video.py in.mp4 out.mp4 --preset 1080p
    python ascii_video.py in.mp4 out.mp4 --preset 4k
    python ascii_video.py in.mp4 test.png --preview-at 5.0      # single still for tuning
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

RAMPS = {
    # the original 10-step ramp: reads as a dithered image
    "classic": " .:-=+*#%@",
    # many distinct letterforms: reads as text. Sorted by ink coverage at runtime.
    "text": " .,:;'`^~-_\"!ilI1rtfjcvxznuoeasyYJLCUQO0ZmwqpdbkhgXRBNM8&%#@$",
}
EDGE_GLYPHS = "-\\|/"  # edge direction bins: 0, 45 (down-right), 90, 135 degrees
SPARKLE_GLYPHS = ".+*"   # twinkle stages, dim -> peak
CACHE_DIR = Path(__file__).resolve().parent.parent / "data" / "cache"
LUMA = np.array([0.2126, 0.7152, 0.0722], dtype=np.float32)

PRESETS = {
    # Same character grid at both sizes, so letters appear the same size on
    # screen (~12 CSS px wide on a laptop) and stay readable; 4K is just sharper.
    "1080p": dict(width=1920, height=1080, cols=96),    # 20x29 px cells, 96x37 grid
    "4k": dict(width=3840, height=2160, cols=96),       # 40x58 px cells, same grid
}

FONT_CANDIDATES = [
    "/System/Library/Fonts/Menlo.ttc",
    "/System/Library/Fonts/SFNSMono.ttf",
    "/Library/Fonts/JetBrainsMono-Regular.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
    "/usr/share/fonts/TTF/DejaVuSansMono.ttf",
    "C:/Windows/Fonts/consola.ttf",
]

# fine samples per cell horizontally (vertical follows the cell aspect)
FINE_X = 4


# --------------------------------------------------------------------------- utils
def log(*a):
    print(*a, file=sys.stderr, flush=True)


def find_font(explicit: str | None) -> str:
    if explicit:
        if not Path(explicit).exists():
            sys.exit(f"font not found: {explicit}")
        return explicit
    for f in FONT_CANDIDATES:
        if Path(f).exists():
            return f
    sys.exit("no monospace font found; pass --font /path/to/mono.ttf")


def probe(path: str) -> dict:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height,r_frame_rate:stream_side_data=rotation:format=duration",
         "-of", "json", path],
        check=True, capture_output=True, text=True).stdout
    j = json.loads(out)
    s = j["streams"][0]
    w, h = s["width"], s["height"]
    rot = 0
    for sd in s.get("side_data_list", []) or []:
        if "rotation" in sd:
            rot = int(sd["rotation"])
    if abs(rot) % 180 == 90:  # ffmpeg autorotates on decode
        w, h = h, w
    num, den = (int(x) for x in s["r_frame_rate"].split("/"))
    return dict(width=w, height=h, fps=num / max(den, 1), duration=float(j["format"]["duration"]))


def bayer(n: int) -> np.ndarray:
    """Normalized ordered-dither matrix in (0,1), size n x n (n power of 2)."""
    m = np.array([[0]], dtype=np.float32)
    while m.shape[0] < n:
        m = np.block([[4 * m + 0, 4 * m + 2], [4 * m + 3, 4 * m + 1]])
    return (m + 0.5) / m.size


def box3(a: np.ndarray) -> np.ndarray:
    p = np.pad(a, 1, mode="edge")
    return sum(p[y:y + a.shape[0], x:x + a.shape[1]] for y in range(3) for x in range(3)) / 9.0


def cell_sum(a: np.ndarray, fy: int, fx: int) -> np.ndarray:
    """Sum (rows*fy, cols*fx, ...) blocks into (rows, cols, ...)."""
    r, c = a.shape[0] // fy, a.shape[1] // fx
    return a.reshape(r, fy, c, fx, *a.shape[2:]).sum(axis=(1, 3))


def brightness_of(rgb: np.ndarray, value_mix: float) -> np.ndarray:
    """Blend of Rec.709 luma and HSV value. Pure luma renders saturated reds and
    blues as near-black; mixing in max(R,G,B) keeps vivid petals dense."""
    return (1 - value_mix) * (rgb @ LUMA) + value_mix * rgb.max(axis=-1)


# --------------------------------------------------------------------- glyph atlas
def _font_for_cell(font_path, font_index, W, H, font_scale):
    size = int(H * 1.4)
    while size > 4:
        font = ImageFont.truetype(font_path, size, index=font_index)
        boxes = [font.getbbox(c) for c in "@#%WMg|"]
        gw = max(b[2] - b[0] for b in boxes)
        gh = max(b[3] for b in boxes) - min(b[1] for b in boxes)
        if gw <= W * 0.98 * font_scale and gh <= H * 0.98 * font_scale:
            return font
        size -= 1
    return ImageFont.truetype(font_path, 5, index=font_index)


def build_atlas(font_path: str, font_index: int, glyphs: str, cw: int, ch: int,
                font_scale: float, stroke_gamma: float, ss: int = 4) -> np.ndarray:
    """(N, ch, cw) float32 coverage masks, cached on disk."""
    key = hashlib.sha1(json.dumps([font_path, font_index, glyphs, cw, ch, font_scale,
                                   stroke_gamma, ss, 3]).encode()).hexdigest()[:16]
    CACHE_DIR.mkdir(exist_ok=True)
    cache = CACHE_DIR / f"atlas_{key}.npy"
    if cache.exists():
        return np.load(cache)

    W, H = cw * ss, ch * ss
    font = _font_for_cell(font_path, font_index, W, H, font_scale)
    # vertically center the ink span shared by tall glyphs, not the em box
    top = min(font.getbbox(c)[1] for c in "@|gWM")
    bot = max(font.getbbox(c)[3] for c in "@|gWM")
    y0 = (H - (bot - top)) / 2 - top

    masks = []
    for c in glyphs:
        img = Image.new("L", (W, H), 0)
        if c != " ":
            ImageDraw.Draw(img).text(((W - font.getlength(c)) / 2, y0), c, fill=255, font=font)
        img = img.resize((cw, ch), Image.Resampling.BOX)
        masks.append(np.power(np.asarray(img, dtype=np.float32) / 255.0, stroke_gamma))
    atlas = np.stack(masks).astype(np.float32)
    np.save(cache, atlas)
    return atlas


def sort_ramp(ramp: str, atlas: np.ndarray) -> str:
    """Order glyphs by measured ink coverage (dark -> bright), dropping duplicates."""
    seen, chars, cov = set(), [], []
    for c, m in zip(ramp, atlas):
        if c not in seen:
            seen.add(c)
            chars.append(c)
            cov.append(m.mean())
    order = np.argsort(np.array(cov), kind="stable")
    return "".join(chars[i] for i in order)


# ------------------------------------------------------------------ cell features
def frame_features(fine_u8: np.ndarray, fy: int, fx: int, py: float, px: float, value_mix: float):
    """From one fine frame (rows*fy, cols*fx, 3) compute per cell:
    mean RGB, edge strength (coherent gradient magnitude) and edge direction bin."""
    rgb = fine_u8.astype(np.float32) / 255.0
    n = fy * fx
    mean_rgb = cell_sum(rgb, fy, fx) / n

    Y = brightness_of(rgb, value_mix)
    p = np.pad(Y, 1, mode="edge")
    # Sobel, scaled to "brightness change per cell width": tall cells don't skew angles
    # and thresholds are identical at 1080p and 4K
    gx = ((p[:-2, 2:] + 2 * p[1:-1, 2:] + p[2:, 2:]) - (p[:-2, :-2] + 2 * p[1:-1, :-2] + p[2:, :-2])) / (8 * px)
    gy = ((p[2:, :-2] + 2 * p[2:, 1:-1] + p[2:, 2:]) - (p[:-2, :-2] + 2 * p[:-2, 1:-1] + p[:-2, 2:])) / (8 * py)

    # structure tensor per cell: dominant orientation + how one-directional it is
    jxx = cell_sum(gx * gx, fy, fx) / n
    jyy = cell_sum(gy * gy, fy, fx) / n
    jxy = cell_sum(gx * gy, fy, fx) / n
    tr = jxx + jyy
    aniso = np.sqrt((jxx - jyy) ** 2 + 4 * jxy ** 2)
    coherence = aniso / np.maximum(tr, 1e-9)
    strength = np.sqrt(tr) * coherence

    theta = 0.5 * np.arctan2(2 * jxy, jxx - jyy)          # gradient direction
    edge_dir = np.degrees(theta + np.pi / 2) % 180         # contour runs perpendicular
    ebin = (np.floor((edge_dir + 22.5) / 45) % 4).astype(np.uint8)
    return mean_rgb, strength.astype(np.float32), ebin


# ------------------------------------------------------------------ grid analysis
def auto_white_point(a, grids: list[np.ndarray]) -> float:
    if a.white_point is not None:
        return a.white_point
    sample = np.stack(grids[:: max(1, len(grids) // 60)])
    Y = brightness_of(sample, a.value_mix)
    Y = Y[Y > a.black_point]
    wp = float(np.percentile(Y, a.auto_percentile)) if Y.size else 1.0
    return float(np.clip(wp, a.black_point + 0.1, 1.0))


class Analyzer:
    """Per-cell features -> (glyph index, cell color)."""

    def __init__(self, a, rows, cols, n_levels, total_frames):
        self.a = a
        self.n = n_levels
        self.total = total_frames
        self.prev = None
        self.prev_e = None
        self.anchor = None
        self.prev_idx = None
        self.prev_col = None
        self.prev_edge = None
        self.prev_ebin = None
        self.rows, self.cols = rows, cols
        self.rng = np.random.default_rng(a.seed)
        self.sparkles = []  # [row, col, birth_frame, life_frames, max_stage, hue]
        b = bayer(a.bayer)
        reps = (math.ceil(rows / b.shape[0]), math.ceil(cols / b.shape[1]))
        self.threshold = (np.tile(b, reps)[:rows, :cols] - 0.5) * a.dither

    def fade(self, i):
        a, fps = self.a, self.a.fps
        t, T = i / fps, self.total / fps
        f = 1.0
        if a.fade_in > 0:
            f = min(f, t / a.fade_in)
        if a.fade_out > 0:
            f = min(f, (T - t - 1 / fps) / a.fade_out)
        f = max(0.0, min(1.0, f))
        return f * f * (3 - 2 * f)  # smoothstep

    def __call__(self, rgb, strength, ebin, i):
        a = self.a
        if a.temporal > 0 and self.prev is not None:
            rgb = a.temporal * self.prev + (1 - a.temporal) * rgb
            strength = a.temporal * self.prev_e + (1 - a.temporal) * strength
        self.prev, self.prev_e = rgb, strength

        Y0 = rgb @ LUMA
        Y = brightness_of(rgb, a.value_mix)
        if a.sharpen > 0:
            Y = Y + a.sharpen * (Y - box3(Y))

        f = self.fade(i)
        lum = np.clip((Y - a.black_point) / max(a.white_point - a.black_point, 1e-6), 0, 1)
        lum = np.power(lum, a.gamma) * f

        # ordered Bayer dither between adjacent ramp levels
        v = lum * (self.n - 1) + self.threshold
        # hysteresis: a cell keeps its glyph until brightness moves `hold` levels.
        # Stops letters from boiling frame to frame (and halves the bitrate).
        if a.hold > 0 and self.anchor is not None:
            keep = np.abs(v - self.anchor) < a.hold
            v = np.where(keep, self.anchor, v)
        self.anchor = v
        idx = np.clip(np.floor(v + 0.5), 0, self.n - 1).astype(np.uint8)
        idx[lum <= 0] = 0  # true black stays empty

        # contour glyphs on strong, coherent edges (on/off thresholds differ)
        is_edge = np.zeros_like(lum, dtype=bool)
        if a.edges > 0:
            s_ = strength * f
            on = s_ > a.edges
            if self.prev_edge is not None:
                on |= self.prev_edge & (s_ > a.edges * 0.7)
                # keep the previous direction unless the edge is new
                ebin = np.where(self.prev_edge & on, self.prev_ebin, ebin)
            is_edge = on & (lum > 0.02)
            self.prev_edge, self.prev_ebin = is_edge, ebin
            idx = np.where(is_edge, self.n + ebin, idx).astype(np.uint8)

        # color: normalize to a full-value hue, boost its HSV saturation while
        # keeping the hue angle (so orange stays orange instead of sliding to
        # red), then re-light it. No global tint is ever introduced.
        mx = np.maximum(rgb.max(axis=-1, keepdims=True), 1e-4)
        hue = np.clip(rgb / mx, 0, 1)
        s = 1 - hue.min(axis=-1, keepdims=True)
        s2 = 1 - np.power(1 - s, a.saturation)          # >1 boosts, never past 1
        hue = 1 - (1 - hue) * (s2 / np.maximum(s, 1e-4))
        value = a.min_value + (1 - a.min_value) * np.sqrt(lum)
        value = np.where(is_edge, np.maximum(value, a.edge_value * f), value)
        col = (np.clip(hue * value[..., None] * a.brightness, 0, 1) * 255 + 0.5).astype(np.uint8)
        # color hysteresis: repaint a cell only when its glyph changes or its color
        # moves noticeably. Static pixels are nearly free for the encoder.
        if a.color_hold > 0 and self.prev_col is not None:
            same = (idx == self.prev_idx) & (
                np.abs(col.astype(np.int16) - self.prev_col).max(axis=-1) < a.color_hold)
            col = np.where(same[..., None], self.prev_col, col)
        self.prev_idx, self.prev_col = idx, col
        if a.sparkles > 0:
            idx, col = self.sparkle(idx, col, hue, lum, f, i)
        return idx, col

    def sparkle(self, idx, col, hue, lum, f, i):
        """Overlay short twinkles on the flower (not leaves/stems) once it opens.
        They start in the second part of the clip, get more frequent, and grow
        from '.' to '+' to '*' as it goes. Tinted toward white in the cell's hue."""
        a, fps = self.a, self.a.fps
        prog = (i / max(self.total - 1, 1) - a.sparkle_start) / max(a.sparkle_full - a.sparkle_start, 1e-6)
        prog = float(np.clip(prog, 0, 1))
        prog = prog * prog * (3 - 2 * prog)

        hmax = hue.max(axis=-1)
        greenish = hue[..., 1] > 0.92 * np.maximum(hue[..., 0], hue[..., 2])
        whitish = hue.min(axis=-1) > 0.7 * hmax
        flower = (lum > 0.08) & (~greenish | (whitish & (lum > 0.5)))
        cand = np.flatnonzero(flower)
        if cand.size and prog > 0:
            expected = a.sparkles * prog * cand.size / 1000.0 / fps
            # Spread twinkles over every flower, not just the big bright one:
            # weight by brightness, but damp areas dense with flower cells so
            # small or dim blooms near the edges still get their share.
            B = 8
            R, C = flower.shape
            pad = np.zeros((-(-R // B) * B, -(-C // B) * B))
            pad[:R, :C] = flower
            dens = pad.reshape(pad.shape[0] // B, B, pad.shape[1] // B, B).sum(axis=(1, 3))
            dens = np.repeat(np.repeat(dens, B, 0), B, 1)[:R, :C].ravel()[cand]
            w = np.sqrt(lum.ravel()[cand]) / np.sqrt(dens)
            max_stage = 0 if prog < 0.34 else (1 if prog < 0.67 else 2)
            for _ in range(self.rng.poisson(expected)):
                k = cand[self.rng.choice(cand.size, p=w / w.sum())]
                life = max(4, int(fps * a.sparkle_life * self.rng.uniform(0.6, 1.4)))
                self.sparkles.append([k // self.cols, k % self.cols, i, life, max_stage,
                                      hue.reshape(-1, 3)[k].copy()])
        if not self.sparkles:
            return idx, col
        idx, col = idx.copy(), col.copy()
        base = self.n + len(EDGE_GLYPHS)
        alive = []
        for sp in self.sparkles:
            r, c, birth, life, max_stage, h = sp
            p = (i - birth) / life
            if p >= 1:
                continue
            alive.append(sp)
            inten = math.sin(math.pi * p)                      # rise and fall
            stage = min(max_stage, int(inten * (max_stage + 1) * 0.999))
            peak = 0.6 + 0.4 * (max_stage / 2)                 # later sparkles shine brighter
            tint = h * (1 - 0.8 * inten * peak) + 0.8 * inten * peak
            v = (0.6 + 0.4 * inten) * peak * f
            idx[r, c] = base + stage
            col[r, c] = np.clip(tint * v * 255 + 0.5, 0, 255).astype(np.uint8)
        self.sparkles = alive
        return idx, col


# ----------------------------------------------------------------------- renderer
_W = {}


def _init_worker(atlas, cfg):
    _W["atlas"] = atlas
    _W["cfg"] = cfg


def render(idx: np.ndarray, col: np.ndarray, atlas: np.ndarray, cfg: dict) -> np.ndarray:
    rows, cols = idx.shape
    _, ch, cw = atlas.shape
    c = col.astype(np.float32) / 255.0
    tiles = atlas[idx][..., None] * c[:, :, None, None, :]          # rows, cols, ch, cw, 3
    img = tiles.transpose(0, 2, 1, 3, 4).reshape(rows * ch, cols * cw, 3)

    if cfg["glow"] > 0:
        # blur a downsampled copy (Pillow, C speed), upsample, threshold so the
        # background stays exactly 0, then add. Glow is built from the frame's own
        # colors, so it can only echo existing hues.
        h, w = img.shape[:2]
        k = cfg["glow_downsample"]
        u8 = Image.fromarray((img * 255).astype(np.uint8))
        small = u8.resize((max(1, w // k), max(1, h // k)), Image.Resampling.BOX)
        small = small.filter(ImageFilter.GaussianBlur(cfg["glow_radius"] / k))
        g = np.asarray(small.resize((w, h), Image.Resampling.BILINEAR), dtype=np.float32) / 255.0
        g = np.maximum(g - cfg["glow_floor"], 0) * (cfg["glow"] / max(1 - cfg["glow_floor"], 1e-6))
        img = img + g
        # hue-preserving clip (per-channel clipping would push orange->yellow etc.)
        m = img.max(axis=-1, keepdims=True)
        img = img / np.maximum(m, 1.0)

    out = np.zeros((cfg["height"], cfg["width"], 3), dtype=np.uint8)
    oy, ox = cfg["offset"]
    out[oy:oy + img.shape[0], ox:ox + img.shape[1]] = (img * 255 + 0.5).astype(np.uint8)
    return out


def _render_job(job):
    idx, col = job
    return render(idx, col, _W["atlas"], _W["cfg"]).tobytes()


# ------------------------------------------------------------------------ ffmpeg IO
def decode_cmd(a, grid_w, grid_h, fine_w, fine_h):
    vf = []
    if a.crop:
        w, h, x, y = a.crop.split(":")
        vf.append(f"crop={w}:{h}:{x}:{y}")
    vf += [
        f"fps={a.fps}",
        # cover-fit the on-screen grid aspect, then area-resample to the fine grid
        f"scale={grid_w}:{grid_h}:force_original_aspect_ratio=increase:flags=lanczos",
        f"crop={grid_w}:{grid_h}",
        f"scale={fine_w}:{fine_h}:flags=area",
        "format=rgb24",
    ]
    cmd = ["ffmpeg", "-v", "error"]
    if a.start:
        cmd += ["-ss", str(a.start)]
    if a.duration:
        cmd += ["-t", str(a.duration)]
    return cmd + ["-i", a.input, "-an", "-vf", ",".join(vf), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]


def read_features(a, geo):
    """Stream fine frames from ffmpeg; keep only the small per-cell features."""
    fine_w, fine_h = geo["cols"] * geo["fx"], geo["rows"] * geo["fy"]
    proc = subprocess.Popen(decode_cmd(a, geo["grid_w"], geo["grid_h"], fine_w, fine_h),
                            stdout=subprocess.PIPE)
    size = fine_w * fine_h * 3
    feats = []
    while True:
        buf = proc.stdout.read(size)
        if len(buf) < size:
            break
        fine = np.frombuffer(buf, np.uint8).reshape(fine_h, fine_w, 3)
        feats.append(frame_features(fine, geo["fy"], geo["fx"], geo["py"], geo["px"], a.value_mix))
    proc.wait()
    return feats


def encoder(a, out_path):
    level = "5.1" if a.width * a.height > 2048 * 1088 else "4.2"
    cmd = [
        "ffmpeg", "-v", "error", "-y",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{a.width}x{a.height}",
        "-r", str(a.fps), "-i", "-",
        # explicit BT.709 limited-range conversion: mismatched matrices are a classic
        # source of magenta/green casts on playback
        "-vf", "scale=out_color_matrix=bt709:out_range=tv:flags=accurate_rnd+full_chroma_int,format=yuv420p",
        "-c:v", "libx264", "-preset", a.x264_preset, "-crf", str(a.crf),
        "-profile:v", "high", "-level:v", level, "-pix_fmt", "yuv420p",
        "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
        "-color_range", "tv", "-g", str(int(a.fps * a.gop)),
        "-movflags", "+faststart", "-an", str(out_path),
    ]
    return subprocess.Popen(cmd, stdin=subprocess.PIPE)


def save_poster(im: Image.Image, a):
    if a.poster_width and a.poster_width < im.width:
        im = im.resize((a.poster_width, round(im.height * a.poster_width / im.width)),
                       Image.Resampling.LANCZOS)
    Path(a.poster).parent.mkdir(parents=True, exist_ok=True)
    im.save(a.poster, quality=75, method=6) if a.poster.endswith(".webp") else im.save(a.poster, quality=80)


# --------------------------------------------------------------------------- main
def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("input")
    p.add_argument("output", help=".mp4 for video, .png/.jpg with --preview-at")
    g = p.add_argument_group("output")
    g.add_argument("--preset", choices=PRESETS, default="1080p")
    g.add_argument("--width", type=int)
    g.add_argument("--height", type=int)
    g.add_argument("--fps", type=float, default=30)
    g.add_argument("--cols", type=int, help="ASCII columns (rows follow from --cell-aspect)")
    g.add_argument("--cell-aspect", type=float, default=1.4375, help="cell height / width (~terminal line)")
    g.add_argument("--crf", type=int, default=18)
    g.add_argument("--x264-preset", default="veryslow")
    g.add_argument("--gop", type=float, default=4.0, help="keyframe interval in seconds")
    g.add_argument("--poster", help="also write this frame image (jpg/png/webp)")
    g.add_argument("--poster-at", type=float, help="seconds into output (default: last frame)")
    g.add_argument("--poster-width", type=int, default=1280, help="poster is only a placeholder")
    g = p.add_argument_group("source")
    g.add_argument("--start", type=float, default=0)
    g.add_argument("--duration", type=float)
    g.add_argument("--crop", help="w:h:x:y applied to the (auto-rotated) source first")
    g = p.add_argument_group("look")
    g.add_argument("--ramp", default="text",
                   help=f"preset name ({', '.join(RAMPS)}) or a literal dark->bright string")
    g.add_argument("--no-sort-ramp", action="store_true", help="keep a literal ramp's order")
    g.add_argument("--font")
    g.add_argument("--font-index", type=int, default=0)
    g.add_argument("--font-scale", type=float, default=0.86, help="<1 leaves gaps between glyphs")
    g.add_argument("--stroke-gamma", type=float, default=0.7, help="<1 = bolder glyph strokes")
    g.add_argument("--edges", type=float, default=0.6,
                   help="edge threshold for | / \\ - contour glyphs (0 disables; lower = more)")
    g.add_argument("--edge-value", type=float, default=1.0, help="min brightness of edge glyphs")
    g.add_argument("--hold", type=float, default=2.0,
                   help="glyph hysteresis in ramp levels (0 = off); calmer text, smaller file")
    g.add_argument("--color-hold", type=int, default=6,
                   help="repaint a cell's color only if it moves this much (0-255; 0 = off)")
    g.add_argument("--dither", type=float, default=0.6, help="Bayer strength, 0 disables")
    g.add_argument("--bayer", type=int, default=4, choices=[2, 4, 8])
    g.add_argument("--black-point", type=float, default=0.05)
    g.add_argument("--white-point", type=float, default=None,
                   help="brightness mapped to the densest glyph (default: auto from clip)")
    g.add_argument("--value-mix", type=float, default=0.3,
                   help="0 = pure luma, 1 = max(R,G,B) for glyph density")
    g.add_argument("--auto-percentile", type=float, default=97.0)
    g.add_argument("--gamma", type=float, default=0.85, help="<1 lifts mid-tones")
    g.add_argument("--sharpen", type=float, default=0.35)
    g.add_argument("--saturation", type=float, default=2.2)
    g.add_argument("--min-value", type=float, default=0.45, help="floor of glyph color brightness")
    g.add_argument("--brightness", type=float, default=1.0)
    g.add_argument("--temporal", type=float, default=0.3, help="0..0.9 smoothing vs glyph flicker")
    g.add_argument("--sparkles", type=float, default=110,
                   help="peak twinkles per second per 1000 flower cells (0 = off)")
    g.add_argument("--sparkle-start", type=float, default=0.5,
                   help="fraction of the clip where sparkles begin (flower opening)")
    g.add_argument("--sparkle-full", type=float, default=0.85,
                   help="fraction of the clip where sparkles reach full rate and size")
    g.add_argument("--sparkle-life", type=float, default=0.5, help="average twinkle duration, s")
    g.add_argument("--seed", type=int, default=7, help="sparkle randomness (same seed = same video)")
    g.add_argument("--fade-in", type=float, default=0.5)
    g.add_argument("--fade-out", type=float, default=0.7)
    g = p.add_argument_group("glow")
    g.add_argument("--glow", type=float, default=0.12, help="strength, 0 disables")
    g.add_argument("--glow-radius", type=float, help="px at output res (default: ~1 cell width)")
    g.add_argument("--glow-floor", type=float, default=0.03, help="keeps background pure black")
    g.add_argument("--preview-at", type=float, help="render one frame at this time and exit")
    g.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) - 1))
    a = p.parse_args(argv)

    for k, v in PRESETS[a.preset].items():
        if getattr(a, k) is None:
            setattr(a, k, v)
    return a


def main(argv=None):
    a = parse_args(argv)
    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            sys.exit(f"{tool} not found on PATH")

    cw = a.width // a.cols
    ch = max(1, round(cw * a.cell_aspect))
    rows = a.height // ch
    if cw < 4:
        sys.exit("cells are under 4px wide; use fewer --cols")
    fx, fy = FINE_X, max(2, round(FINE_X * ch / cw))
    geo = dict(cols=a.cols, rows=rows, fx=fx, fy=fy, grid_w=a.cols * cw, grid_h=rows * ch,
               px=1.0 / fx, py=(ch / cw) / fy)  # fine-pixel size in cell widths
    offset = ((a.height - geo["grid_h"]) // 2, (a.width - geo["grid_w"]) // 2)
    radius = a.glow_radius if a.glow_radius else 1.0 * cw
    cfg = dict(width=a.width, height=a.height, offset=offset, glow=a.glow,
               glow_radius=radius, glow_floor=a.glow_floor,
               glow_downsample=max(2, cw // 2))

    info = probe(a.input)
    log(f"source  {info['width']}x{info['height']} @ {info['fps']:.2f} fps, {info['duration']:.2f}s")
    log(f"grid    {a.cols}x{rows} cells of {cw}x{ch}px -> {a.width}x{a.height} @ {a.fps:g} fps")

    font = find_font(a.font)
    ramp = RAMPS.get(a.ramp, a.ramp)
    if not a.no_sort_ramp:
        ramp = sort_ramp(ramp, build_atlas(font, a.font_index, ramp, cw, ch, a.font_scale, a.stroke_gamma))
    if ramp[0] != " ":
        ramp = " " + ramp.replace(" ", "")
    log(f"ramp    {ramp!r}  ({len(ramp)} levels) + edges {EDGE_GLYPHS!r} + sparkles {SPARKLE_GLYPHS!r}")
    atlas = build_atlas(font, a.font_index, ramp + EDGE_GLYPHS + SPARKLE_GLYPHS, cw, ch,
                        a.font_scale, a.stroke_gamma)

    if a.preview_at is not None:
        a.start, a.duration = (a.start or 0) + a.preview_at, 1 / a.fps
        feats = read_features(a, geo)
        a.white_point = auto_white_point(a, [f[0] for f in feats])
        log(f"white point {a.white_point:.3f}")
        an = Analyzer(a, rows, a.cols, len(ramp), total_frames=10**9)
        an.fade = lambda i: 1.0
        Image.fromarray(render(*an(*feats[0], 0), atlas, cfg)).save(a.output)
        log(f"wrote preview {a.output}")
        return

    t0 = time.time()
    feats = read_features(a, geo)
    n = len(feats)
    if n == 0:
        sys.exit("no frames decoded; check --start/--duration")
    log(f"decoded + analysed {n} frames in {time.time() - t0:.1f}s")

    a.white_point = auto_white_point(a, [f[0] for f in feats])
    log(f"white point {a.white_point:.3f}")
    an = Analyzer(a, rows, a.cols, len(ramp), n)
    jobs = [an(*f, i) for i, f in enumerate(feats)]
    edge_share = np.mean([(j[0] >= len(ramp)).mean() for j in jobs])
    log(f"edge glyphs {edge_share * 100:.1f}% of cells")

    out = Path(a.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    enc = encoder(a, out)
    poster_i = n - 1 if a.poster_at is None else min(n - 1, int(a.poster_at * a.fps))
    t1 = time.time()
    with ProcessPoolExecutor(a.workers, initializer=_init_worker, initargs=(atlas, cfg)) as ex:
        for i, buf in enumerate(ex.map(_render_job, jobs, chunksize=2)):
            enc.stdin.write(buf)
            if a.poster and i == poster_i:
                save_poster(Image.frombuffer("RGB", (a.width, a.height), buf), a)
            if i % 30 == 0 or i == n - 1:
                log(f"  frame {i + 1}/{n}  {(i + 1) / (time.time() - t1):.1f} fps")
    enc.stdin.close()
    if enc.wait() != 0:
        sys.exit("ffmpeg encode failed")
    mb = out.stat().st_size / 1e6
    log(f"wrote {out}  {mb:.2f} MB, {n / a.fps:.2f}s, total {time.time() - t0:.1f}s")


if __name__ == "__main__":
    main()
