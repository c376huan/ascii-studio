#!/usr/bin/env python3
"""
text_transition: play a clip as ASCII, then dissolve it into big ASCII text.

    text_transition.py in.mp4 out.mp4 --text Welcome [--start S --duration D] [look options]

Timeline
  clip       the video as ASCII (same renderer and look options as ascii_video.py)
  transition starts --overlap seconds before the clip ends: cells scramble outward
             from the centre (a ring of glitch characters runs ahead of it) and
             each one settles into the big text, drawn in the densest glyphs
  hold       the text shimmers: a light sweep plus the odd twinkling letter
  end fade   so the result loops cleanly (--end-fade 0 to keep the text on screen)

Any option this script doesn't know is passed to the ASCII renderer
(run `ascii_video.py -h` for the list), e.g. --cols 110 --glow 0.2.
"""
from __future__ import annotations

import argparse
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ascii_video as av  # noqa: E402

SCRAMBLE = "<>/\\|[]{}=+*#%@&$01?!"
DEFAULT_FONT = "/System/Library/Fonts/Avenir Next.ttc"   # index 0 = Bold
FLASH = np.array([255, 244, 250], np.float32)


def smooth(x):
    x = np.clip(x, 0.0, 1.0)
    return x * x * (3 - 2 * x)


def hex_rgb(s: str) -> np.ndarray:
    s = s.strip().lstrip("#")
    return np.array([int(s[i:i + 2], 16) for i in (0, 2, 4)], np.float32)


def text_coverage(text: str, font_path: str, rows: int, cols: int, cw: int, ch: int,
                  width_frac: float, ss: int = 2, index: int = 0) -> np.ndarray:
    """Ink coverage (rows, cols) of `text`, drawn in output-pixel space so letters
    keep their real proportions on the non-square character grid."""
    W, H = cols * cw * ss, rows * ch * ss
    img = Image.new("L", (W, H), 0)
    d = ImageDraw.Draw(img)
    size = H
    while True:
        font = ImageFont.truetype(font_path, size, index=index)
        l, t, r, b = d.textbbox((0, 0), text, font=font)
        if (r - l <= W * width_frac and b - t <= H * 0.62) or size <= 8:
            break
        size = int(size * 0.96)
    d.text(((W - (r - l)) / 2 - l, (H - (b - t)) / 2 - t), text, fill=255, font=font)
    a = np.asarray(img, np.float32) / 255.0
    return a.reshape(rows, ch * ss, cols, cw * ss).mean(axis=(1, 3))


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("input")
    p.add_argument("output")
    p.add_argument("--text", default="Welcome")
    p.add_argument("--text-font", default=DEFAULT_FONT, help="TTF/OTF/TTC for the big letters")
    p.add_argument("--text-font-index", type=int, default=0, help="face inside a .ttc")
    p.add_argument("--text-width", type=float, default=0.86, help="text width as a fraction of the frame")
    p.add_argument("--colors", default="ff5fa8,ffe6f2", help="text gradient, left,right (hex)")
    p.add_argument("--overlap", type=float, default=1.2, help="s of clip still playing as the transition starts")
    p.add_argument("--transition", type=float, default=2.4, help="s from first scramble to last letter settling")
    p.add_argument("--scramble", type=float, default=0.45, help="s each cell spends scrambling")
    p.add_argument("--hold", type=float, default=3.0, help="s the finished text stays up")
    p.add_argument("--end-fade", type=float, default=0.8, help="s fade to black at the very end (0 = none)")
    t, rest = p.parse_known_args(argv)
    if t.transition < t.overlap:
        sys.exit("--transition must be at least --overlap")

    a = av.parse_args([t.input, t.output, "--fade-out", "0", *rest])
    t0 = time.time()

    # --- grid + glyphs (same geometry as ascii_video.main)
    cw = a.width // a.cols
    ch = max(1, round(cw * a.cell_aspect))
    rows = a.height // ch
    fx, fy = av.FINE_X, max(2, round(av.FINE_X * ch / cw))
    geo = dict(cols=a.cols, rows=rows, fx=fx, fy=fy, grid_w=a.cols * cw, grid_h=rows * ch,
               px=1.0 / fx, py=(ch / cw) / fy)
    offset = ((a.height - geo["grid_h"]) // 2, (a.width - geo["grid_w"]) // 2)
    cfg = dict(width=a.width, height=a.height, offset=offset, glow=a.glow,
               glow_radius=a.glow_radius or cw, glow_floor=a.glow_floor, glow_downsample=max(2, cw // 2))

    font = av.find_font(a.font)
    ramp = av.RAMPS.get(a.ramp, a.ramp)
    if not a.no_sort_ramp:
        ramp = av.sort_ramp(ramp, av.build_atlas(font, a.font_index, ramp, cw, ch, a.font_scale, a.stroke_gamma))
    if ramp[0] != " ":
        ramp = " " + ramp.replace(" ", "")
    extra = "".join(dict.fromkeys(SCRAMBLE))
    base = len(ramp) + len(av.EDGE_GLYPHS) + len(av.SPARKLE_GLYPHS)
    atlas = av.build_atlas(font, a.font_index, ramp + av.EDGE_GLYPHS + av.SPARKLE_GLYPHS + extra,
                           cw, ch, a.font_scale, a.stroke_gamma)
    xi = {c: base + k for k, c in enumerate(extra)}
    scr_idx = np.array([xi[c] for c in SCRAMBLE], np.uint8)
    av.log(f"grid    {a.cols}x{rows}, text {t.text!r}")

    # --- the clip
    feats = av.read_features(a, geo)
    n = len(feats)
    if not n:
        sys.exit("no frames decoded; check --start/--duration")
    a.white_point = av.auto_white_point(a, [f[0] for f in feats])
    an = av.Analyzer(a, rows, a.cols, len(ramp), n)
    clip = [an(*f, i) for i, f in enumerate(feats)]
    del feats
    av.log(f"clip    {n} frames analysed in {time.time() - t0:.1f}s")

    # --- target: the text
    rng_fill = np.random.default_rng(a.seed + 1)
    cov = text_coverage(t.text, t.text_font, rows, a.cols, cw, ch, t.text_width, index=t.text_font_index)
    R, C = np.mgrid[0:rows, 0:a.cols]
    lv = len(ramp) - 1
    dense = np.arange(lv - 9, lv + 1, dtype=np.uint8)     # the 10 inkiest glyphs
    t_idx = np.zeros((rows, a.cols), np.uint8)
    solid = cov >= 0.45
    soft = (cov >= 0.12) & ~solid
    t_idx[solid] = dense[rng_fill.integers(0, len(dense), int(solid.sum()))]
    t_idx[soft] = np.clip(np.round(cov[soft] * 2 * lv * 0.75), 1, lv).astype(np.uint8)
    c0, c1 = (hex_rgb(s) for s in t.colors.split(","))
    gx = smooth((C - C[solid].min()) / max(1, C[solid].max() - C[solid].min())) if solid.any() else C / a.cols
    gy = 1 + 0.12 * (0.5 - R / rows)                      # a touch brighter at the top
    t_col = (c0 * (1 - gx[..., None]) + c1 * gx[..., None]) * gy[..., None]
    t_col *= np.where(solid, 1.0, 0.45 + 0.55 * np.clip(cov * 2, 0, 1))[..., None]
    t_col = np.clip(t_col, 0, 255)
    text_cells = t_idx > 0

    # --- per-cell timing: outward from the centre, with noise
    rng = np.random.default_rng(a.seed)
    dy, dx = (R - (rows - 1) / 2) * ch, (C - (a.cols - 1) / 2) * cw
    dist = np.hypot(dx, dy)
    delay = 0.68 * dist / dist.max() + 0.32 * rng.random(dist.shape)
    delay = (delay - delay.min()) / (delay.max() - delay.min())
    fps = a.fps
    tr, ov, scr = int(round(t.transition * fps)), int(round(t.overlap * fps)), max(2, int(round(t.scramble * fps)))
    start = np.round(delay * (tr - scr)).astype(int)
    ring = rng.random(dist.shape) < 0.33                   # empty cells that flash as the wave passes
    phase = rng.integers(0, 10_000, dist.shape)            # twinkle phase per cell

    S = n - ov
    hold_f, fade_f = int(round(t.hold * fps)), int(round(t.end_fade * fps))
    total = S + tr + hold_f + fade_f
    sweep_f = int(round(1.6 * fps))

    def frame(i):
        if i < S:
            return clip[i]
        k = i - S
        fi, fc = clip[min(i, n - 1)]
        if k < tr:
            local = k - start
            scrambling = (local >= 0) & (local < scr)
            settled = local >= scr
            src_on = fi > 0
            rnd = scr_idx[(phase + (k // 2) * 7919) % len(scr_idx)]
            idx = np.where(settled, t_idx, fi)
            show_scr = scrambling & (src_on | text_cells | (ring & (local < scr // 2)))
            idx = np.where(show_scr, rnd, np.where(scrambling, 0, idx)).astype(np.uint8)
            # colours: flash toward white while scrambling, then ease into the text colour
            u = smooth(local / scr)[..., None]
            fcf = fc.astype(np.float32)
            scr_base = np.where(src_on[..., None], fcf, t_col * 0.6)
            scr_col = scr_base + (FLASH - scr_base) * (0.55 * np.sin(np.pi * u) + 0.15)
            ring_only = ~src_on & ~text_cells
            scr_col = np.where(ring_only[..., None], scr_col * 0.55, scr_col)
            v = smooth((local - scr) / (0.35 * fps))[..., None]
            set_col = FLASH + (t_col - FLASH) * v
            col = np.where(settled[..., None], set_col, np.where(scrambling[..., None], scr_col, fcf))
            return idx, np.clip(col, 0, 255).astype(np.uint8)
        # hold (+ end fade): sweep of light, occasional twinkling letter
        h = k - tr
        idx = t_idx.copy()
        col = t_col.copy()
        if h < sweep_f:
            x = smooth(h / sweep_f) * (a.cols + 24) - 12
            boost = np.exp(-((C - x - 0.35 * (R - rows / 2)) / 3.5) ** 2)[..., None] * 0.65
            col = col + (FLASH - col) * boost
        tw = text_cells & (((h + phase) % 46) < 3) & (h > sweep_f // 2)
        idx[tw] = scr_idx[(phase[tw] + h) % len(scr_idx)]
        col[tw] = col[tw] + (FLASH - col[tw]) * 0.6
        if h >= hold_f:
            col = col * (1 - smooth((h - hold_f + 1) / max(1, fade_f)))
        return idx, np.clip(col, 0, 255).astype(np.uint8)

    out = Path(a.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    enc = av.encoder(a, out)
    t1 = time.time()
    jobs = (frame(i) for i in range(total))
    with ProcessPoolExecutor(a.workers, initializer=av._init_worker, initargs=(atlas, cfg)) as ex:
        for i, buf in enumerate(ex.map(av._render_job, jobs, chunksize=2)):
            enc.stdin.write(buf)
            if i % 30 == 0 or i == total - 1:
                av.log(f"  frame {i + 1}/{total}  {(i + 1) / (time.time() - t1):.1f} fps")
    enc.stdin.close()
    if enc.wait() != 0:
        sys.exit("ffmpeg encode failed")
    av.log(f"wrote {out}  {out.stat().st_size / 1e6:.2f} MB, {total / fps:.2f}s, total {time.time() - t0:.1f}s")


if __name__ == "__main__":
    main()
