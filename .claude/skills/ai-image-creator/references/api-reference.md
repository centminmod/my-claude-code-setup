# API reference

For changing `scripts/generate-image.py`. Nothing here is needed to use the skill.

Model IDs, endpoint, limits and prices live in `MODEL_REGISTRY` in the script; `--list-models KEYWORD` prints one entry. An OpenRouter image model whose entry has `"api": "images"` uses `/v1/images`, the others chat completions. A full model ID that isn't in the registry is sent to chat completions as multimodal, which image-only models can reject.

## Endpoints

| Provider | Through Cloudflare AI Gateway (`https://gateway.ai.cloudflare.com/v1/{account}/{gateway}`) | Direct |
|---|---|---|
| OpenRouter chat | `/openrouter/v1/chat/completions` | `https://openrouter.ai/api/v1/chat/completions` |
| OpenRouter images | `/openrouter/v1/images` | `https://openrouter.ai/api/v1/images` |
| Google AI Studio | `/google-ai-studio/v1beta/models/{model}:generateContent` | `https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent` |

Direct calls authenticate with `Authorization: Bearer KEY` (OpenRouter) or `x-goog-api-key: KEY` (Google). Gateway calls use keys stored in Cloudflare:

| Header | Purpose |
|---|---|
| `cf-aig-authorization: Bearer TOKEN` | Gateway authentication |
| `cf-aig-byok-alias` | Stored provider key: `default` is OpenRouter, `aistudio` is Google |
| `cf-aig-skip-cache: true` | A repeated prompt must give a new image, not a cached one |
| `cf-aig-max-attempts: 1` | The gateway must not repeat a request that may already be billed |

## OpenRouter chat completions

```json
{"model": "google/gemini-nano-banana-3", "modalities": ["image", "text"],
 "image_config": {"aspect_ratio": "16:9", "image_size": "1K"},
 "messages": [{"role": "user", "content": [
   {"type": "text", "text": "PROMPT"},
   {"type": "image_url", "image_url": {"url": "data:image/png;base64,..."}}]}]}
```

- Image-only models (`flux2`) need `"modalities": ["image"]`.
- The image is a data URL in `choices[0].message.images[0].image_url.url`; its real type can differ from the label, so the script reads the bytes.
- Billed by tokens. A cancelled or cut-off reply can be billed.

## OpenRouter images

```json
{"model": "openai/gpt-image-2.5-flare", "prompt": "PROMPT", "aspect_ratio": "1:1",
 "quality": "high", "background": "transparent", "output_format": "png",
 "input_references": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,..."}}]}
```

- The script sends only the fields the registry's `caps` list for a model.
- The reply holds `data[0].b64_json` and `usage.cost` in USD.
- Billing is all-or-nothing: a failed or cancelled generation is not charged (OpenRouter image guide, checked 2026-12-23). The script relies on this for direct calls only.
- `GET https://openrouter.ai/api/v1/images/models` (free) returns each model's `supported_parameters`. Compare it with `caps` when you add or update a model, and refresh the copy the tests use.

## Google AI Studio

```json
{"contents": [{"parts": [{"text": "PROMPT"}, {"inline_data": {"mime_type": "image/png", "data": "..."}}]}],
 "generationConfig": {"imageConfig": {"aspectRatio": "16:9", "imageSize": "2K"}}}
```

The image is the part with `inlineData` in `candidates[0].content.parts[]`. A safety block has no candidates and gives `promptFeedback.blockReason`; a refusal has only text parts.

## Errors

| Source | Body |
|---|---|
| OpenRouter, Google | `{"error": {"message": "...", "code": 400}}` |
| Cloudflare gateway | `{"success": false, "error": [{"code": 2009, "message": "Unauthorized"}]}` |

The script tells the two apart by that shape. It tries the direct route only when nothing reached a model: no connection, any 401 through the gateway, or the gateway's own 403, 404 or 429. It never does so after a Guardrails or DLP block (codes 2016, 2017, 2029, 2030): that would bypass the policy, and after 2017 and 2030 the model has already answered and may have billed.
