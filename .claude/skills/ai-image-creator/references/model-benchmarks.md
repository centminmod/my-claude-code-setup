# Model Benchmarks — Claude Opus Robot Preset

Measured cost, time and output for each image model on one fixed prompt, so model choice can be
based on real numbers instead of list prices. Re-run with the `ai-image-test-run` skill; add each new
run as a dated section below and update the headline figures in `SKILL.md` → Choose the model.

> **Keywords changed on 2026-12-23:** `muse` now runs Muse Image 2, `mai-flash` runs MAI-Image-2.7
> Flash and `riverflow` runs Riverflow v2.7 Pro. The Run 1 rows for `muse` and `mai-flash` measured
> the previous versions. Those three and the new `flux3.1`, `seedream-5.5`, `gpt-sunburst-2.6` and
> `gpt-flare-2.6` were measured on the Run 4 scene, not on the Opus robot prompt.

## Run 1 — 2026-09-28

**Test:** the Claude Opus robot from the Claude robot family cast sheet
(`Create Images/claude-models/claude-robots-castsheet-v2.png`), described in text only by the
standard prompt `ai-image-test-run/references/opus-standard-prompt.txt`. It uses the preset's style
DNA and Opus anchor, with no reference image, so every model gets identical input (`muse` and
`recraft-flash` cannot take `-r`).

**Settings:** `-a 1:1` (`muse` has no aspect-ratio option, so it gets the model default), default
size and quality, OpenRouter via the Cloudflare AI Gateway. Cost is the `usage.cost` OpenRouter
billed. Time is end-to-end `elapsed_seconds` (request → decoded image). **One sample per model**:
times vary run to run, so treat them as rough. Total run cost: $0.375.

| Keyword | Model ID | Cost | Time | Tokens (in / out) | Native output | Fidelity to the cast-sheet Opus |
|---|---|---|---|---|---|---|
| `recraft-flash` | `recraft/recraft-v4.1-flash` | $0.007 | 5.4 s | 457 / 4175 | WebP 1024² | Least faithful: no black screen faceplate (eyes drawn on the ivory head); clean, flat, barely weathered |
| `muse` | `meta/muse-image` | $0.010 | 18.2 s | 457 / 1686 | WebP 1600² | Very close; laurel drawn as a circlet; weathered matte finish and thick outlines match the sheet's style |
| `gpt-flare` | `openai/gpt-image-2.5-flare` | $0.015 | 18.6 s | 431 / 439 | PNG 1024² | Faithful, broad heavy build; detailed plaza (banners, fountain) despite "gently out of focus" |
| `gpt-sunburst` | `openai/gpt-image-2.5-sunburst` | $0.015 | 25.8 s | 431 / 439 | PNG 1024² | Most convincing heavy-mecha Opus; busiest background (statue, fountain, banners) |
| `mai-flash` | `microsoft/mai-image-2.6-flash` | $0.020 | 14.8 s | 424 / 1024 | PNG 1024² | Faithful; slightly more ornate armour; sharp, detailed background |
| `qwen` | `qwen/qwen-image-3` | $0.030 | 63.0 s | 457 / 4175 | PNG 1024² | Faithful with a restrained warm background; slow |
| `gemini-lite` | `google/gemini-3.1-flash-lite-image` | $0.034 | 5.1 s | 423 / 1120 | JPEG 1024² | Faithful, but small in frame and drew a picture-frame border |
| `seedream` | `bytedance-seed/seedream-5-0-lite` | $0.035 | 39.9 s | 457 / 16384 | JPEG 2048² | Slimmer and lighter than a heavy mecha; drew a picture-frame border; 2K by default |
| `qwen-pro` | `qwen/qwen-image-3-pro` | $0.040 | 56.6 s | 457 / 4175 | PNG 1024² | Very faithful; no visible gain over `qwen` on this prompt |
| `mai` | `microsoft/mai-image-2.6` | $0.041 | 24.6 s | 424 / 1024 | PNG 1024² | Faithful; heavier armour (hexagonal knee guards); rich scenic background |
| `grok` | `x-ai/grok-imagine-image-2.0` | $0.060 | 66.0 s | 457 / 4175 | JPEG 1024² | Faithful; moodier, darker shading; billed above its $0.04 list price; slowest |
| `gemini` (baseline) | `google/gemini-3.1-flash-image` | $0.067 | 12.4 s | 423 / 1120 | PNG 1024² | Closest match overall, with a home advantage: Gemini drew the original cast sheet |

**Every model** spelled the chest plaque `CLAUDE OPUS` correctly and produced the laurel wreath,
purple starry cape, sun medallion, star pauldrons, belt, gold knee guards and cyan crescent eyes.

### Takeaways

- **Best value:** `muse` ($0.010) and `gpt-flare` / `gpt-sunburst` ($0.015) come near baseline
  fidelity at 15–25% of `gemini`'s cost.
- **Fastest:** `gemini-lite` (5.1 s) and `recraft-flash` (5.4 s). **Slowest:** `grok`, `qwen`,
  `qwen-pro` (~1 minute each).
- **List price vs billed:** `grok` billed $0.06 against a $0.04 list price. MAI and GPT Image 2.5
  are token-billed and came in far below a flat-rate reading of their per-token prices.
- **Background restraint:** GPT Image 2.5 and both MAI models add detailed scenery even when asked
  for a soft, out-of-focus background. Say so more strongly if the background must stay plain.
- **Native formats:** `gemini-lite`, `grok` and `seedream` return JPEG; `muse` and
  `recraft-flash` return WebP. `generate-image.py` now converts to the `-o` extension (ImageMagick).

### Known quirk of the standard prompt

"centered in a square frame" made `gemini-lite` and `seedream` draw a literal picture frame. The
wording is kept verbatim so later runs stay comparable with this one; if the prompt is ever changed,
start a new benchmark series instead of mixing results.

**Artifacts:** `Create Images/ai-image-creator-test-images/` — `opus-<keyword>.png` per model, its
`.prompt.md`, `standardized-prompt.txt`, `00-reference-opus-from-castsheet.png` and the labelled
comparison sheet `opus-model-comparison.png`.

## Run 2 — 2026-10-07

**Test:** Nano Banana 2.1 (released on OpenRouter 2026-10-06) against the `gemini` baseline, with the
same standard prompt and settings as Run 1 (`-a 1:1`, default size, CF gateway). One sample per
model. Total run cost: $0.105.

| Keyword | Model ID | Cost | Time | Tokens (in / out) | Native output | Fidelity to the cast-sheet Opus |
|---|---|---|---|---|---|---|
| `nano-banana-2.1` | `google/gemini-nano-banana-2.1` | $0.038 | 11.9 s | 424 / 1585 | non-PNG (converted) 1024² | Passes every check; one-line plaque, stockier chibi build, hand-on-hip pose, cape hides the left pauldron |
| `gemini` (baseline) | `google/gemini-3.1-flash-image` | $0.067 | 10.9 s | 423 / 1120 | PNG 1024² | Still the closest match: two-line plaque and upright, symmetric stance like the sheet |

### Takeaways

- **Cost:** `nano-banana-2.1` is 44% cheaper than `gemini` at 1K. OpenRouter lists its image-output
  tokens at $30/M, half of `gemini`'s $60/M. The 1120 image tokens come to about $0.034. The
  other ~465 output tokens are text/thinking billed at $7.50/M (~$0.003); `gemini` emits none.
- **Speed:** same as `gemini` within one-sample noise (11.9 s vs 10.9 s; `gemini` took 12.4 s in Run 1).
- **Fidelity:** both pass every check. `gemini` stays marginally closer to the sheet's layout,
  probably helped by having drawn the original cast sheet.
- **Native format:** the saved PNG carries ImageMagick's conversion chunks, so the API returned a
  non-PNG format. `results.json` does not record which one.
- **Not measured:** 2K/4K cost, `-r` editing quality, `--analyze`.

**Artifacts:** `Create Images/ai-image-creator-test-images/20261007_084553/` (`results.json`,
`opus-model-comparison.png`).

## Run 3 — 2026-12-09

**Test:** Nano Banana 3 (released on OpenRouter 2026-12-08) against `nano-banana-2.1` and the
`gemini` baseline, with the same standard prompt and settings as Run 1 (`-a 1:1`, default size, CF
gateway). One sample per model. Total run cost: $0.144.

| Keyword | Model ID | Cost | Time | Tokens (in / out) | Native output | Fidelity to the cast-sheet Opus |
|---|---|---|---|---|---|---|
| `nano-banana-3` | `google/gemini-nano-banana-3` | $0.038 | 12.5 s | 423 / 1640 | JPEG (converted) 1024² | Plaque, face, laurel, cape, clasp pass; **build and style drift**: slim, light chibi frame instead of the heavy broad mecha, thin soft linework (5% dark-ink pixels vs ~13% for the others), smaller in frame |
| follow-up: `nano-banana-3` + `-r` | `google/gemini-nano-banana-3` | $0.040 | 18.7 s | 1543 / 1680 | JPEG (converted) 1024² | Same prompt plus `-r 00-reference-opus.png`: near-copy of the cast-sheet Opus, passes every check; dark ink back to 13% |
| `nano-banana-2.1` | `google/gemini-nano-banana-2.1` | $0.038 | 9.0 s | 424 / 1610 | non-PNG (converted) 1024² | Passes every check; two-line plaque, heavy stance |
| `gemini` (baseline) | `google/gemini-3.1-flash-image` | $0.067 | 10.8 s | 423 / 1120 | PNG 1024² | Passes every check; closest to the sheet's heavy, symmetric Opus |

### Lineup test — Claude and Codex robot families (same day)

A second, harder test, run before Nano Banana 3 was registered (raw model ID): each family's full
five-robot lineup, `-a 16:9 -s 2K` (`gemini-lite` 1K only), the family cast sheet as `-r`, and the
preset's reference-locked EDIT prompt with verbatim anchors. Total cost: $0.795.

| Keyword | Claude family | Codex family | Fidelity |
|---|---|---|---|
| `gemini-lite` (1K) | $0.034 · 13.0 s | $0.034 · 12.4 s | Good; 1K only |
| `nano-banana-2.1` | $0.060 · 26.3 s | $0.057 · 24.3 s | Added extra background robots and people to the Claude plaza |
| `nano-banana-3` | $0.062 · 30.5 s | $0.061 · 28.4 s | Best: right order, every plaque spelled right, no extras, livelier poses |
| `gemini` | $0.102 · 22.4 s | $0.102 · 23.5 s | Claude lineup out of order (Haiku first, Opus in the middle) |
| `geminipro` | $0.142 · 32.5 s | $0.141 · 32.2 s | Faithful; more than twice the cost |

### Takeaways

- **Cost:** `nano-banana-3` has `nano-banana-2.1`'s list price ($1.50/M in, $7.50/M text out,
  $30/M image out). Billed cost matches at 1K ($0.038) and is ~5% higher at 2K ($0.061 vs $0.058)
  because it writes more text/thinking tokens (~1000 vs ~790 at 2K). It is 40% cheaper than `gemini`
  at 2K.
- **Speed:** 3–4 s slower than `nano-banana-2.1` at both sizes (12.5 s vs 9.0 s at 1K; ~29 s vs
  ~25 s at 2K).
- **Fidelity:** split, and the reference explains why. The prompt itself does not change, but
  `nano-banana-2.1` and `gemini` draw an almost identical robot in the house style that `gemini`
  used for the original cast sheet. `nano-banana-3` has a different default style. Text-only, it
  resolves the prompt's "chibi … short limbs" vs "heavy-duty mecha … thick limbs" tension toward
  chibi, with lighter linework. Given the cast-sheet crop as `-r` (same prompt, +$0.002, +6 s), it
  reproduced the sheet's Opus almost exactly. With a cast sheet on multi-character scenes, it was
  the most reliable Nano Banana. For character work, pass the cast sheet.
- **Default:** made the default on 2026-12-09 on the strength of the reference-locked lineup results
  at the same price. `nano-banana-2.1` stays selectable.
- **Native format:** JPEG, converted to PNG (the follow-up run logged `Converted JPEG -> PNG`).
- **Not measured:** 4K cost, `--analyze`, `--provider google` generation (native ID
  `gemini-nano-banana-3` confirmed in AI Studio's model list).

**Artifacts:** `Create Images/ai-image-creator-test-images/20261209_211133/` (Opus run, plus
`opus-nano-banana-3-ref.png` from the follow-up) and
`20261209_204300-nano-banana-families/` (lineup test: `results.json`, two comparison JPGs).

## Run 4 — 2026-12-23 — ten-robot scene

**Test:** the Claude and OpenAI robot families together, five robots each, in an e-sports arena. The
prompt is `Create Images/faceoff-5v5/00-shared-cast.prompt.md` verbatim plus one scene paragraph, with
both family cast sheets as `-r` (2048px JPEGs, ~1 MB in total).

**Settings:** `-a 16:9`, `-s 2K` on models that take a size (`mai-flash` and the GPT models don't),
default quality, CF gateway, one at a time. One sample per model. Total run cost: $0.745.

| Keyword | Cost | Time | Tokens (in / out) | Native output | Robots | Notes |
|---|---|---|---|---|---|---|
| `muse` | $0.010 | 21.3 s | 1858 / 11028 | WebP 2048×1152 | 10/10 | Every nameplate right; drew the VS badge twice |
| `mai-flash` | $0.022 | 24.2 s | 5377 / 1023 | PNG 1365×768 | **8/10** | Sol missing, Fable and Mythos merged into one; most Claude nameplates, Sol Daybreak's and Luna's garbled |
| `seedream-5.5` | $0.036 | 43.0 s | 1858 / 9216 | PNG 2048×1152 | 10/10 | Every nameplate right; muted colours; added OpenAI logos |
| `flux3.1` | $0.045 | 18.1 s | 1858 / 4175 | JPEG 2666×1500 | 10/10 | Every nameplate right; gibberish on the scoreboard and banners despite "no other lettering"; Astra oversized, behind Terra and Luna |
| `nano-banana-3` | $0.065 | 15.1 s | 4084 / 2847 | JPEG 2720×1530 | 10/10 | Every nameplate right; one VS badge, no readable stray lettering; Fable holds a book, his satchel is mostly hidden |
| `gpt-flare-2.6` | $0.140 | 19.0 s | 4825 / 3558 | PNG 1536×864 | 10/10 | Every nameplate right; closest to the requested heights; added OpenAI logos and a robot audience |
| `gpt-sunburst-2.6` | $0.162 | 85.6 s | 4825 / 4312 | PNG 1536×864 | 10/10 | Every nameplate right; liveliest poses; added OpenAI logos |
| `riverflow` | $0.265 | 164.1 s | 1858 / 4175 | WebP 2560×1440 | 10/10 | Every nameplate right; clean VS badge; Astra oversized; an OpenAI logo on the Claude side too |

Heights were judged by eye.

### Takeaways

- **Best value:** `muse` kept all ten robots and nameplates at 15% of `nano-banana-3`'s cost.
- **Default holds:** `nano-banana-3` was the fastest and followed the text rules most closely.
- **GPT Image 2.6 `auto` quality is expensive.** It spent 3,558–4,312 output tokens at 1536×864, against
  OpenAI's 1,132 for a medium image of about that size. Set `--quality` to control the cost.
- **`riverflow` billed $0.265 against a $0.15 list price** at 2K. OpenRouter says its price varies per job.
- **`seedream-5.5` bills by pixels.** $0.036 is the $0.02 tier plus two $0.008 references, so 2K at 16:9
  (2.36 MP) gets the lower price. A square 2K image (4.2 MP) should cost $0.035 before references.
- **References add up on token-billed models:** about $0.012 of `mai-flash`'s $0.022 and $0.033 of the
  GPT models' cost was input.
- **Not measured:** native `-t`, 4K, and explicit `--quality` tiers on the new models.

**Artifacts:** `Create Images/ai-image-creator-test-images/20261223_104514-claude-gpt-families/`
(`claude-gpt-families-comparison.jpg`, one PNG per model, `prompt.txt`, `refs/`, `results.json`).
