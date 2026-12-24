# Analyze a video

Turns a clip into a description, usually to seed or extend a video prompt. No image or video is generated.

```bash
uv run --no-cache --no-project python "${CLAUDE_SKILL_DIR}/scripts/generate-image.py" --analyze-video -r "clip.mp4" \
  [-m video-cheap] [-p "Focus on camera movement"] [--prose] [--contact-sheet "frames.png"] [--verify]
```

- **Source:** exactly one `-r`: a local mp4, mov, webm, mkv or avi, or a public URL (YouTube works). Files over 20 MB may be slow or rejected; use a URL or a shorter clip.
- **Model:** default `gemini3.5-flash` (most accurate, hears audio). `video-cheap` has under 1/20 of its token price, for quick summaries; `video-quality` for the most careful reading. `--list-models video` lists them all. Image keywords such as `gemini` or `qwen` are not valid here. For long footage avoid the Seed and Step models (about 256K context).
- **Not combinable** with `--analyze`, `-t`, `-a`, `-s` or `--provider google`.

## Output

JSON with `structured: true` and `analysis` holding: `summary`, `setting`, `subjects[]` (`role`, `appearance`, `confidence`), `shot_timeline[]` (`timestamp`, `action`, `camera`), `camera_techniques[]`, `editing_stylization[]`, `lighting`, `color_palette[]`, `mood`, `uncertain_details[]`, `video_generation_prompt`. If `structured` is false, `analysis` is plain text: either `--prose` was passed or the model ignored the schema.

Treat `uncertain_details` as unknown; don't turn them into facts in a prompt.

## Checking against real frames (local files, needs ffmpeg)

Models can invent a detail in a single shot. Two optional checks:

- `--contact-sheet PATH` saves about 12 evenly spaced, labelled frames as one image. Open it and compare it with the description. Free.
- `--verify` makes one more model call on those frames only and adds `verification`: `claims[]` (`claim`, `verdict` of `supported`, `contradicted` or `not_visible`, `evidence`), `corrections[]`, `overall_accuracy`.

Both are skipped with a warning for URLs or when ffmpeg is missing; the analysis still runs.
