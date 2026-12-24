# Keep a character, product or scene consistent across images

The script has no seed, so consistency comes from two things used together:

1. **Anchor text:** a fixed description pasted word for word into every prompt. Never paraphrase it.
2. **One key image** passed as `-r` to every frame. Generate it first: one subject, neutral pose, plain background, or a cast sheet with everyone in it.

Model: `muse` for one subject or a long set (0.010 USD per image at any size; kept ten of ten characters in a crowd test). `nano-banana-3` when a cast must match its sheet as closely as possible (0.061 USD at 2K). Not `flux2` or `recraft-flash`, which take no references. Tell the user the model and the price of the whole set before you start.

Keep `-m`, `-a` and `-s` identical for the whole set; 2K or 4K holds identity detail better than 1K. Without a reference `nano-banana-3` falls back to its own slimmer, lighter style.

## Anchors

| Anchor | Lock | Leave out (changes per frame) |
|---|---|---|
| Character | face, hair, skin and clothing colors as hex, build, accessories | pose, expression, action, camera |
| Object | shape, material, color, branding, proportions | placement, angle, lighting state |
| Scene | location, time of day, lighting, palette | camera angle, framing, who is present |

Example: "Mira: young woman, round face, short copper hair (#B5522B), olive skin, forest-green raincoat (#2F5D3A) with brass buttons, round brass glasses, slim build. Flat storybook illustration, thick dark outlines."

If the project already has a style-preset file with character sheets, use those anchors as they are.

## Generate the set

Make the key image first and look at it, then send every frame in one batch. `prompt_prefix` holds the anchor once, so it cannot drift between prompts:

```bash
uv run --no-cache --no-project python "${CLAUDE_SKILL_DIR}/scripts/generate-image.py" -o "exports/frames/set1/key.png" \
  -m muse -a 16:9 -s 2K --preview -p "ANCHOR. Neutral standing pose, plain light-grey background."
uv run --no-cache --no-project python "${CLAUDE_SKILL_DIR}/scripts/generate-image.py" --preview --batch - <<'EOF'
{"defaults": {"model": "muse", "aspect_ratio": "16:9", "image_size": "2K", "ref": ["exports/frames/set1/key.png"], "prompt_prefix": "ANCHOR."},
 "jobs": [{"output": "exports/frames/set1/frame-01.png", "prompt": "SCENE: action, camera, expression."},
          {"output": "exports/frames/set1/frame-02.png", "prompt": "SCENE: ..."}]}
EOF
```

Use a new folder per set.

Reference the key image from every frame. Chaining frame to frame accumulates drift; if you need gradual change, go back to the key image every few frames. Regenerate a drifted frame from the key image, not from itself.

**Video first and last frame:** make the first frame from the key image and the last from the first frame, with the same anchor and the target video's ratio. Then use `ai-video-creator` with `--first-frame` and `--last-frame`. Its instructions name the models that take `--ref-image` instead (Kling 3, 3 Turbo and 2.6, Muse Video) or only the first frame.

**Comic or storyboard:** one image per panel, caption text in the prompt, then join them:

```bash
magick montage exports/frames/set1/panel-*.png -tile 3x1 -geometry +8+8 -background white exports/frames/set1/strip.png
```
