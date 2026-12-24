---
name: ai-image-creator
description: Generate, edit or analyze images with AI via OpenRouter (Gemini / Nano Banana, GPT Image, Seedream, Qwen, MAI, Grok, FLUX, Recraft, Muse, Riverflow), and describe a video as text (--analyze-video; creates no video). Use to generate an image, PNG, icon, logo, banner or transparent image, edit with a reference, keep a character consistent across images, or describe, analyze or explain an image or video ("what's in this image", "what happens in this video").
allowed-tools: Bash, Read, Write
compatibility: Requires uv (Python runner), network access and API credentials in environment variables (see references/setup-guide.md).
---

# AI Image Creator

`${CLAUDE_SKILL_DIR}` is the folder holding this file; if your tool leaves it unexpanded, use the real path.

## Pick the path

| Request | Do this |
|---|---|
| Describe, explain, compare or read text from an image | **Analyze** below; no prompt work, no output path |
| Describe a video | **Analyze** below |
| User's existing logo, unchanged, on a plain or gradient background at several standard sizes | Read `references/composite-reference.md` (offline, free) |
| Same character, product or scene across several images; storyboard, comic, first/last video frame | Read `references/consistency-presets.md`, then generate |
| Anything else, including designing a new logo or an artistic banner | **Generate** below |

## Generate

```bash
uv run --no-cache --no-project python "${CLAUDE_SKILL_DIR}/scripts/generate-image.py" -o "out.png" --preview \
  [-m KEYWORD] [-a 16:9] [-s 2K] [-r ref.png]... [-t] [--quality high] --prompt-file - <<'EOF'
PROMPT TEXT
EOF
```

Without heredocs, save the prompt inside the project and pass `--prompt-file FILE`. Without uv, use `python3`. Allow 600 s for the call.

**Two or more images: one `--batch` call, never one call each.** Only an image that others use as `-r` comes first, on its own. A batch checks every job before spending and runs 4 at once. For more than 4 images say the model and total price first, then go ahead; run more than 12 in the background.

```bash
uv run --no-cache --no-project python "${CLAUDE_SKILL_DIR}/scripts/generate-image.py" --preview --batch - <<'EOF'
{"defaults": {"model": "muse", "aspect_ratio": "16:9", "image_size": "2K", "ref": ["key.png"], "prompt_prefix": "text shared by every prompt"},
 "jobs": [{"output": "a.png", "prompt": "..."}, {"output": "b.png", "prompt": "...", "aspect_ratio": "9:16"}]}
EOF
```

Add `--dry-run` to either form to check it for free.

Success prints one JSON line (`output`, `width`, `height`, `cost_usd`, `warnings`, `preview`); a batch prints one per image, then a summary with one contact `sheet`. Settings and prompt are saved next to the image as `.prompt.md`.

- **Paths:** `-o`, `-r` and `--prompt-file` must be inside the current directory. Add `--allow-external-output` or `--allow-external-input` only for a path the user gave.
- **Format:** the `-o` extension decides (`.png`, `.jpg`, `.webp`). Converting needs ImageMagick; without it the file keeps the model's format, with a warning.
- **`-a`:** 1:1, 16:9, 9:16, 3:2, 2:3, 4:3, 3:4, 4:5, 5:4, 21:9. Some models take fewer; the error names the nearest. For another shape, crop.
- **`-s`:** 1K, 2K or 4K; most models give about 1K without it. GPT, MAI, Recraft and `flux2` take none; `qwen` models, `grok` and `seedream-5.5` stop at 2K; `gemini-lite` has 1K only. For small icons generate at 1K and resize.

**Failures** print `ok: false`, `error`, `retry_safe`, `maybe_billed`. Safe retries are already done, so never loop: fix the reported cause.
- `maybe_billed: true`: tell the user the attempt may have been charged and ask before repeating it.
- `recovered`: that image is paid for but unprocessed. Use the file instead of generating again.
- Batch: resend only the failed jobs, in a new batch.
- Credentials: `references/setup-guide.md`.

## Choose the model

Use the default unless the user names a model or a row fits. Prices are USD per image; on GPT models references cost extra.

| Need | `-m` | Price |
|---|---|---|
| Default; best with a cast of characters | `nano-banana-3` | 0.038 at 1K, 0.061 at 2K |
| Cheapest at 2K/4K, or many images; handles references and crowds | `muse` | 0.010 |
| Throwaway draft (no `-r`) | `recraft-flash` | 0.007 |
| Transparent background, or a quick cheap edit | `gpt-flare` | 0.015 |
| Precise edit | `gpt-sunburst` | 0.015 |
| Small legible text: posters, UI, infographics | `qwen` | 0.030 |
| Dense text-heavy layout | `gpt-sunburst-2.6 --quality medium` | 0.05 est. |

- `riverflow` costs 0.27 and takes almost 3 minutes. The 2.6 models cost 0.14 to 0.16 without `--quality`.
- `mai-flash` lost 2 of 10 characters in a crowded scene. GPT and MAI models add scenery unless told firmly not to; `flux3.1` puts gibberish signs in busy backgrounds.
- Other keywords: `nano-banana-2.1`, `gemini` ("nano banana 2"), `gemini-lite`, `geminipro`, `gpt5.4`, `gpt-flare-2.6`, `mai`, `grok`, `qwen-pro`, `flux2` ("flux"), `flux3.1` ("flux 3"), `seedream` (2K/4K only), `seedream-5.5`. "GPT image" alone means `gpt-sunburst`; "recraft" means `recraft-flash`.
- All limits and prices: `--list-models [KEYWORD]`. Unsupported options fail before anything is billed. `--provider google` uses a Google key, for Gemini and Nano Banana only.

## Write the prompt

If the user gave a detailed prompt, send it as is. Otherwise describe the scene in full sentences, as you would to a photographer or illustrator, not as a keyword list; two or three are enough for a simple request.

- State the background (except with `-t`) and the intended use. Skip "4k", "masterpiece" and similar.
- Text to render: the user's exact words in quotation marks, in short lines, with case and position; describe the font style, don't name a font; add "no other text".
- Never let the model invent facts, labels or numbers. Use the user's or ones you can source; otherwise ask.
- Photos: name lens, aperture and light. Icons: "recognizable at 32px, bold shapes, at most 3 colors"; iOS app icons must be 1024x1024 without transparency.
- Platform, ad, web or print sizes, or what to include for a category: read `references/prompting.md`.

## References (`-r`, repeatable)

Edit: "Using image 1, change only X to Y. Keep everything else exactly the same: identity, pose, framing, lighting, text." Repeat the keep list on every further edit, one change at a time. Match `-a` to the source; the result may have fewer pixels. Recoloring one flat area is free and exact with `magick`. For a photo of a person, always edit the original rather than an earlier result, and compare the face before you report.

Several references: "Image 1 = subject identity only; image 2 = style only; image 3 = background." For a character in a house style, always pass its sheet: text alone drifts. `flux2` and `recraft-flash` take no references, `qwen` models 3, `grok` and `mai` models 5, the rest 10 or more.

## Transparent background (`-t`)

Use `-m gpt-flare`, without `-s`. `gpt-sunburst`, the 2.6 models, `mai-flash`, `seedream-5.5` and `riverflow` also render real alpha. Other models, the default included, use a green screen that shifts yellow, green and cyan. Save as PNG or WebP. Ask for one isolated subject and don't mention a background, floor or shadow. In the preview, transparent areas are magenta.

## Analyze

If you can open the image yourself, do that and answer: it is free. Otherwise, or for a second opinion:

```bash
uv run --no-cache --no-project python "${CLAUDE_SKILL_DIR}/scripts/generate-image.py" --analyze -r "photo.png" [-r "second.png"] [-p "QUESTION"]
```

The answer is in the JSON field `analysis`. Only the Gemini and Nano Banana models and `gpt5.4` work; not combinable with `-t`, `-a` or `-s`.

Video: the same command with `--analyze-video -r "clip.mp4"` (or a public URL) and no `-m`. For focus questions, cheaper models or checking the answer against real frames, read `references/analyze-video.md`.

## Check the result

1. Read `warnings`: most mean the file is not what was asked for.
2. Look once at `preview` (or the batch `sheet`). Open the full file only to read small text, or when there is no preview.
3. Check it against the request: subject count, each quoted text exact and only once, colors and positions, and for edits that nothing else changed.
4. All good: report path, size and cost. If not: name what failed and offer one targeted edit with its price (`-r` the result; for a person the original, in a series the key image). Do not regenerate without approval. After two failed fixes suggest another model.

Resize or convert with `magick` or `sips`. `--costs` prints this project's spend. To change the script: `references/api-reference.md`, `references/model-benchmarks.md`.
