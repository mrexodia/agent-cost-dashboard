#!/usr/bin/env python3
"""Serve a dynamic HTML dashboard with cost statistics for all pi-agent sessions."""

import hashlib
import json
import multiprocessing
import os
import pickle
import re
import subprocess
import tempfile
import threading
import urllib.parse
import uuid
from concurrent.futures import ProcessPoolExecutor
from functools import lru_cache
from pathlib import Path
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import html
import http.server
import socketserver
import argparse
import shlex
import shutil
import sqlite3
import sys
from typing import TypedDict, DefaultDict

from antigravity_cost import (
    decode_protobuf,
    read_model_names as read_antigravity_model_names,
    resolve_model_name as antigravity_model_name,
)


# Type definitions
class ModelStats(TypedDict):
    messages: int
    tokens: int
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    reasoning_tokens: int
    cost: float
    llm_time: float


class ToolStats(TypedDict):
    calls: int
    time: float
    errors: int


class DailyStats(TypedDict):
    messages: int
    cost: float
    # Per-model cost breakdown for stacked bar chart.
    # Keys are model names, values are accumulated costs.
    models: dict[str, float]


class SessionStats(TypedDict):
    messages: int
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    reasoning_tokens: int
    total_tokens: int
    cost_total: float
    models: DefaultDict[str, ModelStats]
    start: datetime | None
    end: datetime | None
    llm_time: float
    tool_time: float
    tools: DefaultDict[str, ToolStats]
    # Output tokens and LLM seconds of the calls that were timed.
    tps_tokens: int
    tps_time: float
    daily_stats: DefaultDict[str, DailyStats]
    cwd: str


class ProjectStats(TypedDict):
    name: str
    agent_cmd: str
    sessions: list["Session"]
    total_messages: int
    total_tokens: int
    total_input_tokens: int
    total_output_tokens: int
    total_cache_read_tokens: int
    total_cache_write_tokens: int
    total_reasoning_tokens: int
    total_cost: float
    total_llm_time: float
    total_tool_time: float
    models: DefaultDict[str, ModelStats]
    tools: DefaultDict[str, ToolStats]
    daily_stats: DefaultDict[str, DailyStats]
    first_activity: datetime | None
    last_activity: datetime | None
    # Output tokens and LLM seconds of the calls that were timed.
    tps_tokens: int
    tps_time: float


class GlobalStats(TypedDict):
    total_cost: float
    total_tokens: int
    total_input_tokens: int
    total_output_tokens: int
    total_cache_read_tokens: int
    total_cache_write_tokens: int
    total_reasoning_tokens: int
    total_messages: int
    total_sessions: int
    total_projects: int
    total_llm_time: float
    total_tool_time: float
    models: DefaultDict[str, ModelStats]
    tools: DefaultDict[str, ToolStats]
    daily_stats: DefaultDict[str, DailyStats]
    # Output tokens and LLM seconds of the calls that were timed.
    tps_tokens: int
    tps_time: float


class Session(TypedDict):
    """Session data for a single agent session."""

    file: str
    path: str
    uid: str
    relative_path: str
    cwd: str
    agent_cmd: str
    messages: int
    tokens: int
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    reasoning_tokens: int
    cost: float
    start: datetime | None
    end: datetime | None
    duration: float
    llm_time: float
    tool_time: float
    tools: dict[str, ToolStats]
    avg_tps: float
    subagent_sessions: list["Session"]


# Helper functions to create properly-typed defaultdicts
def create_model_stats() -> ModelStats:
    return {
        "messages": 0,
        "tokens": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "reasoning_tokens": 0,
        "cost": 0.0,
        "llm_time": 0.0,
    }


def create_tool_stats() -> ToolStats:
    return {"calls": 0, "time": 0.0, "errors": 0}


def create_daily_stats() -> DailyStats:
    return {"messages": 0, "cost": 0.0, "models": {}}


# Session directories for different agents: (path, agent_command, source_type)
# source_type: "standard" (pi/omp), "claude" (~/.claude/projects), "codex" (~/.codex/sessions), "antigravity"
SESSIONS_DIRS = [
    (Path.home() / ".pi" / "agent" / "sessions", "pi", "standard"),
    (
        Path.home() / "agentbox" / "config" / ".pi" / "agent" / "sessions",
        "pi",
        "standard",
    ),
    (Path.home() / ".omp" / "agent" / "sessions", "omp", "standard"),
    (Path.home() / ".claude" / "projects", "claude", "claude"),
    (Path.home() / ".codex" / "sessions", "codex", "codex"),
    (Path.home() / ".gemini" / "tmp", "gemini-cli", "gemini"),
    (Path.home() / ".gemini" / "antigravity-cli", "agy", "antigravity"),
    (Path.home() / ".gemini" / "antigravity", "agy", "antigravity"),
    (Path.home() / ".antigravity", "agy", "antigravity"),
    (Path.home() / ".local" / "share" / "opencode", "opencode", "opencode"),
]
# Sessions that are identified by an id resolved through the agent's own
# tooling rather than by a file on disk. OpenCode keeps every session in one
# database, so there is no per-session path to check before exporting.
SESSION_ID_ONLY_AGENTS = {"opencode"}
TEMP_DIR = Path(tempfile.gettempdir()) / "pi-dashboard"
ASSETS_DIR = Path(__file__).parent / "assets"

# Registry mapping session UUIDs to session data
# This keeps sensitive path/command info server-side only
SESSION_REGISTRY: dict[str, Session] = {}


def clear_session_registry() -> None:
    """Clear all sessions from the registry."""
    SESSION_REGISTRY.clear()


def get_session_id_from_file(
    filepath: str, source_type: str = "standard"
) -> str | None:
    """Extract session ID from a session file.

    For standard (pi/omp): read the ID from the session record. Newer OMP
    files may put an in-place title metadata record before it.
    For claude / antigravity: use the filename stem (UUID)
    For codex: read session_meta.payload.id
    """
    if source_type in ("claude", "antigravity"):
        return Path(filepath).stem
    return _cached(
        f"session-id:{source_type}",
        Path(filepath),
        _file_signature(Path(filepath)),
        lambda: _read_session_id(filepath, source_type),
    )


def _read_session_id(filepath: str, source_type: str) -> str | None:
    try:
        with open(filepath, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    data = json.loads(line)
                except (json.JSONDecodeError, TypeError):
                    continue
                if source_type == "codex":
                    if data.get("type") == "session_meta":
                        return data.get("payload", {}).get("id")
                elif data.get("type") == "session" and "id" in data:
                    return data["id"]
    except (OSError, json.JSONDecodeError, KeyError, TypeError):
        pass
    return None


# Manual pricing for models that report zero cost (price per million tokens).
# Format: model_pattern -> {"input": price_per_M, "output": price_per_M, "cache_read": price_per_M}
# Prices sourced from OpenRouter (openrouter.ai/api/v1/models) as of 2026-05
#
# Rules:
#  - Only add entries for specific known model versions. No broad family prefixes
#    (e.g. "gpt-5", "gpt-4") — a generic pattern can silently misprice a totally
#    different model in the same family at a wildly wrong rate.
#  - More specific patterns must appear before less specific ones (dict is ordered).
#  - Cache pricing from provider docs where available; 0.0 where unknown.
MANUAL_PRICING = {
    # ── Gemini (Google Cloud Code Assist / OpenRouter) ────────────────────────
    "gemini-2.5-pro": {
        "input": 1.25,
        "output": 10.00,
        "cache_read": 0.125,
        "cache_write": 0.375,
    },
    "gemini-2.5-flash-lite": {
        "input": 0.10,
        "output": 0.40,
        "cache_read": 0.025,
        "cache_write": 0.083,
    },
    "gemini-2.5-flash": {
        "input": 0.30,
        "output": 2.50,
        "cache_read": 0.03,
        "cache_write": 0.083,
    },
    "gemini-2.0-flash": {
        "input": 0.10,
        "output": 0.40,
        "cache_read": 0.025,
        "cache_write": 0.083,
    },
    "gemini-1.5-pro": {
        "input": 1.25,
        "output": 5.00,
        "cache_read": 0.31,
        "cache_write": 1.25,
    },
    "gemini-1.5-flash": {
        "input": 0.075,
        "output": 0.30,
        "cache_read": 0.01875,
        "cache_write": 0.075,
    },
    "gemini-3-flash-preview": {
        "input": 0.50,
        "output": 3.00,
        "cache_read": 0.05,
        "cache_write": 0.083,
    },
    "gemini-3-pro-preview": {
        "input": 2.00,
        "output": 12.00,
        "cache_read": 0.20,
        "cache_write": 0.375,
    },
    "gemini-3.1-pro-preview": {
        "input": 2.00,
        "output": 12.00,
        "cache_read": 0.20,
        "cache_write": 0.375,
    },
    # ── Gemini 3.1+ (Antigravity model tiers) ─────────────────────────────────
    # Antigravity labels models as display names ("Gemini 3.1 Pro (High)"), which
    # the antigravity analyzer normalizes to hyphens before pricing, so these
    # hyphenated patterns match every tier suffix (Low/Medium/High/Thinking).
    "gemini-3.1-flash-lite": {
        "input": 0.25,
        "output": 1.50,
        "cache_read": 0.025,
        "cache_write": 0.083,
    },
    "gemini-3.1-flash": {
        "input": 0.50,
        "output": 3.00,
        "cache_read": 0.05,
        "cache_write": 0.083,
    },
    "gemini-3.1-pro": {
        "input": 2.00,
        "output": 12.00,
        "cache_read": 0.20,
        "cache_write": 0.375,
    },
    # Gemini 3.5–3.8 Flash all bill at the $0.50/$3.00 Flash tier.
    "gemini-3.5-flash": {
        "input": 0.50,
        "output": 3.00,
        "cache_read": 0.05,
        "cache_write": 0.083,
    },
    "gemini-3.6-flash": {
        "input": 0.50,
        "output": 3.00,
        "cache_read": 0.05,
        "cache_write": 0.083,
    },
    "gemini-3.7-flash": {
        "input": 0.50,
        "output": 3.00,
        "cache_read": 0.05,
        "cache_write": 0.083,
    },
    "gemini-3.8-flash": {
        "input": 0.50,
        "output": 3.00,
        "cache_read": 0.05,
        "cache_write": 0.083,
    },
    # ── Claude (Anthropic API pricing per 1M tokens) ──────────────────────────
    # Specific version strings avoid mislabelling different-priced variants.
    # pi sessions use hyphens (claude-opus-4-5); direct API / OR use dots (4.5).
    # claude-opus-4.5 / 4.6 — $5/$25
    "claude-opus-4.5": {
        "input": 5.0,
        "output": 25.0,
        "cache_read": 0.5,
        "cache_write": 6.25,
    },
    "claude-opus-4-5": {
        "input": 5.0,
        "output": 25.0,
        "cache_read": 0.5,
        "cache_write": 6.25,
    },
    "claude-opus-4.6": {
        "input": 5.0,
        "output": 25.0,
        "cache_read": 0.5,
        "cache_write": 6.25,
    },
    "claude-opus-4-6": {
        "input": 5.0,
        "output": 25.0,
        "cache_read": 0.5,
        "cache_write": 6.25,
    },
    # claude-opus-4.7 / 4.8 — same $5/$25 tier as 4.5/4.6
    "claude-opus-4.7": {
        "input": 5.0,
        "output": 25.0,
        "cache_read": 0.5,
        "cache_write": 6.25,
    },
    "claude-opus-4-7": {
        "input": 5.0,
        "output": 25.0,
        "cache_read": 0.5,
        "cache_write": 6.25,
    },
    "claude-opus-4.8": {
        "input": 5.0,
        "output": 25.0,
        "cache_read": 0.5,
        "cache_write": 6.25,
    },
    "claude-opus-4-8": {
        "input": 5.0,
        "output": 25.0,
        "cache_read": 0.5,
        "cache_write": 6.25,
    },
    # claude-opus-4.0 / 4.1 — $15/$75 (different, more expensive model)
    "claude-opus-4.1": {
        "input": 15.0,
        "output": 75.0,
        "cache_read": 1.5,
        "cache_write": 18.75,
    },
    "claude-opus-4-1": {
        "input": 15.0,
        "output": 75.0,
        "cache_read": 1.5,
        "cache_write": 18.75,
    },
    "claude-opus-4.0": {
        "input": 15.0,
        "output": 75.0,
        "cache_read": 1.5,
        "cache_write": 18.75,
    },
    "claude-opus-4-0": {
        "input": 15.0,
        "output": 75.0,
        "cache_read": 1.5,
        "cache_write": 18.75,
    },
    "claude-sonnet-4": {
        "input": 3.0,
        "output": 15.0,
        "cache_read": 0.3,
        "cache_write": 3.75,
    },
    "claude-haiku-4": {
        "input": 1.0,
        "output": 5.0,
        "cache_read": 0.1,
        "cache_write": 1.25,
    },
    # ── GLM (Z-AI / ZhipuAI) ─────────────────────────────────────────────────
    "glm-4.7": {
        "input": 0.38,
        "output": 1.74,
        "cache_read": 0.0,
        "cache_write": 0.0,
    },
    "glm-4.5-air": {
        "input": 0.13,
        "output": 0.85,
        "cache_read": 0.025,
        "cache_write": 0.0,
    },
    # ── Grok (xAI) ───────────────────────────────────────────────────────────
    "grok-code-fast-1": {
        "input": 0.20,
        "output": 1.50,
        "cache_read": 0.02,
    },
    # ── OpenAI / Codex ────────────────────────────────────────────────────────
    # More specific patterns before less specific ones.
    # Cache pricing ~10% of input (Codex CLI product rate).
    "gpt-5.3-codex": {
        "input": 1.75,
        "output": 14.0,
        "cache_read": 0.175,
    },
    "gpt-5.2-codex": {
        "input": 1.75,
        "output": 14.0,
        "cache_read": 0.175,
    },
    "gpt-5.1-codex": {
        "input": 1.25,
        "output": 10.0,
        "cache_read": 0.125,
    },
    "gpt-5-codex": {
        "input": 1.25,
        "output": 10.0,
        "cache_read": 0.125,
    },
    "gpt-5.4": {
        "input": 2.50,
        "output": 15.0,
        "cache_read": 0.25,
    },
    "o3": {
        "input": 2.0,
        "output": 8.0,
        "cache_read": 0.5,
    },
    "o4-mini": {
        "input": 1.1,
        "output": 4.4,
        "cache_read": 0.275,
    },
    # gpt-oss-120b — Antigravity's open-weight tier; served at a local rate.
    "gpt-oss-120b": {
        "input": 0.15,
        "output": 0.60,
        "cache_read": 0.015,
    },
}


# Live pricing from OpenRouter, read from the committed models.json next to this
# script (refresh it with `python3 update_models.py`). Prices are per-token
# strings that we convert to dollars-per-million. MANUAL_PRICING above is the
# offline fallback for models missing from the file.
OPENROUTER_MODELS_FILE = Path(__file__).parent / "models.json"
_OPENROUTER_PRICING: dict[str, dict[str, float]] | None = None


def _normalize_model_name(name: str) -> str:
    """Collapse a model id to a vendor-/format-agnostic key for matching.

    Drops any 'vendor/' prefix, lowercases, strips a trailing YYYYMMDD date
    stamp, and unifies '.'/'-' version separators so 'claude-opus-4-8',
    'anthropic/claude-opus-4.8' and 'claude-opus-4-8-20260528' all collapse to
    the same key.
    """
    name = name.split("/")[-1].lower()
    name = re.sub(r"-20\d{6}$", "", name)
    return name.replace(".", "-")


def _load_openrouter_models() -> dict:
    """Return the OpenRouter models payload from the local models.json.

    Returns {} when the file is missing or unreadable (built-in pricing is then
    used as a fallback)."""
    if not OPENROUTER_MODELS_FILE.exists():
        print(
            f"{OPENROUTER_MODELS_FILE.name} not found; using built-in pricing. "
            "Run `python3 update_models.py` to fetch live pricing."
        )
        return {}
    try:
        return json.loads(OPENROUTER_MODELS_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _build_openrouter_pricing() -> dict[str, dict[str, float]]:
    """Build {normalized_model -> per-million pricing} from the OpenRouter data."""
    pricing: dict[str, dict[str, float]] = {}
    for m in _load_openrouter_models().get("data", []):
        model_id = m.get("id")
        raw = m.get("pricing") or {}
        if not model_id:
            continue

        def per_million(key: str) -> float:
            try:
                return float(raw.get(key, 0) or 0) * 1_000_000
            except (TypeError, ValueError):
                return 0.0

        entry = {
            "input": per_million("prompt"),
            "output": per_million("completion"),
            "cache_read": per_million("input_cache_read"),
            "cache_write": per_million("input_cache_write"),
        }
        # Routers such as openrouter/auto use -1 for unknown pricing, not
        # a negative charge. Leave them unpriced so manual fallback can apply.
        if any(rate < 0 for rate in entry.values()):
            continue
        key = _normalize_model_name(model_id)
        # Don't let a $0 variant clobber an already-priced entry.
        if key in pricing and entry["input"] == 0 and entry["output"] == 0:
            continue
        pricing[key] = entry
    return pricing


def get_openrouter_cost(
    model: str,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int,
    cache_write_tokens: int = 0,
) -> float | None:
    """Cost from live OpenRouter pricing, or None when the model isn't listed."""
    global _OPENROUTER_PRICING
    if _OPENROUTER_PRICING is None:
        _OPENROUTER_PRICING = _build_openrouter_pricing()
    pricing = _OPENROUTER_PRICING.get(_normalize_model_name(model))
    if not pricing:
        return None
    return (
        (input_tokens / 1_000_000) * pricing["input"]
        + (output_tokens / 1_000_000) * pricing["output"]
        + (cache_read_tokens / 1_000_000) * pricing["cache_read"]
        + (cache_write_tokens / 1_000_000) * pricing["cache_write"]
    )


def get_manual_cost(
    model: str,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int,
    cache_write_tokens: int = 0,
) -> float:
    """Calculate cost, preferring live OpenRouter pricing, then the built-in table."""
    or_cost = get_openrouter_cost(
        model, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens
    )
    if or_cost is not None:
        return or_cost

    model_lower = model.lower()
    # Prefer the longest (most specific) matching pattern so e.g.
    # "gemini-2.5-flash-lite" matches its own entry rather than the shorter
    # "gemini-2.5-flash" pattern that happens to be a substring of it.
    best_pattern = None
    for pattern in MANUAL_PRICING:
        if pattern in model_lower:
            if best_pattern is None or len(pattern) > len(best_pattern):
                best_pattern = pattern
    if best_pattern is not None:
        pricing = MANUAL_PRICING[best_pattern]
        input_cost = (input_tokens / 1_000_000) * pricing["input"]
        output_cost = (output_tokens / 1_000_000) * pricing["output"]
        cache_read_cost = (cache_read_tokens / 1_000_000) * pricing.get("cache_read", 0)
        cache_write_cost = (cache_write_tokens / 1_000_000) * pricing.get(
            "cache_write", 0
        )
        return input_cost + output_cost + cache_read_cost + cache_write_cost
    return 0.0


def parse_timestamp(ts):
    """Parse ISO timestamp string to datetime."""
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None


def format_duration(seconds):
    """Format seconds into human-readable duration like 1h23m45s."""
    if seconds < 60:
        return f"{seconds:.0f}s"
    elif seconds < 3600:
        mins = int(seconds // 60)
        secs = int(seconds % 60)
        return f"{mins}m{secs:02d}s" if secs else f"{mins}m"
    else:
        hours = int(seconds // 3600)
        mins = int((seconds % 3600) // 60)
        return f"{hours}h{mins:02d}m" if mins else f"{hours}h"


def load_asset(name: str) -> str:
    """Read a dashboard asset bundled with the script."""
    return (ASSETS_DIR / name).read_text(encoding="utf-8")


def format_full_number(value: int | float) -> str:
    """Render a count without locale-dependent grouping."""
    return str(int(round(value)))


def trim_one_decimal(value: float) -> str:
    text = f"{value:.1f}"
    return text[:-2] if text.endswith(".0") else text


def format_tokens(value: int | float) -> str:
    """Compact count for high-level cards and summary columns."""
    n = float(value or 0)
    sign = "-" if n < 0 else ""
    n = abs(n)
    for size, suffix in (
        (1_000_000_000_000, "T"),
        (1_000_000_000, "B"),
        (1_000_000, "M"),
        (1_000, "k"),
    ):
        if n >= size:
            return f"{sign}{trim_one_decimal(n / size)}{suffix}"
    return f"{sign}{format_full_number(n)}"


def json_for_script(data) -> str:
    """Serialize JSON safely for embedding in a script tag."""
    return json.dumps(data).replace("</", "<\\/")


def render_token_summary_card(global_stats: GlobalStats) -> str:
    """Render the global token card with separated cache read/write counts."""
    items = [
        ("Input", global_stats["total_input_tokens"]),
        ("Output", global_stats["total_output_tokens"]),
        ("Cache read", global_stats["total_cache_read_tokens"]),
        ("Cache write", global_stats["total_cache_write_tokens"]),
        ("Reasoning", global_stats["total_reasoning_tokens"]),
    ]
    rows = "".join(
        f'<div><span>{label}</span><strong title="{format_full_number(count)}">{format_tokens(count)}</strong></div>'
        for label, count in items
    )
    return f"""
            <div class="stat-card token-card">
                <div class="label">Total Tokens</div>
                <div class="value">{format_tokens(global_stats["total_tokens"])}</div>
                <div class="token-breakdown">{rows}</div>
            </div>"""


def calc_avg_tokens_per_sec(stats) -> float:
    """Calculate average tokens/second over the timed calls in stats.

    Returns a token-time-weighted average (sum tokens / sum seconds), or 0 if
    nothing was timed — averaging per-call ratios directly would let a small,
    fast call skew the result as much as a large, slow one.
    """
    if stats["tps_time"] <= 0:
        return 0.0
    return stats["tps_tokens"] / stats["tps_time"]


TOKEN_DETAIL_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
)
MODEL_STAT_FIELDS = (
    "messages",
    "tokens",
    *TOKEN_DETAIL_FIELDS,
    "cost",
    "llm_time",
)


def create_session_stats() -> SessionStats:
    """Create a zeroed stats record for one session file."""
    return {
        "messages": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "reasoning_tokens": 0,
        "total_tokens": 0,
        "cost_total": 0.0,
        "models": defaultdict(create_model_stats),
        "start": None,
        "end": None,
        "llm_time": 0.0,
        "tool_time": 0.0,
        "tools": defaultdict(create_tool_stats),
        "tps_tokens": 0,
        "tps_time": 0.0,
        "daily_stats": defaultdict(create_daily_stats),
        "cwd": "",
    }


def _record_timestamp(stats: SessionStats, ts: datetime | None) -> None:
    if not ts:
        return
    if stats["start"] is None or ts < stats["start"]:
        stats["start"] = ts
    if stats["end"] is None or ts > stats["end"]:
        stats["end"] = ts


def record_llm_usage(
    stats: SessionStats,
    model: str,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int,
    cache_write_tokens: int = 0,
    reasoning_tokens: int = 0,
    total_tokens: int | None = None,
    cost: float = 0.0,
    ts: datetime | None = None,
    llm_delta: float = 0.0,
) -> None:
    """Record one LLM usage event into session and per-model stats."""
    total = (
        total_tokens
        if total_tokens is not None
        else input_tokens + output_tokens + cache_read_tokens + cache_write_tokens
    )
    model_name = model or "unknown"

    stats["messages"] += 1
    stats["input_tokens"] += input_tokens
    stats["output_tokens"] += output_tokens
    stats["cache_read_tokens"] += cache_read_tokens
    stats["cache_write_tokens"] += cache_write_tokens
    stats["reasoning_tokens"] += reasoning_tokens
    stats["total_tokens"] += total
    stats["cost_total"] += cost

    mstats = stats["models"][model_name]
    mstats["messages"] += 1
    mstats["tokens"] += total
    mstats["input_tokens"] += input_tokens
    mstats["output_tokens"] += output_tokens
    mstats["cache_read_tokens"] += cache_read_tokens
    mstats["cache_write_tokens"] += cache_write_tokens
    mstats["reasoning_tokens"] += reasoning_tokens
    mstats["cost"] += cost

    if llm_delta > 0 and output_tokens > 0:
        stats["tps_tokens"] += output_tokens
        stats["tps_time"] += llm_delta
        mstats["llm_time"] += llm_delta

    # Attribute cost to the day/model it was actually incurred on, using each
    # LLM call's own timestamp rather than splitting the session total evenly
    # across the session — an even split misattributes cost across a midnight
    # boundary or across models when a session uses more than one.
    if ts:
        day = stats["daily_stats"][ts.strftime("%Y-%m-%d")]
        day["messages"] += 1
        day["cost"] += cost
        day["models"][model_name] = day["models"].get(model_name, 0.0) + cost

    _record_timestamp(stats, ts)


def create_project_stats(name: str, agent_cmd: str) -> ProjectStats:
    """Create a zeroed project aggregate."""
    return {
        "name": name,
        "agent_cmd": agent_cmd,
        "sessions": [],
        "total_messages": 0,
        "total_tokens": 0,
        "total_input_tokens": 0,
        "total_output_tokens": 0,
        "total_cache_read_tokens": 0,
        "total_cache_write_tokens": 0,
        "total_reasoning_tokens": 0,
        "total_cost": 0.0,
        "total_llm_time": 0.0,
        "total_tool_time": 0.0,
        "models": defaultdict(create_model_stats),
        "tools": defaultdict(create_tool_stats),
        "daily_stats": defaultdict(create_daily_stats),
        "first_activity": None,
        "last_activity": None,
        "tps_tokens": 0,
        "tps_time": 0.0,
    }


def build_session_record(
    filepath: Path,
    uid: str,
    relative_path: str,
    stats: SessionStats,
    agent_cmd: str,
    duration: float,
    subagent_sessions: list[Session] | None = None,
) -> Session:
    """Build the serializable session record used by the UI and registry."""
    return Session(
        file=filepath.name,
        path=str(filepath),
        uid=uid,
        relative_path=relative_path,
        cwd=stats["cwd"],
        agent_cmd=agent_cmd,
        messages=stats["messages"],
        tokens=stats["total_tokens"],
        input_tokens=stats["input_tokens"],
        output_tokens=stats["output_tokens"],
        cache_read_tokens=stats["cache_read_tokens"],
        cache_write_tokens=stats["cache_write_tokens"],
        reasoning_tokens=stats["reasoning_tokens"],
        cost=stats["cost_total"],
        start=stats["start"],
        end=stats["end"],
        duration=duration,
        llm_time=stats["llm_time"],
        tool_time=stats["tool_time"],
        tools=dict(stats["tools"]),
        avg_tps=calc_avg_tokens_per_sec(stats),
        subagent_sessions=subagent_sessions or [],
    )


def merge_model_stats(
    target: DefaultDict[str, ModelStats], source: DefaultDict[str, ModelStats]
) -> None:
    for model, source_stats in source.items():
        target_stats = target[model]
        for field in MODEL_STAT_FIELDS:
            target_stats[field] += source_stats.get(field, 0)


def merge_tool_stats(
    target: DefaultDict[str, ToolStats], source: DefaultDict[str, ToolStats]
) -> None:
    for tool_name, source_stats in source.items():
        target_stats = target[tool_name]
        target_stats["calls"] += source_stats["calls"]
        target_stats["time"] += source_stats["time"]
        target_stats["errors"] += source_stats["errors"]


def merge_daily_stats(
    target: DefaultDict[str, DailyStats], source: DefaultDict[str, DailyStats]
) -> None:
    for day, source_stats in source.items():
        target_stats = target[day]
        target_stats["messages"] += source_stats["messages"]
        target_stats["cost"] += source_stats["cost"]
        for model, cost in source_stats["models"].items():
            target_stats["models"][model] = (
                target_stats["models"].get(model, 0.0) + cost
            )


def accumulate_session_into_project(
    project_stats: ProjectStats, stats: SessionStats
) -> None:
    """Add a parsed session (or subagent session) to a project aggregate."""
    project_stats["total_messages"] += stats["messages"]
    project_stats["total_tokens"] += stats["total_tokens"]
    project_stats["total_input_tokens"] += stats["input_tokens"]
    project_stats["total_output_tokens"] += stats["output_tokens"]
    project_stats["total_cache_read_tokens"] += stats["cache_read_tokens"]
    project_stats["total_cache_write_tokens"] += stats["cache_write_tokens"]
    project_stats["total_reasoning_tokens"] += stats["reasoning_tokens"]
    project_stats["total_cost"] += stats["cost_total"]
    project_stats["total_llm_time"] += stats["llm_time"]
    project_stats["total_tool_time"] += stats["tool_time"]
    project_stats["tps_tokens"] += stats["tps_tokens"]
    project_stats["tps_time"] += stats["tps_time"]

    merge_model_stats(project_stats["models"], stats["models"])
    merge_tool_stats(project_stats["tools"], stats["tools"])
    merge_daily_stats(project_stats["daily_stats"], stats["daily_stats"])

    if stats["start"]:
        if (
            project_stats["first_activity"] is None
            or stats["start"] < project_stats["first_activity"]
        ):
            project_stats["first_activity"] = stats["start"]
    if stats["end"]:
        if (
            project_stats["last_activity"] is None
            or stats["end"] > project_stats["last_activity"]
        ):
            project_stats["last_activity"] = stats["end"]


def get_project_path_from_jsonl(project_dir, source_type: str = "standard"):
    """Get the actual project path from the first session file's cwd field."""
    jsonl_files = _list_sessions_dir(project_dir)[0]
    for filepath in jsonl_files:
        try:
            with open(filepath, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    data = json.loads(line)
                    if source_type == "claude":
                        # Most Claude records carry cwd (user, assistant, ...)
                        # but header/meta lines (permission-mode,
                        # file-history-snapshot, summary, ...) do not. Keep
                        # scanning the file until one with cwd shows up rather
                        # than giving up on the first line.
                        if data.get("cwd"):
                            return data["cwd"]
                        continue
                    elif source_type == "codex":
                        if data.get("type") == "session_meta":
                            cwd = data.get("payload", {}).get("cwd")
                            if cwd:
                                return cwd
                    elif source_type == "gemini":
                        # For Gemini, the project name is the parent of the chats directory
                        return project_dir.parent.name
                    else:
                        # OMP 17+ reserves the first line for mutable title
                        # metadata, so keep scanning until the session record.
                        if data.get("type") == "session":
                            cwd = data.get("cwd")
                            if cwd:
                                return cwd
                            break
        except (OSError, json.JSONDecodeError, KeyError, TypeError):
            continue
    return project_dir.name


def analyze_jsonl_file(
    filepath: Path, seen_calls: set | None = None, *, subagent: bool = False
) -> SessionStats:
    """Analyze a single JSONL file and return stats.

    Replies already in seen_calls are skipped, and new ones are added to it.
    """
    stats = create_session_stats()

    last_request_ts = None  # Timestamp of last user message or toolResult
    pending_tool_calls = {}  # tool_call_id -> {"name": str, "timestamp": datetime}
    cwd = ""
    worker_id = None

    try:
        with open(filepath, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    data = json.loads(line.strip())
                    if data.get("type") == "session":
                        cwd = data.get("cwd", cwd)
                        # Copied workers keep their session ID. A /tan clone
                        # inherits the main transcript and shares its call IDs.
                        if subagent and data.get("forkTrigger") != "tan":
                            worker_id = data.get("id") or str(filepath)
                        continue
                    if data.get("type") != "message" or "message" not in data:
                        continue

                    msg = data["message"]
                    ts = parse_timestamp(data.get("timestamp"))
                    role = msg.get("role")

                    # Process assistant messages (with or without usage)
                    if role == "assistant":
                        if seen_calls is not None and ts and data.get("id"):
                            # omp may fill in totalTokens on a copy, so leave it out.
                            usage = msg.get("usage") or {}
                            call = (
                                worker_id,
                                data["id"],
                                data.get("parentId"),
                                ts,
                                msg.get("model"),
                                usage.get("input"),
                                usage.get("output"),
                            )
                            if call in seen_calls:
                                last_request_ts = None
                                continue
                            seen_calls.add(call)

                        # Calculate LLM time for this call
                        llm_delta = 0
                        if ts and last_request_ts:
                            llm_delta = (ts - last_request_ts).total_seconds()
                            if 0 < llm_delta < 300:  # Cap at 5 min to filter outliers
                                stats["llm_time"] += llm_delta
                            else:
                                llm_delta = 0  # Invalid, don't use for tokens/sec
                            last_request_ts = None

                        # Process usage data if present
                        if "usage" in msg:
                            usage = msg["usage"]
                            cost = usage.get("cost", {})
                            model = msg.get("model", "unknown")

                            input_tok = usage.get("input", 0)
                            output_tok = usage.get("output", 0)
                            cache_read_tok = usage.get("cacheRead", 0)
                            cache_write_tok = usage.get("cacheWrite", 0)
                            total_tok = usage.get("totalTokens") or (
                                input_tok
                                + output_tok
                                + cache_read_tok
                                + cache_write_tok
                            )
                            reported_cost = cost.get("total", 0)

                            if reported_cost == 0:
                                reported_cost = get_manual_cost(
                                    model,
                                    input_tok,
                                    output_tok,
                                    cache_read_tok,
                                    cache_write_tok,
                                )

                            record_llm_usage(
                                stats,
                                model,
                                input_tok,
                                output_tok,
                                cache_read_tok,
                                cache_write_tok,
                                total_tokens=total_tok,
                                cost=reported_cost,
                                ts=ts,
                                llm_delta=llm_delta,
                            )

                        # Track tool calls from assistant messages
                        if ts:
                            content = msg.get("content", [])
                            if isinstance(content, list):
                                for item in content:
                                    if (
                                        isinstance(item, dict)
                                        and item.get("type") == "toolCall"
                                    ):
                                        tool_id = item.get("id")
                                        tool_name = item.get("name", "unknown")
                                        if tool_id:
                                            pending_tool_calls[tool_id] = {
                                                "name": tool_name,
                                                "timestamp": ts,
                                            }

                    elif role == "user":
                        if ts:
                            last_request_ts = ts

                    elif role == "toolResult":
                        if ts:
                            last_request_ts = ts
                            # Match tool result with pending call
                            tool_call_id = msg.get("toolCallId")
                            tool_name = msg.get("toolName", "unknown")
                            is_error = msg.get("isError", False)

                            if tool_call_id and tool_call_id in pending_tool_calls:
                                call_info = pending_tool_calls.pop(tool_call_id)
                                tool_delta = (
                                    ts - call_info["timestamp"]
                                ).total_seconds()
                                if (
                                    0 < tool_delta < 600
                                ):  # Cap at 10 min to filter outliers
                                    stats["tool_time"] += tool_delta
                                    stats["tools"][tool_name]["calls"] += 1
                                    stats["tools"][tool_name]["time"] += tool_delta
                                    if is_error:
                                        stats["tools"][tool_name]["errors"] += 1

                except json.JSONDecodeError:
                    continue
    except Exception as e:
        print(f"Error reading {filepath}: {e}")

    stats["cwd"] = cwd
    return stats


def analyze_claude_jsonl_file(filepath: Path) -> SessionStats:
    """Analyze a Claude Code JSONL session file and return stats.

    Claude Code format: each line is a JSON record with top-level 'type' field.
    Types include: user, assistant, progress, file-history-snapshot, summary.
    Usage is in message.usage with input_tokens, output_tokens, cache_read_input_tokens,
    cache_creation_input_tokens. No embedded cost - compute via get_manual_cost().
    Each content block of a reply gets its own line, and every line repeats the
    usage of the whole reply, so usage is counted once per message id.
    """
    stats = create_session_stats()

    last_request_ts = None
    pending_tool_calls = {}  # tool_use id -> {"name": str, "timestamp": datetime}
    replies = {}  # message id -> (model, tokens, timestamp, llm_delta)
    cwd = ""

    try:
        with open(filepath, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    data = json.loads(line.strip())
                except json.JSONDecodeError:
                    continue

                record_type = data.get("type")

                # Skip progress records (subagent data - avoid double-counting)
                # Skip file-history-snapshot and summary records
                if record_type in ("progress", "file-history-snapshot", "summary"):
                    continue

                # Extract cwd from first record that has it
                if not cwd and data.get("cwd"):
                    cwd = data["cwd"]

                ts = parse_timestamp(data.get("timestamp"))

                if record_type == "user":
                    if ts:
                        last_request_ts = ts
                    # Check for tool_result in user message content
                    msg = data.get("message", {})
                    content = msg.get("content", [])
                    if isinstance(content, list):
                        for item in content:
                            if not isinstance(item, dict):
                                continue
                            if item.get("type") == "tool_result":
                                tool_use_id = item.get("tool_use_id")
                                is_error = item.get("is_error", False)
                                if (
                                    ts
                                    and tool_use_id
                                    and tool_use_id in pending_tool_calls
                                ):
                                    call_info = pending_tool_calls.pop(tool_use_id)
                                    tool_delta = (
                                        ts - call_info["timestamp"]
                                    ).total_seconds()
                                    if 0 < tool_delta < 600:
                                        stats["tool_time"] += tool_delta
                                        tool_name = call_info["name"]
                                        stats["tools"][tool_name]["calls"] += 1
                                        stats["tools"][tool_name]["time"] += tool_delta
                                        if is_error:
                                            stats["tools"][tool_name]["errors"] += 1

                elif record_type == "assistant":
                    msg = data.get("message", {})
                    usage = msg.get("usage", {})
                    model = msg.get("model", "")

                    # Skip synthetic records
                    if model == "<synthetic>":
                        continue

                    # Calculate LLM time
                    llm_delta = 0
                    if ts and last_request_ts:
                        llm_delta = (ts - last_request_ts).total_seconds()
                        if 0 < llm_delta < 300:
                            stats["llm_time"] += llm_delta
                        else:
                            llm_delta = 0
                        last_request_ts = None

                    # Process usage data if present
                    if usage and model:
                        tokens = (
                            usage.get("input_tokens", 0),
                            usage.get("output_tokens", 0),
                            usage.get("cache_read_input_tokens", 0),
                            usage.get("cache_creation_input_tokens", 0),
                        )
                        reply_id = msg.get("id") or len(replies)
                        if reply_id in replies:
                            model, first, first_ts, llm_delta = replies[reply_id]
                            # An early line can hold a partial output count.
                            tokens = tuple(map(max, first, tokens))
                            replies[reply_id] = (model, tokens, first_ts, llm_delta)
                            _record_timestamp(stats, ts)
                        else:
                            replies[reply_id] = (model, tokens, ts, llm_delta)

                    # Track tool_use calls from assistant content
                    content = msg.get("content", [])
                    if isinstance(content, list):
                        for item in content:
                            if (
                                isinstance(item, dict)
                                and item.get("type") == "tool_use"
                            ):
                                tool_id = item.get("id")
                                tool_name = item.get("name", "unknown")
                                if tool_id and ts:
                                    pending_tool_calls[tool_id] = {
                                        "name": tool_name,
                                        "timestamp": ts,
                                    }

    except Exception as e:
        print(f"Error reading Claude session {filepath}: {e}")

    for model, tokens, ts, llm_delta in replies.values():
        record_llm_usage(
            stats,
            model,
            *tokens,
            total_tokens=sum(tokens),
            cost=get_manual_cost(model, *tokens),
            ts=ts,
            llm_delta=llm_delta,
        )

    stats["cwd"] = cwd
    return stats


def analyze_codex_jsonl_file(filepath: Path) -> SessionStats:
    """Analyze a Codex CLI JSONL session file and return stats.

    Codex format uses record types: session_meta, turn_context, event_msg, response_item.
    Usage is in event_msg records where payload.type == "token_count".
    We prefer last_token_usage deltas when available, otherwise derive deltas from
    total_token_usage using running totals.
    """

    def to_nonneg_int(value) -> int:
        try:
            if value is None:
                return 0
            return max(0, int(value))
        except (TypeError, ValueError):
            try:
                return max(0, int(float(value)))
            except (TypeError, ValueError):
                return 0

    def parse_usage(usage_obj: dict | None) -> dict | None:
        if not isinstance(usage_obj, dict):
            return None

        raw_input = to_nonneg_int(usage_obj.get("input_tokens", 0))
        cache_read = to_nonneg_int(usage_obj.get("cached_input_tokens", 0))
        output = to_nonneg_int(usage_obj.get("output_tokens", 0))
        reasoning = to_nonneg_int(usage_obj.get("reasoning_output_tokens", 0))
        reported_total = to_nonneg_int(usage_obj.get("total_tokens", 0))

        # Codex input_tokens includes cached_input_tokens. Store net input to avoid
        # double counting input + cache read in totals and manual pricing.
        input_net = max(0, raw_input - cache_read)

        computed_total = input_net + output + cache_read
        total = reported_total or computed_total

        return {
            "input_tokens": input_net,
            "output_tokens": output,
            "reasoning_tokens": reasoning,
            "cache_read_tokens": cache_read,
            "total_tokens": total,
        }

    def subtract_usage(current: dict, previous: dict) -> dict:
        return {
            "input_tokens": max(0, current["input_tokens"] - previous["input_tokens"]),
            "output_tokens": max(
                0, current["output_tokens"] - previous["output_tokens"]
            ),
            "reasoning_tokens": max(
                0, current["reasoning_tokens"] - previous["reasoning_tokens"]
            ),
            "cache_read_tokens": max(
                0,
                current["cache_read_tokens"] - previous["cache_read_tokens"],
            ),
            "total_tokens": max(0, current["total_tokens"] - previous["total_tokens"]),
        }

    def add_usage(left: dict, right: dict) -> dict:
        return {
            "input_tokens": left["input_tokens"] + right["input_tokens"],
            "output_tokens": left["output_tokens"] + right["output_tokens"],
            "reasoning_tokens": left["reasoning_tokens"] + right["reasoning_tokens"],
            "cache_read_tokens": left["cache_read_tokens"] + right["cache_read_tokens"],
            "total_tokens": left["total_tokens"] + right["total_tokens"],
        }

    stats = create_session_stats()

    cwd = ""
    model = ""
    pending_tool_calls = {}  # call_id -> {"name": str, "timestamp": datetime}
    previous_total_usage = None
    previous_token_count_sig = None

    try:
        with open(filepath, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    data = json.loads(line.strip())
                except json.JSONDecodeError:
                    continue

                record_type = data.get("type")
                payload = data.get("payload", {})
                if not isinstance(payload, dict):
                    payload = {}
                ts = parse_timestamp(data.get("timestamp"))

                if record_type == "session_meta":
                    if not cwd:
                        cwd = payload.get("cwd", "")
                    if ts:
                        if stats["start"] is None or ts < stats["start"]:
                            stats["start"] = ts

                elif record_type == "turn_context":
                    if payload.get("model"):
                        model = payload["model"]

                elif record_type == "event_msg":
                    if payload.get("type") != "token_count":
                        continue

                    info = payload.get("info")
                    if not isinstance(info, dict):
                        continue

                    # Codex emits each token_count event twice in a row with
                    # identical usage. Skip the duplicate so we don't count it
                    # (and its cost) twice. total_token_usage is cumulative and
                    # monotonic, so distinct real turns never share a signature.
                    token_count_sig = (
                        info.get("last_token_usage"),
                        info.get("total_token_usage"),
                    )
                    if token_count_sig == previous_token_count_sig:
                        continue
                    previous_token_count_sig = token_count_sig

                    last_usage = parse_usage(info.get("last_token_usage"))
                    total_usage = parse_usage(info.get("total_token_usage"))

                    delta_usage = None
                    latest_total_usage = None

                    if last_usage:
                        delta_usage = last_usage
                        latest_total_usage = total_usage
                    elif total_usage:
                        if previous_total_usage and (
                            total_usage["total_tokens"]
                            < previous_total_usage["total_tokens"]
                        ):
                            # The cumulative counter decreased (e.g. a context
                            # compaction/reset shrank the running total).
                            # subtract_usage would clamp every field to 0 here
                            # and silently drop this turn's usage forever, so
                            # treat the new cumulative value as a fresh epoch
                            # and charge it directly instead.
                            delta_usage = total_usage
                        else:
                            delta_usage = (
                                subtract_usage(total_usage, previous_total_usage)
                                if previous_total_usage
                                else total_usage
                            )
                        latest_total_usage = total_usage

                    if not delta_usage:
                        continue

                    has_usage_signal = (
                        delta_usage["input_tokens"] > 0
                        or delta_usage["output_tokens"] > 0
                        or delta_usage["reasoning_tokens"] > 0
                        or delta_usage["cache_read_tokens"] > 0
                        or delta_usage["total_tokens"] > 0
                    )
                    if not has_usage_signal:
                        if latest_total_usage:
                            previous_total_usage = latest_total_usage
                        continue

                    input_tok = delta_usage["input_tokens"]
                    output_tok = delta_usage["output_tokens"]
                    cache_read_tok = delta_usage["cache_read_tokens"]
                    reasoning_tok = delta_usage["reasoning_tokens"]
                    total_tok = delta_usage["total_tokens"]

                    cost = get_manual_cost(model, input_tok, output_tok, cache_read_tok)

                    record_llm_usage(
                        stats,
                        model,
                        input_tok,
                        output_tok,
                        cache_read_tok,
                        reasoning_tokens=reasoning_tok,
                        total_tokens=total_tok,
                        cost=cost,
                        ts=ts,
                    )

                    if latest_total_usage:
                        previous_total_usage = latest_total_usage
                    elif previous_total_usage:
                        previous_total_usage = add_usage(
                            previous_total_usage, delta_usage
                        )
                    else:
                        previous_total_usage = delta_usage

                elif record_type == "response_item":
                    payload_type = payload.get("type")

                    if payload_type == "function_call":
                        call_id = payload.get("call_id")
                        tool_name = payload.get("name", "unknown")
                        if call_id and ts:
                            pending_tool_calls[call_id] = {
                                "name": tool_name,
                                "timestamp": ts,
                            }

                    elif payload_type == "function_call_output":
                        call_id = payload.get("call_id")
                        if ts and call_id and call_id in pending_tool_calls:
                            call_info = pending_tool_calls.pop(call_id)
                            tool_delta = (ts - call_info["timestamp"]).total_seconds()
                            if 0 < tool_delta < 600:
                                stats["tool_time"] += tool_delta
                                tool_name = call_info["name"]
                                stats["tools"][tool_name]["calls"] += 1
                                stats["tools"][tool_name]["time"] += tool_delta

                    if ts:
                        if stats["end"] is None or ts > stats["end"]:
                            stats["end"] = ts

    except Exception as e:
        print(f"Error reading Codex session {filepath}: {e}")

    stats["cwd"] = cwd
    return stats


def analyze_gemini_jsonl_file(filepath: Path) -> SessionStats:
    """Analyze a Gemini CLI JSONL session file and return stats."""
    stats = create_session_stats()

    # Try to find cwd from history
    project_name = filepath.parent.parent.name
    history_root = Path.home() / ".gemini" / "history" / project_name / ".project_root"
    if history_root.exists():
        try:
            stats["cwd"] = history_root.read_text().strip()
        except Exception:
            pass

    last_request_ts = None

    try:
        with open(filepath, "r") as f:
            for line in f:
                try:
                    data = json.loads(line.strip())
                except json.JSONDecodeError:
                    continue

                record_type = data.get("type")
                # Gemini format uses startTime for the session meta line, and timestamp for others
                ts_str = data.get("timestamp") or data.get("startTime")
                ts = parse_timestamp(ts_str)

                if ts:
                    if stats["start"] is None or ts < stats["start"]:
                        stats["start"] = ts
                    if stats["end"] is None or ts > stats["end"]:
                        stats["end"] = ts

                if record_type == "user":
                    if ts:
                        last_request_ts = ts

                elif record_type == "gemini":
                    model = data.get("model", "unknown")
                    tokens = data.get("tokens", {})

                    # Calculate LLM time
                    llm_delta = 0
                    if ts and last_request_ts:
                        llm_delta = (ts - last_request_ts).total_seconds()
                        if 0 < llm_delta < 300:
                            stats["llm_time"] += llm_delta
                        else:
                            llm_delta = 0
                        last_request_ts = None

                    raw_input_tok = tokens.get("input", 0)
                    output_tok = tokens.get("output", 0)
                    cache_read_tok = tokens.get("cached", 0)
                    cache_write_tok = tokens.get(
                        "cacheWrite", 0
                    )  # Check for explicit write tokens

                    # Gemini's reported "input" token count is inclusive of any
                    # cached tokens served from context cache, so bill/store
                    # only the net (uncached) portion at the input rate to
                    # avoid double counting input + cache read (mirrors the
                    # same fix applied to the Codex analyzer above).
                    input_tok = max(0, raw_input_tok - cache_read_tok)
                    total_tok = tokens.get(
                        "total",
                        input_tok + output_tok + cache_read_tok + cache_write_tok,
                    )

                    cost = get_manual_cost(
                        model,
                        input_tok,
                        output_tok,
                        cache_read_tok,
                        cache_write_tok,
                    )

                    record_llm_usage(
                        stats,
                        model,
                        input_tok,
                        output_tok,
                        cache_read_tok,
                        cache_write_tok,
                        total_tokens=total_tok,
                        cost=cost,
                        ts=ts,
                        llm_delta=llm_delta,
                    )

                    # Process tool calls
                    tool_calls = data.get("toolCalls", [])
                    for tc in tool_calls:
                        tool_name = tc.get("name", "unknown")
                        # Tool execution completion timestamp
                        tc_ts = parse_timestamp(tc.get("timestamp"))
                        if tc_ts and ts:
                            tool_delta = (tc_ts - ts).total_seconds()
                            if 0 < tool_delta < 600:
                                stats["tool_time"] += tool_delta
                                stats["tools"][tool_name]["calls"] += 1
                                stats["tools"][tool_name]["time"] += tool_delta
                                if tc.get("status") == "error":
                                    stats["tools"][tool_name]["errors"] += 1

    except Exception as e:
        print(f"Error reading Gemini session {filepath}: {e}")

    return stats


# Antigravity (the `agy` CLI and the IDE extension) stores each conversation as a
# SQLite database rather than JSONL. Everything interesting lives in protobuf
# blobs on the `steps` table:
#   metadata.f1  google.protobuf.Timestamp — step start
#   metadata.f8  google.protobuf.Timestamp — step end
#   metadata.f4  tool call descriptor (f2 = tool name) on tool steps
#   metadata.f9  token usage on LLM steps (field map below)
#
# The workspace directory is in the conversation's trajectory_metadata_blob
# record, or for older databases in a step_payload submessage; see
# _read_antigravity_cwd below.
#
# The usage message (metadata.f9) uses these field numbers:
#   1 = model id, 2 = uncached input, 3 = total output, 5 = cache read,
#   9 = reasoning, 10 = non-reasoning output
# with the invariant output (3) == reasoning (9) + non-reasoning (10).
#
# Note the input (2) and cache read (5) counters are *disjoint* buckets, not a
# total plus the cached part of it — across every recorded call the cached count
# exceeds the input count in the large majority of turns, which would be
# impossible if input included cache. So they are summed, never subtracted from
# one another (unlike the Codex and Gemini analyzers above).
ANTIGRAVITY_STEP_LLM = (15, 23)
ANTIGRAVITY_STEP_TOOL = 132
ANTIGRAVITY_STEP_ERROR = 7


def _antigravity_field(blob: bytes, field_num: int) -> bytes | None:
    """Return the raw bytes of a length-delimited protobuf field, or None."""
    for fn, wire_type, value in decode_protobuf(blob):
        if fn == field_num and wire_type == 2:
            return value
    return None


def _antigravity_varints(blob: bytes) -> dict[int, int]:
    """Collect a protobuf message's varint fields into a {field_num: value} map."""
    return {fn: val for fn, wire_type, val in decode_protobuf(blob) if wire_type == 0}


def _antigravity_string(blob: bytes, field_num: int) -> str:
    """Return a protobuf string field decoded as UTF-8, or '' when absent."""
    raw = _antigravity_field(blob, field_num)
    if not raw:
        return ""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return ""


def _antigravity_timestamp(blob: bytes | None) -> datetime | None:
    """Decode a google.protobuf.Timestamp ({1: seconds, 2: nanos}) to UTC."""
    if not blob:
        return None
    parts = _antigravity_varints(blob)
    seconds = parts.get(1)
    if not seconds:
        return None
    try:
        return datetime.fromtimestamp(
            seconds + parts.get(2, 0) / 1_000_000_000, tz=timezone.utc
        )
    except (OSError, OverflowError, ValueError):
        return None


def get_antigravity_cost(
    model_label: str,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int,
    api_name: str = "",
) -> float:
    """Price an Antigravity model label such as 'Gemini 3.1 Pro (High)'.

    Antigravity identifies models with a display name plus a tier suffix rather
    than a provider model id, so the OpenRouter table (keyed on ids like
    'google/gemini-3.1-pro') will not match one. Strip the tier suffix and
    hyphenate what is left so MANUAL_PRICING can price every tier of a model
    from a single entry.

    Newer display names carry no version ("Gemini Neon (High)"), so that alone
    finds nothing. The API name the conversation recorded ("gemini-4-neon") is
    tried next. Failing that — some conversations record a variant such as
    "gemini-4-neon-c", or no name — the family's "-latest" entry is used, which
    is the least exact: it follows whatever version is current.
    """
    base = re.sub(r"\s*\([^)]*\)\s*", " ", model_label).strip().lower()
    base = base.replace(" ", "-").replace("_", "-")
    for name in (base, api_name, f"{base}-latest"):
        if name and (
            cost := get_manual_cost(
                name, input_tokens, output_tokens, cache_read_tokens, 0
            )
        ):
            return cost
    return 0.0


def _antigravity_local_path(value: str) -> str:
    """Normalize a workspace string to a local path, or "" if it is not one.

    A workspace is stored as a bare absolute path or as a file:// URI such as
    "file:///C:/code/project". The slots it is read from can also hold tool
    arguments and file contents, so anything that is not a single-line absolute
    path is rejected: a source comment ("// ...", "/** ...") starts with a
    slash too, and must not become a project name.
    """
    if value.startswith("file://"):
        value = urllib.parse.unquote(urllib.parse.urlsplit(value).path)
        if re.match(r"/[A-Za-z]:", value):
            value = value[1:]  # "/C:/code" -> "C:/code"
    if re.fullmatch(r"[A-Za-z]:[\\/].*", value):
        # Match the spelling other agents report, so "c:/code" and "C:\code"
        # are one project.
        return value[0].upper() + value[1:].replace("/", "\\")
    if re.fullmatch(r"/[^/*\s].*", value):
        return value
    return ""


def _read_antigravity_workspace(conn: sqlite3.Connection) -> str:
    """The workspace from a conversation's own metadata record, or "".

    trajectory_metadata_blob holds one record per conversation, with the
    workspace URI in f7 and again in f1.f1.
    """
    try:
        rows = conn.execute("SELECT data FROM trajectory_metadata_blob").fetchall()
    except sqlite3.Error:
        return ""  # databases from older versions have no such table
    for (blob,) in rows:
        if not blob:
            continue
        for value in (
            _antigravity_string(blob, 7),
            _antigravity_string(_antigravity_field(blob, 1) or b"", 1),
        ):
            if workspace := _antigravity_local_path(value):
                return workspace
    return ""


def _read_antigravity_cwd(filepath: Path) -> str:
    """Read a conversation's workspace directory out of its database.

    Current versions record it in the conversation's metadata record, which is
    used when present. Older ones only have it in a step_payload submessage,
    and which submessage depends on the front-end and version: the `agy` CLI
    writes it to f28.f2, the IDE to f140.f1.f2, and both to
    f19.f12.f1.f42.f11.f1. Those slots also carry unrelated strings and
    per-file paths, so candidates must look like an absolute path, and a
    directory that still exists on disk is preferred over a file that happens
    to be mentioned more often.

    Collection reads each database's workspace once to bucket it by project and
    again while analyzing it, so the result is memoized against the file's
    signature to keep that second lookup free.
    """
    signature = _file_signature(filepath)
    if signature is None:
        return ""
    return _cached(
        "antigravity-cwd",
        filepath,
        signature,
        lambda: _read_antigravity_cwd_cached(str(filepath), signature),
    )


@lru_cache(maxsize=8192)
def _read_antigravity_cwd_cached(filepath: str, _signature: tuple) -> str:
    """Uncached worker for _read_antigravity_cwd; the extra argument keys the cache."""
    path = Path(filepath)
    field_paths = ((28, 2), (140, 1, 2), (19, 12, 1, 42, 11, 1))
    counts: DefaultDict[str, int] = defaultdict(int)

    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            if workspace := _read_antigravity_workspace(conn):
                return workspace
            payloads = conn.execute(
                "SELECT step_payload FROM steps WHERE step_payload IS NOT NULL"
            )
            for (blob,) in payloads:
                for field_path in field_paths:
                    raw = _antigravity_field(blob, field_path[0])
                    for part in field_path[1:]:
                        if not raw:
                            break
                        raw = _antigravity_field(raw, part)
                    if not raw:
                        continue
                    try:
                        value = raw.decode("utf-8")
                    except UnicodeDecodeError:
                        continue
                    if candidate := _antigravity_local_path(value):
                        counts[candidate] += 1
        finally:
            conn.close()
    except sqlite3.Error:
        return ""

    if not counts:
        return ""
    best = max(counts, key=lambda p: counts[p])
    for candidate, _ in sorted(counts.items(), key=lambda kv: -kv[1]):
        if os.path.isdir(candidate):
            return candidate
    return best


def analyze_antigravity_db_file(filepath: Path) -> SessionStats:
    """Analyze one Antigravity conversation database and return stats."""
    stats = create_session_stats()
    stats["cwd"] = _read_antigravity_cwd(filepath)

    try:
        conn = sqlite3.connect(f"file:{filepath}?mode=ro", uri=True)
        try:
            rows = conn.execute(
                "SELECT step_type, status, metadata FROM steps ORDER BY idx"
            ).fetchall()
            recorded_models = read_antigravity_model_names(conn)
        finally:
            conn.close()
    except sqlite3.Error as e:
        print(f"Error reading Antigravity session {filepath}: {e}")
        return stats

    for step_type, status, metadata in rows:
        if not metadata:
            continue

        start_ts = _antigravity_timestamp(_antigravity_field(metadata, 1))
        if start_ts:
            _record_timestamp(stats, start_ts)
        end_ts = _antigravity_timestamp(_antigravity_field(metadata, 8))
        step_duration = (
            (end_ts - start_ts).total_seconds() if (start_ts and end_ts) else 0.0
        )

        if step_type in ANTIGRAVITY_STEP_LLM:
            usage_blob = _antigravity_field(metadata, 9)
            if not usage_blob:
                continue
            usage = _antigravity_varints(usage_blob)

            model_id = usage.get(1, 0)
            model = (
                antigravity_model_name(model_id, recorded_models)
                or f"Antigravity Model {model_id}"
            )

            input_tok = max(0, usage.get(2, 0))
            # Field 3 is the full generated count; reasoning (9) is a slice of
            # it, so bill the whole thing at the output rate and report the
            # non-reasoning remainder as output plus reasoning separately.
            output_tok = max(0, usage.get(3, 0))
            cache_read_tok = max(0, usage.get(5, 0))
            reasoning_tok = max(0, usage.get(9, 0))

            cost = get_antigravity_cost(
                model,
                input_tok,
                output_tok,
                cache_read_tok,
                api_name=recorded_models.get(model_id, ("", ""))[1],
            )

            visible_tok = output_tok - reasoning_tok
            llm_delta = step_duration if 0 < step_duration < 600 else 0.0
            if llm_delta:
                stats["llm_time"] += llm_delta

            record_llm_usage(
                stats,
                model,
                input_tok,
                visible_tok,
                cache_read_tok,
                reasoning_tokens=reasoning_tok,
                # Reasoning is reported as its own slice of the output, so the
                # headline total counts only the tokens the UI itemises.
                total_tokens=input_tok + visible_tok + cache_read_tok,
                cost=cost,
                ts=start_ts,
                llm_delta=llm_delta,
            )

        elif step_type == ANTIGRAVITY_STEP_TOOL:
            tool_name = _antigravity_string(_antigravity_field(metadata, 4) or b"", 2)
            if not tool_name:
                continue
            tool_delta = step_duration if 0 < step_duration < 600 else 0.0
            if tool_delta:
                stats["tool_time"] += tool_delta
            stats["tools"][tool_name]["calls"] += 1
            stats["tools"][tool_name]["time"] += tool_delta
            if status == ANTIGRAVITY_STEP_ERROR:
                stats["tools"][tool_name]["errors"] += 1

    return stats


# OpenCode keeps every session from every project in a single SQLite database
# (~/.local/share/opencode/opencode.db) rather than one file per project, so it
# needs its own loader. The rows carry a JSON payload in `data`:
#   message.data  role, modelID/providerID, tokens (input/output/reasoning and
#                 cache.read/cache.write), and time.created/time.completed
#   part.data     tool calls, with the tool name and state.time start/end
# All timestamps are epoch milliseconds.
#
# OpenCode 2 renamed the tables to session_v2, session_message and
# session_part, and moved a few things around in the payloads:
#   - a message's kind is the `type` column rather than a `role` in the data;
#     besides "assistant" there is "compaction", a separate billed model call
#   - the model is data.model.id rather than data.modelID
#   - a tool part names its tool in `name` rather than `tool`, and times it in
#     time.ran/time.completed rather than state.time.start/end
# Both layouts are read.
#
# As with Antigravity, the token buckets are disjoint and additive: the reported
# total is input + output + cache.read + cache.write + reasoning, so cache reads
# and reasoning must not be subtracted from input or output the way the Codex
# analyzer has to. OpenCode also reports a cost of zero for everything — most of
# it runs local or free-tier models, and the paid models it does call are not in
# the pricing table — so costs here are derived from the token counts.
OPENCODE_DB_FILENAME = "opencode.db"


def opencode_timestamp(value) -> datetime | None:
    """Convert an OpenCode epoch-millisecond timestamp to a UTC datetime."""
    if not value:
        return None
    try:
        return datetime.fromtimestamp(int(value) / 1000, tz=timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _opencode_tool_name(part: dict) -> str:
    """The tool a part belongs to, for the dashboard's tool table.

    When a model emits input OpenCode cannot parse it records the part under a
    synthetic "invalid" tool, keeping the real tool name alongside the parse
    error. Counting those under a tool literally called "invalid" would hide
    them from the tool they actually failed on, so prefer the real name.
    """
    name = part.get("tool") or part.get("name")
    if name and name != "invalid":
        return name
    original = ((part.get("state") or {}).get("input") or {}).get("tool")
    return original or name or "unknown"


def opencode_tables(conn: sqlite3.Connection) -> tuple[str, str, str]:
    """Names of the session, message and part tables in an OpenCode database."""
    tables = {
        name
        for (name,) in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    if "session_v2" in tables:
        return "session_v2", "session_message", "session_part"
    return "session", "message", "part"


def analyze_opencode_session(
    directory: str, messages: list[dict], tool_parts: list[dict]
) -> SessionStats:
    """Build SessionStats for one OpenCode session from its rows.

    `messages` are the assistant message payloads and `tool_parts` the tool
    part payloads belonging to that session.
    """
    stats = create_session_stats()
    stats["cwd"] = directory or ""

    for message in messages:
        tokens = message.get("tokens") or {}
        cache = tokens.get("cache") or {}

        input_tok = int(tokens.get("input") or 0)
        output_tok = int(tokens.get("output") or 0)
        reasoning_tok = int(tokens.get("reasoning") or 0)
        cache_read_tok = int(cache.get("read") or 0)
        cache_write_tok = int(cache.get("write") or 0)
        # Sum the components rather than trusting tokens.total: on aborted
        # streams the total can disagree with the counters it is derived from.
        # Reasoning is left out so the itemised rows add up to the total, the
        # same convention the other analyzers use.
        total_tok = input_tok + output_tok + cache_read_tok + cache_write_tok

        model = (
            message.get("modelID")
            or (message.get("model") or {}).get("id")
            or "unknown"
        )

        times = message.get("time") or {}
        created = opencode_timestamp(times.get("created"))
        completed = opencode_timestamp(times.get("completed"))
        llm_delta = (
            (completed - created).total_seconds() if (created and completed) else 0.0
        )
        if 0 < llm_delta < 600:
            stats["llm_time"] += llm_delta

        cost = get_manual_cost(
            model,
            input_tok,
            output_tok + reasoning_tok,
            cache_read_tok,
            cache_write_tok,
        )

        record_llm_usage(
            stats,
            model,
            input_tok,
            output_tok,
            cache_read_tok,
            cache_write_tok,
            reasoning_tokens=reasoning_tok,
            total_tokens=total_tok,
            cost=cost,
            ts=completed or created,
            llm_delta=llm_delta,
        )

    for part in tool_parts:
        state = part.get("state") or {}
        tool_name = _opencode_tool_name(part)

        tool_delta = 0.0
        times = state.get("time") or part.get("time") or {}
        start = opencode_timestamp(times.get("start") or times.get("ran"))
        end = opencode_timestamp(times.get("end") or times.get("completed"))
        if start and end:
            tool_delta = (end - start).total_seconds()

        stats["tools"][tool_name]["calls"] += 1
        if 0 < tool_delta < 600:
            stats["tool_time"] += tool_delta
            stats["tools"][tool_name]["time"] += tool_delta
        if state.get("status") == "error":
            stats["tools"][tool_name]["errors"] += 1
        # Keep the session window anchored even for sessions whose only tool
        # activity came after the last completed model call.
        if start:
            _record_timestamp(stats, start)
        if end:
            _record_timestamp(stats, end)

    return stats


def analyze_opencode_db(db_path: Path, agent_cmd: str) -> list[ProjectStats]:
    """Read every OpenCode session from one database, grouped by directory."""
    projects: dict[str, ProjectStats] = {}

    def project_for(directory: str) -> ProjectStats:
        key = directory or "unknown"
        if key not in projects:
            projects[key] = create_project_stats(key, agent_cmd)
        return projects[key]

    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            session_table, message_table, part_table = opencode_tables(conn)
            sessions = conn.execute(
                f"SELECT id, directory, time_created, time_updated FROM {session_table}"
            ).fetchall()
            # Pull every message and tool part in two passes rather than
            # querying per session: the table is large and json_extract() over
            # every part row costs far more than filtering in Python. The
            # owning session comes from the session_id column, not the payload.
            messages_by_session: DefaultDict[str, list[dict]] = defaultdict(list)
            kind_column = "type" if message_table == "session_message" else "NULL"
            for session_id, kind, data in conn.execute(
                f"SELECT session_id, {kind_column}, data FROM {message_table}"
            ):
                message = _load_json_object(data)
                if message and (kind or message.get("role")) in (
                    "assistant",
                    "compaction",
                ):
                    messages_by_session[session_id].append(message)

            tools_by_session: DefaultDict[str, list[dict]] = defaultdict(list)
            for session_id, data in conn.execute(
                f"SELECT session_id, data FROM {part_table}"
            ):
                part = _load_json_object(data)
                if part and part.get("type") == "tool":
                    tools_by_session[session_id].append(part)
        finally:
            conn.close()
    except sqlite3.Error as e:
        print(f"Error reading OpenCode database {db_path}: {e}")
        return []

    for session_id, directory, created_ms, updated_ms in sessions:
        stats = analyze_opencode_session(
            directory,
            messages_by_session.get(session_id) or [],
            tools_by_session.get(session_id) or [],
        )
        if stats["messages"] == 0:
            continue

        # Fall back to the session row for a window when no row carried one.
        if stats["start"] is None:
            stats["start"] = opencode_timestamp(created_ms)
        if stats["end"] is None:
            stats["end"] = opencode_timestamp(updated_ms)

        duration = (
            (stats["end"] - stats["start"]).total_seconds()
            if stats["start"] and stats["end"]
            else 0
        )

        session = build_session_record(
            Path(session_id),
            session_id,
            session_id,
            stats,
            agent_cmd,
            duration,
        )
        SESSION_REGISTRY[session_id] = session
        project = project_for(directory)
        project["sessions"].append(session)
        accumulate_session_into_project(project, stats)

    return [project for project in projects.values() if project["sessions"]]


def _load_json_object(data) -> dict | None:
    """Parse a JSON payload column, returning None when it is unusable."""
    if not data:
        return None
    try:
        parsed = json.loads(data)
    except (json.JSONDecodeError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


# ── Parsed-session cache ─────────────────────────────────────────────────────
# Parsing dominates a page load: every request used to re-read gigabytes of
# session logs that had not changed since the previous one. Parsed results are
# now remembered per file and reused for as long as the file's size and
# modification time stay the same — within a run, and across restarts through
# a file in SESSION_CACHE_DIR. Files that are not cached yet are parsed on all
# CPU cores at once.
SESSION_CACHE_DIR = Path.home() / ".cache" / "agent-cost-dashboard"
SESSION_CACHE_FORMAT = 1
# Below this much unparsed data, starting worker processes costs more than the
# parsing they would share out.
PARALLEL_PARSE_MIN_BYTES = 256 * 1024 * 1024

# The only names a cache file may refer to. Anything else in it is rejected
# rather than imported, so a tampered file cannot make the dashboard run code.
_CACHE_PICKLE_GLOBALS = {
    "datetime": datetime,
    "timedelta": timedelta,
    "timezone": timezone,
    "defaultdict": defaultdict,
    "create_model_stats": create_model_stats,
    "create_tool_stats": create_tool_stats,
    "create_daily_stats": create_daily_stats,
}


class _CacheUnpickler(pickle.Unpickler):
    def find_class(self, module, name):
        try:
            return _CACHE_PICKLE_GLOBALS[name]
        except KeyError:
            raise pickle.UnpicklingError(f"unexpected {module}.{name}") from None


def _cache_fingerprint() -> str:
    """Hash everything besides the session file that a cached result depends on.

    Parsed stats have costs baked in, so a pricing refresh or any change to the
    parsers has to discard them.
    """
    digest = hashlib.sha256(f"format {SESSION_CACHE_FORMAT}".encode())
    code_dir = Path(__file__).parent
    for source in (
        Path(__file__),
        code_dir / "antigravity_cost.py",
        OPENROUTER_MODELS_FILE,
    ):
        try:
            digest.update(source.read_bytes())
        except OSError:
            digest.update(b"\0missing")
    return digest.hexdigest()


class SessionCache:
    """Parsed results keyed by (kind, path), each valid for one file signature."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path
        self.fingerprint = _cache_fingerprint()
        self.entries: dict[tuple[str, str], tuple[tuple, object]] = {}
        self.used: set[tuple[str, str]] = set()
        self.dirty = False
        # Directory listings and file signatures, remembered for the length of
        # one collection pass so that each file is looked at once per pass.
        self.memo: dict | None = None
        if path is not None:
            self._load()

    def _load(self) -> None:
        try:
            with open(self.path, "rb") as f:
                fingerprint, entries = _CacheUnpickler(f).load()
        except FileNotFoundError:
            return
        except Exception as e:
            print(f"Ignoring unreadable session cache {self.path}: {e}")
            return
        if fingerprint == self.fingerprint and isinstance(entries, dict):
            self.entries = entries

    def has(self, kind: str, key: str, signature: tuple) -> bool:
        self.used.add((kind, key))
        entry = self.entries.get((kind, key))
        return entry is not None and entry[0] == signature

    def store(self, kind: str, key: str, signature: tuple, value) -> None:
        self.used.add((kind, key))
        self.entries[(kind, key)] = (signature, value)
        self.dirty = True

    def get(self, kind: str, key: str, signature: tuple):
        """The cached value, or None if there is none for this signature."""
        if self.has(kind, key, signature):
            return self.entries[(kind, key)][1]
        return None

    def cached(self, kind: str, key: str, signature: tuple, compute):
        if not self.has(kind, key, signature):
            self.store(kind, key, signature, compute())
        return self.entries[(kind, key)][1]

    def begin_pass(self) -> None:
        self.memo = {}

    def finish_pass(self, complete: bool = True) -> None:
        """Save anything new and, after a complete pass, forget files that are gone."""
        self.memo = None
        stale = self.entries.keys() - self.used if complete else ()
        for ident in stale:
            del self.entries[ident]
        self.used = set()
        if (self.dirty or stale) and self.path is not None:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                partial = self.path.with_name(self.path.name + ".tmp")
                with open(partial, "wb") as f:
                    pickle.dump(
                        (self.fingerprint, self.entries),
                        f,
                        protocol=pickle.HIGHEST_PROTOCOL,
                    )
                os.replace(partial, self.path)
            except Exception as e:
                print(f"Could not save session cache {self.path}: {e}")
        self.dirty = False


# Off unless main() turns it on, so importing this module parses files afresh.
SESSION_CACHE: SessionCache | None = None
_COLLECT_LOCK = threading.Lock()


def _pass_memo(func):
    """Remember func(path) until the current collection pass ends."""

    def remembered(path: Path):
        memo = SESSION_CACHE.memo if SESSION_CACHE is not None else None
        if memo is None:
            return func(path)
        key = (func, str(path))
        if key not in memo:
            memo[key] = func(path)
        return memo[key]

    return remembered


@_pass_memo
def _file_signature(filepath: Path) -> tuple | None:
    """Size and modification time of a session file, or None if it is gone.

    SQLite sessions keep their latest writes in a "-wal" file beside the
    database, which can change while the database itself does not.
    """
    try:
        file_stat = os.stat(filepath)
    except OSError:
        return None
    signature = (file_stat.st_size, file_stat.st_mtime_ns)
    if filepath.suffix == ".db":
        try:
            wal_stat = os.stat(f"{filepath}-wal")
        except OSError:
            return signature
        signature += (wal_stat.st_size, wal_stat.st_mtime_ns)
    return signature


def _cached(kind: str, filepath: Path, signature: tuple | None, compute):
    """Return compute()'s result, reusing the cached one for an unchanged file.

    The signature must be taken before the file is read: if the file grows
    while it is being parsed, the result is then filed under the older
    signature and parsed again next time, rather than trusted.
    """
    cache = SESSION_CACHE
    if cache is None or signature is None:
        return compute()
    return cache.cached(kind, str(filepath), signature, compute)


@_pass_memo
def _project_dirs(sessions_dir: Path) -> list[Path]:
    """The per-project directories directly inside an agent's sessions directory."""
    with os.scandir(sessions_dir) as entries:
        return [
            sessions_dir / entry.name
            for entry in entries
            if entry.is_dir() and not entry.name.startswith(".")
        ]


@_pass_memo
def _list_sessions_dir(directory: Path) -> tuple[list[Path], frozenset[str]]:
    """A directory's own *.jsonl files, sorted, and its subdirectories' names."""
    files, subdirs = [], set()
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                name = os.path.normcase(entry.name)
                if name.endswith(".jsonl"):
                    files.append(directory / entry.name)
                elif entry.is_dir():
                    subdirs.add(name)
    except OSError:
        pass
    return sorted(files), frozenset(subdirs)


@_pass_memo
def _subagent_files(filepath: Path) -> list[Path]:
    """Session files of the subagents a session spawned.

    They live in a directory named after the session: "session.jsonl" ->
    "session/".
    """
    if os.path.normcase(filepath.stem) not in _list_sessions_dir(filepath.parent)[1]:
        return []
    return sorted((filepath.parent / filepath.stem).rglob("*.jsonl"))


@_pass_memo
def _omp_session_files(project_dir: Path) -> list[Path]:
    """Every Oh My Pi session file of a project, in the order they are parsed."""
    files = []
    for filepath in _list_sessions_dir(project_dir)[0]:
        files.append(filepath)
        files.extend(_subagent_files(filepath))
    return files


class _CallLog:
    """Stands in for analyze_jsonl_file's seen_calls to note a file's replies."""

    def __init__(self, seen: set) -> None:
        self.seen = seen
        self.calls = set()

    def __contains__(self, call) -> bool:
        if call in self.calls:
            return True
        self.calls.add(call)
        return call in self.seen

    def add(self, call) -> None:
        pass  # __contains__ has already noted it


def _analyze_omp_project(
    project_dir: Path, cache: SessionCache | None
) -> list[tuple[str, tuple | None, tuple]]:
    """Analyze a project's Oh My Pi sessions, counting replies shared by forks once.

    OMP filenames normally start with the creation time, so the original
    precedes its copies. Forks can also copy the subagent directory. A reply is
    counted in the first file that holds it and skipped in the later ones.

    That makes a file's stats depend on the files before it, but only through
    which of its own replies they already hold. So the cache keeps, with each
    file's stats, the replies it contains and the ones that were skipped, and
    the stats are reused as long as the same ones would be skipped again.

    Returns (path, signature, (replies, skipped, stats)) for each file.
    """
    seen = set()
    results = []
    for filepath in _omp_session_files(project_dir):
        key = str(filepath)
        signature = _file_signature(filepath)
        entry = None
        if cache is not None and signature is not None:
            entry = cache.get("omp", key, signature)
        if entry is None or entry[1] != entry[0] & seen:
            log = _CallLog(seen)
            stats = analyze_jsonl_file(
                filepath, log, subagent=filepath.parent != project_dir
            )
            calls = frozenset(log.calls)
            entry = (calls, calls & seen, stats)
            if cache is not None and signature is not None:
                cache.store("omp", key, signature, entry)
        seen |= entry[0]
        results.append((key, signature, entry))
    return results


def _pending_parse_jobs(cache: SessionCache) -> list[tuple]:
    """List the session files whose stats are not in the cache yet.

    This follows the same walk as collect_all_stats. It only has to agree with
    it for speed, not correctness: anything missed here is parsed in-process
    when the real walk reaches it.

    Each job is (bytes, kind, path); for Oh My Pi the path is a whole project,
    because its files have to be parsed in order.
    """
    jobs = []

    def pending(kind: str, filepath: Path) -> int:
        signature = _file_signature(filepath)
        if signature is None or cache.has(kind, str(filepath), signature):
            return 0
        return signature[0]

    def add_files(kind: str, files) -> None:
        for filepath in files:
            if size := pending(kind, filepath):
                jobs.append((size, kind, str(filepath)))

    for sessions_dir, agent_cmd, source_type in SESSIONS_DIRS:
        if not sessions_dir.exists():
            continue
        if source_type == "codex":
            add_files("codex", sessions_dir.rglob("*.jsonl"))
        elif source_type == "antigravity":
            add_files("antigravity", (sessions_dir / "conversations").glob("*.db"))
        elif source_type == "opencode":
            continue
        else:
            for project_dir in _project_dirs(sessions_dir):
                if source_type == "gemini":
                    project_dir = project_dir / "chats"
                if agent_cmd == "omp":
                    files = _omp_session_files(project_dir)
                    if size := sum(pending("omp", filepath) for filepath in files):
                        jobs.append((size, "omp", str(project_dir)))
                else:
                    for filepath in _list_sessions_dir(project_dir)[0]:
                        add_files(source_type, [filepath, *_subagent_files(filepath)])
    return jobs


def _run_parse_job(job: tuple) -> list[tuple]:
    """Parse one pending job in a worker process; returns cache entries."""
    _, kind, key = job
    filepath = Path(key)
    if kind == "omp":
        return [
            ("omp", path, signature, entry)
            for path, signature, entry in _analyze_omp_project(filepath, None)
            if signature is not None
        ]
    signature = _file_signature(filepath)
    if signature is None:
        return []
    stats = parse_session_file(filepath, kind)
    entries = [(kind, key, signature, stats)]
    if kind == "antigravity":
        entries.append(("antigravity-cwd", key, signature, stats["cwd"]))
    return entries


def warm_session_cache(cache: SessionCache) -> None:
    """Parse whatever the cache is missing, using every CPU core."""
    jobs = _pending_parse_jobs(cache)
    size = sum(job[0] for job in jobs)
    workers = min(len(jobs), os.cpu_count() or 1, 32)
    if workers < 2 or size < PARALLEL_PARSE_MIN_BYTES:
        return

    print(
        f"Parsing {size / 1_000_000:.0f} MB of new or changed sessions "
        f"on {workers} processes..."
    )
    # Largest first, so the last jobs to finish are small ones.
    jobs.sort(key=lambda job: -job[0])
    try:
        # "spawn" everywhere: forking a process that has threads is unsafe.
        with ProcessPoolExecutor(
            max_workers=workers, mp_context=multiprocessing.get_context("spawn")
        ) as pool:
            for entries in pool.map(_run_parse_job, jobs):
                for kind, key, signature, value in entries:
                    cache.store(kind, key, signature, value)
    except Exception as e:
        print(f"Parallel parsing failed ({e}); continuing on one process.")


def analyze_session_file(filepath: Path, source_type: str) -> SessionStats:
    """Return a session file's stats, parsing it only if it changed."""
    return _cached(
        source_type,
        filepath,
        _file_signature(filepath),
        lambda: parse_session_file(filepath, source_type),
    )


def parse_session_file(filepath: Path, source_type: str) -> SessionStats:
    """Dispatch to the correct parser based on source type."""
    if source_type == "claude":
        return analyze_claude_jsonl_file(filepath)
    elif source_type == "codex":
        return analyze_codex_jsonl_file(filepath)
    elif source_type == "gemini":
        return analyze_gemini_jsonl_file(filepath)
    elif source_type == "antigravity":
        return analyze_antigravity_db_file(filepath)
    else:
        return analyze_jsonl_file(filepath)


def analyze_project(
    project_dir: Path, agent_cmd: str, source_type: str = "standard"
) -> ProjectStats | None:
    """Analyze all sessions in a project directory."""

    # Gemini sessions are in a 'chats' subdirectory within the project folder
    if source_type == "gemini" and project_dir.name != "chats":
        chats_dir = project_dir / "chats"
        if chats_dir.exists() and chats_dir.is_dir():
            project_dir = chats_dir
        else:
            return None

    project_stats = create_project_stats(
        get_project_path_from_jsonl(project_dir, source_type), agent_cmd
    )

    # Only get top-level JSONL files (not in subdirectories)
    jsonl_files = _list_sessions_dir(project_dir)[0]
    if not jsonl_files:
        return None

    omp_stats = None
    if agent_cmd == "omp":
        omp_stats = {
            key: entry[2]
            for key, _, entry in _analyze_omp_project(project_dir, SESSION_CACHE)
        }

    def analyze(filepath: Path) -> SessionStats:
        if omp_stats is not None:
            # A file created since the project was listed waits for the next load.
            return omp_stats.get(str(filepath)) or create_session_stats()
        return analyze_session_file(filepath, source_type)

    for filepath in jsonl_files:
        stats = analyze(filepath)
        # A fork with no new replies can still have billable subagents.
        if stats["messages"] == 0 and not (
            agent_cmd == "omp" and filepath.with_suffix("").is_dir()
        ):
            continue

        duration = (
            (stats["end"] - stats["start"]).total_seconds()
            if stats["start"] and stats["end"]
            else 0
        )

        subagent_sessions = []
        for sub_jsonl in _subagent_files(filepath):
            sub_stats = analyze(sub_jsonl)
            if sub_stats["messages"] > 0:
                sub_duration = (
                    (sub_stats["end"] - sub_stats["start"]).total_seconds()
                    if sub_stats["start"] and sub_stats["end"]
                    else 0
                )
                try:
                    sub_relative = sub_jsonl.relative_to(project_dir)
                except ValueError:
                    sub_relative = sub_jsonl

                # Get UID from file or generate random one
                sub_uid = get_session_id_from_file(str(sub_jsonl), source_type) or str(
                    uuid.uuid4()
                )

                sub_session = build_session_record(
                    sub_jsonl,
                    sub_uid,
                    str(sub_relative),
                    sub_stats,
                    agent_cmd,
                    sub_duration,
                )
                SESSION_REGISTRY[sub_uid] = sub_session
                subagent_sessions.append(sub_session)
                accumulate_session_into_project(project_stats, sub_stats)

        if not stats["messages"] and not subagent_sessions:
            continue

        # Get UID from file or generate random one
        session_uid = get_session_id_from_file(str(filepath), source_type) or str(
            uuid.uuid4()
        )

        session = build_session_record(
            filepath,
            session_uid,
            filepath.name,
            stats,
            agent_cmd,
            duration,
            subagent_sessions,
        )
        SESSION_REGISTRY[session_uid] = session
        project_stats["sessions"].append(session)
        accumulate_session_into_project(project_stats, stats)

    return project_stats if project_stats["sessions"] else None


def split_agent_command(agent_cmd: str) -> list[str]:
    """Split an agent command while respecting platform quoting rules."""
    try:
        parts = shlex.split(agent_cmd, posix=sys.platform != "win32")
    except ValueError:
        parts = agent_cmd.split()

    if sys.platform == "win32":
        parts = [part.strip('"') for part in parts]

    return parts


def resolve_command_executable(cmd: list[str]) -> list[str]:
    """Resolve console shims like pi.cmd on Windows before subprocess runs."""
    if not cmd:
        return cmd

    resolved = shutil.which(cmd[0])
    if not resolved and sys.platform == "win32" and not Path(cmd[0]).suffix:
        for ext in (".cmd", ".bat", ".exe"):
            resolved = shutil.which(cmd[0] + ext)
            if resolved:
                break

    return [resolved or cmd[0], *cmd[1:]]


def run_export_subprocess(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    """Run an export command, handling Windows .cmd/.bat shims correctly."""
    run_kwargs = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": 30,
    }

    if sys.platform == "win32" and cmd:
        suffix = Path(cmd[0]).suffix.lower()
        if suffix in {".cmd", ".bat"}:
            return subprocess.run(
                subprocess.list2cmdline(cmd),
                shell=True,
                **run_kwargs,
            )

    try:
        return subprocess.run(cmd, **run_kwargs)
    except FileNotFoundError:
        if sys.platform == "win32":
            return subprocess.run(
                subprocess.list2cmdline(cmd),
                shell=True,
                **run_kwargs,
            )
        raise


def export_session_to_html(session_path: str, agent_cmd: str) -> str:
    """Export a session file to HTML.

    For pi/omp: use agent_cmd --export.
    For claude/codex: use standalone export scripts.
    """
    TEMP_DIR.mkdir(parents=True, exist_ok=True)

    # Create a unique output filename based on the session path
    session_hash = hash(session_path) & 0xFFFFFFFF
    output_file = TEMP_DIR / f"session_{session_hash}.html"

    try:
        base_cmd = split_agent_command(agent_cmd)
        base_cmd = resolve_command_executable(base_cmd)

        agent_name = Path(base_cmd[0]).name.lower() if base_cmd else ""

        if agent_name.startswith("claude"):
            script = Path(__file__).parent / "claude_export.py"
            cmd = [
                sys.executable or "python3",
                str(script),
                session_path,
                str(output_file),
            ]
        elif agent_name.startswith("codex"):
            script = Path(__file__).parent / "codex_export.py"
            cmd = [
                sys.executable or "python3",
                str(script),
                session_path,
                str(output_file),
            ]
        elif agent_name.startswith("gemini"):
            script = Path(__file__).parent / "gemini_export.py"
            cmd = [
                sys.executable or "python3",
                str(script),
                session_path,
                str(output_file),
            ]
        elif agent_name.startswith("agy") or agent_name.startswith("antigravity"):
            script = Path(__file__).parent / "antigravity_export.py"
            cmd = [
                sys.executable or "python3",
                str(script),
                session_path,
                str(output_file),
            ]
        elif agent_name.startswith("opencode"):
            script = Path(__file__).parent / "opencode_export.py"
            cmd = [
                sys.executable or "python3",
                str(script),
                session_path,
                str(output_file),
            ]
        else:
            cmd = [*base_cmd, "--export", session_path, str(output_file)]

        result = run_export_subprocess(cmd)
        if result.returncode == 0 and output_file.exists():
            return output_file.read_text(encoding="utf-8")
    except Exception as e:
        return f"<html><body><h1>Error exporting session</h1><pre>{html.escape(str(e))}</pre></body></html>"

    error_text = result.stderr or result.stdout or "Unknown export error"
    return f"<html><body><h1>Error exporting session</h1><pre>{html.escape(error_text)}</pre></body></html>"


def get_session_cwd(session_path: str, source_type: str = "standard") -> str:
    """Get the working directory from a session file."""
    try:
        with open(session_path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                data = json.loads(line)
                if source_type == "claude":
                    if data.get("type") in ("file-history-snapshot", "summary"):
                        continue
                    if data.get("cwd"):
                        return data["cwd"]
                    break
                elif source_type == "codex":
                    if data.get("type") == "session_meta":
                        return data.get("payload", {}).get("cwd", "")
                    # session_meta can be preceded by other record types in a
                    # resumed/forked session — keep scanning instead of giving
                    # up after one line (which would otherwise dump this
                    # session into the catch-all "unknown" project bucket).
                    continue
                else:
                    if data.get("type") == "session" and "cwd" in data:
                        return data["cwd"]
                    continue
    except (OSError, json.JSONDecodeError, KeyError, TypeError):
        pass
    return ""


def _build_codex_project_stats(
    project_cwd: str, files: list[Path], agent_cmd: str
) -> ProjectStats | None:
    """Build a ProjectStats from a list of Codex session files grouped by cwd."""
    project_stats = create_project_stats(project_cwd, agent_cmd)

    for filepath in sorted(files):
        stats = analyze_session_file(filepath, "codex")
        if stats["messages"] == 0:
            continue

        duration = (
            (stats["end"] - stats["start"]).total_seconds()
            if stats["start"] and stats["end"]
            else 0
        )

        session_uid = get_session_id_from_file(str(filepath), "codex") or str(
            uuid.uuid4()
        )

        session = build_session_record(
            filepath,
            session_uid,
            filepath.name,
            stats,
            agent_cmd,
            duration,
        )
        SESSION_REGISTRY[session_uid] = session
        project_stats["sessions"].append(session)
        accumulate_session_into_project(project_stats, stats)

    return project_stats if project_stats["sessions"] else None


def _build_antigravity_project_stats(
    project_cwd: str, files: list[Path], agent_cmd: str
) -> ProjectStats | None:
    """Build a ProjectStats from Antigravity conversation DBs grouped by cwd."""
    project_stats = create_project_stats(project_cwd, agent_cmd)

    for filepath in sorted(files):
        stats = analyze_session_file(filepath, "antigravity")
        if stats["messages"] == 0:
            continue

        duration = (
            (stats["end"] - stats["start"]).total_seconds()
            if stats["start"] and stats["end"]
            else 0
        )

        session_uid = get_session_id_from_file(str(filepath), "antigravity") or str(
            uuid.uuid4()
        )

        session = build_session_record(
            filepath,
            session_uid,
            filepath.name,
            stats,
            agent_cmd,
            duration,
        )
        SESSION_REGISTRY[session_uid] = session
        project_stats["sessions"].append(session)
        accumulate_session_into_project(project_stats, stats)

    return project_stats if project_stats["sessions"] else None


def _accumulate_global_stats(
    global_stats: GlobalStats, project_stats: ProjectStats
) -> None:
    """Accumulate project stats into global stats."""
    global_stats["total_cost"] += project_stats["total_cost"]
    global_stats["total_tokens"] += project_stats["total_tokens"]
    global_stats["total_input_tokens"] += project_stats["total_input_tokens"]
    global_stats["total_output_tokens"] += project_stats["total_output_tokens"]
    global_stats["total_cache_read_tokens"] += project_stats["total_cache_read_tokens"]
    global_stats["total_cache_write_tokens"] += project_stats[
        "total_cache_write_tokens"
    ]
    global_stats["total_reasoning_tokens"] += project_stats["total_reasoning_tokens"]
    global_stats["total_messages"] += project_stats["total_messages"]
    global_stats["total_sessions"] += len(project_stats["sessions"])
    global_stats["total_projects"] += 1
    global_stats["total_llm_time"] += project_stats["total_llm_time"]
    global_stats["total_tool_time"] += project_stats["total_tool_time"]
    global_stats["tps_tokens"] += project_stats["tps_tokens"]
    global_stats["tps_time"] += project_stats["tps_time"]

    merge_model_stats(global_stats["models"], project_stats["models"])
    merge_tool_stats(global_stats["tools"], project_stats["tools"])
    merge_daily_stats(global_stats["daily_stats"], project_stats["daily_stats"])


def collect_all_stats() -> tuple[list[ProjectStats], GlobalStats]:
    """Collect statistics from all projects."""
    # One pass at a time: a second page load waits for the first and then finds
    # everything cached, instead of parsing the same files alongside it.
    with _COLLECT_LOCK:
        cache = SESSION_CACHE
        if cache is None:
            return _collect_all_stats()
        cache.begin_pass()
        complete = False
        try:
            warm_session_cache(cache)
            result = _collect_all_stats()
            complete = True
            return result
        finally:
            cache.finish_pass(complete)


def _collect_all_stats() -> tuple[list[ProjectStats], GlobalStats]:
    # Clear the session registry to avoid stale entries on reload
    clear_session_registry()

    all_projects: list[ProjectStats] = []
    global_stats: GlobalStats = {
        "total_cost": 0.0,
        "total_tokens": 0,
        "total_input_tokens": 0,
        "total_output_tokens": 0,
        "total_cache_read_tokens": 0,
        "total_cache_write_tokens": 0,
        "total_reasoning_tokens": 0,
        "total_messages": 0,
        "total_sessions": 0,
        "total_projects": 0,
        "total_llm_time": 0.0,
        "total_tool_time": 0.0,
        "models": defaultdict(create_model_stats),
        "tools": defaultdict(create_tool_stats),
        "daily_stats": defaultdict(create_daily_stats),
        "tps_tokens": 0,
        "tps_time": 0.0,
    }

    for sessions_dir, agent_cmd, source_type in SESSIONS_DIRS:
        if not sessions_dir.exists():
            continue

        if source_type == "codex":
            # Codex: date-based hierarchy (YYYY/MM/DD/file.jsonl)
            # Group sessions by cwd to create virtual "projects"
            codex_projects: dict[str, list[Path]] = defaultdict(list)
            for jsonl_file in sessions_dir.rglob("*.jsonl"):
                cwd = get_session_cwd(str(jsonl_file), "codex")
                key = cwd if cwd else "unknown"
                codex_projects[key].append(jsonl_file)

            for project_cwd, files in codex_projects.items():
                # Create a temporary directory-like structure for analyze
                # by building ProjectStats directly
                project_stats = _build_codex_project_stats(
                    project_cwd, files, agent_cmd
                )
                if project_stats and project_stats["sessions"]:
                    all_projects.append(project_stats)
                    _accumulate_global_stats(global_stats, project_stats)
            continue

        if source_type == "antigravity":
            # Antigravity: one SQLite database per conversation, all sitting
            # flat in conversations/. Group them by the workspace each one ran
            # in to create virtual "projects".
            agy_projects: dict[str, list[Path]] = defaultdict(list)
            conversations_dir = sessions_dir / "conversations"
            if conversations_dir.is_dir():
                for db_file in conversations_dir.glob("*.db"):
                    cwd = _read_antigravity_cwd(db_file)
                    agy_projects[cwd if cwd else "unknown"].append(db_file)

            for project_cwd, files in agy_projects.items():
                project_stats = _build_antigravity_project_stats(
                    project_cwd, files, agent_cmd
                )
                if project_stats and project_stats["sessions"]:
                    all_projects.append(project_stats)
                    _accumulate_global_stats(global_stats, project_stats)
            continue

        if source_type == "opencode":
            # OpenCode: every session from every project shares one database,
            # already carrying the directory each session ran in.
            db_file = sessions_dir / OPENCODE_DB_FILENAME
            if not db_file.exists():
                continue
            for project_stats in analyze_opencode_db(db_file, agent_cmd):
                all_projects.append(project_stats)
                _accumulate_global_stats(global_stats, project_stats)
            continue

        # Standard, Claude, Gemini: iterate per-project subdirectories
        for project_dir in _project_dirs(sessions_dir):
            project_stats = analyze_project(project_dir, agent_cmd, source_type)

            if project_stats:
                all_projects.append(project_stats)
                _accumulate_global_stats(global_stats, project_stats)

    return all_projects, global_stats


def generate_html():
    """Generate HTML dashboard."""
    all_projects, global_stats = collect_all_stats()

    # Sort projects by cost for initial display
    all_projects.sort(key=lambda p: -p["total_cost"])

    # Build projects JSON for client-side sorting
    projects_json = []
    for p in all_projects:
        sessions_json = []
        for s in p["sessions"]:
            duration_secs = s["duration"] if s["duration"] else 0
            llm_secs = s["llm_time"] if s["llm_time"] else 0

            # Include subagent sessions in JSON
            sub_sessions_json = []
            for sub in s.get("subagent_sessions", []):
                sub_duration = sub["duration"] if sub["duration"] else 0
                sub_llm = sub["llm_time"] if sub["llm_time"] else 0
                sub_tool = sub.get("tool_time", 0) if sub.get("tool_time") else 0
                sub_tps = sub.get("avg_tps", 0)
                sub_sessions_json.append(
                    {
                        "file": sub["file"],
                        "uid": sub["uid"],
                        "path": sub[
                            "path"
                        ],  # Keep path for resume command (local use only)
                        "relative_path": sub["relative_path"],
                        "cwd": sub["cwd"],
                        "messages": sub["messages"],
                        "tokens": sub["tokens"],
                        "input_tokens": sub["input_tokens"],
                        "output_tokens": sub["output_tokens"],
                        "cache_read_tokens": sub["cache_read_tokens"],
                        "cache_write_tokens": sub["cache_write_tokens"],
                        "reasoning_tokens": sub["reasoning_tokens"],
                        "cost": sub["cost"],
                        "start": sub["start"].isoformat() if sub["start"] else "",
                        "start_display": sub["start"].strftime("%Y-%m-%d %H:%M")
                        if sub["start"]
                        else "N/A",
                        "end": sub["end"].isoformat() if sub["end"] else "",
                        "duration": sub_duration,
                        "duration_display": format_duration(sub_duration),
                        "llm_time": sub_llm,
                        "llm_time_display": format_duration(sub_llm),
                        "tool_time": sub_tool,
                        "tool_time_display": format_duration(sub_tool),
                        "avg_tps": sub_tps,
                    }
                )

            tool_secs = s.get("tool_time", 0) if s.get("tool_time") else 0
            session_tps = s.get("avg_tps", 0)
            sessions_json.append(
                {
                    "file": s["file"],
                    "uid": s["uid"],
                    "path": s["path"],  # Keep path for resume command (local use only)
                    "relative_path": s.get("relative_path", s["file"]),
                    "cwd": s["cwd"],
                    "messages": s["messages"],
                    "tokens": s["tokens"],
                    "input_tokens": s["input_tokens"],
                    "output_tokens": s["output_tokens"],
                    "cache_read_tokens": s["cache_read_tokens"],
                    "cache_write_tokens": s["cache_write_tokens"],
                    "reasoning_tokens": s["reasoning_tokens"],
                    "cost": s["cost"],
                    "start": s["start"].isoformat() if s["start"] else "",
                    "start_display": s["start"].strftime("%Y-%m-%d %H:%M")
                    if s["start"]
                    else "N/A",
                    "end": s["end"].isoformat() if s["end"] else "",
                    "duration": duration_secs,
                    "duration_display": format_duration(duration_secs),
                    "llm_time": llm_secs,
                    "llm_time_display": format_duration(llm_secs),
                    "tool_time": tool_secs,
                    "tool_time_display": format_duration(tool_secs),
                    "avg_tps": session_tps,
                    "subagent_sessions": sub_sessions_json,
                }
            )
        # Build model breakdown for this project
        models_list = []
        for model_name, mstats in sorted(
            p["models"].items(), key=lambda x: -x[1]["cost"]
        ):
            model_tps = (
                mstats.get("output_tokens", 0) / mstats.get("llm_time", 1)
                if mstats.get("llm_time", 0) > 0
                else 0
            )
            models_list.append(
                {
                    "name": model_name,
                    "messages": mstats["messages"],
                    "tokens": mstats["tokens"],
                    "input_tokens": mstats["input_tokens"],
                    "output_tokens": mstats["output_tokens"],
                    "cache_read_tokens": mstats["cache_read_tokens"],
                    "cache_write_tokens": mstats["cache_write_tokens"],
                    "reasoning_tokens": mstats["reasoning_tokens"],
                    "cost": mstats["cost"],
                    "avg_tps": model_tps,
                }
            )

        # Build tool breakdown for this project
        tools_list = []
        for tool_name, tstats in sorted(
            p["tools"].items(), key=lambda x: -x[1]["time"]
        ):
            tools_list.append(
                {
                    "name": tool_name,
                    "calls": tstats["calls"],
                    "time": tstats["time"],
                    "time_display": format_duration(tstats["time"]),
                    "errors": tstats["errors"],
                    "avg_time": tstats["time"] / tstats["calls"]
                    if tstats["calls"] > 0
                    else 0,
                    "avg_time_display": format_duration(
                        tstats["time"] / tstats["calls"]
                    )
                    if tstats["calls"] > 0
                    else "0s",
                }
            )

        project_avg_tps = calc_avg_tokens_per_sec(p)
        projects_json.append(
            {
                "name": p["name"],
                "agent_cmd": p["agent_cmd"],  # Needed for resume command
                "sessions": len(p["sessions"]),
                "sessions_list": sessions_json,
                "messages": p["total_messages"],
                "tokens": p["total_tokens"],
                "input_tokens": p["total_input_tokens"],
                "output_tokens": p["total_output_tokens"],
                "cache_read_tokens": p["total_cache_read_tokens"],
                "cache_write_tokens": p["total_cache_write_tokens"],
                "reasoning_tokens": p["total_reasoning_tokens"],
                "cost": p["total_cost"],
                "llm_time": p["total_llm_time"],
                "llm_time_display": format_duration(p["total_llm_time"]),
                "tool_time": p["total_tool_time"],
                "tool_time_display": format_duration(p["total_tool_time"]),
                "avg_tps": project_avg_tps,
                "last_activity": p["last_activity"].isoformat()
                if p["last_activity"]
                else "",
                "last_activity_display": p["last_activity"].strftime("%Y-%m-%d %H:%M")
                if p["last_activity"]
                else "N/A",
                "models": models_list,
                "tools": tools_list,
            }
        )

    # Build daily stats JSON for client-side chart rendering.
    # Each entry: {day, cost, models: {modelName: cost}}
    daily_stats_list = []
    for day in sorted(global_stats["daily_stats"].keys()):
        day_data = global_stats["daily_stats"][day]
        daily_stats_list.append(
            {
                "day": day,
                "cost": day_data["cost"],
                "models": day_data.get("models", {}),
            }
        )

    # Build global models JSON for client-side sorting
    total_cost_val = global_stats["total_cost"] if global_stats["total_cost"] > 0 else 1
    models_json = []
    for model_name, mstats in global_stats["models"].items():
        model_tps = (
            mstats.get("output_tokens", 0) / mstats.get("llm_time", 1)
            if mstats.get("llm_time", 0) > 0
            else 0
        )
        models_json.append(
            {
                "name": model_name,
                "messages": mstats["messages"],
                "tokens": mstats["tokens"],
                "input_tokens": mstats.get("input_tokens", 0),
                "output_tokens": mstats.get("output_tokens", 0),
                "cache_read_tokens": mstats.get("cache_read_tokens", 0),
                "cache_write_tokens": mstats.get("cache_write_tokens", 0),
                "reasoning_tokens": mstats.get("reasoning_tokens", 0),
                "llm_time": mstats.get("llm_time", 0),
                "cost": mstats["cost"],
                "avg_tps": model_tps,
                "pct": mstats["cost"] / total_cost_val * 100,
            }
        )

    # Build global tools JSON for client-side sorting
    total_tool_time_val = (
        global_stats["total_tool_time"] if global_stats["total_tool_time"] > 0 else 1
    )
    tools_json = []
    for tool_name, tstats in global_stats["tools"].items():
        tools_json.append(
            {
                "name": tool_name,
                "calls": tstats["calls"],
                "time": tstats["time"],
                "time_display": format_duration(tstats["time"]),
                "errors": tstats["errors"],
                "avg_time": tstats["time"] / tstats["calls"]
                if tstats["calls"] > 0
                else 0,
                "avg_time_display": format_duration(tstats["time"] / tstats["calls"])
                if tstats["calls"] > 0
                else "0s",
                "pct": tstats["time"] / total_tool_time_val * 100,
            }
        )

    dashboard_css = load_asset("dashboard.css")
    dashboard_js = load_asset("dashboard.js")
    dashboard_data_json = json_for_script(
        {
            "projects": projects_json,
            "dailyStats": daily_stats_list,
            "models": models_json,
            "tools": tools_json,
            "totalCost": global_stats["total_cost"],
            "totalToolTime": global_stats["total_tool_time"],
        }
    )
    token_summary_card = render_token_summary_card(global_stats)

    html_content = f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Agent Cost Dashboard</title>
    <style>
{dashboard_css}
    </style>
</head>
<body>
    <div class="container">
        <h1>Agent Cost Dashboard</h1>
        <p class="subtitle">Generated on {datetime.now().strftime("%Y-%m-%d %H:%M:%S")} <span class="refresh-note">Refresh page for updated stats</span></p>

        <div class="stats-grid">
            <div class="stat-card">
                <div class="label">Total Cost</div>
                <div class="value cost">${global_stats["total_cost"]:.2f}</div>
            </div>
            <div class="stat-card">
                <div class="label">Projects</div>
                <div class="value">{global_stats["total_projects"]}</div>
            </div>
            <div class="stat-card">
                <div class="label">Sessions</div>
                <div class="value">{global_stats["total_sessions"]}</div>
            </div>
            <div class="stat-card">
                <div class="label">LLM Calls</div>
                <div class="value" title="{format_full_number(global_stats["total_messages"])}">{format_tokens(global_stats["total_messages"])}</div>
            </div>
            {token_summary_card}
            <div class="stat-card">
                <div class="label">LLM Time</div>
                <div class="value" style="color: var(--accent-purple)">{format_duration(global_stats["total_llm_time"])}</div>
            </div>
            <div class="stat-card">
                <div class="label">Tool Time</div>
                <div class="value" style="color: var(--accent-yellow)">{format_duration(global_stats["total_tool_time"])}</div>
            </div>
            <div class="stat-card">
                <div class="label">Avg Tokens/s</div>
                <div class="value" style="color: var(--accent-blue)">{calc_avg_tokens_per_sec(global_stats):.1f}</div>
            </div>
        </div>

        <div class="section">
            <div class="section-header">
                <span>Daily Spending</span>
            </div>
            <div class="daily-chart" id="daily-chart-content"></div>
        </div>

        <div class="section">
            <div class="section-header">
                <span>Models Used</span>
            </div>
            <table id="models-table">
                <thead>
                    <tr>
                        <th data-sort="name">Model <span class="sort-icon">▼</span></th>
                        <th data-sort="messages">Messages <span class="sort-icon">▼</span></th>
                        <th data-sort="tokens">Total <span class="sort-icon">▼</span></th>
                        <th data-sort="input_tokens">Input <span class="sort-icon">▼</span></th>
                        <th data-sort="output_tokens">Output <span class="sort-icon">▼</span></th>
                        <th data-sort="cache_read_tokens">Cache Read <span class="sort-icon">▼</span></th>
                        <th data-sort="cache_write_tokens">Cache Write <span class="sort-icon">▼</span></th>
                        <th data-sort="reasoning_tokens">Reasoning <span class="sort-icon">▼</span></th>
                        <th data-sort="avg_tps">Avg Tokens/s <span class="sort-icon">▼</span></th>
                        <th data-sort="cost">Cost <span class="sort-icon">▼</span></th>
                        <th data-sort="pct">% of Total <span class="sort-icon">▼</span></th>
                    </tr>
                </thead>
                <tbody id="models-tbody">
                </tbody>
            </table>
        </div>

        <div class="section">
            <div class="section-header">
                <span>Tools Used</span>
            </div>
            <table id="tools-table">
                <thead>
                    <tr>
                        <th data-sort="name">Tool <span class="sort-icon">▼</span></th>
                        <th data-sort="calls">Calls <span class="sort-icon">▼</span></th>
                        <th data-sort="time">Total Time <span class="sort-icon">▼</span></th>
                        <th data-sort="avg_time">Avg Time <span class="sort-icon">▼</span></th>
                        <th data-sort="errors">Errors <span class="sort-icon">▼</span></th>
                        <th data-sort="pct">% of Time <span class="sort-icon">▼</span></th>
                    </tr>
                </thead>
                <tbody id="tools-tbody">
                </tbody>
            </table>
        </div>

        <div class="section">
            <div class="section-header">
                <span>Projects</span>
                <span class="badge">{len(all_projects)} projects</span>
            </div>
            <table id="projects-table">
                <thead>
                    <tr>
                        <th data-sort="name">Project <span class="sort-icon">▼</span></th>
                        <th data-sort="sessions">Sessions <span class="sort-icon">▼</span></th>
                        <th data-sort="messages">Messages <span class="sort-icon">▼</span></th>
                        <th data-sort="tokens">Tokens <span class="sort-icon">▼</span></th>
                        <th data-sort="llm_time">LLM Time <span class="sort-icon">▼</span></th>
                        <th data-sort="tool_time">Tool Time <span class="sort-icon">▼</span></th>
                        <th data-sort="avg_tps">Tok/s <span class="sort-icon">▼</span></th>
                        <th data-sort="cost">Cost <span class="sort-icon">▼</span></th>
                        <th data-sort="last_activity" class="sorted">Last Activity <span class="sort-icon">▼</span></th>
                    </tr>
                </thead>
                <tbody id="projects-tbody">
                </tbody>
            </table>
        </div>

        <div class="section">
            <div class="section-header">
                <span>All Sessions</span>
                <span class="badge" id="sessions-count"></span>
            </div>
            <table id="sessions-table">
                <thead>
                    <tr>
                        <th data-sort="project">Project / Session <span class="sort-icon">▼</span></th>
                        <th data-sort="start">Date <span class="sort-icon">▼</span></th>
                        <th data-sort="duration">Duration <span class="sort-icon">▼</span></th>
                        <th data-sort="llm_time">LLM Time <span class="sort-icon">▼</span></th>
                        <th data-sort="tool_time">Tool Time <span class="sort-icon">▼</span></th>
                        <th data-sort="avg_tps">Tok/s <span class="sort-icon">▼</span></th>
                        <th data-sort="messages">Messages <span class="sort-icon">▼</span></th>
                        <th data-sort="tokens">Tokens <span class="sort-icon">▼</span></th>
                        <th data-sort="cost">Cost <span class="sort-icon">▼</span></th>
                        <th>Actions</th>
                    </tr>
                </thead>
                <tbody id="sessions-tbody">
                </tbody>
            </table>
        </div>

        <footer>
            Agent Cost Dashboard • Data from ~/.pi, ~/.omp, ~/.claude, ~/.codex,
            ~/.gemini, ~/.antigravity and ~/.local/share/opencode
        </footer>
    </div>
    <script>
        window.dashboardData = {dashboard_data_json};
    </script>
    <script>
{dashboard_js}
    </script>
</body>
</html>
"""

    return html_content


class DashboardHandler(http.server.BaseHTTPRequestHandler):
    """HTTP request handler for the dashboard."""

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        query = urllib.parse.parse_qs(parsed.query)

        if parsed.path == "/" or parsed.path == "/index.html":
            self.send_response(200)
            self.send_header("Content-type", "text/html; charset=utf-8")
            self.end_headers()
            html_content = generate_html()
            self.wfile.write(html_content.encode("utf-8"))

        elif parsed.path == "/session":
            uid = query.get("uid", [""])[0]
            session_info = SESSION_REGISTRY.get(uid)

            if session_info:
                session_path = session_info["path"]
                agent_cmd = session_info["agent_cmd"]
                if Path(session_path).exists() or (agent_cmd in SESSION_ID_ONLY_AGENTS):
                    self.send_response(200)
                    self.send_header("Content-type", "text/html; charset=utf-8")
                    self.end_headers()
                    html_content = export_session_to_html(session_path, agent_cmd)
                    self.wfile.write(html_content.encode("utf-8"))
                else:
                    self.send_response(404)
                    self.send_header("Content-type", "text/html; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(
                        b"<html><body><h1>Session file not found</h1></body></html>"
                    )
            else:
                self.send_response(404)
                self.send_header("Content-type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(
                    b"<html><body><h1>Invalid session ID</h1></body></html>"
                )

        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, format, *args):
        print(f"[{datetime.now().strftime('%H:%M:%S')}] {args[0]}")


def main():
    parser = argparse.ArgumentParser(description="Agent Cost Dashboard Server")
    parser.add_argument(
        "-H",
        "--host",
        type=str,
        default="localhost",
        help="Host to bind to (default: localhost)",
    )
    parser.add_argument(
        "-p", "--port", type=int, default=8753, help="Port to serve on (default: 8753)"
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="Re-parse every session file on each page load instead of reusing "
        f"results cached in {SESSION_CACHE_DIR}",
    )
    args = parser.parse_args()

    # Check if any sessions directory exists
    any_exists = any(sessions_dir.exists() for sessions_dir, _, _ in SESSIONS_DIRS)
    if not any_exists:
        print("⚠️  No sessions directories found. No data to display yet.")

    # Start server
    class DashboardServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
        daemon_threads = True  # clean shutdown on Ctrl+C

        def server_bind(self):
            # Allow port reuse to avoid "Address already in use" on quick restart
            self.allow_reuse_address = True
            socketserver.TCPServer.server_bind(self)

    httpd = DashboardServer((args.host, args.port), DashboardHandler)
    print("🚀 Agent Cost Dashboard (pi, omp, claude, codex, gemini, antigravity)")
    print(f"   Serving on: http://{args.host}:{args.port}")
    print("   Data from:")
    for sessions_dir, agent_cmd, source_type in SESSIONS_DIRS:
        exists = "✓" if sessions_dir.exists() else "✗"
        print(f"     {exists} {sessions_dir} ({agent_cmd})")
    if not args.no_cache:
        global SESSION_CACHE
        SESSION_CACHE = SessionCache(SESSION_CACHE_DIR / "sessions.pickle")
        print(f"   Parsed sessions are cached in {SESSION_CACHE_DIR}")
        # Start parsing now rather than when the first page is requested.
        threading.Thread(target=collect_all_stats, daemon=True).start()
    print("\n   Press Ctrl+C to stop\n")

    # Set a timeout on the socket so we can check for shutdown periodically
    httpd.timeout = 0.5

    try:
        while True:
            httpd.handle_request()
    except KeyboardInterrupt:
        print("\n👋 Shutting down...")
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
