#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# ///
"""
session-metrics.py — Claude Code session cost estimator

Reads the JSONL conversation log and produces a timeline-ordered table of
per-turn token usage and estimated USD cost.

Usage:
  uv run python session-metrics.py                        # auto-detect from cwd
  uv run python session-metrics.py --session <uuid>       # specific session
  uv run python session-metrics.py --slug <slug>          # specific project slug
  uv run python session-metrics.py --list                 # list sessions for project
  uv run python session-metrics.py --project-cost         # all sessions, timeline + totals
  uv run python session-metrics.py --output json html     # export to exports/session-metrics/
  uv run python session-metrics.py --no-include-subagents # skip spawned agents (default: included)

--output accepts one or more of: text json csv md html
  Writes to <cwd>/exports/session-metrics/<name>_<timestamp>.<ext>
  Text is always printed to stdout; other formats are written to files.

Environment variables (all optional — CLI flags take precedence):
  CLAUDE_SESSION_ID       Session UUID to analyse
  CLAUDE_PROJECT_SLUG     Project slug override (e.g. -Volumes-foo-bar-project)
  CLAUDE_PROJECTS_DIR     Override ~/.claude/projects (default: ~/.claude/projects)
"""

import atexit  # noqa: I001 — block keeps `secrets`/`zoneinfo` re-imports below for sm.* test patching
import importlib.util as _ilu
import re
import secrets  # accessed as sm.secrets by tests; actual use is in _data.py  # noqa: F401
import sys
from datetime import date as _date
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError  # accessed as sm.ZoneInfo / sm.ZoneInfoNotFoundError by tests  # noqa: F401

# Bump when the parsed-entries shape changes — invalidates old parse caches.
# 1.1.0 (2026-04-30): cache format switched from gzip+JSON to pickle protocol 5.
# Bench measured -67% cold / -18% warm / -17% project on this single change
# (bench/results/README.md in the dev repo). Trade-off: cache files ~2× larger
# on disk (~9 MB → ~19 MB per typical session); acceptable for a developer-tool
# cache. Version bump invalidates every existing user blob exactly once.
_SCRIPT_VERSION = "1.1.0"
_SKILL_VERSION  = "1.98.0"  # embedded in every export; bump when plugin version bumps
# C.6: the date the built-in `_PRICING` table was last verified against the
# published rate card (mirrors the "Snapshot:" comment below). Embedded in
# every report so a reader can see how fresh the cost math is and decide
# whether to supply `--refresh-pricing` for any unresolved models.
_PRICING_SNAPSHOT_DATE = "2026-09-23"

# ---------------------------------------------------------------------------
# Pricing table  (USD per million tokens)
# See references/pricing.md for notes and source.
# ---------------------------------------------------------------------------
# Per-million-token rates (USD). Source: https://platform.claude.com/docs/en/about-claude/pricing
# Snapshot: 2026-09-23. Two cache-write tiers: `cache_write` = 5-minute TTL
# (1.25x base input), `cache_write_1h` = 1-hour TTL (2x base input). The
# per-entry split is read from `usage.cache_creation.ephemeral_{5m,1h}_input_tokens`
# when present; legacy transcripts without the nested object fall back to the
# 5-minute rate via `_cost`.
#
# IMPORTANT: Opus 4.5-and-later (4.5 / 4.6 / 4.7 / 4.8 / 4.9 / 5) use the NEW
# cheaper tier ($5/$25) introduced with the 4.5 generation. Opus 4 / 4.1 retain
# the OLD tier ($15/$75). Dict order matters for prefix fallback — more-specific
# entries must appear first.
_PRICING: dict[str, dict[str, float]] = {
    # --- Opus 4.5-generation (new tier: $5 input / $25 output) ---
    # `claude-opus-5` is a bare-major key (pre-provisioned, v1.44.0): as a
    # prefix it catches every 5.x minor + `[1m]` + date suffix in one entry.
    # Opus 5 shipped at this $5/$25 tier (verified 2026-09-25, v1.90.2).
    # Opus 5.5 (v1.89.0) is CHEAPER than Opus 5: $4/$20, 5m-write 1.25x = $5,
    # 1h-write 2x = $8, cache reads $0.20 (0.05x base input, not the usual
    # 0.1x). Needs its own key listed BEFORE the bare-major `claude-opus-5`,
    # otherwise the prefix sweep bills `claude-opus-5-5` (and its `[1m]` /
    # date forms) at the $5/$25 Opus 5 rate — a 25% over-count.
    # Opus 5.6 (v1.97.0) bills exactly as Opus 5.5; same key-order requirement.
    "claude-opus-5-6":           {"input":  4.00, "output": 20.00, "cache_read": 0.20,  "cache_write":  5.00, "cache_write_1h":  8.00},
    "claude-opus-5-5":           {"input":  4.00, "output": 20.00, "cache_read": 0.20,  "cache_write":  5.00, "cache_write_1h":  8.00},
    "claude-opus-5":            {"input":  5.00, "output": 25.00, "cache_read": 0.50,  "cache_write":  6.25, "cache_write_1h": 10.00},
    "claude-opus-4-9":           {"input":  5.00, "output": 25.00, "cache_read": 0.50,  "cache_write":  6.25, "cache_write_1h": 10.00},
    "claude-opus-4-8":           {"input":  5.00, "output": 25.00, "cache_read": 0.50,  "cache_write":  6.25, "cache_write_1h": 10.00},
    "claude-opus-4-7":           {"input":  5.00, "output": 25.00, "cache_read": 0.50,  "cache_write":  6.25, "cache_write_1h": 10.00},
    "claude-opus-4-6":           {"input":  5.00, "output": 25.00, "cache_read": 0.50,  "cache_write":  6.25, "cache_write_1h": 10.00},
    "claude-opus-4-5":           {"input":  5.00, "output": 25.00, "cache_read": 0.50,  "cache_write":  6.25, "cache_write_1h": 10.00},
    # --- Opus 4 / 4.1 (old tier) — no plain string keys live here ---
    # NOTE: neither the bare "claude-opus-4" (removed v1.41.2) nor
    # "claude-opus-4-1" (removed v1.45.1) are plain keys in this dict. As prefix
    # keys they silently caught their two-digit extensions in the `_pricing_for`
    # prefix sweep and over-charged by 3x at OLD-tier $15/$75: "claude-opus-4"
    # caught any `claude-opus-4-N`, and "claude-opus-4-1" caught
    # `claude-opus-4-10`..`-19`. Both are now anchored regexes in
    # `_PRICING_PATTERNS` below, so only the exact IDs (+ their date / `[1m]`
    # forms) price OLD-tier; un-keyed future Opus 4 minors — two-digit
    # `4-10`+ included — route to the NEW $5/$25 tier via
    # `_PRICING_FAMILY_FALLBACKS` with an unknown-model warning. See the v1.41.2
    # and v1.45.1 changelog entries.
    # --- Sonnet 4.x + 3.7 (shared rates) ---
    # `claude-sonnet-5` bare-major key (pre-provisioned, v1.44.0): Sonnet has
    # held one rate tier across all minors, so a bare major catching every 5.x
    # variant is safe (same reasoning as the bare `claude-sonnet-4` below).
    # Sonnet 5 standard is $2/$10 (v1.89.1): the launch "introductory" price
    # became permanent and the planned 2026-09-01 rise to $3/$15 was cancelled.
    # Sonnet 5.5 (v1.91.0) keeps Sonnet 5's $2/$10 and cache-write rates but
    # reads cache at $0.10 (0.05x base input, as Opus 5.5). Needs its own key
    # BEFORE the bare-major `claude-sonnet-5`, else the prefix sweep bills its
    # cache reads (and `[1m]` / date forms) at Sonnet 5's $0.20 — a 2x over-count.
    # Sonnet 5.6 (v1.97.0) bills exactly as Sonnet 5.5; same key-order requirement.
    "claude-sonnet-5-6":         {"input":  2.00, "output": 10.00, "cache_read": 0.10,  "cache_write":  2.50, "cache_write_1h":  4.00},
    "claude-sonnet-5-5":         {"input":  2.00, "output": 10.00, "cache_read": 0.10,  "cache_write":  2.50, "cache_write_1h":  4.00},
    "claude-sonnet-5":         {"input":  2.00, "output": 10.00, "cache_read": 0.20,  "cache_write":  2.50, "cache_write_1h":  4.00},
    "claude-sonnet-4-9":         {"input":  3.00, "output": 15.00, "cache_read": 0.30,  "cache_write":  3.75, "cache_write_1h":  6.00},
    "claude-sonnet-4-8":         {"input":  3.00, "output": 15.00, "cache_read": 0.30,  "cache_write":  3.75, "cache_write_1h":  6.00},
    "claude-sonnet-4-7":         {"input":  3.00, "output": 15.00, "cache_read": 0.30,  "cache_write":  3.75, "cache_write_1h":  6.00},
    "claude-sonnet-4-6":         {"input":  3.00, "output": 15.00, "cache_read": 0.30,  "cache_write":  3.75, "cache_write_1h":  6.00},
    "claude-sonnet-4-5":         {"input":  3.00, "output": 15.00, "cache_read": 0.30,  "cache_write":  3.75, "cache_write_1h":  6.00},
    "claude-sonnet-4":           {"input":  3.00, "output": 15.00, "cache_read": 0.30,  "cache_write":  3.75, "cache_write_1h":  6.00},
    "claude-3-7-sonnet":         {"input":  3.00, "output": 15.00, "cache_read": 0.30,  "cache_write":  3.75, "cache_write_1h":  6.00},
    "claude-3-5-sonnet":         {"input":  3.00, "output": 15.00, "cache_read": 0.30,  "cache_write":  3.75, "cache_write_1h":  6.00},
    # --- Haiku 4.5 (own tier: $1 input / $5 output) ---
    # Haiku 5.5 (v1.91.0) is 10x CHEAPER than Haiku 4.5: $0.10/$0.50, standard
    # cache ratios (read 0.1x = $0.01, 5m-write 1.25x = $0.125, 1h-write 2x =
    # $0.20). These are its <=100K-prompt rates; prompts over 100K tokens bill
    # the whole request on a second rate card — see _PRICING_PROMPT_TIERS.
    # Listed BEFORE the bare-major `claude-haiku-5`, otherwise the prefix sweep
    # bills `claude-haiku-5-5` (and its `[1m]` / date forms) at $1/$5 silently.
    "claude-haiku-5-5":          {"input":  0.10, "output":  0.50, "cache_read": 0.01,  "cache_write":  0.125, "cache_write_1h":  0.20},
    # `claude-haiku-5` bare-major key (pre-provisioned, v1.44.0): assumed same
    # Haiku tier; as a prefix it catches every 5.x minor + `[1m]` + date suffix.
    "claude-haiku-5":            {"input":  1.00, "output":  5.00, "cache_read": 0.10,  "cache_write":  1.25, "cache_write_1h":  2.00},
    "claude-haiku-4-9":          {"input":  1.00, "output":  5.00, "cache_read": 0.10,  "cache_write":  1.25, "cache_write_1h":  2.00},
    "claude-haiku-4-8":          {"input":  1.00, "output":  5.00, "cache_read": 0.10,  "cache_write":  1.25, "cache_write_1h":  2.00},
    "claude-haiku-4-7":          {"input":  1.00, "output":  5.00, "cache_read": 0.10,  "cache_write":  1.25, "cache_write_1h":  2.00},
    "claude-haiku-4-6":          {"input":  1.00, "output":  5.00, "cache_read": 0.10,  "cache_write":  1.25, "cache_write_1h":  2.00},
    "claude-haiku-4-5-20251001": {"input":  1.00, "output":  5.00, "cache_read": 0.10,  "cache_write":  1.25, "cache_write_1h":  2.00},
    "claude-haiku-4-5":          {"input":  1.00, "output":  5.00, "cache_read": 0.10,  "cache_write":  1.25, "cache_write_1h":  2.00},
    # --- Haiku 3.5 (older, cheaper input) ---
    "claude-3-5-haiku":          {"input":  0.80, "output":  4.00, "cache_read": 0.08,  "cache_write":  1.00, "cache_write_1h":  1.60},
    # --- Opus 3 (deprecated; old-tier rates) ---
    "claude-3-opus":             {"input": 15.00, "output": 75.00, "cache_read": 1.50,  "cache_write": 18.75, "cache_write_1h": 30.00},
    # --- Fable 5 (own premium tier: $10 input / $50 output) ---
    # New model family shipped 2026-06 (Claude Code CLI first; desktop later).
    # `claude-fable-5` is a bare-major key: as a prefix it catches every `5.x`
    # minor + `[1m]` + date suffix in one entry (same pattern as the bare-major
    # Opus/Sonnet/Haiku keys above). Cache columns follow the standard Anthropic
    # ratios off the $10 base input: read 0.1x = $1, 5m-write 1.25x = $12.50,
    # 1h-write 2x = $20. Review if Anthropic re-tiers at a future Fable major.
    # Fable 5.1 (v1.88.0): same $10/$50 tier and same cache-WRITE rates as
    # Fable 5, but cache READS dropped to $0.25 (0.025x base input — every
    # other Anthropic model reads at 0.1x). Needs its own key, listed BEFORE
    # the bare-major `claude-fable-5` so the prefix sweep lands here for the
    # `[1m]` / date-suffixed forms instead of on the $1.00 Fable 5 read rate.
    # Claude Code stamps `message.model` as `claude-fable-5-1` (no `[1m]`).
    # Fable 5.2 (v1.92.0): CHEAPER tier — $8 / $40, cache writes $10 (5m) /
    # $16 (1h), cache reads $0.20 (0.025x base input, same ratio as 5.1).
    # Listed before the bare-major `claude-fable-5`, which would otherwise
    # price it at the $10/$50/$1.00 Fable 5 rate with no warning. A dated
    # Fable 5 id (`claude-fable-5-YYYYMMDD`) also starts with `claude-fable-5-2`;
    # the anchored Fable 5 regex in `_PRICING_PATTERNS` (checked before this
    # prefix sweep) keeps those on the Fable 5 rate.
    "claude-fable-5-2":          {"input":  8.00, "output": 40.00, "cache_read": 0.20,  "cache_write": 10.00, "cache_write_1h": 16.00},
    "claude-fable-5-1":          {"input": 10.00, "output": 50.00, "cache_read": 0.25,  "cache_write": 12.50, "cache_write_1h": 20.00},
    "claude-fable-5":            {"input": 10.00, "output": 50.00, "cache_read": 1.00,  "cache_write": 12.50, "cache_write_1h": 20.00},
    # --- Mythos 5 / 5.1 / 5.2 (v1.92.0): limited-availability counterparts of
    #     Fable 5 / 5.1 / 5.2, priced identically (the rate card lists each pair
    #     at the same rates). Same layout as Fable: minors before the bare-major,
    #     and the dated-Mythos-5 regex in `_PRICING_PATTERNS` guards `-5-2`.
    "claude-mythos-5-2":         {"input":  8.00, "output": 40.00, "cache_read": 0.20,  "cache_write": 10.00, "cache_write_1h": 16.00},
    "claude-mythos-5-1":         {"input": 10.00, "output": 50.00, "cache_read": 0.25,  "cache_write": 12.50, "cache_write_1h": 20.00},
    "claude-mythos-5":           {"input": 10.00, "output": 50.00, "cache_read": 1.00,  "cache_write": 12.50, "cache_write_1h": 20.00},
    # --- Non-Anthropic models (OpenRouter rates, 2026-04-25 unless noted; cache
    #     columns 0 unless the entry bills caching: GLM + DeepSeek V4 families
    #     and kimi-k3 / minimax-m3+ bill cache reads, the GPT-5.6 / GPT-6 families bill reads
    #     AND writes — see their entries below) ---
    # GLM models — Z.ai / Zhipu AI. v1.93.1: every GLM entry re-snapshotted from
    # OpenRouter /api/v1/models (2026-11-23), incl. billed cache reads (no write
    # premium). OpenRouter's figures are provider-weighted and drift (z.ai's
    # own list prices differ); re-snapshot rather than trust them long-term.
    "glm-4.7":                   {"input":  0.60,   "output":  2.20,   "cache_read": 0.11,    "cache_write": 0.00, "cache_write_1h": 0.00},
    # GLM-4.7-Flash (v1.94.0): OpenRouter publishes no cache-read rate for it,
    # so cache_read stays 0 (the one GLM entry that doesn't bill cache reads).
    "z-ai/glm-4.7-flash":        {"input":  0.0605, "output":  0.40,   "cache_read": 0.00,    "cache_write": 0.00, "cache_write_1h": 0.00},
    # GLM-4.5-Air (v1.95.0, OpenRouter 2026-11-23): was the Sonnet default + warning.
    "z-ai/glm-4.5-air":          {"input":  0.13,   "output":  0.85,   "cache_read": 0.025,   "cache_write": 0.00, "cache_write_1h": 0.00},
    "glm-5":                    {"input":  1.00,   "output":  3.20,   "cache_read": 0.20,    "cache_write": 0.00, "cache_write_1h": 0.00},
    "glm-5.1":                   {"input":  1.40,   "output":  4.40,   "cache_read": 0.26,    "cache_write": 0.00, "cache_write_1h": 0.00},
    # GLM-5.2: own key; a dedicated regex guard below keeps suffixed forms off
    # the bare `glm-5` prefix (same trap documented for glm-5.1).
    "glm-5.2":                   {"input":  0.62,   "output":  2.42,   "cache_read": 0.14,    "cache_write": 0.00, "cache_write_1h": 0.00},
    # GLM-5.3 family (v1.90.0 flash / v1.90.1 base + flashx). Regex guards keep
    # every bare `glm-5.3*` form off the bare `glm-5` prefix.
    "z-ai/glm-5.3-flash":        {"input":  0.0399, "output":  0.0784, "cache_read": 0.03,    "cache_write": 0.00, "cache_write_1h": 0.00},
    "z-ai/glm-5.3-flashx":       {"input":  0.37,   "output":  1.25,   "cache_read": 0.075,   "cache_write": 0.00, "cache_write_1h": 0.00},
    "z-ai/glm-5.3":              {"input":  0.0699, "output":  1.40,   "cache_read": 0.0689,  "cache_write": 0.00, "cache_write_1h": 0.00},
    # GLM-5.3-Prime (v1.94.0): own key + regex guard ahead of the base 5.3 pattern.
    "z-ai/glm-5.3-prime":        {"input":  1.68,   "output":  5.28,   "cache_read": 0.336,   "cache_write": 0.00, "cache_write_1h": 0.00},
    # GLM-5.4 (v1.93.0): PROVISIONAL — no published rate yet (absent from
    # OpenRouter /api/v1/models and docs.z.ai pricing, 2026-11-23), so it is
    # provisioned at the glm-5.3 rate as stored before the v1.93.1 re-snapshot
    # (OpenRouter, 2026-09-23). Not part of that re-snapshot: OpenRouter has no
    # glm-5.4 entry. Re-price once a rate is published.
    "z-ai/glm-5.4":              {"input":  0.6538, "output":  2.0548, "cache_read": 0.12142, "cache_write": 0.00, "cache_write_1h": 0.00},
    # Google Gemma 4 — OpenRouter: google/gemma-4-26b-a4b-it @ $0.06/$0.33; prefix covers Ollama variants
    "google/gemma-4-26b-a4b":    {"input":  0.06, "output":  0.33, "cache_read": 0.00, "cache_write": 0.00, "cache_write_1h": 0.00},
    "gemma4":                    {"input":  0.06, "output":  0.33, "cache_read": 0.00, "cache_write": 0.00, "cache_write_1h": 0.00},
    # Qwen3.5 9B — OpenRouter: qwen/qwen3.5-9b @ $0.10/$0.15
    "qwen3.5:9b":                {"input":  0.10, "output":  0.15, "cache_read": 0.00, "cache_write": 0.00, "cache_write_1h": 0.00},
    # OpenAI GPT-5.5 family (via OpenRouter, 2026-04-25) — Pro before base
    "openai/gpt-5.5-pro":        {"input": 30.00, "output": 180.00, "cache_read": 0.00, "cache_write": 0.00, "cache_write_1h": 0.00},
    "openai/gpt-5.5":            {"input":  5.00, "output":  30.00, "cache_read": 0.00, "cache_write": 0.00, "cache_write_1h": 0.00},
    # OpenAI GPT-5.6 family (OpenRouter + official Codex CLI slugs, 2026-07) —
    # three capability tiers (Sol > Terra > Luna). Each tier has an OpenRouter
    # `-pro` sibling at IDENTICAL rates, deliberately covered by the same tier
    # regex below; if OpenAI ever re-prices a pro variant it needs its own
    # preceding pattern (reactive per-model policy, as glm-5.1/5.2). First GPT
    # entries with billed prompt caching: cache_read = 0.1x input and
    # cache_write = 1.25x input per OpenRouter. OpenRouter publishes ONE write
    # rate (no 5m/1h split), so both cache_write columns carry it — whichever
    # bucket a transcript reports is billed at the published rate.
    # v1.89.1: re-verified against OpenAI's own pricing page. Terra/Luna hold
    # the post-2026-07-30 cut rates; Sol holds its standard rate. Earlier Terra/
    # Luna turns and the Sol $4/$20 promo are date-effective — see
    # _PRICING_SCHEDULES below.
    "openai/gpt-5.6-sol":        {"input":  5.00, "output":  30.00, "cache_read": 0.50, "cache_write": 6.25,  "cache_write_1h": 6.25},
    "openai/gpt-5.6-terra":      {"input":  2.00, "output":  12.00, "cache_read": 0.20, "cache_write": 2.50,  "cache_write_1h": 2.50},
    "openai/gpt-5.6-luna":       {"input":  0.20, "output":   1.20, "cache_read": 0.02, "cache_write": 0.25,  "cache_write_1h": 0.25},
    # OpenAI GPT-6 family (v1.89.0; OpenAI API pricing page, 2026-09-23) —
    # three tiers: Astra (flagship) > Sol > Luna. Cached input 0.1x and cache
    # writes 1.25x input; one published write rate, so both write columns
    # carry it (same convention as GPT-5.6). OpenAI's long-context surcharge
    # (2x input/cache, 1.5x output) is NOT modelled — same as the Anthropic
    # >200K premium; these are the standard-context rates.
    "openai/gpt-6-astra":        {"input": 10.00, "output":  50.00, "cache_read": 1.00, "cache_write": 12.50, "cache_write_1h": 12.50},
    "openai/gpt-6-sol":          {"input":  2.00, "output":  10.00, "cache_read": 0.20, "cache_write": 2.50,  "cache_write_1h": 2.50},
    "openai/gpt-6-luna":         {"input":  0.10, "output":   0.50, "cache_read": 0.01, "cache_write": 0.125, "cache_write_1h": 0.125},
    # OpenAI GPT-6.x point releases (v1.96.0; OpenRouter /api/v1/models,
    # 2026-12-12): 6.1 Sol/Terra (2026-09-30 / 10-27), 6.2 Astra/Sol
    # (2026-11-18), 6.3 Astra (2026-12-11). Unlike base GPT-6, cached input is
    # 0.05x input; cache writes stay 1.25x input. `-pro` siblings share each
    # tier's rate (same convention as GPT-5.6 / GPT-6).
    "openai/gpt-6.3-astra":      {"input":  8.00, "output":  40.00, "cache_read": 0.40, "cache_write": 10.00, "cache_write_1h": 10.00},
    "openai/gpt-6.2-astra":      {"input":  8.00, "output":  40.00, "cache_read": 0.40, "cache_write": 10.00, "cache_write_1h": 10.00},
    "openai/gpt-6.2-sol":        {"input":  2.00, "output":  10.00, "cache_read": 0.10, "cache_write": 2.50,  "cache_write_1h": 2.50},
    "openai/gpt-6.1-sol":        {"input":  2.00, "output":  10.00, "cache_read": 0.10, "cache_write": 2.50,  "cache_write_1h": 2.50},
    "openai/gpt-6.1-terra":      {"input":  1.00, "output":   5.00, "cache_read": 0.05, "cache_write": 1.25,  "cache_write_1h": 1.25},
    # DeepSeek V4 dated snapshots + V4.1 Flash (v1.90.0; OpenRouter, 2026-09-23).
    # Distinct rates from the base V4 entries below, with billed cache reads
    # (no write premium, as kimi-k3). Dated keys precede their base key so the
    # prefix sweep can't land a suffixed form on the base rate.
    "deepseek/deepseek-v4-pro-0813":   {"input": 0.66, "output": 1.98, "cache_read": 0.022, "cache_write": 0.00, "cache_write_1h": 0.00},
    "deepseek/deepseek-v4-flash-0731": {"input": 0.04, "output": 0.64, "cache_read": 0.016, "cache_write": 0.00, "cache_write_1h": 0.00},
    "deepseek/deepseek-v4.1-flash":    {"input": 0.15, "output": 0.60, "cache_read": 0.003, "cache_write": 0.00, "cache_write_1h": 0.00},
    # DeepSeek V4
    # v1.90.1: re-snapshotted from OpenRouter (2026-09-23), incl. billed cache
    # reads. The v4-pro figure is provider-weighted and drifted within the hour.
    "deepseek/deepseek-v4-pro":  {"input": 0.899058, "output": 1.798116, "cache_read": 0.074922, "cache_write": 0.00, "cache_write_1h": 0.00},
    "deepseek/deepseek-v4-flash":{"input": 0.049,    "output": 0.098,    "cache_read": 0.0098,   "cache_write": 0.00, "cache_write_1h": 0.00},
    # Xiaomi MiMo V2.5 — Pro before base
    "xiaomi/mimo-v2.5-pro":      {"input":  1.00, "output":   3.00, "cache_read": 0.00, "cache_write": 0.00, "cache_write_1h": 0.00},
    "xiaomi/mimo-v2.5":          {"input":  0.40, "output":   2.00, "cache_read": 0.00, "cache_write": 0.00, "cache_write_1h": 0.00},
    # Moonshot Kimi K2.6
    "moonshotai/kimi-k2.6":      {"input": 0.7448, "output":  4.655, "cache_read": 0.00, "cache_write": 0.00, "cache_write_1h": 0.00},
    # Moonshot Kimi K2.7 Code (OpenRouter, 2026-06)
    "moonshotai/kimi-k2.7-code": {"input":  0.75, "output":   3.50, "cache_read": 0.00, "cache_write": 0.00, "cache_write_1h": 0.00},
    # Moonshot Kimi K3 (OpenRouter, 2026-07) — first non-Anthropic entry with a
    # NON-ZERO cache_read: K3 transcripts populate cache_read_input_tokens and
    # OpenRouter publishes a $0.30/M cache-read rate. cache_write stays 0 —
    # transcripts show cache_creation always 0 and OpenRouter bills no write
    # premium — so the cache_write columns remain unused for this model.
    "moonshotai/kimi-k3":        {"input":  3.00, "output":  15.00, "cache_read": 0.30, "cache_write": 0.00, "cache_write_1h": 0.00},
    # Qwen 3.6 Plus
    "qwen/qwen3.6-plus":         {"input": 0.325,  "output":   1.95, "cache_read": 0.00, "cache_write": 0.00, "cache_write_1h": 0.00},
    # Qwen 3.7 Plus (OpenRouter, 2026-06)
    "qwen/qwen3.7-plus":         {"input":  0.32,  "output":   1.28, "cache_read": 0.00, "cache_write": 0.00, "cache_write_1h": 0.00},
    # MiniMax M2.7
    "minimax/minimax-m2.7":      {"input":  0.30, "output":   1.20, "cache_read": 0.00, "cache_write": 0.00, "cache_write_1h": 0.00},
    # MiniMax M3.1-Flash (v1.98.0) — must precede minimax-m3 in the prefix scan
    "minimax/minimax-m3.1-flash": {"input": 0.15, "output":   0.60, "cache_read": 0.015, "cache_write": 0.00, "cache_write_1h": 0.00},
    # MiniMax M3 (OpenRouter, 2026-06; cache reads billed since v1.98.0)
    "minimax/minimax-m3":        {"input":  0.30, "output":   1.20, "cache_read": 0.06, "cache_write": 0.00, "cache_write_1h": 0.00},
    # MiniMax M4 (v1.98.0; MiniMax rate card, 2026-12-22): bills cache reads, no
    # published write rate. Highspeed is 2x and must precede its base key.
    "minimax/minimax-m4-highspeed": {"input": 1.60, "output":  6.20, "cache_read": 0.10, "cache_write": 0.00, "cache_write_1h": 0.00},
    "minimax/minimax-m4":        {"input":  0.80, "output":   3.10, "cache_read": 0.05, "cache_write": 0.00, "cache_write_1h": 0.00},
    # GLM-5-Turbo (Z.ai) — must precede glm-5 in prefix scan; regex guard also added below
    "z-ai/glm-5-turbo":          {"input":  1.20, "output":   4.00, "cache_read": 0.24, "cache_write": 0.00, "cache_write_1h": 0.00},
    # GLM-5V-Turbo (v1.94.0, OpenRouter 2026-11-23) — `glm-5v-turbo` is NOT
    # matched by the `glm-5-turbo` guard and would fall to the bare `glm-5` prefix.
    "z-ai/glm-5v-turbo":         {"input":  1.20, "output":   4.00, "cache_read": 0.24, "cache_write": 0.00, "cache_write_1h": 0.00},
}
# v1.95.0: OpenRouter-style `z-ai/` ids for the two GLM entries keyed bare.
# Without these, `z-ai/glm-4.7` / `z-ai/glm-5` (and their suffixed forms)
# prefix-matched nothing and fell to the Sonnet default. Same dict object as
# the bare key, so a re-snapshot of the bare entry updates both.
_PRICING["z-ai/glm-4.7"] = _PRICING["glm-4.7"]
_PRICING["z-ai/glm-5"]   = _PRICING["glm-5"]
_DEFAULT_PRICING = {"input": 3.00, "output": 15.00, "cache_read": 0.30, "cache_write": 3.75, "cache_write_1h": 6.00}
# Zero-rate tier for non-billable placeholder turns. Dynamic-workflow
# transcripts carry a single ``<synthetic>``-model orchestrator row per run
# (no real inference); pricing it at the Sonnet default would both overcharge
# and pollute the unknown-model advisory. Short-circuited in `_pricing_for`.
_ZERO_PRICING = {"input": 0.0, "output": 0.0, "cache_read": 0.0, "cache_write": 0.0, "cache_write_1h": 0.0}
_SYNTHETIC_MODEL = "<synthetic>"

# ---------------------------------------------------------------------------
# Date-effective pricing overrides  (v1.84.0)
# ---------------------------------------------------------------------------
# Most models hold one rate for their whole life, so the flat `_PRICING` table
# above is sufficient. When a model's PUBLISHED rate changes on a calendar date
# (a limited-time introductory promo, or a scheduled list-price change), the
# flat entry alone can't price historical transcripts correctly — a session
# analysed months later must still price each turn at the rate in effect on
# that turn's own date. This table carries those exceptions.
#
# Shape: model-key -> list of half-open windows [from, until) (UTC dates).
#   * ``from``  = None means "open start" (any date before ``until``).
#   * ``until`` = None means "open end"   (any date from ``from`` onward).
# A turn whose UTC date (see `_effective_date`) falls in a window is priced at
# that window's `rates`; outside every window — and whenever the turn timestamp
# is missing / unparseable / timezone-naive — the flat `_PRICING` entry applies
# (a promo window's flat entry is the standard rate, so an unknown-date turn is
# never under-priced against a discount; after a permanent price change the
# flat entry is the CURRENT list price). A schedule applies to the key itself,
# its prefix variants (date-suffixed / `[1m]`), AND any model id that resolves
# to that key's flat `_PRICING` entry — so bare Codex slugs (`gpt-5.6-terra`)
# and `openai/…-pro` siblings reached via `_PRICING_PATTERNS` inherit it too.
#
# History: claude-sonnet-5 carried an introductory $2/$10 window here
# (v1.84.0) ahead of a scheduled 2026-09-01 rise to $3/$15. Anthropic cancelled
# the rise — $2/$10 is now the standard price — so the flat entry moved to $2
# and the window was removed (v1.89.1).
#
# GPT-5.6 (v1.89.1; OpenAI pricing page + announcements):
#   * Terra / Luna price cut effective 2026-07-30 (Terra $2.50/$15 → $2/$12,
#     Luna $1/$6 → $0.20/$1.20). Flat entries hold the new rates; the windows
#     below reprice earlier turns at the old ones.
#   * Sol promo $4/$20 (cache read $0.40, write $5) from 2026-08-21, "available
#     at least through November 21, 2026" → window ends 2026-11-22 (exclusive).
#     Flat entry stays the standard $5/$30. If OpenAI extends the promo, move
#     `until` out.
_GPT56_WINDOW_OLD = {"from": None, "until": _date(2026, 7, 30)}
_PRICING_SCHEDULES: dict[str, list[dict]] = {
    "openai/gpt-5.6-sol": [
        {
            "from":  _date(2026, 8, 21),
            "until": _date(2026, 11, 22),
            "rates": {"input":  4.00, "output": 20.00, "cache_read": 0.40,
                      "cache_write":  5.00, "cache_write_1h":  5.00},
        },
    ],
    "openai/gpt-5.6-terra": [
        {**_GPT56_WINDOW_OLD,
         "rates": {"input":  2.50, "output": 15.00, "cache_read": 0.25,
                   "cache_write":  3.125, "cache_write_1h":  3.125}},
    ],
    "openai/gpt-5.6-luna": [
        {**_GPT56_WINDOW_OLD,
         "rates": {"input":  1.00, "output":  6.00, "cache_read": 0.10,
                   "cache_write":  1.25, "cache_write_1h":  1.25}},
    ],
}

# ---------------------------------------------------------------------------
# Prompt-length rate tiers  (v1.91.0)
# ---------------------------------------------------------------------------
# A model listed here bills a request on a second rate card when its prompt —
# input + cache-read + cache-write tokens, all of which count toward the
# context window — exceeds ``threshold``. Every token category of that request
# moves to the higher card, output included (the published rate card has one
# row per prompt-length band). Applied per turn by `_pricing_for_turn`; the flat
# `_PRICING` entry is the <=threshold card. Matched by identity on the flat
# entry, so `[1m]` / date-suffixed forms inherit the tier.
#
# Claude Haiku 5.5 is the only such model: prompts over 100,000 tokens pay
# $0.50 / $2.50 (cache read $0.05, writes $0.625 / $1.00). Every other current
# Anthropic model bills its full 1M window at one rate.
_PRICING_PROMPT_TIERS: dict[str, dict] = {
    "claude-haiku-5-5": {
        "threshold": 100_000,
        "rates": {"input": 0.50, "output": 2.50, "cache_read": 0.05,
                  "cache_write": 0.625, "cache_write_1h": 1.00},
    },
}

# Fast-mode premium multipliers. Source: Anthropic pricing
# (https://platform.claude.com/docs/en/about-claude/pricing § "Fast mode
# pricing"). Fast mode exists on the Opus minors below and on Fable / Mythos 5.2, and
# prices EVERY token category at a uniform premium over standard rates —
# prompt-caching multipliers apply on top of the fast base — so a single
# per-model factor applied to the computed token cost is exact (not an
# approximation). Keyed by model-id prefix; `[1m]` and date suffixes resolve via
# the prefix sweep in `_fast_multiplier_for`. Models absent here → 1.0 (no
# premium is ever invented for an unmapped model).
_FAST_MODE_MULTIPLIERS: dict[str, float] = {
    "claude-fable-5-2": 2.0,  # fast $16/$80  vs standard $8/$40
    "claude-mythos-5-2": 2.0, # fast $16/$80  vs standard $8/$40
    "claude-opus-5-6": 2.0,   # fast $8/$40   vs standard $4/$20 (before opus-5: prefix)
    "claude-opus-5-5": 2.0,   # fast $8/$40   vs standard $4/$20 (before opus-5: prefix)
    "claude-opus-5":   2.0,   # fast $10/$50  vs standard $5/$25
    "claude-opus-4-8": 2.0,   # fast $10/$50  vs standard $5/$25
    "claude-opus-4-7": 6.0,   # fast $30/$150 vs standard $5/$25
    "claude-opus-4-6": 6.0,   # fast $30/$150 vs standard $5/$25
}
# Server-side web_search is billed per request, OUTSIDE the token rate
# ($10 / 1,000 searches = $0.01 per request). web_fetch has NO per-request
# charge (token-only), so it is intentionally not modelled. Source: Anthropic
# pricing § "Web search tool" / "Web fetch tool". This is a flat dollar charge,
# so it must be added AFTER any fast-mode multiplier (never scaled by it).
_WEB_SEARCH_REQUEST_USD = 0.01

# Regex patterns for flexible model-ID matching — checked between exact match and prefix
# sweep. re.search so partial IDs (no provider prefix, date suffixes, :tag qualifiers)
# still resolve. More-specific patterns must come first within each family.
#
# Boundary policy (v1.41.0):
#   * Numeric-suffix families (gpt-5.5, qwen3.6/3.7, mimo-v2.5, kimi-k2.6/2.7,
#     minimax-m2.7/m3/m4) carry ``(?!\d)`` so a model with one extra trailing digit
#     (e.g. ``gpt-5.55``, ``qwen3.60``) falls through to default Sonnet rates
#     instead of being mispriced as the shorter version.
#   * Provider/model separators use the class ``[-_/.]`` rather than a bare
#     ``.`` (which matched any character, including letters): keeps OpenRouter
#     dotted IDs (``deepseek.v4-flash``) compatible while blocking arbitrary
#     letter substitutions (``deepseekXv4Yflash``).
#   * Suffix tokens (``pro``, ``flash``, ``plus``) carry ``\b`` so
#     ``pro\b`` does not glue to other words.
#   * Within a family, the more-expensive variant (e.g. pro) is declared
#     first; this is a pricing-policy choice, not a regex bug — a hypothetical
#     ``deepseek-v4-flash-pro`` would price as pro by design.
_PRICING_PATTERNS: list[tuple[re.Pattern[str], dict[str, float]]] = [
    # OpenAI GPT-5.5 — Pro before base
    (re.compile(r"gpt-5\.5(?!\d).*pro\b",            re.I), _PRICING["openai/gpt-5.5-pro"]),
    (re.compile(r"gpt-5\.5(?!\d)",                   re.I), _PRICING["openai/gpt-5.5"]),
    # OpenAI GPT-5.6 — the official Codex CLI slugs are the bare tier names
    # (gpt-5.6-sol / -terra / -luna); OpenRouter prefixes `openai/` and adds
    # `-pro` siblings at identical rates, so each tier regex matches both base
    # and pro forms. The tier token carries \b (blocks a `solstice`-style
    # glue-on); the mandatory separator after `5.6` doubles as the digit guard
    # (`gpt-5.66-sol` has no separator after the literal `5.6`, so it cannot
    # match). An un-tiered `gpt-5.6*` string falls through to the Terra family
    # fallback in _PRICING_FAMILY_FALLBACKS below (priced + warned).
    (re.compile(r"gpt-5\.6[-_/.]sol\b",              re.I), _PRICING["openai/gpt-5.6-sol"]),
    (re.compile(r"gpt-5\.6[-_/.]terra\b",            re.I), _PRICING["openai/gpt-5.6-terra"]),
    (re.compile(r"gpt-5\.6[-_/.]luna\b",             re.I), _PRICING["openai/gpt-5.6-luna"]),
    # OpenAI GPT-6 — same shape as GPT-5.6: bare slugs (gpt-6-astra) and
    # `openai/` forms; the mandatory separator after `6` is the digit guard
    # (`gpt-6.1-sol` / `gpt-66-sol` cannot match). No un-tiered fallback: a
    # bare `gpt-6` falls to _DEFAULT_PRICING + unknown-model warning.
    (re.compile(r"gpt-6[-_/.]astra\b",               re.I), _PRICING["openai/gpt-6-astra"]),
    (re.compile(r"gpt-6[-_/.]sol\b",                 re.I), _PRICING["openai/gpt-6-sol"]),
    (re.compile(r"gpt-6[-_/.]luna\b",                re.I), _PRICING["openai/gpt-6-luna"]),
    # GPT-6.x point releases (v1.96.0) — the literal minor plus a mandatory
    # separator is the digit guard (`gpt-6.33-astra` cannot match). A
    # tier/minor pair with no key here (e.g. `gpt-6.3-sol`, `gpt-6.4-astra`)
    # stays unknown: default + warning.
    (re.compile(r"gpt-6\.3[-_/.]astra\b",            re.I), _PRICING["openai/gpt-6.3-astra"]),
    (re.compile(r"gpt-6\.2[-_/.]astra\b",            re.I), _PRICING["openai/gpt-6.2-astra"]),
    (re.compile(r"gpt-6\.2[-_/.]sol\b",              re.I), _PRICING["openai/gpt-6.2-sol"]),
    (re.compile(r"gpt-6\.1[-_/.]sol\b",              re.I), _PRICING["openai/gpt-6.1-sol"]),
    (re.compile(r"gpt-6\.1[-_/.]terra\b",            re.I), _PRICING["openai/gpt-6.1-terra"]),
    # DeepSeek V4 dated snapshots + V4.1 Flash — before the generic V4 patterns,
    # which would otherwise swallow them at base-V4 rates (`.` is in the
    # separator class, so `deepseek-v4.1-flash` used to match the V4 flash
    # pattern). `\b` after the date stops a longer date/digit glue-on.
    (re.compile(r"deepseek[-_/.]v4[-_/.]pro[-_/.]0813\b",    re.I), _PRICING["deepseek/deepseek-v4-pro-0813"]),
    (re.compile(r"deepseek[-_/.]v4[-_/.]flash[-_/.]0731\b",  re.I), _PRICING["deepseek/deepseek-v4-flash-0731"]),
    (re.compile(r"deepseek[-_/.]v4\.1(?!\d).*flash\b",       re.I), _PRICING["deepseek/deepseek-v4.1-flash"]),
    # DeepSeek V4 (separator between provider prefix and v4 may vary).
    # `(?!\.\d)` keeps un-keyed dotted minors (e.g. a future `v4.1-pro`, `v4.2`)
    # out: they fall to default + unknown-model warning instead of being
    # silently priced as base V4.
    (re.compile(r"deepseek[-_/.]v4(?!\.\d)[-_/.].*pro\b",    re.I), _PRICING["deepseek/deepseek-v4-pro"]),
    (re.compile(r"deepseek[-_/.]v4(?!\.\d)[-_/.].*flash\b",  re.I), _PRICING["deepseek/deepseek-v4-flash"]),
    # Xiaomi MiMo V2.5 — Pro before base
    (re.compile(r"mimo[-_/.]v2\.5(?!\d).*pro\b",     re.I), _PRICING["xiaomi/mimo-v2.5-pro"]),
    (re.compile(r"mimo[-_/.]v2\.5(?!\d)",            re.I), _PRICING["xiaomi/mimo-v2.5"]),
    # Moonshot Kimi K2.6
    (re.compile(r"kimi[-_/.]k2\.6(?!\d)",            re.I), _PRICING["moonshotai/kimi-k2.6"]),
    # Moonshot Kimi K2.7 (Code) — distinct version string from K2.6; matches
    # the `-code` suffix variant the consult skills use (kimi-k2.7-code).
    (re.compile(r"kimi[-_/.]k2\.7(?!\d)",            re.I), _PRICING["moonshotai/kimi-k2.7-code"]),
    # Moonshot Kimi K3 (integer version; (?!\d) blocks a `k30`+ glue-on, same
    # policy as minimax-m3). NB: a future dotted minor (e.g. kimi-k3.5) WOULD
    # match this entry — `.` is not a digit — and must get its own preceding
    # (?!\d)-guarded pattern when it ships, per the reactive per-model policy
    # documented for glm-5.1/glm-5.2 and in _pricing_for's F5 v1.80.1 note.
    (re.compile(r"kimi[-_/.]k3(?!\d)",               re.I), _PRICING["moonshotai/kimi-k3"]),
    # Qwen 3.6 Plus
    (re.compile(r"qwen3\.6(?!\d).*plus\b",           re.I), _PRICING["qwen/qwen3.6-plus"]),
    # Qwen 3.7 Plus
    (re.compile(r"qwen3\.7(?!\d).*plus\b",           re.I), _PRICING["qwen/qwen3.7-plus"]),
    # MiniMax M2.7
    (re.compile(r"minimax[-_/.]m2\.7(?!\d)",         re.I), _PRICING["minimax/minimax-m2.7"]),
    # MiniMax M3.1-Flash before M3, whose pattern also matches `m3.1`
    (re.compile(r"minimax[-_/.]m3\.1(?!\d).*flash\b", re.I), _PRICING["minimax/minimax-m3.1-flash"]),
    # MiniMax M3 (integer version; (?!\d) blocks an `m30`+ glue-on)
    (re.compile(r"minimax[-_/.]m3(?!\d)",            re.I), _PRICING["minimax/minimax-m3"]),
    # MiniMax M4 — Highspeed first, or the base pattern bills it at half rate
    (re.compile(r"minimax[-_/.]m4[-_/.]highspeed\b", re.I), _PRICING["minimax/minimax-m4-highspeed"]),
    (re.compile(r"minimax[-_/.]m4(?!\d)",            re.I), _PRICING["minimax/minimax-m4"]),
    # GLM-4.7-Flash before the `glm-4.7` prefix entry (v1.94.0)
    (re.compile(r"glm-4\.7(?!\d).*flash\b",          re.I), _PRICING["z-ai/glm-4.7-flash"]),
    # GLM-4.5-Air (v1.95.0). `air\b` only: base glm-4.5 / glm-4.5v stay unkeyed.
    (re.compile(r"glm-4\.5(?!\d).*air\b",            re.I), _PRICING["z-ai/glm-4.5-air"]),
    # GLM-5-Turbo before the bare glm-5 prefix entry
    (re.compile(r"glm-5-turbo\b",                    re.I), _PRICING["z-ai/glm-5-turbo"]),
    # GLM-5V-Turbo before the bare glm-5 prefix entry (v1.94.0)
    (re.compile(r"glm-5v-turbo\b",                   re.I), _PRICING["z-ai/glm-5v-turbo"]),
    # GLM-5.1 before the bare glm-5 prefix entry. `glm-5` is a strict prefix of
    # `glm-5.1`, so without this guard a suffixed variant (`glm-5.1-air`,
    # `glm-5.1:1m`, `glm-5.1-20260101`) prefix-matches the cheaper `glm-5` entry
    # and undercharges. `(?!\d)` keeps a hypothetical `glm-5.10`+ from gluing on.
    (re.compile(r"glm-5\.1(?!\d)",                   re.I), _PRICING["glm-5.1"]),
    # GLM-5.2 before the bare glm-5 prefix entry — identical guard rationale to
    # glm-5.1: `glm-5` is a strict prefix of `glm-5.2`, so without this a
    # suffixed variant (`glm-5.2-air`, `glm-5.2[1m]`, `glm-5.2-20260601`)
    # prefix-matches the cheaper `glm-5` entry and undercharges. `(?!\d)` keeps
    # a hypothetical `glm-5.20`+ from gluing on.
    (re.compile(r"glm-5\.2(?!\d)",                   re.I), _PRICING["glm-5.2"]),
    # GLM-5.3-Flash before the bare glm-5 prefix entry (same trap). `flash\b`
    # deliberately does NOT match `flashx` (a separate, pricier SKU).
    (re.compile(r"glm-5\.3(?!\d).*flash\b",          re.I), _PRICING["z-ai/glm-5.3-flash"]),
    (re.compile(r"glm-5\.3(?!\d).*flashx\b",         re.I), _PRICING["z-ai/glm-5.3-flashx"]),
    # GLM-5.3-Prime (v1.94.0) — also before the base 5.3 pattern.
    (re.compile(r"glm-5\.3(?!\d).*prime\b",          re.I), _PRICING["z-ai/glm-5.3-prime"]),
    # Bare GLM-5.3 (and any other suffixed 5.3 form) — after the flash tiers.
    (re.compile(r"glm-5\.3(?!\d)",                   re.I), _PRICING["z-ai/glm-5.3"]),
    # GLM-5.4 (provisional rate) — same guard: keeps `glm-5.4`, `glm-5.4[1m]`
    # and suffixed forms off the bare `glm-5` prefix. No Flash tiers yet, so
    # any `glm-5.4-flash*` id also lands here until those SKUs are published.
    (re.compile(r"glm-5\.4(?!\d)",                   re.I), _PRICING["z-ai/glm-5.4"]),
    # ----- Opus 4.0 (anchored regex; replaces the prefix-fallback `claude-opus-4`
    # entry that was removed in v1.41.2). Without this anchored form, the bare
    # `claude-opus-4` prefix in `_PRICING` would silently catch any future
    # `claude-opus-4-N` (N >= 8 — see _PRICING_FAMILY_FALLBACKS below) and
    # over-charge by 3x at OLD-tier $15/$75. Match policy: the bare ID
    # `claude-opus-4` OR a single date-suffixed form `claude-opus-4-YYYYMMDD`
    # (8 digits). A `claude-opus-4-1` minor is handled by the anchored 4.1 regex
    # just below; `claude-opus-4-8` and other minors fall through to a
    # more-specific entry or the family fallback.
    (re.compile(r"^claude-opus-4(?:-\d{8})?$",       re.I),
        {"input": 15.00, "output": 75.00, "cache_read": 1.50, "cache_write": 18.75, "cache_write_1h": 30.00}),
    # ----- Opus 4.1 (anchored regex; v1.45.1). Moved out of `_PRICING`, where
    # the plain `claude-opus-4-1` key prefix-matched the two-digit minors
    # `claude-opus-4-10`..`-19` and silently priced them at OLD $15/$75 (a 3x
    # overcharge once Anthropic ships a 4.10+). The `(?:-|\[|$)` boundary matches
    # `claude-opus-4-1` itself plus its date-suffix and `[1m]` forms, but NOT a
    # trailing digit — so `claude-opus-4-10`+ no longer matches here and instead
    # routes to the NEW-tier family fallback (with a warning).
    (re.compile(r"^claude-opus-4-1(?:-|\[|$)",       re.I),
        {"input": 15.00, "output": 75.00, "cache_read": 1.50, "cache_write": 18.75, "cache_write_1h": 30.00}),
    # ----- Dated Fable 5 / Mythos 5 (anchored regex; v1.92.0).
    # `claude-fable-5-YYYYMMDD` starts with the `claude-fable-5-2` key (likewise
    # Mythos), so without this the prefix sweep would price a dated 5.0 id at
    # the cheaper 5.2 rate. Exactly 8 digits, so `claude-fable-5-2`,
    # `claude-fable-5-2[1m]` and `claude-fable-5-2-YYYYMMDD` do NOT match and
    # still reach the 5.2 key.
    (re.compile(r"^claude-fable-5-\d{8}(?:-|\[|$)",  re.I), _PRICING["claude-fable-5"]),
    (re.compile(r"^claude-mythos-5-\d{8}(?:-|\[|$)", re.I), _PRICING["claude-mythos-5"]),
]

# Family-aware fallbacks (v1.41.2). Consulted by `_pricing_for` AFTER the exact
# match, the explicit `_PRICING_PATTERNS`, and the prefix sweep — only when
# the model truly has no specific entry. Each fallback hit also adds the
# model to `_UNKNOWN_MODELS_SEEN`, so the at-exit advisory tells the user
# to refresh `references/pricing.md`. The user gets a correct family-tier
# rate AND a nudge to add an explicit entry.
#
# Without these, two silent 3x overcharges leaked through:
#   * `claude-opus-4-8` (or any future Opus 4 minor >= 8) used to prefix-match
#     the bare `claude-opus-4` entry in `_PRICING` and price at OLD-tier
#     $15/$75 instead of NEW-tier $5/$25. The bare entry has been converted
#     to an anchored regex above so the prefix sweep no longer catches it.
#   * `claude-haiku-4-6` / `claude-haiku-5` have no Haiku prefix entry and
#     used to fall to `_DEFAULT_PRICING` (Sonnet $3/$15) instead of Haiku
#     $1/$5.
#
# Sonnet is intentionally omitted: `claude-sonnet-4` (a bare prefix entry
# in _PRICING) already correctly catches every `claude-sonnet-4-N` variant
# at Sonnet rates — Sonnet 4.x has held one rate tier across all minors,
# so the silent prefix-sweep behavior is correct for Sonnet.
#
# Boundary `(?:-|\[|$)` (v1.44.0): the trailing alternation accepts a `-`
# (date suffix), the literal `[` of a `[1m]` context tag, or end-of-string.
# The `\[` was added so an un-keyed future `[1m]` variant (e.g. a hypothetical
# `claude-opus-6[1m]`) still resolves to the family tier instead of falling to
# `_DEFAULT_PRICING` (Sonnet $3) — the same `[1m]` evasion that mispriced
# `claude-opus-4-8[1m]` before its explicit key landed in v1.43.0.
# Two-digit minors (v1.45.1): `claude-opus-4-10`..`-19` are caught by the Opus-4
# minor fallback's `\d{2,}` alternation → NEW $5/$25 tier WITH a warning. (An
# earlier comment here claimed `claude-opus-4-99` "falls through and warns" —
# that was wrong: `4-90`..`-99` prefix-match the explicit `claude-opus-4-9` key
# at step 3 and resolve to $5 SILENTLY — correct tier, no warning, acceptable.)
_PRICING_FAMILY_FALLBACKS: list[tuple[re.Pattern[str], dict[str, float]]] = [
    # Opus 4 minors 5-9 are ALL explicit keys (v1.44.0), caught by exact match /
    # prefix sweep before this fires. The `\d{2,}` alternation (v1.45.1) ALSO
    # catches un-keyed TWO-digit minors (e.g. `claude-opus-4-10`..`-19`): they no
    # longer prefix-match the old `claude-opus-4-1` key (now an anchored regex),
    # so they land here and get the conservative NEW $5/$25 tier + a warning
    # rather than silently defaulting to Sonnet $3.
    (re.compile(r"^claude-opus-4-(?:[5-9]|\d{2,})(?:-|\[|$)", re.I), _PRICING["claude-opus-4-7"]),
    # Future Opus majors (6+). `claude-opus-5` is an explicit bare-major key
    # (catches all 5.x), so this back-stops 6+. New tier is the conservative
    # bet — under-counting by ~10% if Anthropic raises prices beats the prior
    # 3x silent overcharge from the OLD-tier prefix.
    (re.compile(r"^claude-opus-(?:[5-9]|\d{2,})(?:-|\[|$)", re.I), _PRICING["claude-opus-4-7"]),
    # Haiku 4 minors 6-9 are now ALL explicit keys (v1.44.0); like the Opus 4
    # minor regex above, this is now a fully-shadowed defensive back-stop.
    (re.compile(r"^claude-haiku-4-[6-9](?:-|\[|$)",         re.I), _PRICING["claude-haiku-4-5"]),
    # Future Haiku majors (6+). `claude-haiku-5` is an explicit bare-major key,
    # so this back-stops 6+. Same conservative-bet reasoning as Opus.
    (re.compile(r"^claude-haiku-(?:[5-9]|\d{2,})(?:-|\[|$)", re.I), _PRICING["claude-haiku-4-5"]),
    # Future Fable majors (6+). `claude-fable-5` is an explicit bare-major key
    # (catches all 5.x), so this back-stops 6+. Fable is a non-default premium
    # family, so — like Opus/Haiku and unlike Sonnet — it needs an explicit
    # fallback; without it a future `claude-fable-6` would default to Sonnet $3
    # (a ~70% under-count on a $10 model). Holds the Fable 5 tier as the bet.
    (re.compile(r"^claude-fable-(?:[6-9]|\d{2,})(?:-|\[|$)", re.I), _PRICING["claude-fable-5"]),
    # Future Mythos majors (6+): same reasoning as Fable, at the Mythos 5 tier.
    (re.compile(r"^claude-mythos-(?:[6-9]|\d{2,})(?:-|\[|$)", re.I), _PRICING["claude-mythos-5"]),
    # GPT-5.6 with an unrecognised or missing tier token (bare `gpt-5.6`, a
    # future `gpt-5.6-codex` / new tier name): price at Terra — OpenAI's
    # documented "balanced default" tier — and warn, rather than silently
    # landing on Sonnet _DEFAULT_PRICING. First non-Anthropic entry in this
    # list; the mechanism is family-agnostic. `(?!\d)` keeps `gpt-5.66`+ out
    # (those fall to _DEFAULT_PRICING + warn, matching the gpt-5.55 boundary
    # policy). Unanchored on purpose: provider-prefixed forms
    # (`openai/gpt-5.6`) must also land here.
    (re.compile(r"gpt-5\.6(?!\d)",                   re.I), _PRICING["openai/gpt-5.6-terra"]),
]

# Module-level advisory state — populated during parsing, printed via atexit.
# Sets/lists avoid the `global` keyword; atexit fires at normal process exit.
_UNKNOWN_MODELS_SEEN: set[str] = set()
_FAST_MODE_TURNS: list[int] = [0]  # [0] is the running count


def _print_run_advisories() -> None:
    if _UNKNOWN_MODELS_SEEN:
        names = ", ".join(sorted(_UNKNOWN_MODELS_SEEN))
        # v1.41.2: family-fallback hits route to the family's most recent
        # tier (NEW Opus / Haiku / Sonnet) rather than always landing on
        # _DEFAULT_PRICING. The phrasing "fallback rates" covers both
        # paths; users who want the exact rate should check the table.
        print(
            f"[warn] Unknown model(s) priced at fallback rates "
            f"(verify in references/pricing.md): {names}.",
            file=sys.stderr,
        )
    if _FAST_MODE_TURNS[0]:
        n = _FAST_MODE_TURNS[0]
        plural = "s" if n != 1 else ""
        if _FAST_PREMIUM_DISABLED:
            print(
                f"[note] {n} fast-mode turn{plural} detected; the fast-mode "
                "premium (Opus 4.6/4.7 6×; Opus 4.8/5/5.5/5.6 and Fable/Mythos 5.2 2× "
                "standard rates) was SUPPRESSED "
                "via --no-fast-premium, so cost is under-stated for those turns. "
                "See references/pricing.md § Fast mode.",
                file=sys.stderr,
            )
        else:
            print(
                f"[note] {n} fast-mode turn{plural} detected; priced at the "
                "fast-mode premium (Opus 4.6/4.7 6×; Opus 4.8/5/5.5/5.6 and Fable/Mythos 5.2 "
                "2× standard rates). "
                "Pass --no-fast-premium to reproduce pre-premium numbers. "
                "See references/pricing.md § Fast mode.",
                file=sys.stderr,
            )


atexit.register(_print_run_advisories)

# Register this module under the canonical "session_metrics" key so that
# leaf modules' _sm() helper resolves correctly whether the script is run
# directly (__name__ == "__main__") or loaded via spec_from_file_location.
sys.modules.setdefault("session_metrics", sys.modules[__name__])


# ---------------------------------------------------------------------------
# Leaf module loader — siblings in the same scripts/ directory.
# Uses spec_from_file_location (matching _load_compare_module pattern) so
# sys.path is never mutated globally. Each module is registered in sys.modules
# so cross-sibling imports (e.g. _user_prompt importing from _dt) resolve.
# Modules are loaded in dependency order: _dt before _user_prompt.
# ---------------------------------------------------------------------------

def _load_leaf(name: str):
    if name in sys.modules:
        return sys.modules[name]
    _here = Path(__file__).resolve().parent
    spec = _ilu.spec_from_file_location(name, _here / f"{name}.py")
    if spec is None or spec.loader is None:
        print(f"[error] Cannot locate leaf module {name!r} next to "
              f"session-metrics.py", file=sys.stderr)
        sys.exit(1)
    mod = _ilu.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


# Load _constants first — leaves that need def-time literals
# (``def fn(x: int = _NAME)``) import from it at their own load time.
_co_m = _load_leaf("_constants")
_CACHE_BREAK_DEFAULT_THRESHOLD = _co_m._CACHE_BREAK_DEFAULT_THRESHOLD
_MODEL_CONTEXT_WINDOWS         = _co_m._MODEL_CONTEXT_WINDOWS
_DEFAULT_CONTEXT_WINDOW        = _co_m._DEFAULT_CONTEXT_WINDOW
_LONG_CONTEXT_WINDOW           = _co_m._LONG_CONTEXT_WINDOW
del _co_m

_dt_m = _load_leaf("_dt")
_parse_iso_dt = _dt_m._parse_iso_dt
_effective_date = _dt_m._effective_date
del _dt_m

_tz_m = _load_leaf("_tz")
_local_tz_offset  = _tz_m._local_tz_offset
_local_tz_label   = _tz_m._local_tz_label
_parse_peak_hours = _tz_m._parse_peak_hours
_build_peak       = _tz_m._build_peak
_resolve_tz       = _tz_m._resolve_tz
del _tz_m

_up_m = _load_leaf("_user_prompt")
_is_user_prompt          = _up_m._is_user_prompt
_extract_user_timestamps = _up_m._extract_user_timestamps
del _up_m

_je_m = _load_leaf("_json_export")
_tod_for_json            = _je_m._tod_for_json
_REDACTED_TURN_FIELDS    = _je_m._REDACTED_TURN_FIELDS
_REDACTED_PLACEHOLDER    = _je_m._REDACTED_PLACEHOLDER
_redact_turns_for_json   = _je_m._redact_turns_for_json
render_json              = _je_m.render_json
_render_instance_json    = _je_m._render_instance_json
del _je_m

_tod_m = _load_leaf("_time_of_day")
_TOD_PERIODS               = _tod_m._TOD_PERIODS
_bucket_time_of_day        = _tod_m._bucket_time_of_day
_build_hour_of_day         = _tod_m._build_hour_of_day
_build_weekday_hour_matrix = _tod_m._build_weekday_hour_matrix
_build_time_of_day         = _tod_m._build_time_of_day
_is_off_peak_local         = _tod_m._is_off_peak_local
del _tod_m

_an_m = _load_leaf("_analytics")
_INSIGHT_PARALLEL_PCT_THRESHOLD       = _an_m._INSIGHT_PARALLEL_PCT_THRESHOLD
_INSIGHT_LONG_SESSION_HOURS           = _an_m._INSIGHT_LONG_SESSION_HOURS
_INSIGHT_LONG_SESSION_PCT_THRESHOLD   = _an_m._INSIGHT_LONG_SESSION_PCT_THRESHOLD
_INSIGHT_BIG_CONTEXT_TOKENS           = _an_m._INSIGHT_BIG_CONTEXT_TOKENS
_INSIGHT_BIG_CONTEXT_PCT_THRESHOLD    = _an_m._INSIGHT_BIG_CONTEXT_PCT_THRESHOLD
_INSIGHT_BIG_CACHE_MISS_TOKENS        = _an_m._INSIGHT_BIG_CACHE_MISS_TOKENS
_INSIGHT_BIG_CACHE_MISS_PCT_THRESHOLD = _an_m._INSIGHT_BIG_CACHE_MISS_PCT_THRESHOLD
_INSIGHT_SUBAGENT_TASK_COUNT          = _an_m._INSIGHT_SUBAGENT_TASK_COUNT
_INSIGHT_SUBAGENT_PCT_THRESHOLD       = _an_m._INSIGHT_SUBAGENT_PCT_THRESHOLD
_INSIGHT_TOOL_DOMINANCE_MIN_CALLS     = _an_m._INSIGHT_TOOL_DOMINANCE_MIN_CALLS
_INSIGHT_OFF_PEAK_PCT_THRESHOLD       = _an_m._INSIGHT_OFF_PEAK_PCT_THRESHOLD
_INSIGHT_COST_CONCENTRATION_TOP_N     = _an_m._INSIGHT_COST_CONCENTRATION_TOP_N
_INSIGHT_COST_CONCENTRATION_PCT       = _an_m._INSIGHT_COST_CONCENTRATION_PCT
_INSIGHT_COST_CONCENTRATION_MIN_TURNS = _an_m._INSIGHT_COST_CONCENTRATION_MIN_TURNS
_session_task_count                   = _an_m._session_task_count
_turn_total_input                     = _an_m._turn_total_input
_model_family                         = _an_m._model_family
_percentile                           = _an_m._percentile
_fmt_long_duration                    = _an_m._fmt_long_duration
_compare_state_marker_path            = _an_m._compare_state_marker_path
_touch_compare_state_marker           = _an_m._touch_compare_state_marker
_has_compare_state_marker             = _an_m._has_compare_state_marker
_scan_project_family_mix              = _an_m._scan_project_family_mix
_version_suffix_of_family             = _an_m._version_suffix_of_family
_order_family_pair                    = _an_m._order_family_pair
_compute_model_compare_insight        = _an_m._compute_model_compare_insight
_compute_usage_insights               = _an_m._compute_usage_insights
del _an_m

_ch_m = _load_leaf("_charts")
_build_cache_trend_sparkline_svg = _ch_m._build_cache_trend_sparkline_svg
_CHART_PAGE                   = _ch_m._CHART_PAGE
_VENDOR_CHARTS_DIR            = Path(_ch_m.__file__ or __file__).resolve().parent / "vendor" / "charts"
_ALLOW_UNVERIFIED_CHARTS      = False
# --no-fast-premium: when True, suppress the fast-mode cost multiplier so a
# report reproduces pre-fast-premium numbers (parity with exports generated
# before fast-mode pricing was applied). Set from the CLI; read in `_cost`,
# `_no_cache_cost`, and the `extra_1h_cost` derivation.
_FAST_PREMIUM_DISABLED        = False
_PROJECTS_DIR_OVERRIDE: Path | None = None
# v1.41.0: parse-cache and export directories are operator-overridable so
# users with multiple Claude Code installs (CI, ephemeral envs, shared boxes)
# can redirect each independently. Resolution order: --flag > env var > default.
_CACHE_DIR_OVERRIDE:    Path | None = None
_EXPORT_DIR_OVERRIDE:   Path | None = None
VendorChartVerificationError  = _ch_m.VendorChartVerificationError
_chart_verification_failure   = _ch_m._chart_verification_failure
_load_chart_manifest          = _ch_m._load_chart_manifest
_read_vendor_files            = _ch_m._read_vendor_files
_read_vendor_js               = _ch_m._read_vendor_js
_read_vendor_css              = _ch_m._read_vendor_css
_hc_scripts                   = _ch_m._hc_scripts
_extract_chart_series         = _ch_m._extract_chart_series
_render_chart_highcharts      = _ch_m._render_chart_highcharts
_build_lib_chart_pages        = _ch_m._build_lib_chart_pages
_render_chart_uplot           = _ch_m._render_chart_uplot
_render_chart_chartjs         = _ch_m._render_chart_chartjs
_render_chart_none            = _ch_m._render_chart_none
CHART_RENDERERS               = _ch_m.CHART_RENDERERS
_build_chart_html             = _ch_m._build_chart_html
_json_for_script              = _ch_m._json_for_script
_svg_scale                    = _ch_m._svg_scale
_build_cache_efficiency_svg   = _ch_m._build_cache_efficiency_svg
del _ch_m

_tp_m = _load_leaf("_turn_parser")
_EXIT_CMD_MARKER              = _tp_m._EXIT_CMD_MARKER
_CONTINUE_FROM_RESUME_MARKER  = _tp_m._CONTINUE_FROM_RESUME_MARKER
_RESUME_LOOKBACK_USER_ENTRIES = _tp_m._RESUME_LOOKBACK_USER_ENTRIES
_resume_fingerprint_match     = _tp_m._resume_fingerprint_match
_extract_turns                = _tp_m._extract_turns
_extract_compaction_events    = _tp_m._extract_compaction_events
_SLASH_WRAPPED_RE             = _tp_m._SLASH_WRAPPED_RE
_SLASH_BARE_RE                = _tp_m._SLASH_BARE_RE
_XML_MARKER_RE                = _tp_m._XML_MARKER_RE
_ASSISTANT_TEXT_CAP           = _tp_m._ASSISTANT_TEXT_CAP
_PROMPT_TEXT_CAP              = _tp_m._PROMPT_TEXT_CAP
_TOOL_RESULT_TEXT_CAP         = _tp_m._TOOL_RESULT_TEXT_CAP
_extract_tool_results         = _tp_m._extract_tool_results
_tool_input_hash             = _tp_m._tool_input_hash
_tool_input_file_path         = _tp_m._tool_input_file_path
_flatten_tool_result_content  = _tp_m._flatten_tool_result_content
_cache_write_split            = _tp_m._cache_write_split
_cost                         = _tp_m._cost
_advisor_info                 = _tp_m._advisor_info
_no_cache_cost                = _tp_m._no_cache_cost
_count_content_blocks         = _tp_m._count_content_blocks
_truncate                     = _tp_m._truncate
_extract_user_prompt_text     = _tp_m._extract_user_prompt_text
_extract_slash_command        = _tp_m._extract_slash_command
_extract_assistant_text       = _tp_m._extract_assistant_text
_summarise_tool_input         = _tp_m._summarise_tool_input
_build_turn_record            = _tp_m._build_turn_record
_fmt_ts                       = _tp_m._fmt_ts
del _tp_m

_mr_m = _load_leaf("_md_render")
COL                             = _mr_m.COL
_COL_MODE_SUFFIX                = _mr_m._COL_MODE_SUFFIX
_COL_CONTENT_SUFFIX             = _mr_m._COL_CONTENT_SUFFIX
COL_M                           = _mr_m.COL_M
_text_format                    = _mr_m._text_format
_text_table_headers             = _mr_m._text_table_headers
_report_has_any                 = _mr_m._report_has_any
_has_fast                       = _mr_m._has_fast
_has_1h_cache                   = _mr_m._has_1h_cache
_has_thinking                   = _mr_m._has_thinking
_has_tool_use                   = _mr_m._has_tool_use
_has_content_blocks             = _mr_m._has_content_blocks
_fmt_generated_at               = _mr_m._fmt_generated_at
_short_tz_label                 = _mr_m._short_tz_label
_fmt_epoch_local                = _mr_m._fmt_epoch_local
_fmt_cwr_row                    = _mr_m._fmt_cwr_row
_fmt_cwr_subtotal               = _mr_m._fmt_cwr_subtotal
_row_text                       = _mr_m._row_text
_subtotal_text                  = _mr_m._subtotal_text
_text_legend                    = _mr_m._text_legend
render_text                     = _mr_m.render_text
render_csv                      = _mr_m.render_csv
render_md                       = _mr_m.render_md
_fmt_duration                   = _mr_m._fmt_duration
_build_subagent_share_md        = _mr_m._build_subagent_share_md
_build_within_session_split_md  = _mr_m._build_within_session_split_md
_build_workflow_companion_md    = _mr_m._build_workflow_companion_md
_build_tasks_companion_md       = _mr_m._build_tasks_companion_md
_build_insights_companion_md    = _mr_m._build_insights_companion_md
_md_italic_safe                 = _mr_m._md_italic_safe
_build_usage_insights_md        = _mr_m._build_usage_insights_md
_build_waste_analysis_md        = _mr_m._build_waste_analysis_md
_build_cache_efficiency_md      = _mr_m._build_cache_efficiency_md
_build_velocity_md              = _mr_m._build_velocity_md
_build_session_shape_histograms_md = _mr_m._build_session_shape_histograms_md
_build_cache_economics_md       = _mr_m._build_cache_economics_md
_build_project_concentration_md = _mr_m._build_project_concentration_md
_build_activity_heatmap_md      = _mr_m._build_activity_heatmap_md
_build_session_activity_by_hour_md = _mr_m._build_session_activity_by_hour_md
_build_cost_over_time_md        = _mr_m._build_cost_over_time_md
del _mr_m

_cl_m = _load_leaf("_cli")
_SESSION_RE                     = _cl_m._SESSION_RE
_SLUG_RE                        = _cl_m._SLUG_RE
_validate_session_id            = _cl_m._validate_session_id
_validate_slug                  = _cl_m._validate_slug
_projects_dir                   = _cl_m._projects_dir
_ensure_within_projects         = _cl_m._ensure_within_projects
_cwd_to_slug                    = _cl_m._cwd_to_slug
_find_jsonl_files               = _cl_m._find_jsonl_files
_list_all_projects              = _cl_m._list_all_projects
_slug_to_friendly_path          = _cl_m._slug_to_friendly_path
_resolve_session                = _cl_m._resolve_session
_env_validated                  = _cl_m._env_validated
_env_slug                       = _cl_m._env_slug
_env_session_id                 = _cl_m._env_session_id
_list_sessions                  = _cl_m._list_sessions
_build_parser                   = _cl_m._build_parser
_maybe_warn_chart_license       = _cl_m._maybe_warn_chart_license
_load_compare_module            = _cl_m._load_compare_module
main                            = _cl_m.main
del _cl_m

_di_m = _load_leaf("_dispatch")
_export_dir                     = _di_m._export_dir
_write_output                   = _di_m._write_output
_unique_run_ts                  = _di_m._unique_run_ts
_ts_sort_key                    = _di_m._ts_sort_key
_scan_export_runs               = _di_m._scan_export_runs
_write_export_manifest          = _di_m._write_export_manifest
_run_prune_exports              = _di_m._run_prune_exports
_SUBAGENT_FILENAME_RE           = _di_m._SUBAGENT_FILENAME_RE
_resolve_subagent_type          = _di_m._resolve_subagent_type
_load_session                   = _di_m._load_session
_slim_blocks_turn               = _di_m._slim_blocks_turn
_run_single_session             = _di_m._run_single_session
_run_render_tasks               = _di_m._run_render_tasks
_run_prepare_tasks              = _di_m._run_prepare_tasks
_run_prepare_insights           = _di_m._run_prepare_insights
_run_render_insights            = _di_m._run_render_insights
_run_project_cost               = _di_m._run_project_cost
_run_all_projects               = _di_m._run_all_projects
_instance_export_root           = _di_m._instance_export_root
_dispatch_instance              = _di_m._dispatch_instance
_render_instance_text           = _di_m._render_instance_text
_render_instance_csv            = _di_m._render_instance_csv
_render_instance_md             = _di_m._render_instance_md
_render_instance_html           = _di_m._render_instance_html
_print_self_cost_summary        = _di_m._print_self_cost_summary
_dispatch                       = _di_m._dispatch
del _di_m

_hs_m = _load_leaf("_html_sections")
_fmt_content_cell               = _hs_m._fmt_content_cell
_fmt_content_title              = _hs_m._fmt_content_title
_footer_text                    = _hs_m._footer_text
_session_duration_stats         = _hs_m._session_duration_stats
_build_session_duration_html    = _hs_m._build_session_duration_html
_fmt_delta_pct                  = _hs_m._fmt_delta_pct
_build_weekly_rollup_html       = _hs_m._build_weekly_rollup_html
_build_session_blocks_html      = _hs_m._build_session_blocks_html
_build_tod_epoch_blob           = _hs_m._build_tod_epoch_blob
_build_hour_of_day_html         = _hs_m._build_hour_of_day_html
_build_punchcard_html           = _hs_m._build_punchcard_html
_tz_dropdown_options            = _hs_m._tz_dropdown_options
_build_tod_heatmap_html         = _hs_m._build_tod_heatmap_html
_fmt_cost                       = _hs_m._fmt_cost
_build_by_skill_html            = _hs_m._build_by_skill_html
_build_request_units_html       = _hs_m._build_request_units_html
_build_by_subagent_type_html    = _hs_m._build_by_subagent_type_html
_build_by_workflow_html         = _hs_m._build_by_workflow_html
_build_workflow_companion_html  = _hs_m._build_workflow_companion_html
_build_tasks_companion_html     = _hs_m._build_tasks_companion_html
_build_insights_companion_html  = _hs_m._build_insights_companion_html
_md_inline_to_html              = _hs_m._md_inline_to_html
_build_tasks_placeholder_html   = _hs_m._build_tasks_placeholder_html
_build_export_manifest_html     = _hs_m._build_export_manifest_html
_build_subagent_share_card_html = _hs_m._build_subagent_share_card_html
_build_subagent_turn_share_card_html = _hs_m._build_subagent_turn_share_card_html
_build_plan_leverage_card_html  = _hs_m._build_plan_leverage_card_html
_build_ttl_mix_card_html        = _hs_m._build_ttl_mix_card_html
_build_thinking_card_html       = _hs_m._build_thinking_card_html
_build_tool_calls_card_html     = _hs_m._build_tool_calls_card_html
_build_advisor_card_html        = _hs_m._build_advisor_card_html
_build_partial_hit_card_html    = _hs_m._build_partial_hit_card_html
_build_window_ribbon_html       = _hs_m._build_window_ribbon_html
_build_attribution_coverage_html = _hs_m._build_attribution_coverage_html
_build_within_session_split_html = _hs_m._build_within_session_split_html
_build_cache_breaks_html        = _hs_m._build_cache_breaks_html
_build_usage_insights_html      = _hs_m._build_usage_insights_html
_build_waste_analysis_html      = _hs_m._build_waste_analysis_html
_theme_css                      = _hs_m._theme_css
_theme_picker_markup            = _hs_m._theme_picker_markup
_theme_bootstrap_head_js        = _hs_m._theme_bootstrap_head_js
_theme_bootstrap_body_js        = _hs_m._theme_bootstrap_body_js
_overlay_css                    = _hs_m._overlay_css
_overlay_js                     = _hs_m._overlay_js
_stamp_sections_and_build_chips = _hs_m._stamp_sections_and_build_chips
_OVERLAY_NAMED_SECTIONS         = _hs_m._OVERLAY_NAMED_SECTIONS
_build_chartrail_section_html   = _hs_m._build_chartrail_section_html
_chartrail_script               = _hs_m._chartrail_script
_build_daily_cost_rail_html     = _hs_m._build_daily_cost_rail_html
_daily_cost_rail_script         = _hs_m._daily_cost_rail_script
_build_cache_efficiency_html    = _hs_m._build_cache_efficiency_html
_build_velocity_html            = _hs_m._build_velocity_html
_build_cost_over_time_svg_html  = _hs_m._build_cost_over_time_svg_html
_squarify                       = _hs_m._squarify
_build_cost_treemap_html        = _hs_m._build_cost_treemap_html
_build_vital_signs_html         = _hs_m._build_vital_signs_html
_build_session_shape_histograms_html = _hs_m._build_session_shape_histograms_html
_build_cache_economics_html     = _hs_m._build_cache_economics_html
_build_project_concentration_html = _hs_m._build_project_concentration_html
_build_activity_heatmap_html    = _hs_m._build_activity_heatmap_html
_build_session_activity_by_hour_html = _hs_m._build_session_activity_by_hour_html
render_html                     = _hs_m.render_html
del _hs_m

_rp_m = _load_leaf("_report")
_compute_subagent_share             = _rp_m._compute_subagent_share
_build_compaction_summary           = _rp_m._build_compaction_summary
_compute_within_session_split       = _rp_m._compute_within_session_split
_compute_window_stats               = _rp_m._compute_window_stats
_compute_cache_economics            = _rp_m._compute_cache_economics
_compute_project_concentration      = _rp_m._compute_project_concentration
_compute_activity_heatmap           = _rp_m._compute_activity_heatmap
_compute_instance_subagent_share    = _rp_m._compute_instance_subagent_share
_median                             = _rp_m._median
_compute_prompt_anchor_indices      = _rp_m._compute_prompt_anchor_indices
_attribute_subagent_tokens          = _rp_m._attribute_subagent_tokens
_build_report                       = _rp_m._build_report
_build_resumes                      = _rp_m._build_resumes
_project_summary_from_report        = _rp_m._project_summary_from_report
_build_instance_daily               = _rp_m._build_instance_daily
_aggregate_totals                   = _rp_m._aggregate_totals
_aggregate_models                   = _rp_m._aggregate_models
_merge_bucket_rows                  = _rp_m._merge_bucket_rows
_aggregate_attribution_summary      = _rp_m._aggregate_attribution_summary
_build_instance_report              = _rp_m._build_instance_report
del _rp_m

_da_m = _load_leaf("_data")
_pricing_for                = _da_m._pricing_for
_pricing_for_at             = _da_m._pricing_for_at
_pricing_for_turn           = _da_m._pricing_for_turn
_load_pricing_supplement    = _da_m._load_pricing_supplement
_fast_multiplier_for        = _da_m._fast_multiplier_for
_parse_jsonl                = _da_m._parse_jsonl
_parse_cache_dir            = _da_m._parse_cache_dir
_parse_cache_key            = _da_m._parse_cache_key
_cached_parse_jsonl         = _da_m._cached_parse_jsonl
_prune_cache_global         = _da_m._prune_cache_global
_CONTENT_LETTERS            = _da_m._CONTENT_LETTERS
_BLOCK_WINDOW_SEC           = _da_m._BLOCK_WINDOW_SEC
_parse_iso_epoch            = _da_m._parse_iso_epoch
_build_session_blocks       = _da_m._build_session_blocks
_build_weekly_rollup        = _da_m._build_weekly_rollup
_weekly_block_counts        = _da_m._weekly_block_counts
_derive_total_fields        = _da_m._derive_total_fields
_totals_from_turns          = _da_m._totals_from_turns
_add_totals                 = _da_m._add_totals
_model_breakdown            = _da_m._model_breakdown
_detect_cache_breaks        = _da_m._detect_cache_breaks
_TURN_CHARACTER_LABELS      = _da_m._TURN_CHARACTER_LABELS
_RISK_CATEGORIES            = _da_m._RISK_CATEGORIES
_PASTE_BOMB_CHARS           = _da_m._PASTE_BOMB_CHARS
_EXT_GROUP                  = _da_m._EXT_GROUP
_BASH_PATH_RE               = _da_m._BASH_PATH_RE
_READ_EXT_RE                = _da_m._READ_EXT_RE
_analyze_stop_reasons       = _da_m._analyze_stop_reasons
_detect_retry_chains        = _da_m._detect_retry_chains
_assign_context_segments    = _da_m._assign_context_segments
_detect_file_reaccesses     = _da_m._detect_file_reaccesses
_detect_verbose_edits       = _da_m._detect_verbose_edits
_classify_turn              = _da_m._classify_turn
_build_waste_analysis       = _da_m._build_waste_analysis
_empty_skill_row            = _da_m._empty_skill_row
_accumulate_bucket          = _da_m._accumulate_bucket
_finalise_skill_rows        = _da_m._finalise_skill_rows
_build_by_skill             = _da_m._build_by_skill
_build_request_units        = _da_m._build_request_units
_compute_velocity_stats     = _da_m._compute_velocity_stats
_VELOCITY_CYCLE_CAP_S       = _da_m._VELOCITY_CYCLE_CAP_S
_compute_session_shape_histograms = _da_m._compute_session_shape_histograms
_compute_session_activity_by_hour = _da_m._compute_session_activity_by_hour
_HIST_DURATION_LABELS       = _da_m._HIST_DURATION_LABELS
_HIST_TURN_LABELS           = _da_m._HIST_TURN_LABELS
_HIST_COST_LABELS           = _da_m._HIST_COST_LABELS
_detect_multi_intent        = _da_m._detect_multi_intent
_assemble_tasks             = _da_m._assemble_tasks
_build_tasks_skeleton       = _da_m._build_tasks_skeleton
_render_tasks_worksheet     = _da_m._render_tasks_worksheet
_TASKS_WORKSHEET_UNIT_CAP   = _da_m._TASKS_WORKSHEET_UNIT_CAP
_assemble_insights          = _da_m._assemble_insights
_build_insights_skeleton    = _da_m._build_insights_skeleton
_build_insights_digest      = _da_m._build_insights_digest
_insights_facts             = _da_m._insights_facts
_insights_corpus_units      = _da_m._insights_corpus_units
_INSIGHTS_SCHEMA_VERSION    = _da_m._INSIGHTS_SCHEMA_VERSION
_INSIGHTS_LENSES            = _da_m._INSIGHTS_LENSES
_INSIGHTS_DIGEST_UNIT_CAP   = _da_m._INSIGHTS_DIGEST_UNIT_CAP
_INSIGHTS_SNIPPET_CAP       = _da_m._INSIGHTS_SNIPPET_CAP
_INSIGHTS_SECTION_STUBS     = _da_m._INSIGHTS_SECTION_STUBS
_cluster_request_units      = _da_m._cluster_request_units
_suggest_verdict            = _da_m._suggest_verdict
_seed_title                 = _da_m._seed_title
_TASKS_GROUPING_SCHEMA_VERSION = _da_m._TASKS_GROUPING_SCHEMA_VERSION
_SELF_COST_SKILL_NAMES      = _da_m._SELF_COST_SKILL_NAMES
_summarize_self_cost        = _da_m._summarize_self_cost
_empty_subagent_row         = _da_m._empty_subagent_row
_finalise_subagent_rows     = _da_m._finalise_subagent_rows
_build_by_subagent_type     = _da_m._build_by_subagent_type
_build_by_workflow          = _da_m._build_by_workflow
_write_evidence_pack        = _da_m._write_evidence_pack
_csv_safe                   = _da_m._csv_safe
_SafeCsvWriter              = _da_m._SafeCsvWriter
del _da_m

_he_m = _load_leaf("_health")
_build_session_health           = _he_m.build_session_health
_build_session_behavior         = _he_m.build_session_behavior
_classify_outcome               = _he_m.classify_outcome
_compute_tool_health            = _he_m.compute_tool_health
_compute_context_pressure       = _he_m.compute_context_pressure
_compute_health_score           = _he_m.compute_health_score
_detect_automated_session       = _he_m.detect_automated_session
_health_context_window_for      = _he_m._context_window_for
del _he_m

_inv_m = _load_leaf("_invariants")
_run_invariants                 = _inv_m._run_invariants
_format_invariant_results       = _inv_m._format_invariant_results
_invariants_exit_code           = _inv_m._invariants_exit_code
_INVARIANT_EXIT_CODE            = _inv_m._INVARIANT_EXIT_CODE
del _inv_m


# ---------------------------------------------------------------------------
# Output dispatch
# ---------------------------------------------------------------------------

_RENDERERS = {
    "text": render_text,
    "json": render_json,
    "csv":  render_csv,
    "md":   render_md,
    "html": render_html,
}
if __name__ == "__main__":
    main()
