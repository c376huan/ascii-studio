# ASCII Studio

Internal tool: turn a YouTube clip into a colored ASCII-art video.

```
./studio          # opens http://127.0.0.1:8765
```

1. **Get a video**: paste a YouTube link (optionally only download part of it).
   Or paste the path of a video on this Mac (.mp4, .m4v, .mov). It is copied in, so the original is never changed or deleted.
2. **Cut the clip**: drag the start/end handles, step frames, loop, zoom.
   Keys: `Space` play, `I`/`O` start/end, `←`/`→` frame (`Shift` = 1 s), `L` loop, `Z` zoom, `P` preview.
3. **Look**: sliders for columns, color, outlines, glow, sparkles, fades, with single-frame ASCII previews.
4. **Render**: 1080p / 4K / phone cut, final or quick draft.
   By default the downloaded original is deleted after a successful render, so only the ASCII video is kept.

Needs `ffmpeg` and `yt-dlp` (`brew install ffmpeg yt-dlp`). The first run creates `.venv/` with numpy and Pillow.
The server only listens on 127.0.0.1.

Only use videos you own, that are licensed for reuse, or that you have permission to use.

## Layout

| Path | What |
|---|---|
| `studio` | launcher (sets up `.venv`, starts the server) |
| `server.py` | local web server + job runner |
| `static/` | the web page |
| `engine/yt2mp4.py` | YouTube download (yt-dlp, safe flags, https YouTube links only) |
| `engine/asciify.py` | clip handling: auto-crop, formats, poster, page install |
| `engine/ascii_video.py` | the ASCII renderer (ffmpeg + numpy + Pillow) |
| `engine/text_transition.py` | ASCII clip that scrambles into big ASCII text at the end |
| `data/` | downloads, renders, previews, caches (not in git) |
| `config.json` | optional `"website"` folder for "copy to website" / "make homepage video" |

The engine also works from the command line:

```
.venv/bin/python engine/yt2mp4.py URL --start 12 --end 20
.venv/bin/python engine/asciify.py data/downloads/clip.mp4 --start 1 --duration 6
.venv/bin/python engine/text_transition.py clip.mp4 data/renders/out.mp4 --text Welcome --cols 128
```
