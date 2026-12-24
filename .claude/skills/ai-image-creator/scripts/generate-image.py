#!/usr/bin/env python3
"""Generate, edit and analyze images through OpenRouter or Google AI Studio.

Routes through Cloudflare AI Gateway BYOK when configured, with a fallback to
the direct API. Uses only the Python standard library; ImageMagick and ffmpeg
are optional and only needed for format conversion, previews and green screens.

Every run prints JSON on stdout and progress on stderr. See --help, and
--list-models for the models and their limits.
"""

from __future__ import annotations

import argparse
import atexit
import base64
import difflib
import http.client
import itertools
import json
import logging
import math
import os
import re
import shutil
import signal
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
import zlib
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterator, NamedTuple, NoReturn, Sequence

try:
    import fcntl
except ImportError:  # Windows: costs.json is then written without a lock
    fcntl = None  # type: ignore[assignment]

# A reference or analysis image ready to send: (MIME type, base64 text)
EncodedImage = tuple[str, str]

# Default models per provider
DEFAULT_MODELS = {
    "openrouter": "google/gemini-nano-banana-3",
    "google": "gemini-nano-banana-3",
}

# Aspect ratios each family takes, from GET /api/v1/images/models (2026-12-23).
_GEMINI_RATIOS = "1:1 16:9 9:16 3:2 2:3 4:3 3:4 4:5 5:4 21:9 1:4 4:1 1:8 8:1".split()
_GPT_RATIOS = "1:1 16:9 9:16 3:2 2:3 4:3 3:4 4:5 5:4 21:9 2:1 1:2 3:1 1:3 auto".split()
_MAI_RATIOS = "1:1 16:9 9:16 3:2 2:3 4:3 3:4 auto".split()
_QWEN_RATIOS = "1:1 16:9 9:16 3:2 2:3 4:3 3:4 4:5 5:4 2:1 1:2 4:1 1:4".split()
_SEEDREAM_RATIOS = "1:1 16:9 9:16 3:2 2:3 4:3 3:4 4:5 5:4 21:9 9:21 2:1 1:2 20:9 9:20 19.5:9 9:19.5 auto".split()
_GPT_QUALITY = ["auto", "low", "medium", "high", "xhigh", "max"]
_ALPHA = ["auto", "transparent", "opaque"]

# Model registry — maps keyword shortcuts to model metadata.
# Entries without "api" use the OpenRouter /v1/chat/completions endpoint:
# image-only models use modalities: ["image"], multimodal use ["image", "text"].
# Entries with "api": "images" use the dedicated OpenRouter /v1/images endpoint.
# "caps" mirrors the model's supported_parameters from GET /api/v1/images/models
# (value lists, or the max for input_references) and gates -a/-s/--quality/-t/-r
# before anything is sent; a chat entry lists only what is known to apply there.
# "max_ref_bytes" (all references of a request) and "min_ref_side" (pixels) are
# limits the endpoint list does not publish.
# Descriptions are "<name> — <use>; <price>": --list-models prints them and the
# ai-image-test-run benchmark reads the name. Prices are real OpenRouter bills
# (references/model-benchmarks.md) unless marked "est.".
MODEL_REGISTRY: dict[str, dict[str, Any]] = {
    "nano-banana-3": {
        "id": "google/gemini-nano-banana-3",
        "modalities": ["image", "text"],
        "caps": {"aspect_ratio": _GEMINI_RATIOS, "resolution": ["1K", "2K", "4K"], "input_references": 14},
        "description": "Google Nano Banana 3 — default, best with a cast of characters; $0.038 at 1K, $0.061 at 2K",
    },
    "nano-banana-2.1": {
        "id": "google/gemini-nano-banana-2.1",
        "modalities": ["image", "text"],
        "caps": {"aspect_ratio": _GEMINI_RATIOS, "resolution": ["1K", "2K", "4K"], "input_references": 14},
        "description": "Google Nano Banana 2.1 — previous default; $0.038 at 1K, $0.058 at 2K",
    },
    "gemini": {
        "id": "google/gemini-3.1-flash-image",
        "modalities": ["image", "text"],
        "caps": {"aspect_ratio": _GEMINI_RATIOS, "resolution": ["1K", "2K", "4K"], "input_references": 14},
        "description": "Google Gemini 3.1 Flash — older default (Nano Banana 2); $0.067 at 1K, $0.102 at 2K",
    },
    "gemini-lite": {
        "id": "google/gemini-3.1-flash-lite-image",
        "modalities": ["image", "text"],
        "caps": {"aspect_ratio": _GEMINI_RATIOS, "resolution": ["1K"], "input_references": 14},
        "description": "Google Gemini 3.1 Flash Lite — fast drafts, ~5s; $0.034",
    },
    "geminipro": {
        "id": "google/gemini-3-pro-image",
        "modalities": ["image", "text"],
        "caps": {"aspect_ratio": _GEMINI_RATIOS[:10], "resolution": ["1K", "2K", "4K"], "input_references": 14},
        "description": "Google Gemini 3 Pro — highest Gemini tier; $0.142 at 2K",
    },
    "gpt5.4": {
        "id": "openai/gpt-5.4-image-2",
        "modalities": ["image", "text"],
        "caps": {"aspect_ratio": "1:1 3:2 2:3 4:3 3:4 16:9 9:16 21:9 4:5 5:4 auto".split(), "resolution": [], "input_references": 16},
        "description": "OpenAI GPT-5.4 Image 2 — multimodal, 272K context; token-billed, not measured",
    },
    "muse": {
        "id": "meta/muse-image-2",
        "modalities": ["image"],
        "api": "images",
        "caps": {
            "aspect_ratio": "1:1 16:9 9:16 3:2 2:3 4:3 3:4 4:5 5:4 21:9 9:21 2:1 1:2 3:1 1:3 4:1 1:4 5:2 7:5 5:7 "
                            "2.35:1 20:9 9:20 19.5:9 9:19.5".split(),
            "resolution": ["512", "768", "1K", "1.5K", "2K", "2.5K", "3.5K", "4K"],
            "input_references": 10,
        },
        "description": "Meta Muse Image 2 — cheapest above 1K, keeps characters across a series; $0.010 at any size",
    },
    "recraft-flash": {
        "id": "recraft/recraft-v4.1-flash",
        "modalities": ["image"],
        "api": "images",
        "caps": {"aspect_ratio": "1:1 16:9 9:16 3:2 2:3 4:3 3:4 4:5 5:4 2:1 1:2 auto".split()},
        "description": "Recraft V4.1 Flash — throwaway drafts, ~5s; $0.007",
    },
    "gpt-flare": {
        "id": "openai/gpt-image-2.5-flare",
        "modalities": ["image"],
        "api": "images",
        "caps": {"aspect_ratio": _GPT_RATIOS, "quality": _GPT_QUALITY, "background": _ALPHA, "input_references": 16,
                 "output_format": ["png", "jpeg", "webp"]},
        "description": "OpenAI GPT Image 2.5 Flare — transparency and quick cheap edits; ~$0.015",
    },
    "gpt-sunburst": {
        "id": "openai/gpt-image-2.5-sunburst",
        "modalities": ["image"],
        "api": "images",
        "caps": {"aspect_ratio": _GPT_RATIOS, "quality": _GPT_QUALITY, "background": _ALPHA, "input_references": 16,
                 "output_format": ["png", "jpeg", "webp"]},
        "description": "OpenAI GPT Image 2.5 Sunburst — precise edits; ~$0.015",
    },
    "gpt-flare-2.6": {
        "id": "openai/gpt-image-2.6-flare",
        "modalities": ["image"],
        "api": "images",
        "caps": {
            "aspect_ratio": _GPT_RATIOS, "quality": _GPT_QUALITY, "background": _ALPHA, "input_references": 16,
            "output_format": ["png", "jpeg", "webp", "gif"],
        },
        "description": "OpenAI GPT Image 2.6 Flare — speed tier; ~$0.140 with 2 refs, est. $0.046 at --quality medium",
    },
    "gpt-sunburst-2.6": {
        "id": "openai/gpt-image-2.6-sunburst",
        "modalities": ["image"],
        "api": "images",
        "caps": {
            "aspect_ratio": _GPT_RATIOS, "quality": _GPT_QUALITY, "background": _ALPHA, "input_references": 16,
            "output_format": ["png", "jpeg", "webp", "gif"],
        },
        "description": "OpenAI GPT Image 2.6 Sunburst — dense, text-heavy layouts; ~$0.162 with 2 refs, est. $0.046 at --quality medium",
    },
    "qwen": {
        "id": "qwen/qwen-image-3",
        "modalities": ["image"],
        "api": "images",
        "caps": {"aspect_ratio": _QWEN_RATIOS, "resolution": ["1K", "2K"], "input_references": 3},
        "description": "Qwen Image 3 — small legible text: posters, UI, infographics; $0.030",
    },
    "qwen-pro": {
        "id": "qwen/qwen-image-3-pro",
        "modalities": ["image"],
        "api": "images",
        "caps": {"aspect_ratio": _QWEN_RATIOS, "resolution": ["1K", "2K"], "input_references": 3},
        "description": "Qwen Image 3 Pro — qwen with more world knowledge; $0.040 at 1K, list $0.075 at 2K",
    },
    "flux3.1": {
        "id": "black-forest-labs/flux-3-1-image",
        "modalities": ["image"],
        "api": "images",
        "caps": {
            "aspect_ratio": "1:1 16:9 9:16 3:2 2:3 4:3 3:4 4:5 5:4 21:9 9:21 2:1 1:2 7:5 5:7 auto".split(),
            "resolution": ["1K", "1.5K", "2K", "2.5K", "3.5K", "4K"],
            "quality": ["low", "high"],
            "input_references": 10,
        },
        "min_ref_side": 256,
        "description": "Black Forest Labs FLUX 3.1 Image — typography, fine detail; list $0.023 at 1K, $0.045 at 2K, list $0.21 at 4K",
    },
    "flux2": {
        "id": "black-forest-labs/flux.2-max",
        "modalities": ["image"],
        "caps": {"aspect_ratio": "1:1 4:3 3:4 3:2 2:3 16:9 9:16 21:9 auto".split(), "resolution": []},
        "description": "Black Forest Labs FLUX.2 Max — illustration, clean lines; list $0.07 per megapixel",
    },
    "seedream-5.5": {
        "id": "bytedance-seed/seedream-5-5",
        "modalities": ["image"],
        "api": "images",
        "caps": {
            "aspect_ratio": _SEEDREAM_RATIOS, "resolution": ["1K", "1.5K", "2K"], "background": _ALPHA,
            "input_references": 10, "output_format": ["png", "jpeg"],
        },
        "description": "ByteDance Seedream 5.5 — soft, muted look; ~$0.036 at 2K with 2 refs",
    },
    "seedream": {
        "id": "bytedance-seed/seedream-5-0-lite",
        "modalities": ["image"],
        "api": "images",
        "caps": {"aspect_ratio": _SEEDREAM_RATIOS, "resolution": ["2K", "4K"], "input_references": 14},
        "description": "ByteDance Seedream 5.0 Lite — web-connected knowledge; $0.035",
    },
    "mai-flash": {
        "id": "microsoft/mai-image-2.7-flash",
        "modalities": ["image"],
        "api": "images",
        "caps": {"aspect_ratio": _MAI_RATIOS, "background": ["opaque", "transparent"], "input_references": 5},
        "description": "Microsoft MAI-Image-2.7 Flash — compositing, loses characters in crowds; ~$0.022 with 2 refs",
    },
    "mai": {
        "id": "microsoft/mai-image-2.6",
        "modalities": ["image"],
        "api": "images",
        "caps": {"aspect_ratio": _MAI_RATIOS, "input_references": 5},
        "description": "Microsoft MAI-Image-2.6 — compositing people, products and styles; ~$0.041",
    },
    "grok": {
        "id": "x-ai/grok-imagine-image-2.0",
        "modalities": ["image"],
        "api": "images",
        "caps": {
            "aspect_ratio": "1:1 16:9 9:16 3:2 2:3 4:3 3:4 21:9 2:1 1:2 5:2 20:9 9:20 19.5:9 9:19.5 auto".split(),
            "resolution": ["1K", "2K"],
            "quality": ["auto", "low", "medium"],
            "input_references": 5,
        },
        "description": "xAI Grok Imagine Image 2.0 — moodier shading, ~66s; $0.060, +$0.01 per ref",
    },
    "riverflow": {
        "id": "sourceful/riverflow-v2.7-pro",
        "modalities": ["image"],
        "api": "images",
        "caps": {
            "aspect_ratio": "1:1 16:9 9:16 3:2 2:3 4:3 3:4 4:5 5:4 21:9 auto".split(),
            "resolution": ["1K", "2K", "4K"], "background": _ALPHA, "input_references": 10,
            "output_format": ["png", "jpeg", "webp"],
        },
        # Requests over 4.5 MB are rejected, and base64 adds a third.
        "max_ref_bytes": 3_200_000,
        "description": "Sourceful Riverflow v2.7 Pro — artistic, plans first, ~164s; ~$0.265 at 2K with 2 refs",
    },
}

# Video-analysis model registry — OpenRouter LLMs that accept `video` input.
# Unlike the image models above, these OUTPUT text only: they describe a video
# (scene, action, camera, mood) so the description can seed prompts to generate
# or extend videos. Sent via the chat/completions `video_url` content part.
# Pricing is USD per 1M tokens (input/output), captured live from the OpenRouter
# models API; entries are ordered cheapest-first (by input price).
VIDEO_MODEL_REGISTRY: dict[str, dict[str, Any]] = {
    "qwen3.5-flash":      {"id": "qwen/qwen3.5-flash-02-23",      "in": 0.065,  "out": 0.26,  "ctx": "1M",   "description": "Qwen3.5 Flash — rock-bottom cost"},
    "seed-2.0-mini":      {"id": "bytedance-seed/seed-2.0-mini",  "in": 0.10,   "out": 0.40,  "ctx": "262K", "description": "ByteDance Seed 2.0 Mini"},
    "qwen3.6-35b":        {"id": "qwen/qwen3.6-35b-a3b",          "in": 0.14,   "out": 1.00,  "ctx": "262K", "description": "Qwen3.6 35B-A3B (MoE)"},
    "qwen3.6-flash":      {"id": "qwen/qwen3.6-flash",            "in": 0.1875, "out": 1.125, "ctx": "1M",   "description": "Qwen3.6 Flash"},
    "step-3.7-flash":     {"id": "stepfun/step-3.7-flash",        "in": 0.20,   "out": 1.15,  "ctx": "256K", "description": "StepFun Step 3.7 Flash"},
    "gemini3-flash-lite": {"id": "google/gemini-3.1-flash-lite",  "in": 0.25,   "out": 1.50,  "ctx": "1M",   "description": "Google Gemini 3.1 Flash Lite (+audio input)"},
    "seed-2.0-lite":      {"id": "bytedance-seed/seed-2.0-lite",  "in": 0.25,   "out": 2.00,  "ctx": "262K", "description": "ByteDance Seed 2.0 Lite"},
    "qwen3.5-plus":       {"id": "qwen/qwen3.5-plus-02-15",       "in": 0.26,   "out": 1.56,  "ctx": "1M",   "description": "Qwen3.5 Plus"},
    "minimax-m3":         {"id": "minimax/minimax-m3",            "in": 0.30,   "out": 1.20,  "ctx": "1M",   "description": "MiniMax M3"},
    "qwen3.6-plus":       {"id": "qwen/qwen3.6-plus",             "in": 0.325,  "out": 1.95,  "ctx": "1M",   "description": "Qwen3.6 Plus"},
    "gemini3.5-flash":    {"id": "google/gemini-3.5-flash",       "in": 1.50,   "out": 9.00,  "ctx": "1M",   "description": "Google Gemini 3.5 Flash — DEFAULT, best accuracy/speed (+audio input)"},
    "gemini3-pro":        {"id": "google/gemini-3.1-pro-preview", "in": 2.00,   "out": 12.0,  "ctx": "1M",   "description": "Google Gemini 3.1 Pro — highest quality / quality preset (+audio input)"},
}

# Friendly preset aliases for the three recommended tiers.
VIDEO_MODEL_PRESETS = {
    "video-default": "gemini3.5-flash", # default — best accuracy/speed balance
    "video-cheap":   "qwen3.5-flash",   # rock-bottom cost
    "video-quality": "gemini3-pro",     # highest accuracy (Gemini 3.1 Pro)
}

# Default video-analysis model keyword (used when --analyze-video is given with no -m).
DEFAULT_VIDEO_MODEL = "gemini3.5-flash"

# MIME types for local video files sent as base64 data URLs.
VIDEO_MIME_MAP = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
    ".avi": "video/x-msvideo",
}

# Structured-output JSON Schema for --analyze-video (the default mode). All
# registered video models report `structured_outputs: true` on OpenRouter, so
# strict json_schema is the default; --prose opts out to free-form text.
# Strict mode requires every property in `required` and additionalProperties:false
# at every object level. The `uncertain_details` + `editing_stylization` fields
# directly counter the two observed failure modes (confabulation; missed
# freeze-frame / black-and-white stylization).
VIDEO_JSON_SCHEMA: dict[str, Any] = {
    "name": "video_analysis",
    "strict": True,
    "schema": {
        "type": "object",
        "properties": {
            "summary": {"type": "string", "description": "2-3 sentence overview of the clip"},
            "setting": {"type": "string", "description": "Location, environment, and notable scene details"},
            "subjects": {
                "type": "array",
                "description": "Each distinct character/subject visible",
                "items": {
                    "type": "object",
                    "properties": {
                        "role": {"type": "string", "description": "e.g. protagonist, antagonist, bystander"},
                        "appearance": {"type": "string", "description": "Visible appearance, clothing, distinguishing features"},
                        "confidence": {"type": "string", "enum": ["high", "medium", "low"], "description": "How clearly the appearance details could be determined"},
                    },
                    "required": ["role", "appearance", "confidence"],
                    "additionalProperties": False,
                },
            },
            "shot_timeline": {
                "type": "array",
                "description": "Shot-by-shot beats in order",
                "items": {
                    "type": "object",
                    "properties": {
                        "timestamp": {"type": "string", "description": "Approx time or shot index, e.g. '0:03' or 'shot 2'"},
                        "action": {"type": "string", "description": "What happens in this beat"},
                        "camera": {"type": "string", "description": "Camera framing/movement for this beat"},
                    },
                    "required": ["timestamp", "action", "camera"],
                    "additionalProperties": False,
                },
            },
            "camera_techniques": {"type": "array", "items": {"type": "string"}, "description": "e.g. close-up, low-angle, handheld, tracking"},
            "editing_stylization": {"type": "array", "items": {"type": "string"}, "description": "Cuts, slow-motion, freeze-frames, black-and-white/monochrome shifts, color-grade changes, speed ramps"},
            "lighting": {"type": "string"},
            "color_palette": {"type": "array", "items": {"type": "string"}},
            "mood": {"type": "string"},
            "uncertain_details": {"type": "array", "items": {"type": "string"}, "description": "Anything ambiguous or not clearly visible — list it here instead of guessing"},
            "video_generation_prompt": {"type": "string", "description": "A distilled, ready-to-use prompt for generating or extending a similar video"},
        },
        "required": [
            "summary", "setting", "subjects", "shot_timeline", "camera_techniques",
            "editing_stylization", "lighting", "color_palette", "mood",
            "uncertain_details", "video_generation_prompt",
        ],
        "additionalProperties": False,
    },
}

# Default instruction prompts for --analyze-video. The JSON variant accompanies
# the enforced schema; the prose variant is used with --prose.
DEFAULT_VIDEO_PROMPT_JSON = (
    "Analyze this video and return a structured JSON description for use in video "
    "generation. Ground every field in what is visibly present. Put anything "
    "ambiguous or not clearly visible (e.g. a subject's gender or eye color) into "
    "`uncertain_details` rather than guessing. In `editing_stylization`, note cuts, "
    "slow-motion, freeze-frames, any black-and-white/monochrome or color-grade "
    "shifts, and speed ramps. Provide a timestamped `shot_timeline` and a distilled "
    "`video_generation_prompt`."
)
DEFAULT_VIDEO_PROMPT_PROSE = (
    "Describe this video in detail for use as a video-generation prompt. Cover: the "
    "scene and setting; each subject and their appearance and actions; camera "
    "movement and framing; lighting and color palette; mood; and a timestamped "
    "shot-by-shot account of how the shot evolves.\n\n"
    "Ground every claim in what is visibly present. If a detail (such as a subject's "
    "gender, eye color, or an object) is ambiguous or not clearly visible, say so "
    "plainly — do NOT invent specifics. Explicitly call out editing and stylization: "
    "cuts, slow-motion, freeze-frames, black-and-white / monochrome shifts, "
    "color-grade changes, and speed ramps. End with a concise, ready-to-use "
    "generation prompt."
)
# Appended to a user-supplied prompt in JSON mode so the anti-confabulation +
# stylization guidance still applies even when -p / --prompt-file overrides the default.
VIDEO_JSON_DIRECTIVE = (
    "\n\nReturn ONLY a JSON object matching the provided schema. Ground every field "
    "in what is visibly present; put anything ambiguous in `uncertain_details` "
    "rather than guessing; in `editing_stylization` note cuts, slow-motion, "
    "freeze-frames, and any black-and-white/monochrome or color-grade shifts."
)

# Structured-output schema for the --verify pass. The model classifies each
# substantive claim from pass 1 against the extracted still frames — it does NOT
# re-describe the video (which would just re-confabulate from the same pixels).
# `not_visible` is a first-class verdict so an undiscernible detail stays
# undiscernible rather than being "resolved" into a guess.
VERIFY_JSON_SCHEMA: dict[str, Any] = {
    "name": "video_verification",
    "strict": True,
    "schema": {
        "type": "object",
        "properties": {
            "claims": {
                "type": "array",
                "description": "Each substantive visual claim from the prior analysis, checked against the frames",
                "items": {
                    "type": "object",
                    "properties": {
                        "claim": {"type": "string", "description": "The specific claim from the prior analysis"},
                        "verdict": {"type": "string", "enum": ["supported", "contradicted", "not_visible"]},
                        "evidence": {"type": "string", "description": "Which frame(s) and what is visible that supports/contradicts it, or why it cannot be determined from the frames"},
                    },
                    "required": ["claim", "verdict", "evidence"],
                    "additionalProperties": False,
                },
            },
            "corrections": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Concrete corrections where the frames contradict the prior analysis",
            },
            "overall_accuracy": {"type": "string", "enum": ["high", "medium", "low"]},
        },
        "required": ["claims", "corrections", "overall_accuracy"],
        "additionalProperties": False,
    },
}

VERIFY_PROMPT_HEADER = (
    "You are verifying a prior analysis of a video against still frames extracted "
    "from the SAME video. The frames are in chronological order; their timestamps "
    "are listed below. A tiled contact sheet of all frames may come first.\n\n"
    "For each substantive visual claim in the prior analysis JSON, classify it "
    "STRICTLY from what the frames show: `supported`, `contradicted`, or "
    "`not_visible`. Judge only from the frames — do not re-imagine the video. If a "
    "detail (e.g. a subject's eye color or gender) is not discernible in the "
    "frames, mark it `not_visible` — do NOT guess. List concrete corrections only "
    "where the frames actually contradict the analysis.\n\n"
    "Frame timestamps: {timestamps}\n\n"
    "Prior analysis JSON:\n{analysis}"
)

# Documented OpenRouter image_config sizes (canonical, upper-case "K" form).
# 0.5K is only honored by the Gemini 3.1 Flash *preview* build; the GA build
# (google/gemini-3.1-flash-image) rejects it with a native 400, so we catch it
# at the CLI boundary with a clear error instead of a confusing API failure.
SUPPORTED_IMAGE_SIZES = {"0.5K", "1K", "2K", "4K"}

# Environment variable names (prefixed to avoid collisions)
ENV_CF_ACCOUNT_ID = "AI_IMG_CREATOR_CF_ACCOUNT_ID"
ENV_CF_GATEWAY_ID = "AI_IMG_CREATOR_CF_GATEWAY_ID"
ENV_CF_TOKEN = "AI_IMG_CREATOR_CF_TOKEN"
ENV_OPENROUTER_KEY = "AI_IMG_CREATOR_OPENROUTER_KEY"
ENV_GEMINI_KEY = "AI_IMG_CREATOR_GEMINI_KEY"
# Cloudflare AI Gateway BYOK aliases — the names the stored provider keys live
# under in CF. setup-guide.md instructs "aistudio" for Google AI Studio and
# "default" for OpenRouter; override here if different aliases were used.
ENV_CF_BYOK_ALIAS = "AI_IMG_CREATOR_CF_BYOK_ALIAS"                      # Google AI Studio (default "aistudio")
ENV_CF_BYOK_ALIAS_OPENROUTER = "AI_IMG_CREATOR_CF_BYOK_ALIAS_OPENROUTER"  # OpenRouter (default "default")

# Keys the CWD .env (a possibly untrusted directory) is allowed to set. The
# skill-dir .env is trusted and may set anything; a planted .env in some other
# working directory could otherwise inject arbitrary env vars.
_CWD_DOTENV_ALLOWED_KEYS = {
    ENV_CF_ACCOUNT_ID, ENV_CF_GATEWAY_ID, ENV_CF_TOKEN,
    ENV_OPENROUTER_KEY, ENV_GEMINI_KEY,
    ENV_CF_BYOK_ALIAS, ENV_CF_BYOK_ALIAS_OPENROUTER,
}


def _load_dotenv() -> None:
    """Load .env files into os.environ (stdlib only, no pip deps).

    Search order (first found wins per key):
      1. .env in the same directory as this script (skill-level, trusted)
      2. .env in the current working directory (project-level, restricted)
    Called from main(), never on import: the benchmark and the tests import this
    file for its registry. Variables already set (and not empty) win. The CWD .env is
    restricted to `_CWD_DOTENV_ALLOWED_KEYS` so a planted .env in an untrusted
    working directory can't inject arbitrary env vars.
    """
    skill_env = Path(__file__).parent / ".env"
    cwd_env = Path.cwd() / ".env"
    for env_file in (skill_env, cwd_env):
        if not env_file.is_file():
            continue
        restricted = env_file != skill_env
        loaded: list[str] = []
        try:
            lines = env_file.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError) as e:
            print(f"WARNING: could not read {env_file}: {e}", file=sys.stderr)
            continue
        for line in lines:
            line = line.strip().removeprefix("export ")
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            key = key.strip()
            val = val.strip()
            if val[:1] in ("'", '"'):
                val = val[1:].split(val[0], 1)[0]
            else:
                val = val.split(" #", 1)[0].strip()
            if not key or os.environ.get(key):
                continue
            if restricted and key not in _CWD_DOTENV_ALLOWED_KEYS:
                log.debug(f"Ignoring non-allowlisted key '{key}' from CWD .env")
                continue
            os.environ[key] = val
            loaded.append(key)
        if loaded:
            log.debug(f"Loaded {len(loaded)} key(s) from {env_file}: {', '.join(loaded)}")


# Logger — configured in main() based on --debug / --verbose flags
log = logging.getLogger("ai-image-creator")


class Failure(Exception):
    """A run, or one job of a batch, that cannot deliver its result.

    Attributes:
        result: The failure JSON: error, error_type, retry_safe (asking again
            costs nothing extra), maybe_billed (money may already be spent), and
            http_status, retry_after, cost_usd or recovered when known.
        try_direct: True when the direct API could succeed where the gateway failed.
        code: Process exit code.
    """

    def __init__(
        self, message: str, error_type: str = "usage", *, retry_safe: bool = False,
        maybe_billed: bool = False, try_direct: bool = False, code: int = 1, **extra: Any,
    ) -> None:
        super().__init__(message)
        self.try_direct = try_direct
        self.code = code
        self.result: dict[str, Any] = {
            "ok": False, "error": message, "error_type": error_type,
            "retry_safe": retry_safe, "maybe_billed": maybe_billed, **extra,
        }


def guess_video_mime(path: str) -> str:
    """Guess a video MIME type from file extension (defaults to video/mp4)."""
    ext = Path(path).suffix.lower()
    return VIDEO_MIME_MAP.get(ext, "video/mp4")


def mask_key(key: str, visible: int = 4) -> str:
    """Mask an API key for safe logging, showing only the last N chars.

    Args:
        key: The secret key to mask.
        visible: Number of trailing characters to leave visible.

    Returns:
        Masked string like '***abcd'.
    """
    if not key or len(key) <= visible:
        return "***"
    return f"***{key[-visible:]}"


def resolve_model(model_arg: str | None, provider: str) -> tuple[str, list[str]]:
    """Resolve a model keyword or full ID to (model_id, modalities).

    Supports three modes:
    1. No --model flag: returns the default model for the provider (nano-banana-3).
    2. Keyword match (e.g. 'riverflow'): looks up MODEL_REGISTRY.
    3. Full model ID (e.g. 'sourceful/riverflow-v2.7-pro'): reverse-lookups
       registry for modalities, or defaults to ["image", "text"] if unknown.
       OpenRouter IDs always contain "/", so any other unknown name is a typo
       and fails here instead of upstream.

    Args:
        model_arg: The --model CLI value (keyword, full model ID, or None).
        provider: Either 'openrouter' or 'google'.

    Returns:
        Tuple of (model_id, modalities_list) where model_id is the full
        OpenRouter model identifier and modalities_list is the correct
        modalities array for the API request.
    """
    if model_arg is None:
        model_id = DEFAULT_MODELS[provider]
        if provider == "openrouter":
            entry = MODEL_REGISTRY.get("nano-banana-3", {})
            return model_id, entry.get("modalities", ["image", "text"])
        return model_id, ["image", "text"]

    # Check keyword match (case-insensitive)
    keyword = model_arg.lower().strip()
    if keyword in MODEL_REGISTRY:
        entry = MODEL_REGISTRY[keyword]
        log.info(f"Resolved keyword '{keyword}' -> {entry['id']}")
        return entry["id"], entry["modalities"]

    # Full model ID — try reverse lookup in registry for modalities
    for _kw, entry in MODEL_REGISTRY.items():
        if entry["id"] == model_arg:
            log.info(f"Matched full model ID to registry entry '{_kw}'")
            return model_arg, entry["modalities"]

    if provider == "openrouter" and "/" not in model_arg:
        close = difflib.get_close_matches(keyword, MODEL_REGISTRY, n=3, cutoff=0.5)
        hint = f"Did you mean: {', '.join(close)}?" if close else "See --list-models."
        raise Failure(f"unknown model '{model_arg}'. {hint}")

    # Unknown full model ID — default to multimodal (safest)
    log.info(f"Unknown model ID '{model_arg}', defaulting to multimodal modalities")
    return model_arg, ["image", "text"]


def registry_entry(model_id: str) -> dict[str, Any] | None:
    """Return the MODEL_REGISTRY entry for a full model ID, or None if unregistered."""
    return next((e for e in MODEL_REGISTRY.values() if e["id"] == model_id), None)


def resolve_video_model(model_arg: str | None) -> str:
    """Resolve a video-analysis model keyword/preset/full-ID to a model ID.

    Accepts a registry keyword (e.g. 'minimax-m3'), a preset alias
    ('video-default' / 'video-cheap' / 'video-quality'), a full OpenRouter
    model ID (must contain '/'), or None (→ DEFAULT_VIDEO_MODEL).

    Args:
        model_arg: The --model CLI value, or None.

    Returns:
        The full OpenRouter model identifier.

    Raises:
        SystemExit: If an unknown bare keyword is given.
    """
    if model_arg is None:
        return VIDEO_MODEL_REGISTRY[DEFAULT_VIDEO_MODEL]["id"]

    key = model_arg.lower().strip()
    if key in VIDEO_MODEL_PRESETS:
        key = VIDEO_MODEL_PRESETS[key]
        log.info(f"Resolved video preset -> keyword '{key}'")
    if key in VIDEO_MODEL_REGISTRY:
        entry = VIDEO_MODEL_REGISTRY[key]
        log.info(f"Resolved video keyword '{key}' -> {entry['id']}")
        return entry["id"]

    # Full model ID — accept; warn if it isn't one of the verified video models.
    if "/" in model_arg:
        if not any(e["id"] == model_arg for e in VIDEO_MODEL_REGISTRY.values()):
            log.warning(
                f"'{model_arg}' is not in the verified video registry — passing "
                f"through; ensure it accepts video input on OpenRouter."
            )
        return model_arg

    valid = ", ".join(list(VIDEO_MODEL_PRESETS) + list(VIDEO_MODEL_REGISTRY))
    raise Failure(f"unknown video model '{model_arg}'. Valid keywords/presets: {valid}")


# ─────────────────────────────────────────────
# Path containment (defends an agent acting on untrusted instructions)
# ─────────────────────────────────────────────

# Set once in main() from --allow-external-input / --allow-external-output.
_ALLOW_EXTERNAL_INPUT = False
_ALLOW_EXTERNAL_OUTPUT = False


def _is_within_cwd(resolved: Path) -> bool:
    try:
        resolved.relative_to(Path.cwd().resolve())
        return True
    except ValueError:
        return False


def _contain_input_path(path_str: str, allow_external: bool) -> Path:
    """Resolve a local input path (FOLLOWING symlinks) and enforce containment.

    Blocks base64-ing e.g. ~/.ssh/id_rsa into an outbound API request body
    unless the caller explicitly opts in with --allow-external-input.
    """
    resolved = Path(path_str).resolve()
    if not allow_external and not _is_within_cwd(resolved):
        raise Failure(
            f"Refusing to read '{path_str}' — resolves to {resolved}, "
            f"outside the project tree. Pass --allow-external-input to override."
        )
    return resolved


def _contain_output_path(path_str: str, allow_external: bool) -> Path:
    """Resolve --output and enforce containment (no arbitrary overwrite of e.g.
    ~/.zshrc) unless --allow-external-output is passed."""
    resolved = Path(path_str).resolve()
    if not allow_external and not _is_within_cwd(resolved):
        raise Failure(
            f"Refusing to write '{path_str}' — resolves to {resolved}, "
            f"outside the project tree. Pass --allow-external-output to override."
        )
    return resolved


class _Parser(argparse.ArgumentParser):
    """ArgumentParser whose usage errors also end in one JSON line on stdout."""

    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        raise Failure(message, code=2)


HELP_EPILOG = """
One image, prompt on stdin:
  generate-image.py -o out.png -a 16:9 -s 2K --preview --prompt-file - <<'EOF'
  PROMPT TEXT
  EOF

Several images: checked first, then 4 at a time, one JSON line each and a summary:
  generate-image.py --preview --batch - <<'EOF'
  {"defaults": {"model": "muse", "aspect_ratio": "16:9", "ref": ["key.png"], "prompt_prefix": "shared text"},
   "jobs": [{"output": "a.png", "prompt": "..."}, {"output": "b.png", "prompt": "..."}]}
  EOF
  Job keys: output, prompt or prompt_file, prompt_prefix, model, aspect_ratio, image_size,
  quality, ref (list), transparent, provider. A job's value replaces the default; null removes it.

Paths must be inside the current directory unless an --allow-external-* flag is given.
stdout holds JSON only: {"ok": true, "output", "width", "height", "cost_usd", "warnings", ...} or
{"ok": false, "error", "error_type", "retry_safe", "maybe_billed"}, plus "recovered" when a
paid image was kept unprocessed. Ask the user before repeating a run that may have been billed.
"""


def parse_args() -> argparse.Namespace:
    """Parse command-line arguments."""
    parser = _Parser(
        description="Generate, edit and analyze images through OpenRouter or Google AI Studio.",
        epilog=HELP_EPILOG, formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    add = parser.add_argument
    add("-o", "--output", help="Output image path; the extension (.png .jpg .webp) sets the format")
    add("--prompt-file", metavar="FILE", help="Prompt text file, or - for stdin")
    add("-p", "--prompt", help="Inline prompt text")
    add("-m", "--model", help="Model keyword (see --list-models) or full model ID")
    add("-a", "--aspect-ratio", help="1:1, 16:9, 9:16, 3:2, 2:3, 4:3, 3:4, 4:5, 5:4, 21:9; some models take more")
    add("-s", "--image-size", help="1K, 2K or 4K; some models take fewer, more or none")
    add("-r", "--ref", action="append", metavar="FILE",
        help="Reference image for editing or style, repeatable; the source for --analyze and --analyze-video")
    add("-t", "--transparent", action="store_true",
        help="Transparent background: real alpha on models marked 'alpha' in --list-models, "
             "else a green screen that needs ffmpeg and ImageMagick")
    add("--quality", help="Quality tier of the models that have one, such as low or high")
    add("--provider", choices=["openrouter", "google"], default="openrouter", help="API provider (default: openrouter)")
    add("--preview", action="store_true",
        help=f"Also save a {PREVIEW_PIXELS}px JPEG copy for a cheap look; with --batch, one contact sheet")
    add("--batch", metavar="FILE", help="Run a JSON file of jobs, or - for stdin (see below)")
    add("--jobs", type=int, default=4, metavar="N", help="Parallel jobs for --batch, 1 to 8 (default: 4)")
    add("--dry-run", action="store_true", help="Check everything and print the request settings; send nothing")
    add("--analyze", action="store_true", help="Describe the -r image(s), or answer -p about them; no image is made")
    add("--analyze-video", action="store_true",
        help=f"Describe the -r video (file or URL) as JSON (default model: {DEFAULT_VIDEO_MODEL})")
    add("--prose", action="store_true", help="(--analyze-video) Free text instead of JSON")
    add("--contact-sheet", metavar="PATH", help="(--analyze-video, local file) Save evenly spaced frames as one image")
    add("--verify", action="store_true",
        help="(--analyze-video, local file) Second model call that checks the analysis against still frames")
    add("--list-models", nargs="?", const="image", metavar="KEYWORD|video",
        help="List the image models, one model in detail, or the video analysis models")
    add("--costs", action="store_true", help="Show this project's generation history and spend")
    add("--allow-external-input", action="store_true", help="Allow reading files outside the current directory")
    add("--allow-external-output", action="store_true", help="Allow writing files outside the current directory")
    add("--verbose", action="store_true", help="More progress detail")
    add("--debug", action="store_true", help="Full request detail, with keys masked")
    return parser.parse_args()


def setup_logging(debug: bool = False, verbose: bool = False) -> None:
    """Configure logging based on flags."""
    if debug:
        level = logging.DEBUG
    elif verbose:
        level = logging.INFO
    else:
        level = logging.WARNING

    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(
        logging.Formatter("[%(levelname)s] %(message)s")
    )
    log.addHandler(handler)
    log.setLevel(level)


def resolve_prompt(args: argparse.Namespace) -> str:
    """Resolve prompt text from --prompt, or --prompt-file (`-` reads stdin).

    There is no implicit default: a prompt left over from an earlier run must
    never be generated, and billed, by mistake.

    Args:
        args: Parsed CLI arguments.

    Returns:
        The prompt text string.
    """
    if args.prompt is not None:
        source, text = "--prompt", args.prompt
    elif args.prompt_file == "-":
        if sys.stdin.isatty():
            raise Failure("--prompt-file - reads the prompt from stdin, but nothing is piped in")
        source, text = "stdin", sys.stdin.read()
    elif args.prompt_file:
        # Same containment as -r / --analyze-video inputs: the file contents go
        # verbatim into the outbound request body.
        prompt_path = _contain_input_path(args.prompt_file, _ALLOW_EXTERNAL_INPUT)
        source = f"prompt file {prompt_path}"
        try:
            text = prompt_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as e:
            raise Failure(f"Cannot read {source}: {e}")
    else:
        raise Failure("No prompt given. Pass --prompt-file - with the text on stdin, --prompt-file FILE, or --prompt 'text'.")

    text = text.strip()
    if not text:
        raise Failure(f"The prompt is empty ({source})")
    prefix = getattr(args, "prompt_prefix", None)
    if prefix:
        text = f"{prefix.strip()}\n\n{text}"
    log.debug(f"Prompt from {source}: {len(text)} chars: {text[:200]}")
    return text


def detect_mode(provider: str) -> tuple[str, dict[str, str]]:
    """Detect gateway vs direct mode based on available env vars.

    Args:
        provider: Either 'openrouter' or 'google'.

    Returns:
        Tuple of (mode, config) where mode is 'gateway' or 'direct' and
        config contains the relevant credentials.

    Raises:
        SystemExit: If no credentials are configured for the provider.
    """
    cf_account = os.environ.get(ENV_CF_ACCOUNT_ID, "").strip()
    cf_gateway = os.environ.get(ENV_CF_GATEWAY_ID, "").strip()
    cf_token = os.environ.get(ENV_CF_TOKEN, "").strip()
    has_gateway = all([cf_account, cf_gateway, cf_token])

    log.debug(f"Env check: {ENV_CF_ACCOUNT_ID}={'set' if cf_account else 'MISSING'}")
    log.debug(f"Env check: {ENV_CF_GATEWAY_ID}={'set' if cf_gateway else 'MISSING'}")
    log.debug(f"Env check: {ENV_CF_TOKEN}={'set (' + mask_key(cf_token) + ')' if cf_token else 'MISSING'}")

    if provider == "openrouter":
        direct_key = os.environ.get(ENV_OPENROUTER_KEY, "").strip()
        log.debug(f"Env check: {ENV_OPENROUTER_KEY}={'set (' + mask_key(direct_key) + ')' if direct_key else 'MISSING'}")
    else:
        direct_key = os.environ.get(ENV_GEMINI_KEY, "").strip()
        log.debug(f"Env check: {ENV_GEMINI_KEY}={'set (' + mask_key(direct_key) + ')' if direct_key else 'MISSING'}")

    if has_gateway:
        log.info(f"Mode: gateway (account={cf_account}, gateway={cf_gateway})")
        log.debug(f"Gateway has direct_key fallback: {'yes' if direct_key else 'no'}")
        return "gateway", {
            "cf_account": cf_account,
            "cf_gateway": cf_gateway,
            "cf_token": cf_token,
            "direct_key": direct_key,
        }
    elif direct_key:
        log.info("Mode: direct (gateway env vars not fully set)")
        return "direct", {"direct_key": direct_key}
    else:
        key_var = ENV_OPENROUTER_KEY if provider == "openrouter" else ENV_GEMINI_KEY
        raise Failure(
            f"No API credentials configured. Set {key_var}, or all three of {ENV_CF_ACCOUNT_ID}, "
            f"{ENV_CF_GATEWAY_ID} and {ENV_CF_TOKEN} for Cloudflare AI Gateway BYOK. "
            f"See references/setup-guide.md.",
            "credentials",
        )


def build_gateway_url(
    provider: str, model: str, config: dict[str, str], images_api: bool = False,
) -> str:
    """Build CF AI Gateway URL for the given provider.

    Args:
        provider: 'openrouter' or 'google'.
        model: Model ID (used in Google URL path).
        config: Credentials dict with cf_account, cf_gateway keys.
        images_api: Target OpenRouter's dedicated /v1/images endpoint instead
            of /v1/chat/completions (OpenRouter only).

    Returns:
        Full gateway URL string.
    """
    base = f"https://gateway.ai.cloudflare.com/v1/{config['cf_account']}/{config['cf_gateway']}"
    if provider == "openrouter":
        path = "images" if images_api else "chat/completions"
        url = f"{base}/openrouter/v1/{path}"
    else:
        # Google AI Studio paths use the bare model id; strip an OpenRouter-style
        # "google/" prefix so we don't emit .../models/google/<model>:generateContent.
        model_path = model.removeprefix("google/")
        url = f"{base}/google-ai-studio/v1beta/models/{model_path}:generateContent"
    return url


def build_direct_url(provider: str, model: str, images_api: bool = False) -> str:
    """Build direct API URL for the given provider.

    Args:
        provider: 'openrouter' or 'google'.
        model: Model ID (used in Google URL path).
        images_api: Target OpenRouter's dedicated /v1/images endpoint instead
            of /v1/chat/completions (OpenRouter only).

    Returns:
        Full direct API URL string.
    """
    if provider == "openrouter":
        path = "images" if images_api else "chat/completions"
        url = f"https://openrouter.ai/api/v1/{path}"
    else:
        # Google's native API also wants the bare model id (no "google/" prefix).
        model_path = model.removeprefix("google/")
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_path}:generateContent"
    return url


def build_headers(provider: str, mode: str, config: dict[str, str]) -> dict[str, str]:
    """Build HTTP headers for the request.

    Args:
        provider: 'openrouter' or 'google'.
        mode: 'gateway' or 'direct'.
        config: Credentials dict.

    Returns:
        Dict of HTTP header name-value pairs.
    """
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "ai-image-creator/1.0",
    }

    if mode == "gateway":
        headers["cf-aig-authorization"] = f"Bearer {config['cf_token']}"
        # Asking again for the same image must give a new one, not a cached copy.
        headers["cf-aig-skip-cache"] = "true"
        # A gateway set to retry by itself could pay for the same image up to five times.
        headers["cf-aig-max-attempts"] = "1"
        if provider == "google":
            headers["cf-aig-byok-alias"] = os.environ.get(ENV_CF_BYOK_ALIAS, "aistudio").strip() or "aistudio"
        else:  # openrouter
            # BYOK: the OpenRouter key is stored in Cloudflare under this alias and
            # injected server-side, so we do NOT forward Authorization (the key
            # stays in CF, per setup-guide.md's "never sent in request headers").
            # Verified live (free /key probe): a gateway call authenticates with
            # cf-aig-byok-alias + no Authorization — no dual-header needed. The
            # direct_key, if present, is still used by the direct-mode fallback.
            headers["cf-aig-byok-alias"] = os.environ.get(ENV_CF_BYOK_ALIAS_OPENROUTER, "default").strip() or "default"
    else:
        if provider == "openrouter":
            headers["Authorization"] = f"Bearer {config['direct_key']}"
        else:
            headers["x-goog-api-key"] = config["direct_key"]

    for name, value in headers.items():
        if not (value.isascii() and value.isprintable()):
            raise Failure(f"The value sent as {name} holds a character that a key cannot have, such as a curly quote. Paste the key again.", "credentials")

    # Log headers with masked sensitive values
    safe_headers = {}
    for k, v in headers.items():
        if k.lower() in ("authorization", "cf-aig-authorization", "x-goog-api-key"):
            safe_headers[k] = mask_key(v)
        else:
            safe_headers[k] = v
    log.debug(f"Request headers: {json.dumps(safe_headers, indent=2)}")

    return headers


@lru_cache(maxsize=None)
def _image_part(image: EncodedImage) -> dict[str, Any]:
    """One OpenRouter image_url content part, shared by the jobs of a batch."""
    mime, b64 = image
    return {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}}


def build_request_body(
    provider: str,
    model: str,
    prompt: str,
    aspect_ratio: str | None = None,
    image_size: str | None = None,
    modalities: list[str] | None = None,
    refs: Sequence[EncodedImage] = (),
    video_source: str | None = None,
    analysis_images: Sequence[EncodedImage] = (),
    json_schema: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build JSON request body for the given provider.

    Args:
        provider: 'openrouter' or 'google'.
        model: Model ID string.
        prompt: The image generation prompt text.
        aspect_ratio: Optional aspect ratio, e.g. '16:9'.
        image_size: Optional image size, e.g. '2K'.
        modalities: Output modalities list, e.g. ['image'] for image-only models
            or ['image', 'text'] for multimodal models. Defaults to ['image', 'text']
            if not specified. Only used for OpenRouter provider.
        refs: Optional encoded reference images for editing/style transfer.
            Only supported by multimodal models.
        video_source: Optional video file path or URL for video analysis
            (OpenRouter only). When set, builds a text + video_url request and
            takes precedence over refs.
        analysis_images: Optional list of encoded still images for a text-out
            analysis request (OpenRouter only), e.g. the --verify pass (contact
            sheet + keyframes). Builds text + image_url parts with no output
            modalities; honors json_schema. Used only when video_source is unset.
        json_schema: Optional OpenRouter json_schema object (name/strict/schema).
            When set on a video request, adds response_format=json_schema and
            provider.require_parameters=true for strict structured output.

    Returns:
        Dict suitable for JSON serialization as request body.
    """
    if provider == "openrouter" and video_source:
        # Video-analysis request: text prompt + a single video_url content part.
        # The url accepts a public/YouTube URL directly, or a base64 data URL
        # for a local file. Output is text only (modalities=["text"]).
        if video_source.startswith(("http://", "https://")):
            video_url = video_source
            log.info(f"Video source (URL): {video_source}")
        else:
            vb64 = base64.b64encode(Path(video_source).read_bytes()).decode()
            vmime = guess_video_mime(video_source)
            video_url = f"data:{vmime};base64,{vb64}"
            log.info(f"Video source (file): {video_source} ({vmime}, {len(vb64)} base64 chars)")
        # No `modalities` key: that field is the image-generation output-modality
        # extension. Video analysis is a plain text-out chat completion, so omit it
        # to avoid sending an unrecognized field to these LLMs.
        body = {
            "model": model,
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "video_url", "video_url": {"url": video_url}},
                ],
            }],
        }
        if json_schema is not None:
            # Strict structured output. require_parameters forces OpenRouter to route
            # only to a provider that honors response_format (so strict mode holds).
            body["response_format"] = {"type": "json_schema", "json_schema": json_schema}
            body["provider"] = {"require_parameters": True}
            log.info("Structured JSON mode: response_format json_schema (strict)")
        return body

    if provider == "openrouter" and analysis_images:
        # Text-out analysis over still images (e.g. the --verify pass). Plain
        # chat completion — no `modalities` (that is the image-generation
        # output-modality extension). Honors json_schema for strict output.
        content_parts: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
        content_parts += [_image_part(image) for image in analysis_images]
        body = {
            "model": model,
            "messages": [{"role": "user", "content": content_parts}],
        }
        if json_schema is not None:
            body["response_format"] = {"type": "json_schema", "json_schema": json_schema}
            body["provider"] = {"require_parameters": True}
            log.info("Structured JSON mode (verify): response_format json_schema (strict)")
        return body

    if provider == "openrouter":
        if refs:
            # Multimodal content array: text + image_url parts
            content_parts: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
            content_parts += [_image_part(ref) for ref in refs]
            body: dict[str, Any] = {
                "model": model,
                "messages": [{"role": "user", "content": content_parts}],
                "modalities": modalities or ["image", "text"],
            }
        else:
            body = {
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
                "modalities": modalities or ["image", "text"],
            }
        image_config: dict[str, str] = {}
        if aspect_ratio:
            image_config["aspect_ratio"] = aspect_ratio
        if image_size:
            image_config["image_size"] = image_size
        if image_config:
            body["image_config"] = image_config
            log.debug(f"Image config: {json.dumps(image_config)}")
    else:
        # Google AI Studio
        parts: list[dict[str, Any]] = [{"text": prompt}]
        parts += [{"inline_data": {"mime_type": mime, "data": b64}} for mime, b64 in refs]
        body = {"contents": [{"parts": parts}]}
        google_config = {k: v for k, v in (("aspectRatio", aspect_ratio), ("imageSize", image_size)) if v}
        if google_config:
            body["generationConfig"] = {"imageConfig": google_config}

    return body


def build_images_request_body(
    model: str,
    prompt: str,
    aspect_ratio: str | None = None,
    image_size: str | None = None,
    quality: str | None = None,
    background: str | None = None,
    output_format: str | None = None,
    refs: Sequence[EncodedImage] = (),
) -> dict[str, Any]:
    """Build a JSON body for OpenRouter's dedicated /v1/images endpoint.

    Only fields the caller passes are sent; main() has already checked each one
    against the model's registry "caps". References travel as `input_references`
    (base64 data URLs), not as chat message content.

    Args:
        model: Model ID string.
        prompt: The image generation prompt text.
        aspect_ratio: Optional aspect ratio, e.g. '16:9'.
        image_size: Optional resolution tier ('1K', '2K', '4K'), sent as `resolution`.
        quality: Optional quality tier, e.g. 'high'.
        background: Optional background mode, e.g. 'transparent'.
        output_format: Optional native format, e.g. 'png'; the provider picks when omitted.
        refs: Optional encoded reference images.

    Returns:
        Dict suitable for JSON serialization as request body.
    """
    body: dict[str, Any] = {"model": model, "prompt": prompt}
    if aspect_ratio:
        body["aspect_ratio"] = aspect_ratio
    if image_size:
        body["resolution"] = image_size
    if quality:
        body["quality"] = quality
    if background:
        body["background"] = background
    if output_format:
        body["output_format"] = output_format
    if refs:
        body["input_references"] = [_image_part(ref) for ref in refs]
    return body


# One job never runs longer than this, however many attempts and routes it uses.
JOB_DEADLINE_SECONDS = 540
REQUEST_TIMEOUT_SECONDS = 300
MAX_ATTEMPTS = 3
MAX_RETRY_WAIT_SECONDS = 60.0
# The slowest model needs almost 3 minutes. A request that starts with less time
# left would be cut off, and billed.
MIN_REQUEST_SECONDS = 180
# Set by Ctrl-C or SIGTERM: send nothing new.
_STOP = threading.Event()


# Cloudflare's own refusals by Guardrails (2016 prompt, 2017 reply) and DLP (2029
# prompt, 2030 reply): True when the model had already answered, so it is billed.
# Going direct would sidestep a policy that the gateway's owner chose.
_GATEWAY_POLICY_CODES = {"2016": False, "2017": True, "2029": False, "2030": True}


def _http_failure(e: urllib.error.HTTPError, gateway: bool) -> Failure:
    """Turn an HTTP error status into a Failure that says what may be done next."""
    try:
        text = e.read().decode("utf-8", errors="replace")
    except (OSError, http.client.HTTPException):
        text = ""
    try:
        api_error = json.loads(text).get("error")
    except (ValueError, AttributeError):
        api_error = None
    # OpenRouter and Google send `error` as an object. Cloudflare's own errors
    # carry a list there, or are not JSON, so those come from the gateway itself.
    from_gateway = gateway and not isinstance(api_error, dict)
    detail = text.strip()[:400]
    code = re.search(r'"code"\s*:\s*"?(\d+)', text) if gateway else None
    policy = code is not None and code.group(1) in _GATEWAY_POLICY_CODES
    provider = ""
    if isinstance(api_error, dict):
        detail = str(api_error.get("message") or detail)[:400]
        meta = api_error.get("metadata")
        if isinstance(meta, dict):
            provider = f" [provider {meta.get('provider_name', '?')}: {str(meta.get('raw') or meta.get('reasons') or '')[:300]}]"
    # Cloudflare diagnostics (cf-aig-*, CF-RAY) make a gateway auth or guardrail
    # failure debuggable without a second run.
    cf = {k: v for k, v in (e.headers or {}).items() if k.lower().startswith("cf-aig-") or k.lower() == "cf-ray"}
    message = f"HTTP {e.code}: {e.reason}: {detail}{provider}" + (f" (Cloudflare: {json.dumps(cf)})" if cf else "")
    if e.code == 401:
        message += (
            f" — check {ENV_CF_TOKEN if from_gateway else ENV_OPENROUTER_KEY + ' / ' + ENV_GEMINI_KEY}; "
            f"a value set in your agent's settings overrides the shell and .env"
        )
    extra: dict[str, Any] = {"http_status": e.code}
    try:
        extra["retry_after"] = float((e.headers or {}).get("Retry-After") or "")
    except ValueError:
        pass
    kind = {401: "credentials", 402: "credits", 403: "refused", 413: "too_large", 429: "rate_limit"}.get(
        e.code, "server" if e.code >= 500 else "rejected")
    # An OpenRouter 502 or 503 says that this job failed or found no provider.
    # Any other timeout or 5xx may hide a job that still runs and will be billed.
    refused = e.code == 429 or (e.code in (502, 503) and isinstance(api_error, dict))
    if policy:
        kind = "refused"
    return Failure(
        message, kind,
        retry_safe=refused and not policy,
        maybe_billed=_GATEWAY_POLICY_CODES[code.group(1)] if policy else (e.code >= 500 or e.code == 408) and not refused,
        # Only where the gateway itself is the problem. Its 400 can follow a finished, paid reply.
        try_direct=not policy and (e.code == 401 and gateway or e.code in (403, 404, 429) and from_gateway),
        **extra,
    )


def make_request(
    url: str, headers: dict[str, str], data: bytes, deadline: float, timeout: float = REQUEST_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """POST data and return the parsed JSON reply.

    Repeats only what cannot have been billed: failures before the request was
    fully sent, and 429/502/503 refusals. A timeout or a connection lost after
    sending is never repeated, because a chat model keeps working, and billing,
    after the client has gone.

    Args:
        url: Full API endpoint URL.
        headers: HTTP headers dict.
        data: JSON request body.
        deadline: time.monotonic() value after which nothing new is started.
        timeout: Limit for one attempt, in seconds.

    Raises:
        Failure: When there is no usable reply.
    """
    gateway = url.startswith("https://gateway.ai.cloudflare.com/")
    # OpenRouter does not charge for an image that never reached the client. That
    # covers neither chat models nor the gateway, which may have received it for us.
    lost_is_free = url == "https://openrouter.ai/api/v1/images"
    log.debug(f"POST {url} ({len(data)} bytes)")
    for attempt in range(1, MAX_ATTEMPTS + 1):
        raw: bytes | None = None
        try:
            request = urllib.request.Request(url, data=data, method="POST")
            for name, value in headers.items():
                request.add_unredirected_header(name, value)  # a redirect must not carry the key to another host
            with urllib.request.urlopen(request, timeout=min(timeout, deadline - time.monotonic())) as resp:
                raw = b""
                # The timeout restarts with every packet, so check the deadline here too.
                while chunk := resp.read1(1 << 20):
                    raw += chunk
                    if time.monotonic() > deadline and not raw.rstrip().endswith(b"}"):  # a finished reply is paid for
                        raise TimeoutError("the reply took too long")
            reply = json.loads(raw)
            if not isinstance(reply, dict):
                raise ValueError(f"expected an object, got {type(reply).__name__}")
            return reply
        except urllib.error.HTTPError as e:
            failure = _http_failure(e, gateway)
        except urllib.error.URLError as e:
            # Raised while connecting or sending, so the request never arrived whole.
            permanent = isinstance(e.reason, ssl.SSLCertVerificationError) or "Tunnel connection failed" in str(e.reason)
            failure = Failure(
                f"Connection error: {e.reason}. Nothing was sent; a sandbox or proxy may be blocking {request.host}.", "network",
                retry_safe=not permanent, try_direct=gateway,
            )
        except (ValueError, http.client.InvalidURL) as e:
            if raw is None:
                raise Failure(f"The request could not be built ({e}). Check the AI_IMG_CREATOR_* values.", "credentials") from e
            failure = Failure(
                f"The reply is not valid JSON ({e}): {raw[:200]!r}", "bad_reply", maybe_billed=True)
        except (OSError, http.client.HTTPException) as e:
            failure = Failure(
                f"No complete reply after sending the request ({type(e).__name__}: {e}). " + (
                    "OpenRouter does not bill images that were not delivered." if lost_is_free else
                    "The provider may still finish the job and bill it: check your OpenRouter activity before repeating."),
                "lost_reply", maybe_billed=not lost_is_free, retry_safe=lost_is_free,
            )
        if failure.result["error_type"] == "lost_reply":
            raise failure  # it took minutes; repeating it is the caller's choice
        wait = max(2.0 * 2 ** (attempt - 1), failure.result.get("retry_after") or 0.0)
        if (
            not failure.result["retry_safe"] or attempt == MAX_ATTEMPTS
            or wait > MAX_RETRY_WAIT_SECONDS or time.monotonic() + wait > deadline - MIN_REQUEST_SECONDS
        ):
            raise failure
        log.warning(f"{failure} — attempt {attempt}/{MAX_ATTEMPTS}, retrying in {wait:.0f}s")
        if _STOP.wait(wait):
            raise failure
    raise AssertionError("unreachable: the last attempt returns or raises")


Route = tuple[str, str, dict[str, str]]  # (mode, url, headers)


def post_json(routes: list[Route], body: dict[str, Any]) -> tuple[dict[str, Any], Route]:
    """Send body over the first route, moving on only when the next one can help.

    Returns:
        Tuple of (reply, route that answered).
    """
    data = json.dumps(body).encode("utf-8")
    deadline = time.monotonic() + JOB_DEADLINE_SECONDS
    for i, route in enumerate(routes):
        mode, url, headers = route
        try:
            return make_request(url, headers, data, deadline), route
        except Failure as e:
            if i + 1 == len(routes) or not e.try_direct or _STOP.is_set() or time.monotonic() > deadline - MIN_REQUEST_SECONDS:
                raise
            print(f"{mode.capitalize()} request failed: {e}\nFalling back to the direct API...", file=sys.stderr)
    raise AssertionError("unreachable: routes is never empty")


def _first(items: Any) -> dict[str, Any]:
    """First element of a list when it is an object, else an empty dict."""
    return items[0] if isinstance(items, list) and items and isinstance(items[0], dict) else {}


def _content_text(content: Any) -> str:
    """Text of a chat message, whose content is a string, a list of parts, or null."""
    if isinstance(content, list):
        return "".join(p.get("text") or "" for p in content if isinstance(p, dict) and p.get("type") == "text")
    return content if isinstance(content, str) else ""


def _failure_reason(reply: dict[str, Any], text: str = "") -> str:
    """Best explanation a 200 reply gives for not holding a result."""
    choice = _first(reply.get("choices")) or _first(reply.get("candidates"))
    for error in (reply.get("error"), choice.get("error")):
        if error:
            return str(error.get("message") or error) if isinstance(error, dict) else str(error)
    reasons = [
        str(r) for r in (
            choice.get("finish_reason"), choice.get("native_finish_reason"), choice.get("finishReason"),
            (reply.get("promptFeedback") or {}).get("blockReason"),
        ) if r and str(r).lower() != "stop"
    ]
    if text:
        reasons.append(f"the model answered with text: {text[:300]}")
    return "; ".join(reasons) or f"no reason given: {json.dumps(reply)[:300]}"


def extract_image(reply: dict[str, Any], provider: str, images_api: bool) -> tuple[bytes, str, int]:
    """Decode the image in a reply.

    Args:
        reply: Parsed JSON reply.
        provider: 'openrouter' or 'google'.
        images_api: True for the OpenRouter /v1/images reply shape.

    Returns:
        Tuple of (image bytes, accompanying model text, number of images returned).

    Raises:
        Failure: If the reply holds no usable image.
    """
    text = ""
    sources: list[Any] = []
    if images_api:
        sources = [d.get("b64_json") for d in reply.get("data") or [] if isinstance(d, dict)]
    elif provider == "openrouter":
        message = _first(reply.get("choices")).get("message") or {}
        text = _content_text(message.get("content"))
        # Shapes vary across models: {"image_url": {"url"}}, {"image_url": "..."}, {"url"} or a bare string.
        for item in message.get("images") or []:
            node = (item.get("image_url") or item.get("url")) if isinstance(item, dict) else item
            sources.append(node.get("url") if isinstance(node, dict) else node)
    else:
        parts = (_first(reply.get("candidates")).get("content") or {}).get("parts") or []
        parts = [p for p in parts if isinstance(p, dict) and not p.get("thought")]
        text = "\n".join(p["text"] for p in parts if p.get("text"))
        # Google puts the finished image last.
        sources = [p["inlineData"].get("data") for p in reversed(parts) if p.get("inlineData")]
    sources = [s for s in sources if isinstance(s, str) and s]
    if not sources:
        raise Failure(f"No image in the reply: {_failure_reason(reply, text)}", "no_image")
    if sources[0].startswith(("http://", "https://")):
        raise Failure(f"The reply links to the image instead of holding it: {sources[0]}", "bad_reply")
    try:
        return base64.b64decode(sources[0].split(",", 1)[-1]), text, len(sources)
    except ValueError as e:
        raise Failure(f"The image in the reply is not valid base64: {e}", "bad_reply") from e


def extract_text(reply: dict[str, Any], provider: str) -> str:
    """Text answer of an analysis reply.

    Raises:
        Failure: If the reply holds no text.
    """
    if provider == "openrouter":
        text = _content_text((_first(reply.get("choices")).get("message") or {}).get("content"))
    else:
        parts = (_first(reply.get("candidates")).get("content") or {}).get("parts") or []
        text = "\n".join(p["text"] for p in parts if isinstance(p, dict) and p.get("text") and not p.get("thought"))
    if not text.strip():
        raise Failure(f"No text in the reply: {_failure_reason(reply)}", "no_text")
    return text


def billed_cost(reply: dict[str, Any]) -> float | None:
    """USD that OpenRouter billed for a reply, or None when it does not say."""
    usage = reply.get("usage")
    cost = usage.get("cost") if isinstance(usage, dict) else None
    return cost if isinstance(cost, (int, float)) else None


def find_imagemagick() -> str | None:
    """Find ImageMagick binary (magick for v7, convert for v6).

    Returns:
        Path to binary, or None if not found.
    """
    for cmd in ("magick", "convert"):
        path = shutil.which(cmd)
        if path:
            log.debug(f"Found ImageMagick: {cmd} at {path}")
            return cmd
    return None


def run_magick(args: list[str], data: bytes, timeout: int = 60) -> bytes:
    """Pipe image bytes through ImageMagick and return what it prints.

    Only pipes, never file names: ImageMagick gives `%d`, `[0]` and `:` in a
    name a meaning of their own, which once wrote paid images to other files.

    Raises:
        RuntimeError: If ImageMagick is missing, fails, or times out.
    """
    binary = find_imagemagick()
    if not binary:
        raise RuntimeError("ImageMagick is not installed (brew install imagemagick)")
    try:
        result = subprocess.run([binary, *args], input=data, capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RuntimeError(f"ImageMagick: {e}") from e
    if result.returncode != 0:
        raise RuntimeError(f"ImageMagick: {result.stderr.decode(errors='replace').strip()[-300:]}")
    return result.stdout


# Leading-byte signatures, used to tell what an image file really is.
_IMAGE_SIGNATURES = (
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"\xff\xd8\xff", "jpeg"),
    (b"GIF8", "gif"),
)
_EXT_FORMATS = {".png": "png", ".jpg": "jpeg", ".jpeg": "jpeg", ".webp": "webp"}


def sniff_image_format(data: bytes) -> str | None:
    """Identify PNG/JPEG/WebP/GIF bytes by their signature, or None if unknown."""
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return next((fmt for sig, fmt in _IMAGE_SIGNATURES if data.startswith(sig)), None)


def image_size(data: bytes) -> tuple[int, int, bool] | None:
    """Read (width, height, has alpha channel) from an image header.

    Returns:
        None when the bytes are not a readable PNG, JPEG, WebP or GIF, or end too early.
    """
    fmt = sniff_image_format(data)
    complete = {
        "png": b"IEND" in data[-4096:], "jpeg": b"\xff\xd9" in data[-4096:], "gif": b"\x3b" in data[-4096:],
        "webp": len(data) >= max(30, int.from_bytes(data[4:8], "little") + 8),
    }
    if not complete.get(fmt):
        return None
    try:
        if fmt == "png":
            width, height, _depth, color = struct.unpack(">IIBB", data[16:26])
            return (width, height, color in (4, 6) or b"tRNS" in data[:data.index(b"IDAT")]) if width and height else None
        if fmt == "gif":
            return (*struct.unpack("<HH", data[6:10]), False)
        if fmt == "webp":
            chunk = data[12:16]
            if chunk == b"VP8X":
                width, height = (int.from_bytes(data[i:i + 3], "little") + 1 for i in (24, 27))
                return width, height, bool(data[20] & 0x10)
            if chunk == b"VP8L":
                bits = int.from_bytes(data[21:25], "little")
                return (bits & 0x3FFF) + 1, (bits >> 14 & 0x3FFF) + 1, bool(bits >> 28 & 1)
            width, height = struct.unpack("<HH", data[26:30])
            return width & 0x3FFF, height & 0x3FFF, False
        if fmt == "jpeg":
            pos = 2
            while data[pos] == 0xFF:
                marker = data[pos + 1]
                if marker == 0xFF:  # padding
                    pos += 1
                    continue
                # Start-of-frame markers hold the size; C4, C8 and CC are other tables.
                if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                    height, width = struct.unpack(">HH", data[pos + 5:pos + 9])
                    return (width, height, False) if width and height else None
                pos += 2 + int.from_bytes(data[pos + 2:pos + 4], "big")
    except (struct.error, IndexError, ValueError):
        pass
    return None


# OpenRouter refused a request at about 30 MB, and base64 adds a third.
MAX_REFERENCE_BYTES = 21_000_000


@lru_cache(maxsize=None)
def load_references(
    paths: tuple[str, ...], limit: int = MAX_REFERENCE_BYTES, min_side: int = 1,
) -> tuple[EncodedImage, ...]:
    """Read, check and encode reference images, shrinking only a set that is too big to send.

    Cached, so the jobs of a batch share one copy of the same references.

    Args:
        paths: Reference image paths as given on the command line.
        limit: Largest total size in bytes, before base64.
        min_side: Smallest width and height the model accepts, in pixels.

    Returns:
        One (MIME type, base64) pair per path, in order.
    """
    files: list[bytes] = []
    for path in paths:
        resolved = _contain_input_path(path, _ALLOW_EXTERNAL_INPUT)
        if not resolved.is_file():
            raise Failure(f"Reference image not found (or not a regular file): {path}")
        try:
            data = resolved.read_bytes()
        except OSError as e:
            raise Failure(f"Cannot read reference image {path}: {e}")
        if not image_size(data):
            raise Failure(f"Not a readable PNG, JPEG, WebP or GIF image: {path}. Convert it first, for example with magick or sips.")
        files.append(data)

    for i in sorted(range(len(files)), key=lambda i: -len(files[i])):
        total = sum(map(len, files))
        if total <= limit:
            break
        fmt, alpha = sniff_image_format(files[i]), image_size(files[i])[2]
        target = "png" if alpha else "jpeg"
        try:
            smaller = run_magick([f"{fmt}:-[0]", "-resize", "2048x2048>", "-quality", "92", f"{target}:-"], files[i])
        except RuntimeError as e:
            raise Failure(f"References total {total / 1e6:.1f} MB, over the {limit / 1e6:.1f} MB limit, and could not be shrunk. {e}", "too_large")
        if len(smaller) < len(files[i]):
            print(f"Reference shrunk to fit the {limit / 1e6:.1f} MB limit: {paths[i]} "
                  f"({len(files[i]) / 1e6:.1f} -> {len(smaller) / 1e6:.1f} MB)", file=sys.stderr)
            files[i] = smaller
    total = sum(map(len, files))
    if total > limit:
        raise Failure(f"References total {total / 1e6:.1f} MB even after shrinking; the limit is {limit / 1e6:.1f} MB. Pass fewer.", "too_large")
    for path, data in zip(paths, files):
        width, height, _ = image_size(data)
        if min(width, height) < min_side:
            raise Failure(f"Reference {path} is {width}x{height}; this model needs at least {min_side} px on each side.")
    return tuple(encode_image(data) for data in files)


def encode_image(data: bytes) -> EncodedImage:
    """Base64 an image with the MIME type its bytes show, whatever its name says."""
    return f"image/{sniff_image_format(data) or 'png'}", base64.b64encode(data).decode()


def convert_image(data: bytes, output_path: Path) -> tuple[bytes, list[str]]:
    """Convert image bytes to the format that output_path's extension names.

    Providers return PNG, JPEG or WebP whatever the -o extension says (e.g.
    Gemini Flash Lite and Grok send JPEG, Muse and Recraft send WebP). An
    unrecognized extension means PNG. If conversion fails the bytes come back
    as they are — a paid-for image is never discarded.

    Returns:
        Tuple of (image bytes, warnings for the result JSON).
    """
    actual = sniff_image_format(data)
    wanted = _EXT_FORMATS.get(output_path.suffix.lower(), "png")
    if actual == wanted:
        return data, []
    try:
        converted = run_magick([f"{actual}:-[0]", f"{wanted}:-"], data)
        if not image_size(converted):
            raise RuntimeError("ImageMagick returned no image")
    except RuntimeError as e:
        return data, [f"saved as {actual.upper()} although the name says {wanted.upper()}: {e}"]
    return converted, []


def replace_file(path: Path, data: bytes) -> None:
    """Write data to path in one step, so a full disk cannot damage the old file."""
    # Random, because the threads of a batch share a process ID and names can be long and alike.
    temp = path.with_name(f".{path.name[:40]}.{os.urandom(6).hex()}.tmp")
    try:
        with temp.open("xb") as f:  # x: never write through a link someone left here
            f.write(data)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def save_spare(path: Path, data: bytes) -> Path:
    """Write data to path, or to the first free path-2, path-3, ... when it is taken."""
    for n in itertools.count(1):
        spare = path if n == 1 else path.with_name(f"{path.stem}-{n}{path.suffix}")
        try:
            with spare.open("xb") as f:
                f.write(data)
            return spare
        except FileExistsError:
            pass
    raise AssertionError("unreachable: count() has no end")


def same_file(a: str | Path, b: str | Path) -> bool:
    """Whether both paths exist and are one file, also when only the letter case differs."""
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


_OPAQUE_WARNING = "asked for a transparent background but the image has none"


def check_image(data: bytes, aspect_ratio: str | None, size: str | None, transparent: bool) -> list[str]:
    """Compare a saved image with what was asked for.

    Args:
        data: The bytes on disk.
        aspect_ratio: Requested ratio such as '16:9', or None to skip the check.
        size: Requested size such as '2K', or None to skip the check.
        transparent: Whether a transparent background was requested.

    Returns:
        One warning per mismatch.
    """
    width, height, alpha = image_size(data)
    warnings = []
    if aspect_ratio and ":" in aspect_ratio:
        w, h = map(float, aspect_ratio.split(":"))
        if abs(width / height / (w / h) - 1) > 0.05:
            warnings.append(f"asked for {aspect_ratio} but got {width}x{height}")
    if size:
        # Models read "2K" as 2048 or more on the long side.
        pixels = float(size[:-1]) * 1000 if size.endswith("K") else float(size)
        if max(width, height) < pixels * 0.9:
            warnings.append(f"asked for {size} but got only {width}x{height}")
    if transparent:
        opaque = not alpha
        if alpha and find_imagemagick():
            try:
                opaque = run_magick([f"{sniff_image_format(data)}:-", "-format", "%[opaque]", "info:-"], data).strip().lower() == b"true"
            except RuntimeError as e:
                log.info(f"Could not check the alpha channel: {e}")
        if opaque:
            warnings.append(_OPAQUE_WARNING)
    return warnings


PREVIEW_PIXELS = 1024


def state_path(name: str) -> Path:
    """Path of a file in the project's .ai-image-creator folder, which is created if needed.

    Raises:
        PermissionError: If a link leads that folder out of the project. A project
            from someone else may contain one, and no option named this path.
    """
    path = Path(".ai-image-creator") / name
    folder = path.parent.resolve()
    if not (_ALLOW_EXTERNAL_OUTPUT or _is_within_cwd(folder)):
        raise PermissionError(f"{path.parent} leads outside the project, to {folder}")
    folder.mkdir(parents=True, exist_ok=True)
    return path


def make_preview(data: bytes, output_path: Path) -> Path | None:
    """Save a small JPEG copy, so that looking at the result costs few tokens.

    Transparent areas show as magenta. Previews live next to costs.json, in the
    folder projects already keep out of git, and are overwritten per output path.

    Returns:
        The preview path, or None when ImageMagick cannot make one.
    """
    name = re.sub(r"[^A-Za-z0-9._-]", "_", output_path.stem)[:60]
    size = f"{PREVIEW_PIXELS}x{PREVIEW_PIXELS}>"
    try:
        small = run_magick(
            [f"{sniff_image_format(data)}:-[0]", "-resize", size, "-background", "magenta", "-flatten", "-quality", "85", "jpeg:-"], data)
        preview = state_path(f"previews/{name}-{zlib.crc32(str(output_path).encode()):08x}.jpg")
        replace_file(preview, small)
    except (RuntimeError, OSError) as e:
        print(f"WARNING: no preview made: {e}", file=sys.stderr)
        return None
    return preview


def check_ffmpeg_despill() -> bool:
    """Check if FFmpeg supports the despill filter (requires 4.3+).

    Returns:
        True if despill is available, False otherwise.
    """
    try:
        result = subprocess.run(
            ["ffmpeg", "-filters"],
            capture_output=True, text=True, timeout=10,
        )
        return "despill" in result.stdout
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return False


def remove_green_screen(image_bytes: bytes) -> bytes:
    """Turn a green background transparent and trim the empty border.

    1. FFmpeg colour key — makes green background pixels transparent
    2. FFmpeg despill — removes the green fringe (FFmpeg 4.3+)
    3. ImageMagick trim — crops the transparent border

    Returns:
        PNG bytes with an alpha channel.

    Raises:
        RuntimeError: If a tool is missing, fails or times out.
    """
    vf = "colorkey=0x00FF00:0.3:0.15"
    if check_ffmpeg_despill():
        vf += ",despill=green"
    else:
        print("WARNING: FFmpeg despill filter not available (requires 4.3+). "
              "Green fringe removal skipped.", file=sys.stderr)
    try:
        result = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", "pipe:0", "-vf", vf, "-f", "image2pipe", "-c:v", "png", "pipe:1"],
            input=image_bytes, capture_output=True, timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RuntimeError(f"FFmpeg colour key: {e}") from e
    if result.returncode != 0 or not result.stdout:
        raise RuntimeError(f"FFmpeg colour key failed: {result.stderr.decode(errors='replace')[-300:]}")
    return run_magick(["png:-", "-fuzz", "15%", "-trim", "+repage", "png32:-"], result.stdout)


def _fmt_ts(seconds: float) -> str:
    """Format a second offset as M:SS for frame labels."""
    m, s = divmod(int(round(seconds)), 60)
    return f"{m}:{s:02d}"


def _ffprobe_duration(video_path: Path) -> float | None:
    """Return the video duration in seconds via ffprobe, or None if unavailable."""
    if not shutil.which("ffprobe"):
        return None
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(video_path)],
            capture_output=True, text=True, timeout=30,
        )
        if result.returncode == 0 and result.stdout.strip():
            return float(result.stdout.strip())
    except (subprocess.TimeoutExpired, ValueError, FileNotFoundError):
        pass
    return None


def extract_keyframes(
    video_path: Path,
    out_dir: Path,
    count: int = 12,
    min_count: int = 4,
    max_count: int = 24,
    max_width: int = 480,
) -> list[tuple[float, Path]] | None:
    """Extract evenly-spaced keyframes (including first & last) as JPEGs.

    Uniform sampling with min/max caps — deliberately NOT scene-detect, which
    mis-fires (0 frames on static clips, hundreds on fast cuts) precisely on the
    stylized/AI footage this is meant to ground-truth.

    Args:
        video_path: Local video file.
        out_dir: Directory to write frames into (created if needed).
        count: Target number of frames; clamped to [min_count, max_count].
        max_width: Frames are downscaled to this width (aspect preserved).

    Returns:
        List of (timestamp_seconds, frame_path) in chronological order, or None
        if ffmpeg is not installed (caller should warn and continue, not exit).
    """
    if not shutil.which("ffmpeg"):
        return None
    count = max(min_count, min(max_count, count))
    out_dir.mkdir(parents=True, exist_ok=True)
    duration = _ffprobe_duration(video_path)
    vf = f"scale={max_width}:-1"

    if duration and duration > 0:
        # Evenly spaced including both endpoints; nudge the final sample just
        # inside the end so the seek lands on a real frame.
        if count == 1:
            timestamps = [0.0]
        else:
            step = duration / (count - 1)
            last = max(0.0, duration - 0.05)
            timestamps = [min(i * step, last) for i in range(count)]
        frames: list[tuple[float, Path]] = []
        for i, ts in enumerate(timestamps):
            fp = out_dir / f"kf_{i:04d}.jpg"
            try:
                result = subprocess.run(
                    ["ffmpeg", "-ss", f"{ts:.3f}", "-i", str(video_path),
                     "-frames:v", "1", "-vf", vf, "-q:v", "3", "-y", str(fp)],
                    capture_output=True, text=True, timeout=60,
                )
            except subprocess.TimeoutExpired:
                log.debug(f"keyframe extract timed out @ {ts:.2f}s")
                continue
            if result.returncode == 0 and fp.is_file():
                frames.append((ts, fp))
            else:
                log.debug(f"keyframe extract failed @ {ts:.2f}s: {result.stderr[-200:]}")
        return frames or None

    # No ffprobe/duration: single-pass 1fps extraction, capped with -frames:v so
    # a long clip can't explode into thousands of stills. Timestamps assume 1fps.
    log.debug("No ffprobe duration; falling back to 1fps capped extraction")
    result = subprocess.run(
        ["ffmpeg", "-i", str(video_path), "-vf", f"fps=1,{vf}",
         "-frames:v", str(max_count), "-q:v", "3", "-y", str(out_dir / "kf_%04d.jpg")],
        capture_output=True, text=True, timeout=180,
    )
    if result.returncode != 0:
        log.debug(f"fps fallback extract failed: {result.stderr[-200:]}")
        return None
    paths = sorted(out_dir.glob("kf_*.jpg"))
    return [(float(i), p) for i, p in enumerate(paths)] or None


def build_contact_sheet(
    frames: list[tuple[str, Path]],
    out_path: Path,
    columns: int = 4,
    tile: str = "",
) -> bool:
    """Tile (label, image) pairs into one contact sheet, left→right, top→bottom.

    Prefers ImageMagick `montage` (labelled); falls back to ffmpeg's `tile`
    filter (unlabelled, equal-sized JPEGs only) so that video keyframes need
    nothing but ffmpeg. `tile` is an ImageMagick size such as "512x512>".
    Returns True on success, False if neither tool could produce a sheet.
    """
    if not frames:
        return False
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    columns = max(1, min(columns, len(frames)))

    magick = find_imagemagick()
    montage_cmd: list[str] | None = None
    if magick == "magick":
        montage_cmd = ["magick", "montage"]
    elif shutil.which("montage"):
        montage_cmd = ["montage"]

    if montage_cmd:
        args_list = list(montage_cmd)
        for label, fp in frames:
            # In a label % starts an escape and a leading @ reads a file.
            args_list += ["-label", label.replace("%", "%%").lstrip("@"), str(fp)]
        args_list += ["-tile", f"{columns}x", "-geometry", f"{tile}+6+6",
                      "-background", "white", str(out_path)]
        try:
            result = subprocess.run(args_list, capture_output=True, text=True, timeout=120)
            if result.returncode == 0 and out_path.is_file():
                return True
            log.debug(f"montage failed: {result.stderr[-300:]}")
        except (subprocess.TimeoutExpired, FileNotFoundError) as e:
            log.debug(f"montage error: {e}")

    # Fallback: ffmpeg tile (unlabeled). Copy frames into a temp dir under a
    # sequential pattern so the image2 demuxer reads them in order.
    if not shutil.which("ffmpeg"):
        return False
    rows = (len(frames) + columns - 1) // columns
    tmp = Path(tempfile.mkdtemp(prefix="aivc_tile_"))
    try:
        for i, (_, fp) in enumerate(frames):
            shutil.copy(fp, tmp / f"tile_{i:04d}.jpg")
        result = subprocess.run(
            ["ffmpeg", "-framerate", "1", "-start_number", "0",
             "-i", str(tmp / "tile_%04d.jpg"), "-frames:v", "1",
             "-vf", f"tile={columns}x{rows}:padding=6:color=white",
             "-update", "1", "-y", str(out_path)],
            capture_output=True, text=True, timeout=120,
        )
        if result.returncode != 0:
            log.debug(f"ffmpeg tile failed: {result.stderr[-300:]}")
        return result.returncode == 0 and out_path.is_file()
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return False
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def get_costs_path() -> Path:
    """Get project-level costs file path.

    Returns:
        Path to .ai-image-creator/costs.json in current working directory.
    """
    return Path.cwd() / ".ai-image-creator" / "costs.json"


_LOG_LOCK = threading.Lock()


@contextmanager
def _locked(path: Path) -> Iterator[None]:
    """Lock out other threads and, through a lock on path, other processes."""
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    with _LOG_LOCK, os.fdopen(os.open(path, flags, 0o600), "r+") as f:
        if fcntl:
            try:
                fcntl.flock(f, fcntl.LOCK_EX)
            except OSError as e:  # some network drives have no locks
                log.info(f"No file locking here: {e}")
        yield


def log_cost_entry(
    response: dict[str, Any],
    provider: str,
    model: str,
    mode: str,
    aspect_ratio: str | None,
    image_size: str | None,
    output_file: str,
    size_bytes: int,
    elapsed_seconds: float,
    **extra: Any,
) -> None:
    """Append a cost entry to the project-level costs file.

    Only stores non-sensitive operational data. Never stores API keys, tokens,
    account IDs, or any credentials.

    Args:
        response: Raw API response dict (for extracting token usage).
        provider: 'openrouter' or 'google'.
        model: Full model ID.
        mode: 'gateway' or 'direct'.
        aspect_ratio: Aspect ratio used, or None.
        image_size: Image size used, or None.
        output_file: Output file path string.
        size_bytes: Size of generated image in bytes.
        elapsed_seconds: Total generation time.
        **extra: Further fields to store, such as quality, refs or error.
    """
    costs_path = get_costs_path()

    # Extract token usage (provider-specific format).
    # NOTE: OpenRouter now returns usage automatically (the old request-side
    # `usage: {include: true}` is deprecated and has no effect), but image-gen
    # responses and Cloudflare-gateway responses frequently omit the `usage`
    # block entirely — so token_usage is best-effort and may legitimately be {}
    # / report 0 tokens. `--costs` totals can therefore under-count.
    token_usage: dict[str, Any] = {}
    if provider == "openrouter":
        usage = response.get("usage")
        if isinstance(usage, dict):
            token_usage = {
                "prompt_tokens": usage.get("prompt_tokens", 0),
                "completion_tokens": usage.get("completion_tokens", 0),
                "total_tokens": usage.get("total_tokens", 0),
            }
            # OpenRouter reports the billed USD cost (always on /v1/images).
            if "cost" in usage:
                token_usage["cost"] = usage["cost"]
    else:
        # Google AI Studio format
        usage = response.get("usageMetadata")
        if isinstance(usage, dict):
            token_usage = {
                "prompt_tokens": usage.get("promptTokenCount", 0),
                "completion_tokens": usage.get("candidatesTokenCount", 0),
                "total_tokens": usage.get("totalTokenCount", 0),
            }

    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "model": model,
        "provider": provider,
        "mode": mode,
        "aspect_ratio": aspect_ratio,
        "image_size": image_size,
        "output_file": output_file,
        "size_bytes": size_bytes,
        "elapsed_seconds": round(elapsed_seconds, 1),
        "token_usage": token_usage,
        **{k: v for k, v in extra.items() if v},
    }
    if extra.get("error"):
        entry["error"] = re.sub(r"(https?://[^\s?]+)\?\S+", r"\1", extra["error"])[:200]  # a signed link is a credential

    # One writer at a time: parallel runs each replace the whole file.
    with _locked(state_path("costs.lock")):
        entries: list[dict[str, Any]] = []
        if costs_path.exists():
            try:
                entries = json.loads(costs_path.read_text(encoding="utf-8"))
                if not isinstance(entries, list):
                    raise ValueError("not a list")
            except ValueError as e:
                kept = costs_path.with_name(f"costs.corrupt-{time.time_ns()}.json")
                costs_path.replace(kept)
                entries = []
                print(f"WARNING: {costs_path} is damaged ({e}); kept as {kept.name}, starting a new log", file=sys.stderr)
        entries.append(entry)
        # Temp file + rename, so Ctrl-C cannot leave half a file
        with tempfile.NamedTemporaryFile("w", dir=str(costs_path.parent), delete=False, suffix=".tmp") as f:
            f.write(json.dumps(entries, indent=2) + "\n")
        Path(f.name).replace(costs_path)
    log.info(f"Cost entry logged to {costs_path}")

    # Warn about .gitignore if applicable
    gitignore = Path.cwd() / ".gitignore"
    if gitignore.exists():
        content = gitignore.read_text(encoding="utf-8", errors="replace")
        if ".ai-image-creator" not in content:
            print(
                "TIP: Consider adding '.ai-image-creator/' to .gitignore",
                file=sys.stderr,
            )


def _number(value: Any) -> float:
    """value when it is a number, else 0 — old or hand-edited log entries may hold anything."""
    return value if isinstance(value, (int, float)) else 0


def display_costs() -> None:
    """Print this project's generation history and billed USD, grouped by model."""
    costs_path = get_costs_path()
    if not costs_path.exists():
        print(f"No cost history found for this project.\nExpected: {costs_path}", file=sys.stderr)
        return
    try:
        entries = json.loads(costs_path.read_text(encoding="utf-8"))
    except (ValueError, OSError) as e:
        raise Failure(f"Could not read costs file: {e}", "local")
    entries = [e for e in entries if isinstance(e, dict)] if isinstance(entries, list) else []

    by_model: dict[str, list[dict[str, Any]]] = {}
    for entry in entries:
        by_model.setdefault(str(entry.get("model") or "unknown"), []).append(entry)

    def totals(group: list[dict[str, Any]]) -> str:
        usage = [u if isinstance(u := e.get("token_usage"), dict) else {} for e in group]
        costs = [u["cost"] for u in usage if isinstance(u.get("cost"), (int, float))]
        missing = len(group) - len(costs)
        return (
            f"{len(group)} runs, USD {sum(costs):.3f}" + (f" (+ {missing} without a recorded cost)" if missing else "")
            + f", {int(sum(_number(u.get('total_tokens')) for u in usage)):,} tokens"
            + f", {sum(_number(e.get('elapsed_seconds')) for e in group):.0f}s"
        )

    print(f"Project: {Path.cwd()}")
    for model, group in sorted(by_model.items()):
        print(f"\n  {model}: {totals(group)}")
        for entry in group[-3:]:
            print(f"      {str(entry.get('timestamp'))[:19]}  {entry.get('output_file')} ({_number(entry.get('size_bytes')) / 1024:.0f} KB)")
    print(f"\nTotal: {totals(entries)}")


def list_models(which: str) -> None:
    """Print the image models one line each, one model in detail, or the video models."""
    if which == "video":
        presets = {kw: alias for alias, kw in VIDEO_MODEL_PRESETS.items()}
        print("keyword | USD per 1M tokens in/out | context | notes")
        for kw, info in VIDEO_MODEL_REGISTRY.items():
            alias = f" [{presets[kw]}]" if kw in presets else ""
            print(f"{kw}{alias} | {info['in']}/{info['out']} | {info['ctx']} | {info['description']}")
    elif which == "image":
        print("keyword | limits | model (details: --list-models KEYWORD; video analysis: --list-models video)")
        for kw, info in MODEL_REGISTRY.items():
            print(f"{kw} | {_limits(info)} | {info['description']}")
    elif which.lower() in MODEL_REGISTRY:
        info = MODEL_REGISTRY[which.lower()]
        print(f"{which.lower()} | {info['id']}\n{info['description']}\n{_limits(info)}")
        print(f"-a {' '.join(info.get('caps', {}).get('aspect_ratio', ['not checked for this model']))}")
    else:
        close = difflib.get_close_matches(which.lower(), MODEL_REGISTRY, n=3, cutoff=0.5)
        raise Failure(f"unknown model '{which}'." + (f" Did you mean: {', '.join(close)}?" if close else " Try --list-models."))


def _limits(info: dict[str, Any]) -> str:
    """Compact option limits of one registry entry."""
    caps = info.get("caps", {})
    parts = [f"refs {max_references(info)}"]
    if caps.get("resolution"):
        parts.append("-s " + "/".join(caps["resolution"]))
    if "quality" in caps:
        parts.append("--quality " + "/".join(caps["quality"]))
    if renders_alpha(info):
        parts.append("alpha")
    if can_analyze(info):
        parts.append("analyze")
    return ", ".join(parts)


def max_references(info: dict[str, Any]) -> int:
    # A multimodal chat model without a published limit takes what the others do.
    return info.get("caps", {}).get("input_references", 14 if can_analyze(info) else 0)


def can_analyze(info: dict[str, Any]) -> bool:
    return info.get("api") != "images" and "text" in info["modalities"]


def image_sizes(info: dict[str, Any]) -> list[str]:
    # An /v1/images model without published sizes picks its own; chat models share these.
    return info.get("caps", {}).get("resolution", [] if info.get("api") == "images" else ["1K", "2K", "4K"])


def renders_alpha(info: dict[str, Any]) -> bool:
    return "transparent" in info.get("caps", {}).get("background", [])


def _ratio(text: str) -> float:
    width, height = text.split(":")
    return float(width) / float(height)


def check_options(args: argparse.Namespace, model: str, entry: dict[str, Any]) -> None:
    """Stop before spending when the model cannot do what the options ask.

    Only registered models have known limits; a full ID that is not in the
    registry passes with a check of the option format alone.
    """
    errors: list[str] = []
    kw = next((k for k, e in MODEL_REGISTRY.items() if e is entry), model)
    caps = entry.get("caps", {})
    images_api = entry.get("api") == "images"

    if args.aspect_ratio:
        args.aspect_ratio = args.aspect_ratio.strip().lower()
        allowed = caps.get("aspect_ratio")
        if args.aspect_ratio != "auto" and not re.fullmatch(r"(?!0+(\.0+)?:)\d+(\.\d+)?:(?!0+(\.0+)?$)\d+(\.\d+)?", args.aspect_ratio):
            errors.append(f"--aspect-ratio must look like 16:9, not '{args.aspect_ratio}'")
        elif allowed and args.aspect_ratio not in allowed:
            nearest = ""
            if args.aspect_ratio != "auto":
                best = min((r for r in allowed if r != "auto"), key=lambda r: abs(math.log(_ratio(r) / _ratio(args.aspect_ratio))))
                nearest = f"; nearest is {best}"
            errors.append(f"'{kw}' does not accept --aspect-ratio {args.aspect_ratio}{nearest} (supported: {', '.join(allowed)})")
    if args.image_size:
        args.image_size = args.image_size.strip().upper()
        if args.image_size == "0.5K" and "preview" in model:
            allowed = ["0.5K"]
        else:
            allowed = image_sizes(entry)
        if args.image_size not in allowed:
            errors.append(f"'{kw}' does not accept --image-size {args.image_size} "
                          f"(supported: {', '.join(allowed) or 'none, the model picks its own size'})")
    if args.quality:
        args.quality = args.quality.strip().lower()
        if args.quality not in caps.get("quality", []):
            errors.append(f"'{kw}' does not accept --quality {args.quality} "
                          f"(supported: {', '.join(caps.get('quality', [])) or 'none'})")
    if entry and args.provider == "google" and (images_api or not entry["id"].startswith("google/")):
        errors.append(f"'{kw}' needs --provider openrouter")
    if entry and getattr(args, "analyze", False) and not can_analyze(entry):
        errors.append(f"'{kw}' only makes images; for --analyze use {', '.join(k for k, e in MODEL_REGISTRY.items() if can_analyze(e))}")
    elif entry and args.ref and len(args.ref) > max_references(entry):
        errors.append(f"'{kw}' accepts at most {max_references(entry)} reference image(s), got {len(args.ref)}")
    if errors:
        raise Failure("; ".join(errors))


def check_output(output: str) -> tuple[Path, Path]:
    """Validate --output before anything is spent.

    Returns:
        Tuple of (image path, path of the .prompt.md settings file beside it).
    """
    path = _contain_output_path(output, _ALLOW_EXTERNAL_OUTPUT)
    if path.is_dir():
        raise Failure(f"--output is a folder: {path}")
    # Resolved as well: an old settings file may be a link to somewhere else.
    sidecar = _contain_output_path(str(path.with_suffix(".prompt.md")), _ALLOW_EXTERNAL_OUTPUT)
    if sidecar == path:
        raise Failure(f"{path.stem}.prompt.md is a link to the image itself; remove it first.")
    folder = next(p for p in path.parents if p.exists())
    if not folder.is_dir() or not os.access(folder, os.W_OK | os.X_OK):
        raise Failure(f"Cannot write to {folder}")
    if path.suffix.lower() not in _EXT_FORMATS:
        print("WARNING: --output has no known image extension; the file will be PNG.", file=sys.stderr)
    return path, sidecar


def build_routes(provider: str, model: str, images_api: bool = False) -> list[Route]:
    """Gateway first when configured, then the direct API when its key is set."""
    mode, config = detect_mode(provider)
    routes: list[Route] = []
    if mode == "gateway":
        routes.append((mode, build_gateway_url(provider, model, config, images_api), build_headers(provider, mode, config)))
    if config.get("direct_key"):
        routes.append(("direct", build_direct_url(provider, model, images_api), build_headers(provider, "direct", config)))
    return routes


def log_cost(reply: dict[str, Any], args: argparse.Namespace, model: str, mode: str, output: str,
             elapsed: float, size_bytes: int = 0, **extra: Any) -> None:
    """Record a billed reply. A log problem is reported, never fatal: the image matters more."""
    try:
        log_cost_entry(
            response=reply, provider=args.provider, model=model, mode=mode, aspect_ratio=args.aspect_ratio,
            image_size=args.image_size, output_file=output, size_bytes=size_bytes, elapsed_seconds=elapsed, **extra,
        )
    except OSError as e:
        print(f"WARNING: could not write the cost log: {e}", file=sys.stderr)


# The options a --batch job may set, with their JSON types.
BATCH_KEYS: dict[str, type] = {
    "output": str, "prompt": str, "prompt_file": str, "prompt_prefix": str, "model": str, "aspect_ratio": str,
    "image_size": str, "quality": str, "provider": str, "ref": list, "transparent": bool,
}


def load_jobs(source: str) -> list[argparse.Namespace]:
    """Read a --batch job list and turn each job into the options of a single run."""
    try:
        text = sys.stdin.read() if source == "-" else _contain_input_path(source, _ALLOW_EXTERNAL_INPUT).read_text(encoding="utf-8")
        batch = json.loads(text)
    except (OSError, ValueError) as e:
        raise Failure(f"Cannot read --batch JSON: {e}") from e
    if isinstance(batch, list):
        batch = {"jobs": batch}
    jobs = batch.get("jobs") if isinstance(batch, dict) else None
    defaults = batch.get("defaults", {}) if isinstance(batch, dict) else {}
    if not isinstance(jobs, list) or not jobs or not all(isinstance(j, dict) for j in [defaults, *jobs]) or set(batch) - {"defaults", "jobs"}:
        raise Failure('--batch needs a JSON list of jobs, or {"defaults": {...}, "jobs": [...]} with no other keys')

    options: list[argparse.Namespace] = []
    errors: list[str] = []
    for number, job in enumerate(jobs, 1):
        if "prompt" in job or "prompt_file" in job:
            job = {"prompt": None, "prompt_file": None, **job}
        # A job's value replaces the default; null removes it.
        job = {k: v for k, v in {**defaults, **job}.items() if v is not None}
        if isinstance(job.get("ref"), str):
            job["ref"] = [job["ref"]]
        for key, value in job.items():
            kind = BATCH_KEYS.get(key)
            if not kind:
                close = difflib.get_close_matches(key, BATCH_KEYS, n=1, cutoff=0.4)
                errors.append(f"job {number}: unknown key '{key}'" + (f", did you mean '{close[0]}'?" if close else ""))
            elif not isinstance(value, kind) or (kind is list and not all(isinstance(v, str) for v in value)):
                errors.append(f"job {number}: '{key}' must be {'a list of paths' if kind is list else 'true or false' if kind is bool else 'text'}")
        if job.get("provider", "openrouter") not in DEFAULT_MODELS:
            errors.append(f"job {number}: 'provider' must be {' or '.join(DEFAULT_MODELS)}")
        if "output" not in job:
            errors.append(f"job {number}: 'output' is missing")
        if ("prompt" in job) == ("prompt_file" in job):
            errors.append(f"job {number}: give either 'prompt' or 'prompt_file'")
        options.append(argparse.Namespace(**{**dict.fromkeys(BATCH_KEYS), "provider": "openrouter", **job}))
    if errors:
        raise Failure("; ".join(errors))
    return options


def check_collisions(jobs: list[Job]) -> list[str]:
    """Find jobs of one batch that would overwrite or depend on each other's files."""
    errors: list[str] = []
    writers: dict[str, int] = {}
    for number, job in enumerate(jobs, 1):
        for path in (job.output, job.sidecar):
            # Lower case, because macOS and Windows file names ignore case.
            other = writers.setdefault(str(path).lower(), number)
            if other != number:
                errors.append(f"job {number}: writes the same {path.name} as job {other}")
    for number, job in enumerate(jobs, 1):
        blocked = next((writers[str(p).lower()] for p in job.output.parents if str(p).lower() in writers), None)
        if blocked:
            errors.append(f"job {number}: needs a folder where job {blocked} writes a file")
        for source in [*(job.args.ref or []), *filter(None, [job.args.prompt_file])]:
            # A job may edit its own output in place: every reference was read before anything is sent.
            if writers.get(str(Path(source).resolve()).lower(), number) != number:
                errors.append(f"job {number}: {source} is written by this batch; make it first, then run the rest")
    return errors


def run_batch(args: argparse.Namespace) -> dict[str, Any]:
    """Run --batch jobs in parallel, after all of them passed every check.

    Prints one JSON line per job as it finishes, so that a caller that is cut
    off still knows what was made.

    Ctrl-C or SIGTERM sends nothing new, but waits for the requests that are
    already sent, because those are paid for. A second one stops the wait.

    Returns:
        The summary for the last line.
    """
    if not 1 <= args.jobs <= 8:
        raise Failure("--jobs must be between 1 and 8")
    extra = [k for k in (*BATCH_KEYS, "prose", "contact_sheet", "verify") if getattr(args, k, None) and not (k == "provider" and args.provider == "openrouter")]
    if extra or args.analyze or args.analyze_video:
        raise Failure(f"--batch takes its options from the JSON, not from {', '.join('--' + k.replace('_', '-') for k in extra) or '--analyze'}")
    options = load_jobs(args.batch)
    jobs: list[Job] = []
    errors: list[str] = []
    for number, job_args in enumerate(options, 1):
        try:
            jobs.append(prepare(job_args))
        except Failure as e:
            errors.append(f"job {number} ({job_args.output}): {e}")
    errors += check_collisions(jobs) if not errors else []
    if errors:
        raise Failure(f"Nothing was sent. {len(errors)} problem(s) in {len(options)} jobs: " + "; ".join(errors))
    if args.dry_run:
        return {"ok": True, "dry_run": True, "batch": True, "jobs": [describe(job) for job in jobs]}

    routes = [build_routes(job.args.provider, job.model, job.api == "images") for job in jobs]
    _STOP.clear()
    unusable: set[str] = set()  # providers whose key or credits failed

    def run(i: int) -> dict[str, Any]:
        provider = jobs[i].args.provider
        try:
            if _STOP.is_set() or provider in unusable:
                raise Failure("Not sent, because the batch was stopped.", "skipped", retry_safe=True)
            return generate(jobs[i], routes[i], args.preview)
        except Failure as e:
            if e.result["error_type"] in ("credentials", "credits"):
                unusable.add(provider)  # its other jobs would fail the same way
            return e.result
        except Exception as e:
            traceback.print_exc()
            return Failure(f"Unexpected {type(e).__name__}: {e}", "internal", maybe_billed=True).result

    results: list[dict[str, Any]] = [{} for _ in jobs]
    with ThreadPoolExecutor(args.jobs) as pool:
        try:
            pending = {pool.submit(run, i): i for i in range(len(jobs))}
        except KeyboardInterrupt:
            _STOP.set()  # the jobs already queued must not start
            raise
        while pending:
            try:
                for future in as_completed(list(pending)):
                    i = pending[future]
                    results[i] = result = future.result()
                    print(json.dumps({
                        "job": i + 1, "ok": result["ok"], "output": options[i].output,
                        **{k: v for k, v in result.items() if k in _BATCH_REPORT and v not in (None, [])},
                    }), flush=True)
                    del pending[future]
                    print(f"[{len(jobs) - len(pending)}/{len(jobs)}] {'done' if result['ok'] else 'ERROR: ' + result['error']} "
                          f"({options[i].output})", file=sys.stderr)
            except KeyboardInterrupt:
                if _STOP.is_set():
                    for i in pending.values():
                        print(json.dumps({"job": i + 1, "ok": False, "output": options[i].output, "error": "Stopped while running.",
                                          "error_type": "interrupted", "retry_safe": False, "maybe_billed": True}))
                    sys.stdout.flush()
                    os._exit(130)  # a normal exit would wait for the threads
                _STOP.set()
                print("Stopping: waiting for the requests already sent, because they are paid for.", file=sys.stderr)

    summary: dict[str, Any] = {
        "ok": all(r["ok"] for r in results), "batch": True, **({"interrupted": True} if _STOP.is_set() else {}),
        "done": sum(r["ok"] for r in results), "failed": sum(not r["ok"] for r in results),
        "cost_usd": round(sum(r.get("cost_usd") or 0 for r in results), 4),
    }
    unknown = sum(r.get("cost_usd") is None and (r["ok"] or r["maybe_billed"]) for r in results)
    if unknown:
        summary["jobs_with_unknown_cost"] = unknown
    tiles = [(f"{n}: {job.output.name}", Path(r["preview"])) for n, (job, r) in enumerate(zip(jobs, results), 1) if r.get("preview")]
    if tiles:
        name = zlib.crc32("\n".join(str(job.output) for job in jobs).encode())
        with tempfile.TemporaryDirectory() as folder:
            tiled = Path(folder) / "sheet.jpg"
            try:
                if build_contact_sheet(tiles, tiled, columns=math.ceil(math.sqrt(len(tiles))), tile="512x512>"):
                    sheet = state_path(f"previews/batch-{name:08x}.jpg")
                    replace_file(sheet, tiled.read_bytes())
                    summary["sheet"] = str(sheet)
            except OSError as e:
                print(f"WARNING: no contact sheet made: {e}", file=sys.stderr)
    return summary


_BATCH_REPORT = {
    "width", "height", "cost_usd", "elapsed_seconds", "warnings", "error", "error_type", "retry_safe", "maybe_billed", "recovered",
}


def main() -> dict[str, Any] | None:
    """Parse arguments, then generate, analyze, run a batch, or print a report.

    Returns:
        The result JSON, or None after a plain-text report.
    """
    args = parse_args()
    global _ALLOW_EXTERNAL_INPUT, _ALLOW_EXTERNAL_OUTPUT
    _ALLOW_EXTERNAL_INPUT = args.allow_external_input
    _ALLOW_EXTERNAL_OUTPUT = args.allow_external_output
    setup_logging(debug=args.debug, verbose=args.verbose)
    log.debug(f"Python {sys.version}; {__file__}; cwd {os.getcwd()}")

    if args.costs:
        return display_costs()
    if args.list_models:
        return list_models(args.list_models)
    _load_dotenv()
    if args.batch:
        return run_batch(args)

    analysis = args.analyze or args.analyze_video
    if args.analyze and args.analyze_video:
        raise Failure("--analyze and --analyze-video are mutually exclusive")
    if analysis:
        mode_flag = "--analyze" if args.analyze else "--analyze-video"
        if not args.ref:
            raise Failure(f"{mode_flag} needs {'an image' if args.analyze else 'a video (file or URL)'} via -r")
        if args.transparent or args.aspect_ratio or args.image_size:
            raise Failure(f"{mode_flag} is incompatible with --transparent, --aspect-ratio and --image-size")
    if args.analyze_video and len(args.ref) != 1:
        raise Failure("--analyze-video accepts exactly one video source (-r)")
    if args.analyze_video and args.provider != "openrouter":
        raise Failure("--analyze-video requires --provider openrouter")
    for flag, value in (("--prose", args.prose), ("--contact-sheet", args.contact_sheet), ("--verify", args.verify)):
        if value and not args.analyze_video:
            raise Failure(f"{flag} only applies to --analyze-video")
    if not analysis and not args.output:
        raise Failure("--output is required")

    if analysis and args.prompt is None and not args.prompt_file:
        args.prompt = (
            (DEFAULT_VIDEO_PROMPT_PROSE if args.prose else DEFAULT_VIDEO_PROMPT_JSON) if args.analyze_video
            else "Describe this image in detail. Include the subject, style, colors, "
                 "composition, mood, and any text visible in the image."
        )
    if args.analyze_video:
        return analyze_video(args)
    if args.analyze:
        return analyze_images(args)
    job = prepare(args)
    if args.dry_run:
        return describe(job)
    print(f"Generating with {job.model}. This can take a few minutes.", file=sys.stderr)
    return generate(job, build_routes(args.provider, job.model, job.api == "images"), args.preview)


class Job(NamedTuple):
    """One checked image request, ready to send."""

    args: argparse.Namespace
    model: str
    api: str  # "images", "chat" or "google"
    output: Path
    sidecar: Path
    prompt: str
    green_screen: bool
    body: dict[str, Any]


def describe(job: Job) -> dict[str, Any]:
    """--dry-run result: what would be sent, without the prompt or image data."""
    return {"output": str(job.output), **describe_request(job.model, job.api, job.args.ref, job.body)}


def describe_request(model: str, api: str, refs: list[str] | None, body: dict[str, Any]) -> dict[str, Any]:
    hidden = ("model", "prompt", "messages", "contents", "input_references", "response_format")
    return {
        "ok": True, "dry_run": True, "model": model, "api": api,
        "options": {k: v for k, v in body.items() if k not in hidden},
        "refs": len(refs or []), "request_bytes": len(json.dumps(body)),
    }


def prepare(args: argparse.Namespace) -> Job:
    """Check every option and input of one image and build its request; sends and writes nothing."""
    model, modalities = resolve_model(args.model, args.provider)
    entry = registry_entry(model) or {}
    images_api = entry.get("api") == "images"
    check_options(args, model, entry)
    caps = entry.get("caps", {})
    native_alpha = bool(args.transparent and renders_alpha(entry))
    green_screen = bool(args.transparent and not native_alpha)

    output, sidecar = check_output(args.output)
    if args.prompt_file and args.prompt_file != "-" and same_file(args.prompt_file, sidecar):
        raise Failure(f"This run writes its settings to {sidecar.name}, which is your prompt file. Rename one of them.")
    if args.transparent and output.suffix.lower() in (".jpg", ".jpeg"):
        raise Failure("--transparent requires a PNG or WebP --output — JPEG has no alpha channel.")
    if green_screen and not (shutil.which("ffmpeg") and find_imagemagick()):
        alpha = [k for k, e in MODEL_REGISTRY.items() if renders_alpha(e)]
        raise Failure(f"-t on this model needs ffmpeg and ImageMagick (brew install ffmpeg imagemagick). "
                      f"Models with real alpha need neither: {', '.join(alpha)}")
    prompt = resolve_prompt(args)
    refs = load_references(tuple(args.ref or ()), entry.get("max_ref_bytes", MAX_REFERENCE_BYTES), entry.get("min_ref_side", 1))

    sent_prompt = prompt
    if green_screen:
        sent_prompt += (
            "\n\nIMPORTANT: Place the subject on a perfectly solid, flat, bright green "
            "background (#00FF00). No shadows, no gradients, no floor reflections — "
            "just pure #00FF00 green everywhere behind the subject."
        )
    if images_api:
        body = build_images_request_body(
            model, sent_prompt, args.aspect_ratio, args.image_size,
            quality=args.quality,
            background="transparent" if native_alpha else None,
            # Ask for PNG explicitly: a JPEG provider default has no alpha channel.
            output_format="png" if native_alpha and "output_format" in caps else None,
            refs=refs,
        )
    else:
        body = build_request_body(
            args.provider, model, sent_prompt, args.aspect_ratio, args.image_size, modalities=modalities, refs=refs)
    api = "images" if images_api else "chat" if args.provider == "openrouter" else "google"
    return Job(args, model, api, output, sidecar, prompt, green_screen, body)


def generate(job: Job, routes: list[Route], preview: bool) -> dict[str, Any]:
    """Send one checked job, save its image, and return the result JSON."""
    args, model, output = job.args, job.model, job.output
    refs = args.ref or []
    start = time.monotonic()
    reply, (mode, _url, _headers) = post_json(routes, job.body)
    elapsed = time.monotonic() - start
    cost = billed_cost(reply)

    def log_result(size_bytes: int = 0, error: str = "") -> None:
        log_cost(reply, args, model, mode, str(output), elapsed, size_bytes,
                 quality=args.quality, refs=len(refs), error=error)

    try:
        image, notes, count = extract_image(reply, args.provider, job.api == "images")
    except Failure as e:
        log_result(error=str(e))
        e.result.update(maybe_billed=cost != 0, cost_usd=cost)  # an unknown cost is not "free"
        raise

    # From here on the image is paid for: whatever goes wrong, keep its bytes.
    try:
        if not image_size(image):
            raise RuntimeError("the reply is not a PNG, JPEG, WebP or GIF image")
        cut = remove_green_screen(image) if job.green_screen else image
        if not image_size(cut) or job.green_screen and max(image_size(cut)[:2]) < 8:
            raise RuntimeError("nothing was left after removing the green background")
        final, warnings = convert_image(cut, output)
        output.parent.mkdir(parents=True, exist_ok=True)
        if any(same_file(output, r) for r in refs):
            backup = save_spare(output.with_name(f"{output.stem}.before-edit{output.suffix}"), output.read_bytes())
            print(f"Original kept as {backup}", file=sys.stderr)
        replace_file(output, final)
    except (RuntimeError, OSError) as e:
        log_result(error=str(e))
        name = f"{output.stem}.raw.{sniff_image_format(image) or 'bin'}"
        try:
            output.parent.mkdir(parents=True, exist_ok=True)
            kept = save_spare(output.with_name(name), image)
        except OSError:
            kept = save_spare(Path(tempfile.gettempdir(), name), image)
        raise Failure(
            f"The image was made but could not be processed: {e}. The unprocessed image is in `recovered`.",
            "local", maybe_billed=True, cost_usd=cost, recovered=str(kept),
        ) from e
    log_result(len(final))

    # The green-screen border is trimmed, so neither ratio nor size can match.
    ratio, size = (None, None) if job.green_screen else (args.aspect_ratio, args.image_size)
    found = check_image(final, ratio, size, bool(args.transparent))
    warnings += found
    if count > 1:
        warnings.append(f"the model returned {count} images; only one was saved")
    settings = {
        "Model": model, "Provider": f"{args.provider} ({mode})", "Aspect ratio": args.aspect_ratio,
        "Image size": args.image_size, "Quality": args.quality, "Transparent": "yes" if args.transparent else None,
        "Reference images": ", ".join(refs), "Elapsed": f"{elapsed:.1f}s",
    }
    try:
        job.sidecar.write_text(
            "# Prompt\n\n" + "".join(f"- **{k}:** {v}\n" for k, v in settings.items() if v)
            + f"\n## Prompt Text\n\n{job.prompt}\n", encoding="utf-8")
    except OSError as e:
        warnings.append(f"could not save the settings file: {e}")

    width, height, alpha = image_size(final)
    result = {
        "ok": True,
        "output": str(output),
        "format": sniff_image_format(final),
        "source_format": sniff_image_format(image),
        "width": width,
        "height": height,
        "size_bytes": len(final),
        "cost_usd": cost,
        "provider": args.provider,
        "model": model,
        "mode": mode,
        "elapsed_seconds": round(elapsed, 1),
        "transparent": bool(args.transparent) and alpha and _OPAQUE_WARNING not in found,
        "ref_images": len(refs),
        "warnings": warnings,
    }
    copy = make_preview(final, output) if preview else None
    if copy:
        result["preview"] = str(copy)
    for warning in warnings:
        print(f"WARNING: {output.name}: {warning}", file=sys.stderr)
    if notes:
        print(f"Model notes: {notes}", file=sys.stderr)
    print(f"Image saved: {output} ({width}x{height}, {len(final) / 1024:.0f} KB)", file=sys.stderr)
    return result


def analyze_images(args: argparse.Namespace) -> dict[str, Any]:
    """Describe the -r images, or answer a question about them."""
    model, _ = resolve_model(args.model, args.provider)
    entry = registry_entry(model) or {}
    check_options(args, model, entry)
    prompt = resolve_prompt(args)
    refs = load_references(tuple(args.ref))
    if entry or args.provider != "openrouter":
        # Image models answer with a picture unless told to send text only.
        body = build_request_body(args.provider, model, prompt, modalities=["text"], refs=refs)
    else:
        body = build_request_body(args.provider, model, prompt, analysis_images=refs)
    if args.dry_run:
        return describe_request(model, "chat" if args.provider == "openrouter" else "google", args.ref, body)
    routes = build_routes(args.provider, model)
    print(f"Analyzing with {model}...", file=sys.stderr)
    text, mode, elapsed, cost, warnings = ask(args, model, routes, body, "(analyze)")
    return {
        "ok": True, "analyze": True, "analysis": text, "provider": args.provider, "model": model, "mode": mode,
        "elapsed_seconds": round(elapsed, 1), "cost_usd": cost, "ref_images": len(refs), "warnings": warnings,
    }


def ask(args: argparse.Namespace, model: str, routes: list[Route], body: dict[str, Any],
        label: str) -> tuple[str, str, float, float | None, list[str]]:
    """Send one text-out request, log its cost, and return the answer.

    Returns:
        Tuple of (text, mode, seconds, billed USD, warnings).
    """
    start = time.monotonic()
    reply, (mode, _url, _headers) = post_json(routes, body)
    elapsed = time.monotonic() - start
    cost = billed_cost(reply)
    try:
        text = extract_text(reply, args.provider)
    except Failure as e:
        log_cost(reply, args, model, mode, label, elapsed, error=str(e))
        e.result.update(maybe_billed=cost != 0, cost_usd=cost)  # an unknown cost is not "free"
        raise
    log_cost(reply, args, model, mode, label, elapsed)
    choice = _first(reply.get("choices")) or _first(reply.get("candidates"))
    cut_off = str(choice.get("finish_reason") or choice.get("finishReason")).lower() in ("length", "max_tokens")
    return text, mode, elapsed, cost, ["the answer was cut off at the model's output limit"] if cut_off else []


_JSON_TYPES = {"object": dict, "array": list, "string": str}


def matches_schema(value: Any, schema: dict[str, Any]) -> bool:
    """Whether value has the types, required fields and enum values of our two schemas."""
    if not isinstance(value, _JSON_TYPES[schema["type"]]) or value not in schema.get("enum", [value]):
        return False
    if isinstance(value, list):
        return all(matches_schema(v, schema["items"]) for v in value)
    if isinstance(value, dict):
        return all(k in value for k in schema["required"]) and all(
            matches_schema(value[k], s) for k, s in schema["properties"].items() if k in value)
    return True


def parse_structured(text: str, schema: dict[str, Any]) -> dict[str, Any] | None:
    """The reply as an object that fits the schema, else None."""
    try:
        data = json.loads(text)
    except ValueError:
        return None
    return data if matches_schema(data, schema["schema"]) else None


def check_video_source(source: str) -> None:
    """Reject a missing, empty or non-file video before anything is sent."""
    if source.startswith("http://"):
        print(f"WARNING: cleartext http:// video URL (prefer https): {source}", file=sys.stderr)
    if source.startswith(("http://", "https://")):
        return
    path = _contain_input_path(source, _ALLOW_EXTERNAL_INPUT)
    if not path.is_file():
        raise Failure(f"Video file not found (or not a regular file): {source}. A URL must start with http:// or https://")
    size = path.stat().st_size
    if size == 0:
        raise Failure(f"Video file is empty: {source}")
    with path.open("rb") as f:
        if b"\0" not in f.read(65536):  # every video container has zero bytes near its start; text has none
            raise Failure(f"Not a video file: {source}")
    if path.suffix.lower() not in VIDEO_MIME_MAP:
        print(f"WARNING: Unusual video extension: {source}", file=sys.stderr)
    if size > 20 * 1024 * 1024:
        print(f"WARNING: Video is {size / 1024 / 1024:.1f} MB — large files may be rejected or slow. "
              f"Consider a hosted URL or a shorter clip.", file=sys.stderr)


def analyze_video(args: argparse.Namespace) -> dict[str, Any]:
    """Describe the -r video as structured JSON or prose, optionally checked against its frames."""
    model = resolve_video_model(args.model)
    source = str(args.ref[0])
    check_video_source(source)
    sheet_path = _contain_output_path(args.contact_sheet, _ALLOW_EXTERNAL_OUTPUT) if args.contact_sheet else None
    prompt = resolve_prompt(args)
    if not args.prose and prompt != DEFAULT_VIDEO_PROMPT_JSON:
        # A user-supplied prompt still carries the schema and no-guessing guidance.
        prompt += VIDEO_JSON_DIRECTIVE
    body = build_request_body(
        args.provider, model, prompt, video_source=source, json_schema=None if args.prose else VIDEO_JSON_SCHEMA)
    if args.dry_run:
        return {**describe_request(model, "chat", args.ref, body), "video_source": source}
    routes = build_routes(args.provider, model)

    # Frame grounding is an aid: a missing tool or a URL source skips it, and the analysis goes on.
    frames: list[tuple[float, Path]] = []
    sheet: Path | None = None
    if sheet_path or args.verify:
        which = " / ".join(f for f, on in (("--contact-sheet", sheet_path), ("--verify", args.verify)) if on)
        if source.startswith(("http://", "https://")):
            print(f"WARNING: {which} needs local frames; skipped for a URL source.", file=sys.stderr)
        elif not shutil.which("ffmpeg"):
            print(f"WARNING: {which} requires ffmpeg (not found); skipped.", file=sys.stderr)
        else:
            folder = Path(tempfile.mkdtemp(prefix="aivc_kf_"))
            atexit.register(shutil.rmtree, folder, ignore_errors=True)
            print("Extracting keyframes...", file=sys.stderr)
            frames = extract_keyframes(Path(source), folder) or []
            # Built under a plain name: ImageMagick gives % and : in a file name a meaning.
            target = folder / f"contact_sheet{sheet_path.suffix if sheet_path else '.png'}"
            if not frames:
                print(f"WARNING: no frames could be extracted; {which} skipped.", file=sys.stderr)
            elif build_contact_sheet([(_fmt_ts(ts), path) for ts, path in frames], target):
                sheet = target
                if sheet_path:
                    sheet_path.parent.mkdir(parents=True, exist_ok=True)
                    replace_file(sheet_path, target.read_bytes())
            else:
                print("WARNING: contact sheet could not be built.", file=sys.stderr)

    print(f"Analyzing video with {model}. This can take a few minutes...", file=sys.stderr)
    text, mode, elapsed, cost, warnings = ask(args, model, routes, body, "(analyze-video)")
    analysis = None if args.prose else parse_structured(text, VIDEO_JSON_SCHEMA)
    if analysis is None and not args.prose:
        warnings.append("the model ignored the JSON schema; `analysis` is its raw text")

    result: dict[str, Any] = {
        "ok": True, "analyze": True, "analysis": text if analysis is None else analysis, "provider": args.provider,
        "model": model, "mode": mode, "elapsed_seconds": round(elapsed, 1), "cost_usd": cost, "analyze_video": True,
        "structured": analysis is not None, "video_source": source, "warnings": warnings,
    }
    if sheet_path and sheet:
        result["contact_sheet"] = str(sheet_path)
    if args.verify:
        verification, check_cost = verify_analysis(args, model, routes, mode, result["analysis"], frames, sheet) if frames else (None, 0)
        result["verification"] = verification
        result["verification_structured"] = isinstance(verification, dict)
        if verification is None:
            warnings.append("the analysis was not checked against the frames; see stderr")
        if cost is not None and check_cost is None:
            warnings.append(f"cost_usd is unknown: the analysis cost {cost} USD, the check did not report its price")
        result["cost_usd"] = None if cost is None or check_cost is None else round(cost + check_cost, 6)
    return result


def verify_analysis(
    args: argparse.Namespace, model: str, routes: list[Route], mode: str, analysis: Any,
    frames: list[tuple[float, Path]], sheet: Path | None,
) -> tuple[Any, float | None]:
    """Second pass: check the analysis against up to 6 still frames, first and last included.

    No video is re-sent: that would repeat the same mistakes from the same
    pixels rather than check the claims. A failure here never loses the analysis.

    Returns:
        Tuple of (checked claims, raw text, or None on failure; billed USD, None when unknown).
    """
    count = min(6, len(frames))
    picked = [frames[round(i * (len(frames) - 1) / max(1, count - 1))] for i in range(count)]
    prompt = VERIFY_PROMPT_HEADER.format(
        timestamps=", ".join(f"frame@{_fmt_ts(ts)}" for ts, _ in picked),
        analysis=analysis if isinstance(analysis, str) else json.dumps(analysis, indent=2),
    )
    print(f"Checking the analysis against {len(picked)} frames...", file=sys.stderr)
    start = time.monotonic()
    cost: float | None = None
    try:
        images = [encode_image(p.read_bytes()) for p in ([sheet] if sheet else []) + [p for _, p in picked]]
        body = build_request_body(args.provider, model, prompt, analysis_images=images, json_schema=VERIFY_JSON_SCHEMA)
        # Start with the route that just worked.
        reply, (mode, _url, _headers) = post_json(routes[[r[0] for r in routes].index(mode):], body)
        cost = billed_cost(reply)
        log_cost(reply, args, model, mode, "(verify)", time.monotonic() - start)
        text = extract_text(reply, args.provider)
    except OSError as e:
        print(f"WARNING: --verify skipped, a frame could not be read: {e}", file=sys.stderr)
        return None, 0
    except Failure as e:
        print(f"WARNING: --verify pass failed: {e}", file=sys.stderr)
        return None, 0 if cost is None and e.result["error_type"] != "no_text" and not e.result["maybe_billed"] else cost
    checked = parse_structured(text, VERIFY_JSON_SCHEMA)
    if checked is None:
        print("WARNING: --verify reply ignored the JSON schema; keeping its raw text.", file=sys.stderr)
    return checked if checked is not None else text, cost


def cli() -> None:
    """Run main() and print its result; every failure ends in one JSON line on stdout too."""
    signal.signal(signal.SIGTERM, signal.default_int_handler)  # a tool's time limit counts as Ctrl-C
    try:
        try:
            result = main()
        except Failure:
            raise
        except KeyboardInterrupt as e:
            raise Failure("Stopped. A request that was already sent may still be billed.", "interrupted", maybe_billed=True, code=130) from e
        except Exception as e:
            traceback.print_exc()
            raise Failure(f"Unexpected {type(e).__name__}: {e}", "internal", maybe_billed=True) from e
    except Failure as e:
        print(f"ERROR: {e}", file=sys.stderr)
        print(json.dumps(e.result))
        sys.exit(e.code)
    if result:
        print(json.dumps(result))
        sys.exit(0 if result["ok"] else 1)


if __name__ == "__main__":
    cli()
