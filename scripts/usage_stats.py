#!/usr/bin/env python3
"""Detailed usage, TPS/latency analytics, and persistent archival engine for Antigravity.

Reads local Antigravity transcripts (CLI / App / IDE), conversation metadata, and
nanosecond-precision timing/usage protobufs from local conversation SQLite DBs,
archives step-level token/TPS/tool/error records into a deduplicated SQLite ledger,
and renders detailed reports in Markdown, terminal TUI (with optional --watch), JSON, or CSV.
"""

from __future__ import annotations

import argparse
import csv
import glob
import io
import json
import os
import re
import sqlite3
import struct
import sys
import time
import urllib.parse
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import common  # noqa: E402

# Known exact model ID -> (display_name, quota_group)
MODEL_CATALOG: Dict[str, Tuple[str, str]] = {
    "gemini-4-neon-xhigh": ("Gemini 4 Neon (XHigh)", "Gemini Pro"),
    "gemini-4-neon-high": ("Gemini 4 Neon (High)", "Gemini Pro"),
    "gemini-4-neon-medium": ("Gemini 4 Neon (Medium)", "Gemini Pro"),
    "gemini-4-neon-low": ("Gemini 4 Neon (Low)", "Gemini Pro"),
    "gemini-4-carbon-xhigh": ("Gemini 4 Carbon (XHigh)", "Gemini Pro"),
    "gemini-4-carbon-high": ("Gemini 4 Carbon (High)", "Gemini Pro"),
    "gemini-4-carbon-medium": ("Gemini 4 Carbon (Medium)", "Gemini Pro"),
    "gemini-4-carbon-low": ("Gemini 4 Carbon (Low)", "Gemini Pro"),
    "gemini-4-argon-xhigh": ("Gemini 4 Argon (XHigh)", "Gemini Pro"),
    "gemini-4-argon-high": ("Gemini 4 Argon (High)", "Gemini Pro"),
    "gemini-4-argon-medium": ("Gemini 4 Argon (Medium)", "Gemini Pro"),
    "gemini-4-argon-low": ("Gemini 4 Argon (Low)", "Gemini Pro"),
    "gemini-4-hydrogen-xhigh": ("Gemini 4 Hydrogen (XHigh)", "Gemini Pro"),
    "gemini-4-hydrogen-high": ("Gemini 4 Hydrogen (High)", "Gemini Pro"),
    "gemini-4-hydrogen-medium": ("Gemini 4 Hydrogen (Medium)", "Gemini Pro"),
    "gemini-4-hydrogen-low": ("Gemini 4 Hydrogen (Low)", "Gemini Pro"),
    "gemini-pro-orchestrator-neon": ("Orchestrator (Neon)", "Gemini Pro"),
    "gemini-pro-orchestrator": ("Orchestrator (Carbon)", "Gemini Pro"),
    "gemini-pro-orchestrator-argon": ("Orchestrator (Argon)", "Gemini Pro"),
    "gemini-3.8-flash-high": ("Gemini 3.8 Flash (High)", "Gemini Flash"),
    "gemini-3.8-flash-medium": ("Gemini 3.8 Flash (Medium)", "Gemini Flash"),
    "gemini-3.8-flash-low": ("Gemini 3.8 Flash (Low)", "Gemini Flash"),
    "gemini-flash-worker-agy": ("Gemini Flash Worker", "Gemini Flash"),
    "claude-opus-5-5-high": ("Claude Opus 5.5 (High)", "Claude & GPT"),
    "claude-opus-5-5-medium": ("Claude Opus 5.5 (Medium)", "Claude & GPT"),
    "claude-opus-5-5-low": ("Claude Opus 5.5 (Low)", "Claude & GPT"),
    "claude-sonnet-5-5-high": ("Claude Sonnet 5.5 (High)", "Claude & GPT"),
    "claude-sonnet-5-5-medium": ("Claude Sonnet 5.5 (Medium)", "Claude & GPT"),
    "claude-sonnet-5-5-low": ("Claude Sonnet 5.5 (Low)", "Claude & GPT"),
    "gpt-oss-120b-medium": ("GPT-OSS 120B (Medium)", "Claude & GPT"),
    "<checkpoint>": ("Context Compaction", "System / Compaction"),
}

SURFACE_DIRS: Tuple[Tuple[str, str], ...] = (
    ("cli", "~/.gemini/antigravity-cli"),
    ("app", "~/.gemini/antigravity"),
    ("ide", "~/.gemini/antigravity-ide"),
)

USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
TAG_BLOCK_RE = re.compile(
    r"<(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE)>.*?</(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE)>",
    re.DOTALL,
)


def default_db_path() -> Path:
    """Unified global archive path shared by hooks (CLI/App/IDE) and direct terminal runs."""
    env_db = os.environ.get("USAGE_STATS_DB", "").strip()
    if env_db:
        return Path(os.path.expanduser(env_db))
    return Path.home() / ".gemini" / "config" / "plugin-data" / "usage-stats" / "usage.db"


def local_tz():
    return datetime.now().astimezone().tzinfo or timezone.utc


def parse_iso_utc(ts_str: str) -> Optional[datetime]:
    if not ts_str or not isinstance(ts_str, str):
        return None
    s = ts_str.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    s = s.replace(" ", "T")
    m = re.match(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})\.(\d+)(.*)$", s)
    if m:
        frac = m.group(2)[:6].ljust(6, "0")
        s = f"{m.group(1)}.{frac}{m.group(3)}"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def classify_model(model_id: str) -> Tuple[str, str]:
    if not model_id:
        return ("Unknown", "Other")
    if model_id in MODEL_CATALOG:
        return MODEL_CATALOG[model_id]
    low = model_id.lower()
    if "flash" in low:
        group = "Gemini Flash"
    elif "gemini" in low or "orchestrator" in low:
        group = "Gemini Pro"
    elif "claude" in low or "gpt" in low or low.startswith(("o1-", "o3-", "o4-")):
        group = "Claude & GPT"
    elif "checkpoint" in low or "compact" in low:
        group = "System / Compaction"
    else:
        group = "Other"
    parts = model_id.replace("_", "-").split("-")
    effort_map = {"low": "(Low)", "medium": "(Medium)", "high": "(High)", "xhigh": "(XHigh)", "max": "(Max)"}
    suffix = ""
    if parts and parts[-1].lower() in effort_map:
        suffix = " " + effort_map[parts.pop().lower()]
    pretty = " ".join(
        p.upper() if p.lower() in ("gpt", "oss", "ai", "pro") and len(p) <= 3 else p.capitalize()
        for p in parts
    )
    return (f"{pretty}{suffix}".strip() or model_id, group)


def clean_user_preview(content: str, max_len: int = 72) -> str:
    if not content:
        return ""
    m = USER_REQUEST_RE.search(content)
    text = m.group(1) if m else TAG_BLOCK_RE.sub("", content)
    text = " ".join(text.strip().split())
    if len(text) > max_len:
        return text[: max_len - 1].rstrip() + "…"
    return text


def parse_workspace_uris(raw: str) -> str:
    if not raw:
        return ""
    try:
        arr = json.loads(raw)
        if isinstance(arr, list) and arr:
            uri = str(arr[0])
            if uri.startswith("file://"):
                return urllib.parse.unquote(uri[7:])
            return uri
    except Exception:
        pass
    return raw


# ---------------------------------------------------------------------------
# Lightweight zero-dependency protobuf decoder for conversation step timings
# ---------------------------------------------------------------------------


def _pb_varint(buf: bytes, i: int) -> Tuple[int, int]:
    shift = 0
    val = 0
    n = len(buf)
    while i < n:
        b = buf[i]
        i += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, i
        shift += 7
        if shift > 70:
            raise ValueError("varint overflow")
    raise ValueError("truncated varint")


def _pb_fields(buf: bytes) -> Dict[int, List[Tuple[int, Any]]]:
    """Parse top-level wire fields of a protobuf message into {field_num: [(wire_type, value)]}."""
    i = 0
    n = len(buf)
    out: Dict[int, List[Tuple[int, Any]]] = {}
    while i < n:
        tag, i = _pb_varint(buf, i)
        fn = tag >> 3
        wt = tag & 7
        if fn <= 0:
            raise ValueError("invalid field number")
        if wt == 0:
            val, i = _pb_varint(buf, i)
            out.setdefault(fn, []).append((0, val))
        elif wt == 1:
            if i + 8 > n:
                raise ValueError("truncated i64")
            val = struct.unpack("<Q", buf[i : i + 8])[0]
            i += 8
            out.setdefault(fn, []).append((1, val))
        elif wt == 2:
            ln, i = _pb_varint(buf, i)
            if ln < 0 or i + ln > n:
                raise ValueError("truncated bytes")
            out.setdefault(fn, []).append((2, buf[i : i + ln]))
            i += ln
        elif wt == 5:
            if i + 4 > n:
                raise ValueError("truncated i32")
            val = struct.unpack("<I", buf[i : i + 4])[0]
            i += 4
            out.setdefault(fn, []).append((5, val))
        else:
            raise ValueError(f"unsupported wire type {wt}")
    return out


def _pb_timestamp_sec(raw: bytes) -> Optional[float]:
    try:
        f = _pb_fields(raw)
        sec = f[1][0][1] if 1 in f and f[1][0][0] == 0 else 0
        nsec = f[2][0][1] if 2 in f and f[2][0][0] == 0 else 0
        if sec <= 0:
            return None
        return float(sec) + float(nsec) / 1e9
    except Exception:
        return None


def _file_sig(path: Path) -> str:
    """Return size:mtime_ns signature for a file plus its optional SQLite WAL."""
    parts: List[str] = []
    for p in (path, Path(str(path) + "-wal")):
        try:
            st = p.stat()
            parts.append(f"{st.st_size}:{st.st_mtime_ns}")
        except OSError:
            parts.append("0:0")
    return "|".join(parts)


def extract_conversation_timings(conv_db_path: Path) -> Dict[int, Dict[str, Any]]:
    """Extract nanosecond-accurate timing & thinking/response token split per step_index.

    Reads `<surface_root>/conversations/<cid>.db` in read-only mode (including live WAL).
    Metadata protobuf layout on `steps.metadata`:
      - field 1: created_at (google.protobuf.Timestamp)
      - field 6: first_token_at / viewable_at (Timestamp) -> ttft = t6 - t1
      - field 7 (or 8): completed_at (Timestamp) -> decode = t7 - t6, total = t7 - t1
      - field 9: usage message -> field 9 = thinking_tokens, field 10 = response_tokens
    """
    result: Dict[int, Dict[str, Any]] = {}
    if not conv_db_path.is_file():
        return result
    try:
        uri = f"file:{urllib.parse.quote(str(conv_db_path))}?mode=ro"
        sconn = sqlite3.connect(uri, uri=True, timeout=2.0)
        try:
            cur = sconn.execute("SELECT idx, metadata FROM steps WHERE metadata IS NOT NULL")
            for idx, meta in cur.fetchall():
                if not meta or not isinstance(meta, (bytes, bytearray)):
                    continue
                try:
                    top = _pb_fields(bytes(meta))
                except Exception:
                    continue
                if 9 not in top or top[9][0][0] != 2:
                    continue
                try:
                    u = _pb_fields(top[9][0][1])
                except Exception:
                    continue
                thinking_tok = int(u[9][0][1]) if 9 in u and u[9][0][0] == 0 else 0
                response_tok = int(u[10][0][1]) if 10 in u and u[10][0][0] == 0 else 0

                t1 = _pb_timestamp_sec(top[1][0][1]) if 1 in top and top[1][0][0] == 2 else None
                t6 = _pb_timestamp_sec(top[6][0][1]) if 6 in top and top[6][0][0] == 2 else None
                t7 = _pb_timestamp_sec(top[7][0][1]) if 7 in top and top[7][0][0] == 2 else None
                if t7 is None and 8 in top and top[8][0][0] == 2:
                    t7 = _pb_timestamp_sec(top[8][0][1])

                ttft_ms: Optional[float] = None
                decode_ms: Optional[float] = None
                total_ms: Optional[float] = None
                if t1 is not None and t6 is not None and t6 >= t1:
                    ttft_ms = round((t6 - t1) * 1000.0, 2)
                if t6 is not None and t7 is not None and t7 >= t6:
                    decode_ms = round((t7 - t6) * 1000.0, 2)
                if t1 is not None and t7 is not None and t7 >= t1:
                    total_ms = round((t7 - t1) * 1000.0, 2)

                result[int(idx)] = {
                    "thinking_tokens": thinking_tok,
                    "response_tokens": response_tok,
                    "ttft_ms": ttft_ms,
                    "decode_ms": decode_ms,
                    "total_ms": total_ms,
                }
        finally:
            sconn.close()
    except Exception:
        pass
    return result


# ---------------------------------------------------------------------------
# Persistent SQLite Archive (with automatic schema migration)
# ---------------------------------------------------------------------------


def open_archive_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS synced_files (
            path TEXT PRIMARY KEY,
            surface TEXT NOT NULL,
            conversation_id TEXT NOT NULL,
            file_size INTEGER NOT NULL,
            mtime_ns INTEGER NOT NULL,
            db_sig TEXT NOT NULL DEFAULT '',
            last_synced_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS conversations (
            surface TEXT NOT NULL,
            conversation_id TEXT NOT NULL,
            title TEXT NOT NULL DEFAULT '',
            preview TEXT NOT NULL DEFAULT '',
            workspace TEXT NOT NULL DEFAULT '',
            project_id TEXT NOT NULL DEFAULT '',
            agent_name TEXT NOT NULL DEFAULT '',
            parent_conversation_id TEXT NOT NULL DEFAULT '',
            nesting_depth INTEGER NOT NULL DEFAULT 0,
            first_ts TEXT,
            last_ts TEXT,
            PRIMARY KEY (surface, conversation_id)
        );

        CREATE TABLE IF NOT EXISTS usage_steps (
            surface TEXT NOT NULL,
            conversation_id TEXT NOT NULL,
            step_index INTEGER NOT NULL,
            step_type TEXT NOT NULL,
            source TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            created_ts REAL NOT NULL,
            model TEXT NOT NULL DEFAULT '',
            input_tokens INTEGER NOT NULL DEFAULT 0,
            cache_read_tokens INTEGER NOT NULL DEFAULT 0,
            output_tokens INTEGER NOT NULL DEFAULT 0,
            thinking_tokens INTEGER NOT NULL DEFAULT 0,
            response_tokens INTEGER NOT NULL DEFAULT 0,
            ttft_ms REAL,
            decode_ms REAL,
            total_ms REAL,
            tool_calls_json TEXT NOT NULL DEFAULT '[]',
            error_text TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (surface, conversation_id, step_index)
        );

        CREATE INDEX IF NOT EXISTS idx_usage_steps_ts ON usage_steps(created_ts);
        CREATE INDEX IF NOT EXISTS idx_usage_steps_model ON usage_steps(model);
        CREATE INDEX IF NOT EXISTS idx_usage_steps_conv ON usage_steps(surface, conversation_id);
        """
    )

    # Seamless schema migration for v1.0.0 databases
    step_cols = {r[1] for r in conn.execute("PRAGMA table_info(usage_steps)").fetchall()}
    migrated = False
    for col, col_def in (
        ("thinking_tokens", "INTEGER NOT NULL DEFAULT 0"),
        ("response_tokens", "INTEGER NOT NULL DEFAULT 0"),
        ("ttft_ms", "REAL"),
        ("decode_ms", "REAL"),
        ("total_ms", "REAL"),
    ):
        if col not in step_cols:
            conn.execute(f"ALTER TABLE usage_steps ADD COLUMN {col} {col_def}")
            migrated = True

    sf_cols = {r[1] for r in conn.execute("PRAGMA table_info(synced_files)").fetchall()}
    if "db_sig" not in sf_cols:
        conn.execute("ALTER TABLE synced_files ADD COLUMN db_sig TEXT NOT NULL DEFAULT ''")
        migrated = True

    if migrated:
        # Force a one-time backfill of timing columns from existing local conversation DBs
        with conn:
            conn.execute("UPDATE synced_files SET db_sig = '__migrate__'")

    return conn


def load_surface_metadata(root: Path) -> Dict[str, Dict[str, Any]]:
    meta: Dict[str, Dict[str, Any]] = {}

    summary_db = root / "conversation_summaries.db"
    if summary_db.is_file():
        try:
            uri = f"file:{urllib.parse.quote(str(summary_db))}?mode=ro"
            sconn = sqlite3.connect(uri, uri=True, timeout=2.0)
            try:
                cur = sconn.execute(
                    """
                    SELECT conversation_id, title, preview, workspace_uris,
                           project_id, agent_name, parent_conversation_id, nesting_depth
                    FROM conversation_summaries
                    """
                )
                for row in cur.fetchall():
                    cid = row[0] or ""
                    if not cid:
                        continue
                    meta[cid] = {
                        "title": (row[1] or "").strip(),
                        "preview": (row[2] or "").strip(),
                        "workspace": parse_workspace_uris(row[3] or ""),
                        "project_id": (row[4] or "").strip(),
                        "agent_name": (row[5] or "").strip(),
                        "parent_conversation_id": (row[6] or "").strip(),
                        "nesting_depth": int(row[7] or 0),
                    }
            finally:
                sconn.close()
        except Exception:
            pass

    history_file = root / "history.jsonl"
    if history_file.is_file():
        try:
            with history_file.open("r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    cid = obj.get("conversationId") or ""
                    if not cid:
                        continue
                    entry = meta.setdefault(
                        cid,
                        {
                            "title": "",
                            "preview": "",
                            "workspace": "",
                            "project_id": "",
                            "agent_name": "",
                            "parent_conversation_id": "",
                            "nesting_depth": 0,
                        },
                    )
                    if not entry["workspace"] and obj.get("workspace"):
                        entry["workspace"] = str(obj["workspace"])
                    prompt = (obj.get("prompt") or obj.get("text") or obj.get("input") or "").strip()
                    if prompt and not entry["preview"]:
                        entry["preview"] = clean_user_preview(prompt)
        except Exception:
            pass

    return meta


def infer_surface_from_path(path: Path) -> str:
    s = str(path)
    if "antigravity-cli" in s:
        return "cli"
    if "antigravity-ide" in s:
        return "ide"
    if "antigravity" in s:
        return "app"
    return "cli"


def infer_cid_from_transcript_path(path: Path) -> Optional[str]:
    parts = path.parts
    for i, part in enumerate(parts):
        if part == "brain" and i + 1 < len(parts):
            return parts[i + 1]
    return None


def find_surface_root_from_transcript(transcript_path: Path) -> Optional[Path]:
    parts = transcript_path.parts
    for i, part in enumerate(parts):
        if part == "brain" and i > 0:
            return Path(*parts[:i])
    return None


def sync_transcript_file(
    conn: sqlite3.Connection,
    transcript_path: Path,
    surface: str,
    conversation_id: str,
    conv_meta: Optional[Dict[str, Any]] = None,
    force: bool = False,
    surface_root: Optional[Path] = None,
) -> Tuple[bool, int]:
    """Incrementally sync a single transcript.jsonl + conversation DB timings into SQLite."""
    if not transcript_path.is_file():
        return (False, 0)
    try:
        st = transcript_path.stat()
    except OSError:
        return (False, 0)

    root = surface_root or find_surface_root_from_transcript(transcript_path)
    conv_db = (root / "conversations" / f"{conversation_id}.db") if root else None
    db_sig = _file_sig(conv_db) if (conv_db and conv_db.is_file()) else ""

    path_str = str(transcript_path.resolve())
    if not force:
        row = conn.execute(
            "SELECT file_size, mtime_ns, db_sig FROM synced_files WHERE path = ?",
            (path_str,),
        ).fetchone()
        if row and row[0] == st.st_size and row[1] == st.st_mtime_ns and (row[2] or "") == db_sig:
            if conv_meta:
                _upsert_conversation_meta(conn, surface, conversation_id, conv_meta, None, None, None)
            return (False, 0)

    timings_by_step = extract_conversation_timings(conv_db) if (conv_db and conv_db.is_file()) else {}

    steps_to_upsert: List[Tuple[Any, ...]] = []
    first_ts: Optional[str] = None
    last_ts: Optional[str] = None
    fallback_preview = ""

    try:
        with transcript_path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                step_type = str(obj.get("type") or "")
                step_idx = obj.get("step_index")
                if step_idx is None:
                    continue
                try:
                    step_idx = int(step_idx)
                except (TypeError, ValueError):
                    continue

                created_raw = str(obj.get("created_at") or "")
                dt_utc = parse_iso_utc(created_raw)
                if dt_utc is None:
                    dt_utc = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
                created_iso = dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
                created_ts = dt_utc.timestamp()

                if first_ts is None or created_iso < first_ts:
                    first_ts = created_iso
                if last_ts is None or created_iso > last_ts:
                    last_ts = created_iso

                if step_type == "USER_INPUT" and not fallback_preview:
                    cand = clean_user_preview(str(obj.get("content") or ""))
                    if cand:
                        fallback_preview = cand

                has_tokens = (
                    "input_tokens" in obj
                    or "output_tokens" in obj
                    or "cache_read_tokens" in obj
                )
                if step_type not in ("PLANNER_RESPONSE", "CHECKPOINT", "USER_INPUT", "ERROR_MESSAGE") and not has_tokens:
                    continue

                model = str(obj.get("model") or "")
                if not model and step_type == "CHECKPOINT":
                    model = "<checkpoint>"

                in_tok = int(obj.get("input_tokens") or 0)
                cache_tok = int(obj.get("cache_read_tokens") or 0)
                out_tok = int(obj.get("output_tokens") or 0)

                tm = timings_by_step.get(step_idx) or {}
                thinking_tok = int(tm.get("thinking_tokens") or 0)
                response_tok = int(tm.get("response_tokens") or 0)
                ttft_ms = tm.get("ttft_ms")
                decode_ms = tm.get("decode_ms")
                total_ms = tm.get("total_ms")

                tc_names: List[str] = []
                raw_tcs = obj.get("tool_calls")
                if isinstance(raw_tcs, list):
                    for tc in raw_tcs:
                        if isinstance(tc, dict) and tc.get("name"):
                            tc_names.append(str(tc["name"]))
                        elif isinstance(tc, str) and tc:
                            tc_names.append(tc)

                err_text = str(obj.get("error") or "")
                if len(err_text) > 400:
                    err_text = err_text[:399] + "…"

                steps_to_upsert.append(
                    (
                        surface,
                        conversation_id,
                        step_idx,
                        step_type,
                        str(obj.get("source") or ""),
                        str(obj.get("status") or ""),
                        created_iso,
                        created_ts,
                        model,
                        in_tok,
                        cache_tok,
                        out_tok,
                        thinking_tok,
                        response_tok,
                        ttft_ms,
                        decode_ms,
                        total_ms,
                        json.dumps(tc_names, ensure_ascii=False),
                        err_text,
                    )
                )
    except OSError:
        return (False, 0)

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with conn:
        if steps_to_upsert:
            conn.executemany(
                """
                INSERT INTO usage_steps (
                    surface, conversation_id, step_index, step_type, source, status,
                    created_at, created_ts, model, input_tokens, cache_read_tokens,
                    output_tokens, thinking_tokens, response_tokens,
                    ttft_ms, decode_ms, total_ms, tool_calls_json, error_text
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(surface, conversation_id, step_index) DO UPDATE SET
                    step_type=excluded.step_type,
                    source=excluded.source,
                    status=excluded.status,
                    created_at=excluded.created_at,
                    created_ts=excluded.created_ts,
                    model=excluded.model,
                    input_tokens=excluded.input_tokens,
                    cache_read_tokens=excluded.cache_read_tokens,
                    output_tokens=excluded.output_tokens,
                    thinking_tokens=CASE WHEN excluded.thinking_tokens > 0 THEN excluded.thinking_tokens ELSE usage_steps.thinking_tokens END,
                    response_tokens=CASE WHEN excluded.response_tokens > 0 THEN excluded.response_tokens ELSE usage_steps.response_tokens END,
                    ttft_ms=COALESCE(excluded.ttft_ms, usage_steps.ttft_ms),
                    decode_ms=COALESCE(excluded.decode_ms, usage_steps.decode_ms),
                    total_ms=COALESCE(excluded.total_ms, usage_steps.total_ms),
                    tool_calls_json=excluded.tool_calls_json,
                    error_text=excluded.error_text
                """,
                steps_to_upsert,
            )
        _upsert_conversation_meta(
            conn, surface, conversation_id, conv_meta or {}, fallback_preview, first_ts, last_ts
        )
        conn.execute(
            """
            INSERT INTO synced_files (path, surface, conversation_id, file_size, mtime_ns, db_sig, last_synced_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(path) DO UPDATE SET
                file_size=excluded.file_size,
                mtime_ns=excluded.mtime_ns,
                db_sig=excluded.db_sig,
                last_synced_at=excluded.last_synced_at
            """,
            (path_str, surface, conversation_id, st.st_size, st.st_mtime_ns, db_sig, now_iso),
        )
    return (True, len(steps_to_upsert))


def _upsert_conversation_meta(
    conn: sqlite3.Connection,
    surface: str,
    conversation_id: str,
    meta: Dict[str, Any],
    fallback_preview: Optional[str],
    first_ts: Optional[str],
    last_ts: Optional[str],
) -> None:
    title = (meta.get("title") or "").strip()
    preview = (meta.get("preview") or "").strip() or (fallback_preview or "")
    workspace = (meta.get("workspace") or "").strip()
    project_id = (meta.get("project_id") or "").strip()
    agent_name = (meta.get("agent_name") or "").strip()
    parent_cid = (meta.get("parent_conversation_id") or "").strip()
    nesting_depth = int(meta.get("nesting_depth") or 0)

    conn.execute(
        """
        INSERT INTO conversations (
            surface, conversation_id, title, preview, workspace, project_id,
            agent_name, parent_conversation_id, nesting_depth, first_ts, last_ts
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(surface, conversation_id) DO UPDATE SET
            title = CASE WHEN excluded.title != '' THEN excluded.title ELSE conversations.title END,
            preview = CASE WHEN excluded.preview != '' THEN excluded.preview ELSE conversations.preview END,
            workspace = CASE WHEN excluded.workspace != '' THEN excluded.workspace ELSE conversations.workspace END,
            project_id = CASE WHEN excluded.project_id != '' THEN excluded.project_id ELSE conversations.project_id END,
            agent_name = CASE WHEN excluded.agent_name != '' THEN excluded.agent_name ELSE conversations.agent_name END,
            parent_conversation_id = CASE WHEN excluded.parent_conversation_id != '' THEN excluded.parent_conversation_id ELSE conversations.parent_conversation_id END,
            nesting_depth = CASE WHEN excluded.nesting_depth > 0 THEN excluded.nesting_depth ELSE conversations.nesting_depth END,
            first_ts = CASE
                WHEN conversations.first_ts IS NULL THEN excluded.first_ts
                WHEN excluded.first_ts IS NOT NULL AND excluded.first_ts < conversations.first_ts THEN excluded.first_ts
                ELSE conversations.first_ts
            END,
            last_ts = CASE
                WHEN conversations.last_ts IS NULL THEN excluded.last_ts
                WHEN excluded.last_ts IS NOT NULL AND excluded.last_ts > conversations.last_ts THEN excluded.last_ts
                ELSE conversations.last_ts
            END
        """,
        (
            surface,
            conversation_id,
            title,
            preview,
            workspace,
            project_id,
            agent_name,
            parent_cid,
            nesting_depth,
            first_ts,
            last_ts,
        ),
    )


def discover_roots(extra_app_dirs: Optional[List[str]] = None) -> List[Tuple[str, Path]]:
    roots: List[Tuple[str, Path]] = []
    if extra_app_dirs:
        for d in extra_app_dirs:
            p = Path(os.path.expanduser(d))
            if p.is_dir():
                roots.append((infer_surface_from_path(p), p))
        return roots
    for surface, raw in SURFACE_DIRS:
        p = Path(os.path.expanduser(raw))
        if p.is_dir():
            roots.append((surface, p))
    return roots


def sync_all(
    conn: sqlite3.Connection,
    extra_app_dirs: Optional[List[str]] = None,
    force: bool = False,
) -> Dict[str, int]:
    files_found = 0
    files_synced = 0
    steps_upserted = 0

    for surface, root in discover_roots(extra_app_dirs):
        meta_map = load_surface_metadata(root)
        brain_dir = root / "brain"
        if not brain_dir.is_dir():
            continue
        pattern = str(brain_dir / "*" / ".system_generated" / "logs" / "transcript.jsonl")
        for path_str in sorted(glob.glob(pattern)):
            p = Path(path_str)
            cid = infer_cid_from_transcript_path(p)
            if not cid:
                continue
            files_found += 1
            synced, count = sync_transcript_file(
                conn, p, surface, cid, meta_map.get(cid), force=force, surface_root=root
            )
            if synced:
                files_synced += 1
                steps_upserted += count

    return {
        "files_found": files_found,
        "files_synced": files_synced,
        "steps_upserted": steps_upserted,
    }


# ---------------------------------------------------------------------------
# Aggregation & TPS / Latency Statistics
# ---------------------------------------------------------------------------


def _percentile(sorted_vals: List[float], p: float) -> Optional[float]:
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    k = (len(sorted_vals) - 1) * (p / 100.0)
    f = int(k)
    c = min(f + 1, len(sorted_vals) - 1)
    if f == c:
        return sorted_vals[f]
    return sorted_vals[f] * (c - k) + sorted_vals[c] * (k - f)


def is_buffered_flush(output_tokens: int, decode_ms: Optional[float]) -> bool:
    """Detect server-buffered non-streaming flushes where TTFT absorbed generation time."""
    if not output_tokens or decode_ms is None or decode_ms <= 0:
        return True
    tps = output_tokens / (decode_ms / 1000.0)
    return decode_ms < 500.0 and tps > 800.0


def make_empty_bucket() -> Dict[str, Any]:
    return {
        "calls": 0,
        "turns": 0,
        "input_tokens": 0,
        "cache_read_tokens": 0,
        "output_tokens": 0,
        "thinking_tokens": 0,
        "response_tokens": 0,
        "cost_usd": 0.0,
        "tool_calls": 0,
        "compactions": 0,
        "errors": 0,
        "peak_context": 0,
        # Timing / TPS accumulators
        "timed_calls": 0,
        "decode_calls": 0,
        "buffered_calls": 0,
        "_decode_out_tokens": 0,
        "_decode_ms_sum": 0.0,
        "_e2e_out_tokens": 0,
        "_total_ms_sum": 0.0,
        "_ttft_samples_ms": [],
        "_decode_tps_samples": [],
        "_sustained_tps_samples": [],
    }


def add_step_to_bucket(bucket: Dict[str, Any], row: Dict[str, Any]) -> None:
    stype = row["step_type"]
    in_tok = row["input_tokens"]
    cache_tok = row["cache_read_tokens"]
    out_tok = row["output_tokens"]

    if stype == "USER_INPUT":
        bucket["turns"] += 1
        return
    if stype == "ERROR_MESSAGE":
        bucket["errors"] += 1
        return
    if stype == "CHECKPOINT":
        bucket["compactions"] += 1

    if stype in ("PLANNER_RESPONSE", "CHECKPOINT") or (in_tok or cache_tok or out_tok):
        bucket["calls"] += 1
        bucket["input_tokens"] += in_tok
        bucket["cache_read_tokens"] += cache_tok
        bucket["output_tokens"] += out_tok
        bucket["thinking_tokens"] += row.get("thinking_tokens", 0)
        bucket["response_tokens"] += row.get("response_tokens", 0)
        bucket["cost_usd"] += common.step_cost_usd(
            str(row.get("model") or ""),
            in_tok,
            cache_tok,
            out_tok,
            float(row.get("created_ts") or 0.0),
        )
        ctx = in_tok + cache_tok
        if ctx > bucket["peak_context"]:
            bucket["peak_context"] = ctx

        ttft_ms = row.get("ttft_ms")
        decode_ms = row.get("decode_ms")
        total_ms = row.get("total_ms")
        if out_tok > 0 and total_ms is not None and total_ms > 0:
            bucket["timed_calls"] += 1
            bucket["_e2e_out_tokens"] += out_tok
            bucket["_total_ms_sum"] += total_ms
            if ttft_ms is not None and ttft_ms >= 0:
                bucket["_ttft_samples_ms"].append(ttft_ms)
            if decode_ms is not None and decode_ms > 0:
                if is_buffered_flush(out_tok, decode_ms):
                    bucket["buffered_calls"] += 1
                else:
                    step_tps = out_tok / (decode_ms / 1000.0)
                    bucket["decode_calls"] += 1
                    bucket["_decode_out_tokens"] += out_tok
                    bucket["_decode_ms_sum"] += decode_ms
                    bucket["_decode_tps_samples"].append(step_tps)
                    if decode_ms >= 500.0 and out_tok >= 20:
                        bucket["_sustained_tps_samples"].append(step_tps)

    bucket["tool_calls"] += len(row["tool_calls"])


def finalize_bucket(b: Dict[str, Any]) -> Dict[str, Any]:
    prompt_total = b["input_tokens"] + b["cache_read_tokens"]
    uncached_total = b["input_tokens"] + b["output_tokens"]
    grand_total = prompt_total + b["output_tokens"]
    cache_hit_pct = (b["cache_read_tokens"] / prompt_total * 100.0) if prompt_total > 0 else 0.0

    decode_ms_sum = b["_decode_ms_sum"]
    total_ms_sum = b["_total_ms_sum"]
    ttfts = sorted(b["_ttft_samples_ms"])
    tpss = sorted(b["_decode_tps_samples"])
    sustained = sorted(b["_sustained_tps_samples"])

    decode_tps = round(b["_decode_out_tokens"] / (decode_ms_sum / 1000.0), 1) if decode_ms_sum > 0 else None
    e2e_tps = round(b["_e2e_out_tokens"] / (total_ms_sum / 1000.0), 1) if total_ms_sum > 0 else None
    p50_tps = round(_percentile(tpss, 50.0), 1) if tpss else None
    p95_tps = round(_percentile(tpss, 95.0), 1) if tpss else None
    peak_tps = round(sustained[-1], 1) if sustained else (round(tpss[-1], 1) if tpss else None)

    avg_ttft_s = round((sum(ttfts) / len(ttfts)) / 1000.0, 2) if ttfts else None
    p50_ttft_s = round(_percentile(ttfts, 50.0) / 1000.0, 2) if ttfts else None
    p95_ttft_s = round(_percentile(ttfts, 95.0) / 1000.0, 2) if ttfts else None

    out = {k: v for k, v in b.items() if not k.startswith("_")}
    out["cost_usd"] = round(float(b.get("cost_usd") or 0.0), 4)
    out["prompt_total_tokens"] = prompt_total
    out["uncached_tokens"] = uncached_total
    out["total_tokens"] = grand_total
    out["cache_hit_pct"] = round(cache_hit_pct, 1)
    out["decode_tps"] = decode_tps
    out["p50_decode_tps"] = p50_tps
    out["p95_decode_tps"] = p95_tps
    out["peak_decode_tps"] = peak_tps
    out["e2e_tps"] = e2e_tps
    out["avg_ttft_s"] = avg_ttft_s
    out["p50_ttft_s"] = p50_ttft_s
    out["p95_ttft_s"] = p95_ttft_s
    out["total_gen_s"] = round(total_ms_sum / 1000.0, 1)
    return out


def resolve_range_bounds(
    range_name: str,
    since_str: Optional[str],
    until_str: Optional[str],
    now_utc: datetime,
    quota_windows: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[float], Optional[float], str]:
    tz = local_tz()
    now_local = now_utc.astimezone(tz)
    now_ts = now_utc.timestamp()

    if since_str or until_str:
        start_ts: Optional[float] = None
        end_ts: Optional[float] = None
        if since_str:
            start_ts = _parse_user_date(since_str, end_of_day=False).timestamp()
        if until_str:
            end_ts = _parse_user_date(until_str, end_of_day=True).timestamp()
        label = f"{since_str or '...'} .. {until_str or 'now'}"
        return (start_ts, end_ts, label)

    qw = quota_windows if quota_windows is not None else common.resolve_quota_windows(now_ts=now_ts)

    if range_name == "win":
        st, aligned = common.compute_window_start_ts("win", now_ts, qw)
        if aligned and st is not None and isinstance(qw.get("win"), dict):
            s_loc = datetime.fromtimestamp(st, tz=timezone.utc).astimezone(tz)
            r_loc = datetime.fromtimestamp(float(qw["win"]["reset_ts"]), tz=timezone.utc).astimezone(tz)
            return (st, None, f"Quota 5h Window ({s_loc.strftime('%H:%M')} -> {r_loc.strftime('%H:%M')})")
        return ((now_utc - timedelta(hours=5)).timestamp(), None, "Last 5 Hours (5h, no quota snapshot)")
    if range_name == "win7d":
        st, aligned = common.compute_window_start_ts("win7d", now_ts, qw)
        if aligned and st is not None and isinstance(qw.get("win7d"), dict):
            s_loc = datetime.fromtimestamp(st, tz=timezone.utc).astimezone(tz)
            r_loc = datetime.fromtimestamp(float(qw["win7d"]["reset_ts"]), tz=timezone.utc).astimezone(tz)
            return (st, None, f"Quota Weekly Window ({s_loc.strftime('%m-%d %H:%M')} -> {r_loc.strftime('%m-%d %H:%M')})")
        return ((now_utc - timedelta(days=7)).timestamp(), None, "Last 7 Days (7d, no quota snapshot)")
    if range_name == "5h":
        return ((now_utc - timedelta(hours=5)).timestamp(), None, "Last 5 Hours (5h)")
    if range_name == "24h":
        return ((now_utc - timedelta(hours=24)).timestamp(), None, "Last 24 Hours (24h)")
    if range_name == "today":
        start_local = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
        return (start_local.timestamp(), None, f"Today ({start_local.strftime('%Y-%m-%d')})")
    if range_name == "7d":
        return ((now_utc - timedelta(days=7)).timestamp(), None, "Last 7 Days (7d)")
    if range_name == "30d":
        return ((now_utc - timedelta(days=30)).timestamp(), None, "Last 30 Days (30d)")
    return (None, None, "All Time")


def _parse_user_date(raw: str, end_of_day: bool) -> datetime:
    tz = local_tz()
    s = raw.strip()
    dt = parse_iso_utc(s)
    if dt is not None and ("T" in s or " " in s):
        return dt
    try:
        d = datetime.strptime(s, "%Y-%m-%d")
        if end_of_day:
            d = d.replace(hour=23, minute=59, second=59, microsecond=999999)
        return d.replace(tzinfo=tz).astimezone(timezone.utc)
    except ValueError:
        raise ValueError(f"Invalid date format: {raw!r} (expected YYYY-MM-DD or ISO-8601)")


def query_steps(
    conn: sqlite3.Connection,
    surface: str = "all",
    model_filter: Optional[str] = None,
    workspace_filter: Optional[str] = None,
) -> Tuple[List[Dict[str, Any]], Dict[Tuple[str, str], Dict[str, Any]]]:
    convs: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for row in conn.execute(
        """
        SELECT surface, conversation_id, title, preview, workspace, project_id,
               agent_name, parent_conversation_id, nesting_depth, first_ts, last_ts
        FROM conversations
        """
    ).fetchall():
        convs[(row[0], row[1])] = {
            "surface": row[0],
            "conversation_id": row[1],
            "title": row[2] or "",
            "preview": row[3] or "",
            "workspace": row[4] or "",
            "project_id": row[5] or "",
            "agent_name": row[6] or "",
            "parent_conversation_id": row[7] or "",
            "nesting_depth": row[8] or 0,
            "first_ts": row[9] or "",
            "last_ts": row[10] or "",
        }

    sql = """
        SELECT surface, conversation_id, step_index, step_type, source, status,
               created_at, created_ts, model, input_tokens, cache_read_tokens,
               output_tokens, thinking_tokens, response_tokens,
               ttft_ms, decode_ms, total_ms, tool_calls_json, error_text
        FROM usage_steps
    """
    params: List[Any] = []
    if surface and surface != "all":
        sql += " WHERE surface = ?"
        params.append(surface)
    sql += " ORDER BY created_ts ASC, step_index ASC"

    rows: List[Dict[str, Any]] = []
    mf = model_filter.lower().strip() if model_filter else ""
    wf = workspace_filter.lower().strip() if workspace_filter else ""

    for r in conn.execute(sql, params).fetchall():
        key = (r[0], r[1])
        cmeta = convs.get(key)
        if wf:
            ws = (cmeta.get("workspace") if cmeta else "") or ""
            if wf not in ws.lower():
                continue
        model_id = r[8] or ""
        display_name, quota_group = classify_model(model_id) if model_id else ("", "")
        if mf:
            if not model_id:
                continue
            if mf not in model_id.lower() and mf not in display_name.lower() and mf not in quota_group.lower():
                continue
        try:
            tcs = json.loads(r[17] or "[]")
            if not isinstance(tcs, list):
                tcs = []
        except Exception:
            tcs = []
        rows.append(
            {
                "surface": r[0],
                "conversation_id": r[1],
                "step_index": r[2],
                "step_type": r[3],
                "source": r[4],
                "status": r[5],
                "created_at": r[6],
                "created_ts": float(r[7]),
                "model": model_id,
                "model_display": display_name,
                "quota_group": quota_group,
                "input_tokens": int(r[9] or 0),
                "cache_read_tokens": int(r[10] or 0),
                "output_tokens": int(r[11] or 0),
                "thinking_tokens": int(r[12] or 0),
                "response_tokens": int(r[13] or 0),
                "ttft_ms": float(r[14]) if r[14] is not None else None,
                "decode_ms": float(r[15]) if r[15] is not None else None,
                "total_ms": float(r[16]) if r[16] is not None else None,
                "tool_calls": tcs,
                "error_text": r[18] or "",
            }
        )
    return rows, convs


def compute_report(
    all_rows: List[Dict[str, Any]],
    convs: Dict[Tuple[str, str], Dict[str, Any]],
    range_name: str,
    since_str: Optional[str],
    until_str: Optional[str],
    current_cid: Optional[str],
    top_n: int,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    now_utc = now_utc or datetime.now(timezone.utc)
    tz = local_tz()
    now_local = now_utc.astimezone(tz)
    now_ts = now_utc.timestamp()

    # 0. Official Quota snapshot status & aligned window boundaries
    qw = common.resolve_quota_windows(now_ts=now_ts)
    quota_status: Optional[Dict[str, Any]] = None
    if qw.get("win") or qw.get("win7d"):
        qs_buckets: List[Dict[str, Any]] = []
        for kind, name_zh, name_en in (("win", "5h 窗口", "5h Window"), ("win7d", "周窗口", "Weekly")):
            binfo = qw.get(kind)
            if not isinstance(binfo, dict):
                continue
            s_loc = datetime.fromtimestamp(float(binfo["start_ts"]), tz=timezone.utc).astimezone(tz)
            r_loc = datetime.fromtimestamp(float(binfo["reset_ts"]), tz=timezone.utc).astimezone(tz)
            frac = binfo.get("remaining_fraction")
            qs_buckets.append(
                {
                    "kind": kind,
                    "id": binfo["id"],
                    "name_zh": name_zh,
                    "name_en": name_en,
                    "remaining_pct": round(float(frac) * 100.0, 2) if frac is not None else None,
                    "start_local": s_loc.strftime("%H:%M") if kind == "win" else s_loc.strftime("%m-%d %H:%M"),
                    "reset_local": r_loc.strftime("%H:%M") if kind == "win" else r_loc.strftime("%m-%d %H:%M"),
                    "reset_in": common.fmt_duration_short(binfo.get("reset_in_seconds")),
                }
            )
        if qs_buckets:
            quota_status = {
                "plan_tier": qw.get("plan_tier") or "",
                "updated_at": qw.get("updated_at") or "",
                "buckets": qs_buckets,
            }

    # 1. Quota-aligned & rolling windows summary
    today_start = now_local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    window_defs: List[Tuple[str, str, str, Optional[float]]] = []
    if isinstance(qw.get("win"), dict):
        s_loc = datetime.fromtimestamp(float(qw["win"]["start_ts"]), tz=timezone.utc).astimezone(tz)
        hhmm = s_loc.strftime("%H:%M")
        window_defs.append(("win", f"当前5h窗口 ({hhmm}~)", f"Win 5h ({hhmm}~)", float(qw["win"]["start_ts"])))
    window_defs.extend(
        [
            ("5h", "最近 5 小时 (5h)", "Last 5h", (now_utc - timedelta(hours=5)).timestamp()),
            ("today", f"今日 ({now_local.strftime('%m-%d')})", f"Today ({now_local.strftime('%m-%d')})", today_start),
            ("24h", "最近 24 小时 (24h)", "Last 24h", (now_utc - timedelta(hours=24)).timestamp()),
        ]
    )
    if isinstance(qw.get("win7d"), dict):
        s_loc = datetime.fromtimestamp(float(qw["win7d"]["start_ts"]), tz=timezone.utc).astimezone(tz)
        mmdd = s_loc.strftime("%m-%d")
        window_defs.append(("win7d", f"当前周窗口 ({mmdd}~)", f"Win 7d ({mmdd}~)", float(qw["win7d"]["start_ts"])))
    window_defs.extend(
        [
            ("7d", "最近 7 天 (7d)", "Last 7d", (now_utc - timedelta(days=7)).timestamp()),
            ("30d", "最近 30 天 (30d)", "Last 30d", (now_utc - timedelta(days=30)).timestamp()),
            ("all", "累计全部 (All)", "All Time", None),
        ]
    )

    windows: List[Dict[str, Any]] = []
    for wkey, wlabel_zh, wlabel_en, start_ts in window_defs:
        b = make_empty_bucket()
        cids = set()
        for r in all_rows:
            if start_ts is not None and r["created_ts"] < start_ts:
                continue
            add_step_to_bucket(b, r)
            cids.add((r["surface"], r["conversation_id"]))
        fb = finalize_bucket(b)
        fb["key"] = wkey
        fb["label_zh"] = wlabel_zh
        fb["label_en"] = wlabel_en
        fb["conversations"] = len(cids)
        windows.append(fb)

    # 2. Filter rows to requested range
    start_ts, end_ts, range_label = resolve_range_bounds(range_name, since_str, until_str, now_utc, quota_windows=qw)
    rows = [
        r
        for r in all_rows
        if (start_ts is None or r["created_ts"] >= start_ts)
        and (end_ts is None or r["created_ts"] <= end_ts)
    ]

    summary_b = make_empty_bucket()
    by_model: Dict[str, Dict[str, Any]] = {}
    by_group: Dict[str, Dict[str, Any]] = {}
    by_day: Dict[str, Dict[str, Any]] = {}
    by_hour: Dict[str, Dict[str, Any]] = {}
    by_session: Dict[Tuple[str, str], Dict[str, Any]] = {}
    by_surface: Dict[str, Dict[str, Any]] = {}
    by_workspace: Dict[str, Dict[str, Any]] = {}
    tool_counts: Counter = Counter()
    recent_errors: List[Dict[str, Any]] = []
    recent_tps_calls: List[Dict[str, Any]] = []

    for r in rows:
        add_step_to_bucket(summary_b, r)

        sb = by_surface.setdefault(r["surface"], make_empty_bucket())
        add_step_to_bucket(sb, r)

        if r["model"]:
            mb = by_model.setdefault(
                r["model"],
                {
                    **make_empty_bucket(),
                    "model": r["model"],
                    "display_name": r["model_display"],
                    "quota_group": r["quota_group"],
                },
            )
            add_step_to_bucket(mb, r)

            gb = by_group.setdefault(
                r["quota_group"],
                {**make_empty_bucket(), "quota_group": r["quota_group"]},
            )
            add_step_to_bucket(gb, r)

        dt_loc = datetime.fromtimestamp(r["created_ts"], tz=timezone.utc).astimezone(tz)
        day_key = dt_loc.strftime("%Y-%m-%d")
        hour_key = dt_loc.strftime("%Y-%m-%d %H:00")
        db = by_day.setdefault(day_key, {**make_empty_bucket(), "date": day_key})
        add_step_to_bucket(db, r)
        hb = by_hour.setdefault(hour_key, {**make_empty_bucket(), "hour": hour_key})
        add_step_to_bucket(hb, r)

        skey = (r["surface"], r["conversation_id"])
        sess = by_session.get(skey)
        if sess is None:
            cm = convs.get(skey, {})
            sess = {
                **make_empty_bucket(),
                "surface": r["surface"],
                "conversation_id": r["conversation_id"],
                "title": cm.get("title") or cm.get("preview") or r["conversation_id"][:8],
                "workspace": cm.get("workspace") or "",
                "models": Counter(),
                "first_ts": r["created_ts"],
                "last_ts": r["created_ts"],
            }
            by_session[skey] = sess
        add_step_to_bucket(sess, r)
        if r["model"] and r["model"] != "<checkpoint>":
            sess["models"][r["model_display"]] += 1
        if r["created_ts"] < sess["first_ts"]:
            sess["first_ts"] = r["created_ts"]
        if r["created_ts"] > sess["last_ts"]:
            sess["last_ts"] = r["created_ts"]

        ws_key = convs.get(skey, {}).get("workspace") or "(unknown)"
        wb = by_workspace.setdefault(ws_key, {**make_empty_bucket(), "workspace": ws_key})
        add_step_to_bucket(wb, r)

        for tc in r["tool_calls"]:
            tool_counts[tc] += 1

        if r["step_type"] == "ERROR_MESSAGE":
            recent_errors.append(
                {
                    "created_at": dt_loc.strftime("%Y-%m-%d %H:%M:%S"),
                    "conversation_id": r["conversation_id"],
                    "error": r["error_text"],
                }
            )

        # Per-call TPS timeline entry
        if r["output_tokens"] > 0 and r["total_ms"] is not None and r["total_ms"] > 0:
            dec_ms = r["decode_ms"]
            tot_ms = r["total_ms"]
            ttft_ms = r["ttft_ms"]
            buffered = is_buffered_flush(r["output_tokens"], dec_ms)
            dec_tps = (
                round(r["output_tokens"] / (dec_ms / 1000.0), 1)
                if (dec_ms is not None and dec_ms > 0 and not buffered)
                else None
            )
            e2e_tps = round(r["output_tokens"] / (tot_ms / 1000.0), 1)
            recent_tps_calls.append(
                {
                    "time": dt_loc.strftime("%m-%d %H:%M:%S"),
                    "conversation_id": r["conversation_id"],
                    "step_index": r["step_index"],
                    "model": r["model"],
                    "model_display": r["model_display"] or r["model"],
                    "output_tokens": r["output_tokens"],
                    "thinking_tokens": r["thinking_tokens"],
                    "response_tokens": r["response_tokens"],
                    "ttft_s": round(ttft_ms / 1000.0, 2) if ttft_ms is not None else None,
                    "decode_s": round(dec_ms / 1000.0, 2) if dec_ms is not None else None,
                    "total_s": round(tot_ms / 1000.0, 2),
                    "decode_tps": dec_tps,
                    "e2e_tps": e2e_tps,
                    "buffered": buffered,
                }
            )

    summary = finalize_bucket(summary_b)
    summary["conversations"] = len(by_session)
    summary["active_days"] = len([d for d in by_day.values() if d["calls"] > 0 or d["turns"] > 0])

    models_list = [finalize_bucket(v) for v in by_model.values()]
    models_list.sort(key=lambda x: (x["total_tokens"], x["uncached_tokens"], x["calls"]), reverse=True)
    tot_all = summary["total_tokens"] or 1
    unc_all = summary["uncached_tokens"] or 1
    for m in models_list:
        m["share_total_pct"] = round(m["total_tokens"] / tot_all * 100.0, 1)
        m["share_uncached_pct"] = round(m["uncached_tokens"] / unc_all * 100.0, 1)

    groups_list = [finalize_bucket(v) for v in by_group.values()]
    groups_list.sort(key=lambda x: (x["total_tokens"], x["uncached_tokens"]), reverse=True)
    for g in groups_list:
        g["share_total_pct"] = round(g["total_tokens"] / tot_all * 100.0, 1)
        g["share_uncached_pct"] = round(g["uncached_tokens"] / unc_all * 100.0, 1)

    daily_list = [
        finalize_bucket(v)
        for _, v in sorted(by_day.items())
        if v["calls"] > 0 or (v["input_tokens"] + v["cache_read_tokens"] + v["output_tokens"]) > 0
    ]
    hourly_list = [
        finalize_bucket(v)
        for _, v in sorted(by_hour.items())
        if v["calls"] > 0 or (v["input_tokens"] + v["cache_read_tokens"] + v["output_tokens"]) > 0
    ]

    sessions_list: List[Dict[str, Any]] = []
    for v in by_session.values():
        fv = finalize_bucket(v)
        fv["top_models"] = [name for name, _ in v["models"].most_common(3)]
        fv.pop("models", None)
        fv["is_current"] = bool(current_cid and v["conversation_id"] == current_cid)
        fv["last_active"] = datetime.fromtimestamp(v["last_ts"], tz=timezone.utc).astimezone(tz).strftime("%Y-%m-%d %H:%M")
        fv["first_active"] = datetime.fromtimestamp(v["first_ts"], tz=timezone.utc).astimezone(tz).strftime("%Y-%m-%d %H:%M")
        sessions_list.append(fv)
    sessions_list.sort(key=lambda x: (x["total_tokens"], x["calls"], x["last_ts"]), reverse=True)

    total_tools = sum(tool_counts.values())
    tools_list = [
        {
            "name": name,
            "count": cnt,
            "share_pct": round(cnt / total_tools * 100.0, 1) if total_tools else 0.0,
        }
        for name, cnt in tool_counts.most_common(top_n)
    ]

    current_detail: Optional[Dict[str, Any]] = None
    if current_cid:
        crows = [r for r in all_rows if r["conversation_id"] == current_cid]
        if crows:
            cb = make_empty_bucket()
            cmodels: Dict[str, Dict[str, Any]] = {}
            ctools: Counter = Counter()
            for r in crows:
                add_step_to_bucket(cb, r)
                if r["model"]:
                    cmb = cmodels.setdefault(
                        r["model"],
                        {**make_empty_bucket(), "model": r["model"], "display_name": r["model_display"]},
                    )
                    add_step_to_bucket(cmb, r)
                for tc in r["tool_calls"]:
                    ctools[tc] += 1
            skey = (crows[0]["surface"], current_cid)
            cm = convs.get(skey, {})
            current_detail = finalize_bucket(cb)
            current_detail["conversation_id"] = current_cid
            current_detail["title"] = cm.get("title") or cm.get("preview") or current_cid[:8]
            current_detail["workspace"] = cm.get("workspace") or ""
            current_detail["models"] = sorted(
                [finalize_bucket(v) for v in cmodels.values()],
                key=lambda x: x["total_tokens"],
                reverse=True,
            )
            current_detail["top_tools"] = [{"name": k, "count": v} for k, v in ctools.most_common(8)]
            first_dt = datetime.fromtimestamp(crows[0]["created_ts"], tz=timezone.utc).astimezone(tz)
            last_dt = datetime.fromtimestamp(crows[-1]["created_ts"], tz=timezone.utc).astimezone(tz)
            current_detail["started_at"] = first_dt.strftime("%Y-%m-%d %H:%M")
            current_detail["last_active"] = last_dt.strftime("%Y-%m-%d %H:%M")

    surfaces_list = [
        {"surface": k, **finalize_bucket(v)}
        for k, v in sorted(
            by_surface.items(),
            key=lambda kv: kv[1]["input_tokens"] + kv[1]["cache_read_tokens"] + kv[1]["output_tokens"],
            reverse=True,
        )
    ]
    workspaces_list = [
        finalize_bucket(v)
        for v in sorted(
            by_workspace.values(),
            key=lambda x: x["input_tokens"] + x["cache_read_tokens"] + x["output_tokens"],
            reverse=True,
        )
    ]

    # Sort TPS leaderboard by weighted decode TPS descending
    tps_models = [m for m in models_list if m["timed_calls"] > 0]
    tps_models.sort(key=lambda x: (x["decode_tps"] or 0.0, x["e2e_tps"] or 0.0), reverse=True)

    return {
        "generated_at": now_local.strftime("%Y-%m-%d %H:%M:%S %Z"),
        "range": range_name,
        "range_label": range_label,
        "quota_status": quota_status,
        "windows": windows,
        "summary": summary,
        "quota_groups": groups_list,
        "models": models_list,
        "tps_models": tps_models,
        "recent_tps_calls": list(reversed(recent_tps_calls[-max(15, top_n) :])),
        "daily": daily_list,
        "hourly": hourly_list,
        "sessions": sessions_list[:top_n],
        "total_sessions_in_range": len(sessions_list),
        "tools": tools_list,
        "total_tool_calls": total_tools,
        "surfaces": surfaces_list,
        "workspaces": workspaces_list[:top_n],
        "current_session": current_detail,
        "recent_errors": recent_errors[-10:],
    }


# ---------------------------------------------------------------------------
# Formatters: Markdown, Terminal TUI, CSV
# ---------------------------------------------------------------------------


def fmt_num(n: int, exact: bool = False) -> str:
    if exact or abs(n) < 1000:
        return f"{n:,}"
    if abs(n) >= 1_000_000_000:
        return f"{n / 1_000_000_000:.2f}B"
    if abs(n) >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    return f"{n / 1_000:.1f}K"


def fmt_tps(val: Optional[float], unit: bool = True) -> str:
    if val is None:
        return "—"
    return f"{val:.1f} t/s" if unit else f"{val:.1f}"


def fmt_sec(val: Optional[float]) -> str:
    if val is None:
        return "—"
    return f"{val:.2f}s"


def make_bar(pct: float, width: int = 12) -> str:
    pct = max(0.0, min(100.0, pct))
    filled = int(round(pct / 100.0 * width))
    return "█" * filled + "░" * (width - filled)


def esc_md(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def render_markdown(report: Dict[str, Any], view: str, exact: bool = False, lang: str = "zh") -> str:
    zh = lang == "zh"
    lines: List[str] = []
    s = report["summary"]

    title = "Antigravity 使用情况与 TPS 监测" if zh else "Antigravity Usage & TPS Telemetry"
    lines.append(f"## {title}")
    lines.append(
        f"> {'统计范围' if zh else 'Range'}: **{report['range_label']}** · "
        f"{'生成时间' if zh else 'Generated'}: `{report['generated_at']}`"
    )
    qs = report.get("quota_status")
    if isinstance(qs, dict) and qs.get("buckets"):
        q_parts: List[str] = []
        for qb in qs["buckets"]:
            nm = qb["name_zh"] if zh else qb["name_en"]
            pct_s = f"{qb['remaining_pct']:.2f}%" if qb["remaining_pct"] is not None else "—"
            rst_s = f", {'剩' if zh else 'resets in'} {qb['reset_in']}" if qb.get("reset_in") else ""
            q_parts.append(f"{nm} **{pct_s}** (`{qb['start_local']}→{qb['reset_local']}`{rst_s})")
        tier = f" [{qs['plan_tier']}]" if qs.get("plan_tier") else ""
        lines.append(f"> {'官方额度快照' if zh else 'Quota Snapshot'}{tier}: " + " · ".join(q_parts))
    lines.append("")

    show_windows = view in ("overview", "all")
    show_groups = view in ("overview", "models", "groups", "all")
    show_models = view in ("overview", "models", "all")
    show_tps = view in ("overview", "tps", "all")
    show_tps_timeline = view in ("tps", "all")
    show_daily = view in ("overview", "daily", "all")
    show_hourly = view in ("hourly", "all") or (view == "overview" and report["range"] in ("win", "5h", "24h", "today"))
    show_sessions = view in ("overview", "sessions", "all")
    show_tools = view in ("overview", "tools", "all")
    show_current = view in ("current", "all") or (view == "overview" and report["current_session"] is not None)
    show_errors = view in ("errors", "all") or (view == "overview" and len(report["recent_errors"]) > 0)

    if show_windows:
        lines.append(
            "### 1. 额度周期与滚动时间窗口总览"
            if zh
            else "### 1. Quota & Rolling Windows Overview"
        )
        if zh:
            lines.append("| 时间窗口 | 会话 | 调用 | 新增输入 | 缓存读取 | 输出 | 非缓存合计 | 总计(含缓存) | 缓存命中 | API 折算 | 生成 TPS | 平均 TTFT |")
        else:
            lines.append("| Window | Sess | Calls | New In | Cache Read | Output | Uncached | Total | Cache Hit | ~Cost | Decode TPS | Avg TTFT |")
        lines.append("| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
        for w in report["windows"]:
            lbl = w["label_zh"] if zh else w["label_en"]
            lines.append(
                f"| **{lbl}** | {w['conversations']} | {w['calls']} | "
                f"{fmt_num(w['input_tokens'], exact)} | {fmt_num(w['cache_read_tokens'], exact)} | "
                f"{fmt_num(w['output_tokens'], exact)} | **{fmt_num(w['uncached_tokens'], exact)}** | "
                f"{fmt_num(w['total_tokens'], exact)} | {w['cache_hit_pct']:.1f}% | "
                f"~{common.fmt_usd(w['cost_usd'])} | {fmt_tps(w['decode_tps'])} | {fmt_sec(w['avg_ttft_s'])} |"
            )
        lines.append("")
        if zh:
            lines.append(
                f"> 说明：**当前5h/周窗口** 严格按 `/usage` 官方重置时间反推起止；**非缓存合计** = 新增输入 + 输出；"
                f"**API 折算** = 按公开 API 单价估算的等值美元；当前范围峰值上下文 = **{fmt_num(s['peak_context'], exact)}** tokens。"
            )
        else:
            lines.append(
                f"> Note: **Win 5h / Win 7d** align strictly to `/usage` reset cycles; **Uncached** = New Input + Output; "
                f"**~Cost** = API-equivalent USD estimate; peak single-step context = **{fmt_num(s['peak_context'], exact)}** tokens."
            )
        lines.append("")

    if show_groups and report["quota_groups"]:
        lines.append("### 2. 按模型额度分组统计" if zh else "### 2. Breakdown by Quota Group")
        if zh:
            lines.append("| 额度分组 | 调用 | 新增输入 | 缓存读取 | 输出 | 非缓存合计 | 总计(含缓存) | 缓存命中 | API 折算 | 生成 TPS | 占比 |")
        else:
            lines.append("| Quota Group | Calls | New In | Cache Read | Output | Uncached | Total | Cache Hit | ~Cost | Decode TPS | Share |")
        lines.append("| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |")
        for g in report["quota_groups"]:
            bar = make_bar(g["share_total_pct"], 10)
            lines.append(
                f"| **{esc_md(g['quota_group'])}** | {g['calls']} | {fmt_num(g['input_tokens'], exact)} | "
                f"{fmt_num(g['cache_read_tokens'], exact)} | {fmt_num(g['output_tokens'], exact)} | "
                f"**{fmt_num(g['uncached_tokens'], exact)}** | {fmt_num(g['total_tokens'], exact)} | "
                f"{g['cache_hit_pct']:.1f}% | ~{common.fmt_usd(g['cost_usd'])} | {fmt_tps(g['decode_tps'])} | `{bar}` {g['share_total_pct']:.1f}% |"
            )
        lines.append("")

    if show_models and report["models"]:
        lines.append("### 3. 按具体模型明细" if zh else "### 3. Breakdown by Model")
        if zh:
            lines.append("| 模型 | 分组 | 调用 | 新增输入 | 缓存读取 | 输出 | 非缓存合计 | 总计(含缓存) | 缓存命中 | API 折算 | 生成 TPS | P50 TTFT | 占比 |")
        else:
            lines.append("| Model | Group | Calls | New In | Cache Read | Output | Uncached | Total | Cache Hit | ~Cost | Decode TPS | P50 TTFT | Share |")
        lines.append("| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |")
        for m in report["models"]:
            bar = make_bar(m["share_total_pct"], 8)
            lines.append(
                f"| **{esc_md(m['display_name'])}** | {esc_md(m['quota_group'])} | {m['calls']} | "
                f"{fmt_num(m['input_tokens'], exact)} | {fmt_num(m['cache_read_tokens'], exact)} | "
                f"{fmt_num(m['output_tokens'], exact)} | **{fmt_num(m['uncached_tokens'], exact)}** | "
                f"{fmt_num(m['total_tokens'], exact)} | {m['cache_hit_pct']:.1f}% | "
                f"~{common.fmt_usd(m['cost_usd'])} | {fmt_tps(m['decode_tps'])} | {fmt_sec(m['p50_ttft_s'])} | `{bar}` {m['share_total_pct']:.1f}% |"
            )
        lines.append("")

    if show_tps and report["tps_models"]:
        heading = (
            "### TPS 与延迟监测（按模型）"
            if view == "tps"
            else ("### 4. TPS 与首字延迟 (TTFT) 监测" if zh else "### 4. TPS & Latency Telemetry")
        )
        lines.append(heading if zh else ("### TPS & Latency by Model" if view == "tps" else heading))
        if zh:
            lines.append("| 模型 | 采样次数 | 输出 (思考/正文) | 加权生成 TPS | P50 TPS | 峰值 TPS | 端到端 TPS | 平均 TTFT | P50 TTFT | P95 TTFT |")
        else:
            lines.append("| Model | Timed | Output (Think/Resp) | Decode TPS | P50 TPS | Peak TPS | E2E TPS | Avg TTFT | P50 TTFT | P95 TTFT |")
        lines.append("| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
        for m in report["tps_models"]:
            split_str = f"{fmt_num(m['thinking_tokens'], exact)} / {fmt_num(m['response_tokens'], exact)}"
            lines.append(
                f"| **{esc_md(m['display_name'])}** | {m['timed_calls']} | {split_str} | "
                f"**{fmt_tps(m['decode_tps'])}** | {fmt_tps(m['p50_decode_tps'])} | {fmt_tps(m['peak_decode_tps'])} | "
                f"{fmt_tps(m['e2e_tps'])} | {fmt_sec(m['avg_ttft_s'])} | {fmt_sec(m['p50_ttft_s'])} | {fmt_sec(m['p95_ttft_s'])} |"
            )
        lines.append("")
        if zh:
            lines.append(
                f"> 汇总：有效采样 **{s['timed_calls']}** 次 · 加权生成速率 **{fmt_tps(s['decode_tps'])}** · "
                f"端到端速率 **{fmt_tps(s['e2e_tps'])}** · 平均 TTFT **{fmt_sec(s['avg_ttft_s'])}**（P50 `{fmt_sec(s['p50_ttft_s'])}` / P95 `{fmt_sec(s['p95_ttft_s'])}`）· "
                f"累计推理耗时 `{s['total_gen_s']:.1f}s`。"
            )
        else:
            lines.append(
                f"> Summary: **{s['timed_calls']}** timed calls · Weighted Decode **{fmt_tps(s['decode_tps'])}** · "
                f"E2E **{fmt_tps(s['e2e_tps'])}** · Avg TTFT **{fmt_sec(s['avg_ttft_s'])}** (P50 `{fmt_sec(s['p50_ttft_s'])}` / P95 `{fmt_sec(s['p95_ttft_s'])}`) · "
                f"Total generation wall time `{s['total_gen_s']:.1f}s`."
            )
        lines.append("")

    if show_tps_timeline and report["recent_tps_calls"]:
        lines.append(
            f"### 最近 {len(report['recent_tps_calls'])} 次模型调用 TPS 明细"
            if zh
            else f"### Recent {len(report['recent_tps_calls'])} Model Calls TPS Timeline"
        )
        max_tps = max((c["decode_tps"] or c["e2e_tps"] or 1.0 for c in report["recent_tps_calls"]), default=1.0) or 1.0
        if zh:
            lines.append("| 时间 | 会话 | 模型 | 输出 (思考+正文) | TTFT | 生成耗时 | 生成 TPS | 端到端 TPS | 速率条 |")
        else:
            lines.append("| Time | Sess | Model | Output (Think+Resp) | TTFT | Decode | Decode TPS | E2E TPS | Speed |")
        lines.append("| :--- | :--- | :--- | ---: | ---: | ---: | ---: | ---: | :--- |")
        for c in report["recent_tps_calls"]:
            out_s = f"{c['output_tokens']:,} ({c['thinking_tokens']:,}+{c['response_tokens']:,})"
            dtps_s = "buffered" if c["buffered"] else f"**{fmt_tps(c['decode_tps'])}**"
            bar_val = (c["decode_tps"] or c["e2e_tps"] or 0.0) / max_tps * 100.0
            lines.append(
                f"| `{c['time']}` | `{c['conversation_id'][:8]}` | {esc_md(c['model_display'])} | {out_s} | "
                f"{fmt_sec(c['ttft_s'])} | {fmt_sec(c['decode_s'])} | {dtps_s} | {fmt_tps(c['e2e_tps'])} | `{make_bar(bar_val, 10)}` |"
            )
        lines.append("")

    if show_hourly and report["hourly"]:
        lines.append("### 小时活跃趋势" if zh else "### Hourly Activity")
        max_h = max((h["total_tokens"] for h in report["hourly"]), default=1) or 1
        if zh:
            lines.append("| 小时 (本地时间) | 轮次 | 调用 | 新增输入 | 缓存读取 | 输出 | 总计(含缓存) | 生成 TPS | 趋势 |")
        else:
            lines.append("| Hour (Local) | Turns | Calls | New In | Cache Read | Output | Total | Decode TPS | Trend |")
        lines.append("| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |")
        for h in report["hourly"][-24:]:
            bar = make_bar(h["total_tokens"] / max_h * 100.0, 12)
            lines.append(
                f"| `{h['hour']}` | {h['turns']} | {h['calls']} | {fmt_num(h['input_tokens'], exact)} | "
                f"{fmt_num(h['cache_read_tokens'], exact)} | {fmt_num(h['output_tokens'], exact)} | "
                f"{fmt_num(h['total_tokens'], exact)} | {fmt_tps(h['decode_tps'])} | `{bar}` |"
            )
        lines.append("")

    if show_daily and report["daily"]:
        lines.append("### 5. 每日使用趋势" if zh else "### 5. Daily Trend")
        max_d = max((d["total_tokens"] for d in report["daily"]), default=1) or 1
        if zh:
            lines.append("| 日期 | 轮次 | 调用 | 新增输入 | 缓存读取 | 输出 | 非缓存合计 | 总计(含缓存) | 生成 TPS | 趋势 |")
        else:
            lines.append("| Date | Turns | Calls | New In | Cache Read | Output | Uncached | Total | Decode TPS | Trend |")
        lines.append("| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |")
        for d in report["daily"][-30:]:
            bar = make_bar(d["total_tokens"] / max_d * 100.0, 12)
            lines.append(
                f"| `{d['date']}` | {d['turns']} | {d['calls']} | {fmt_num(d['input_tokens'], exact)} | "
                f"{fmt_num(d['cache_read_tokens'], exact)} | {fmt_num(d['output_tokens'], exact)} | "
                f"**{fmt_num(d['uncached_tokens'], exact)}** | {fmt_num(d['total_tokens'], exact)} | "
                f"{fmt_tps(d['decode_tps'])} | `{bar}` |"
            )
        lines.append("")

    if show_sessions and report["sessions"]:
        lines.append(
            f"### 6. 会话消耗排行（共 {report['total_sessions_in_range']} 个会话）"
            if zh
            else f"### 6. Top Sessions ({report['total_sessions_in_range']} total in range)"
        )
        if zh:
            lines.append("| 会话 | 主要模型 | 轮次 | 调用 | 非缓存合计 | 总计(含缓存) | 峰值上下文 | 生成 TPS | 工具 | 最近活跃 |")
        else:
            lines.append("| Session | Models | Turns | Calls | Uncached | Total | Peak Ctx | Decode TPS | Tools | Last Active |")
        lines.append("| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |")
        for sess in report["sessions"]:
            tag = " *(当前)*" if (sess["is_current"] and zh) else (" *(current)*" if sess["is_current"] else "")
            t = esc_md(sess["title"])
            if len(t) > 36:
                t = t[:35] + "…"
            mstr = esc_md(", ".join(sess["top_models"][:2]) or "—")
            lines.append(
                f"| {t}{tag} (`{sess['conversation_id'][:8]}`) | {mstr} | {sess['turns']} | {sess['calls']} | "
                f"**{fmt_num(sess['uncached_tokens'], exact)}** | {fmt_num(sess['total_tokens'], exact)} | "
                f"{fmt_num(sess['peak_context'], exact)} | {fmt_tps(sess['decode_tps'])} | {sess['tool_calls']} | `{sess['last_active']}` |"
            )
        lines.append("")

    if show_tools and report["tools"]:
        lines.append(
            f"### 7. 工具调用统计（共 {report['total_tool_calls']} 次）"
            if zh
            else f"### 7. Tool Calls ({report['total_tool_calls']} total)"
        )
        if zh:
            lines.append("| 工具 | 调用次数 | 占比 |")
        else:
            lines.append("| Tool | Calls | Share |")
        lines.append("| :--- | ---: | :--- |")
        for t in report["tools"]:
            bar = make_bar(t["share_pct"], 12)
            lines.append(f"| `{esc_md(t['name'])}` | {t['count']} | `{bar}` {t['share_pct']:.1f}% |")
        lines.append("")

    if show_current and report["current_session"]:
        cs = report["current_session"]
        lines.append("### 当前会话实时详情" if zh else "### Current Session Detail")
        lines.append(
            f"- **ID**: `{cs['conversation_id']}` · **{'标题' if zh else 'Title'}**: {cs['title']}"
            + (f" · **{'工作区' if zh else 'Workspace'}**: `{cs['workspace']}`" if cs["workspace"] else "")
        )
        lines.append(
            f"- **{'时段' if zh else 'Active'}**: `{cs['started_at']}` → `{cs['last_active']}` · "
            f"**{'轮次' if zh else 'Turns'}**: {cs['turns']} · **{'调用' if zh else 'Calls'}**: {cs['calls']} · "
            f"**{'工具' if zh else 'Tools'}**: {cs['tool_calls']} · **{'压缩' if zh else 'Compactions'}**: {cs['compactions']} · "
            f"**{'错误' if zh else 'Errors'}**: {cs['errors']}"
        )
        lines.append(
            f"- **Tokens**: {'新增输入' if zh else 'New In'} `{fmt_num(cs['input_tokens'], exact)}` · "
            f"{'缓存读取' if zh else 'Cache Read'} `{fmt_num(cs['cache_read_tokens'], exact)}` (`{cs['cache_hit_pct']:.1f}%`) · "
            f"{'输出' if zh else 'Output'} `{fmt_num(cs['output_tokens'], exact)}` "
            f"({'思考' if zh else 'think'} `{fmt_num(cs['thinking_tokens'], exact)}` / {'正文' if zh else 'resp'} `{fmt_num(cs['response_tokens'], exact)}`) · "
            f"{'非缓存合计' if zh else 'Uncached'} **`{fmt_num(cs['uncached_tokens'], exact)}`** · "
            f"{'总计' if zh else 'Total'} `{fmt_num(cs['total_tokens'], exact)}` · "
            f"{'峰值上下文' if zh else 'Peak Ctx'} `{fmt_num(cs['peak_context'], exact)}`"
        )
        lines.append(
            f"- **{'速度 / 延迟' if zh else 'Speed / Latency'}**: "
            f"{'生成 TPS' if zh else 'Decode TPS'} **`{fmt_tps(cs['decode_tps'])}`** "
            f"({'峰值' if zh else 'Peak'} `{fmt_tps(cs['peak_decode_tps'])}`) · "
            f"{'端到端 TPS' if zh else 'E2E TPS'} `{fmt_tps(cs['e2e_tps'])}` · "
            f"{'平均 TTFT' if zh else 'Avg TTFT'} `{fmt_sec(cs['avg_ttft_s'])}` "
            f"(P50 `{fmt_sec(cs['p50_ttft_s'])}`)"
        )
        if cs["models"]:
            m_parts = [
                f"{m['display_name']} ({m['calls']}次, {fmt_num(m['total_tokens'], exact)}, {fmt_tps(m['decode_tps'])})"
                if zh
                else f"{m['display_name']} ({m['calls']} calls, {fmt_num(m['total_tokens'], exact)}, {fmt_tps(m['decode_tps'])})"
                for m in cs["models"]
            ]
            lines.append(f"- **{'使用模型' if zh else 'Models'}**: " + " · ".join(m_parts))
        lines.append("")

    if show_errors and report["recent_errors"]:
        lines.append(
            f"### 异常与重试记录（本范围共 {s['errors']} 次错误，{s['compactions']} 次上下文压缩）"
            if zh
            else f"### Diagnostics ({s['errors']} errors, {s['compactions']} compactions in range)"
        )
        for e in report["recent_errors"][-5:]:
            lines.append(f"- `{e['created_at']}` (`{e['conversation_id'][:8]}`): {e['error']}")
        lines.append("")

    if not report["models"] and not report["sessions"]:
        lines.append("_该时间范围内暂无记录。_" if zh else "_No usage records found in this time range._")

    return "\n".join(lines).strip() + "\n"


def render_tui(report: Dict[str, Any], view: str, exact: bool = False, lang: str = "zh") -> str:
    """Clean ANSI terminal dashboard (zero dependencies)."""
    use_color = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None
    BOLD = "\033[1m" if use_color else ""
    DIM = "\033[2m" if use_color else ""
    CYAN = "\033[36m" if use_color else ""
    GREEN = "\033[32m" if use_color else ""
    YELLOW = "\033[33m" if use_color else ""
    MAGENTA = "\033[35m" if use_color else ""
    RESET = "\033[0m" if use_color else ""

    zh = lang == "zh"
    out: List[str] = []
    out.append(f"{BOLD}{CYAN}=== Antigravity Usage & TPS Monitor ({report['range_label']}) ==={RESET}")
    out.append(f"{DIM}Generated: {report['generated_at']}{RESET}")
    qs = report.get("quota_status")
    if isinstance(qs, dict) and qs.get("buckets"):
        q_parts: List[str] = []
        for qb in qs["buckets"]:
            nm = qb["name_en"]
            pct_s = f"{qb['remaining_pct']:.2f}%" if qb["remaining_pct"] is not None else "—"
            rst_s = f" ({qb['reset_in']})" if qb.get("reset_in") else ""
            q_parts.append(f"{nm} {GREEN}{pct_s}{RESET} [{qb['start_local']}->{qb['reset_local']}]{rst_s}")
        out.append(f"{DIM}Quota:{RESET} " + "  |  ".join(q_parts))
    out.append("")

    if view in ("overview", "all"):
        out.append(f"{BOLD}{'额度周期与滚动窗口 (Quota & Rolling Windows)' if zh else 'Quota & Rolling Windows'}{RESET}")
        out.append(f"{'Window':<18} {'Sess':>4} {'Calls':>5} {'NewIn':>8} {'CacheRd':>9} {'Output':>8} {'Total':>9} {'Hit%':>6} {'~Cost':>7} {'TPS':>7} {'TTFT':>6}")
        out.append("-" * 102)
        for w in report["windows"]:
            lbl = w["label_en"]
            out.append(
                f"{lbl:<18} {w['conversations']:>4} {w['calls']:>5} "
                f"{fmt_num(w['input_tokens'], exact):>8} {fmt_num(w['cache_read_tokens'], exact):>9} "
                f"{fmt_num(w['output_tokens'], exact):>8} {fmt_num(w['total_tokens'], exact):>9} "
                f"{w['cache_hit_pct']:>5.1f}% {YELLOW}{('~' + common.fmt_usd(w['cost_usd'])):>7}{RESET} "
                f"{MAGENTA}{fmt_tps(w['decode_tps'], unit=False):>7}{RESET} {fmt_sec(w['avg_ttft_s']):>6}"
            )
        out.append("")

    if view in ("overview", "models", "groups", "all") and report["quota_groups"]:
        out.append(f"{BOLD}{'按额度分组 (Quota Groups)' if zh else 'By Quota Group'}{RESET}")
        for g in report["quota_groups"]:
            bar = make_bar(g["share_total_pct"], 16)
            out.append(
                f"  {g['quota_group']:<20} {CYAN}{bar}{RESET} {g['share_total_pct']:>5.1f}%  "
                f"calls={g['calls']:<4} cost={YELLOW}~{common.fmt_usd(g['cost_usd']):<6}{RESET}  "
                f"total={fmt_num(g['total_tokens'], exact):>9}  hit={g['cache_hit_pct']:>4.1f}%  tps={fmt_tps(g['decode_tps'])}"
            )
        out.append("")

    if view in ("overview", "models", "all") and report["models"]:
        out.append(f"{BOLD}{'按模型明细 (Models)' if zh else 'By Model'}{RESET}")
        out.append(f"{'Model':<26} {'Calls':>5} {'NewIn':>8} {'CacheRd':>9} {'Output':>8} {'Total':>9} {'~Cost':>7} {'TPS':>7} {'TTFT':>6} {'Share':>6}")
        out.append("-" * 102)
        for m in report["models"]:
            out.append(
                f"{m['display_name'][:26]:<26} {m['calls']:>5} "
                f"{fmt_num(m['input_tokens'], exact):>8} {fmt_num(m['cache_read_tokens'], exact):>9} "
                f"{fmt_num(m['output_tokens'], exact):>8} {fmt_num(m['total_tokens'], exact):>9} "
                f"{YELLOW}{('~' + common.fmt_usd(m['cost_usd'])):>7}{RESET} {MAGENTA}{fmt_tps(m['decode_tps'], unit=False):>7}{RESET} "
                f"{fmt_sec(m['p50_ttft_s']):>6} {m['share_total_pct']:>5.1f}%"
            )
        out.append("")

    if view in ("overview", "tps", "all") and report["tps_models"]:
        out.append(f"{BOLD}{'TPS 与延迟监测 (TPS & Latency by Model)' if zh else 'TPS & Latency by Model'}{RESET}")
        out.append(f"{'Model':<26} {'N':>4} {'DecodeTPS':>10} {'P50':>7} {'Peak':>7} {'E2E':>7} {'AvgTTFT':>8} {'P50TTFT':>8} {'P95TTFT':>8}")
        out.append("-" * 96)
        for m in report["tps_models"]:
            out.append(
                f"{m['display_name'][:26]:<26} {m['timed_calls']:>4} "
                f"{MAGENTA}{fmt_tps(m['decode_tps'], unit=False):>10}{RESET} "
                f"{fmt_tps(m['p50_decode_tps'], unit=False):>7} {fmt_tps(m['peak_decode_tps'], unit=False):>7} "
                f"{fmt_tps(m['e2e_tps'], unit=False):>7} {fmt_sec(m['avg_ttft_s']):>8} "
                f"{fmt_sec(m['p50_ttft_s']):>8} {fmt_sec(m['p95_ttft_s']):>8}"
            )
        out.append("")

    if view in ("tps", "all") and report["recent_tps_calls"]:
        out.append(f"{BOLD}{'最近模型调用 TPS 实时明细 (Recent Calls)' if zh else 'Recent Calls TPS Timeline'}{RESET}")
        max_tps = max((c["decode_tps"] or c["e2e_tps"] or 1.0 for c in report["recent_tps_calls"]), default=1.0) or 1.0
        out.append(f"{'Time':<14} {'Sess':<8} {'Model':<22} {'Out':>6} {'TTFT':>6} {'Dec':>6} {'DecTPS':>8} {'E2E':>7}  {'Bar'}")
        out.append("-" * 98)
        for c in report["recent_tps_calls"]:
            dtps = "buf" if c["buffered"] else fmt_tps(c["decode_tps"], unit=False)
            bar = make_bar((c["decode_tps"] or c["e2e_tps"] or 0.0) / max_tps * 100.0, 12)
            out.append(
                f"{c['time']:<14} {c['conversation_id'][:8]:<8} {c['model_display'][:22]:<22} "
                f"{c['output_tokens']:>6} {fmt_sec(c['ttft_s']):>6} {fmt_sec(c['decode_s']):>6} "
                f"{MAGENTA}{dtps:>8}{RESET} {fmt_tps(c['e2e_tps'], unit=False):>7}  {CYAN}{bar}{RESET}"
            )
        out.append("")

    if view in ("hourly", "all") or (view == "overview" and report["range"] in ("win", "5h", "24h", "today")):
        if report["hourly"]:
            out.append(f"{BOLD}{'按小时活跃 (Hourly)' if zh else 'Hourly Activity'}{RESET}")
            max_h = max((h["total_tokens"] for h in report["hourly"]), default=1) or 1
            for h in report["hourly"][-24:]:
                bar = make_bar(h["total_tokens"] / max_h * 100.0, 18)
                out.append(
                    f"  {h['hour']}  {YELLOW}{bar}{RESET}  calls={h['calls']:<4} "
                    f"cost={YELLOW}~{common.fmt_usd(h['cost_usd']):<6}{RESET}  total={fmt_num(h['total_tokens'], exact):>9}  tps={fmt_tps(h['decode_tps'])}"
                )
            out.append("")

    if view in ("overview", "daily", "all") and report["daily"]:
        out.append(f"{BOLD}{'每日趋势 (Daily)' if zh else 'Daily Trend'}{RESET}")
        max_d = max((d["total_tokens"] for d in report["daily"]), default=1) or 1
        for d in report["daily"][-14:]:
            bar = make_bar(d["total_tokens"] / max_d * 100.0, 18)
            out.append(
                f"  {d['date']}  {YELLOW}{bar}{RESET}  calls={d['calls']:<4} "
                f"cost={YELLOW}~{common.fmt_usd(d['cost_usd']):<6}{RESET}  total={fmt_num(d['total_tokens'], exact):>9}  tps={fmt_tps(d['decode_tps'])}"
            )
        out.append("")

    if view in ("overview", "sessions", "all") and report["sessions"]:
        out.append(f"{BOLD}{'会话排行 (Top Sessions)' if zh else 'Top Sessions'}{RESET}")
        for sess in report["sessions"]:
            mark = "*" if sess["is_current"] else " "
            title = sess["title"][:32]
            out.append(
                f" {mark} [{sess['conversation_id'][:8]}] {title:<32}  "
                f"calls={sess['calls']:<4} cost={YELLOW}~{common.fmt_usd(sess['cost_usd']):<6}{RESET}  "
                f"total={fmt_num(sess['total_tokens'], exact):>9}  tps={fmt_tps(sess['decode_tps'])}"
            )
        out.append("")

    if view in ("overview", "tools", "all") and report["tools"]:
        out.append(f"{BOLD}{'工具调用 (Top Tools)' if zh else 'Top Tools'}{RESET}")
        for t in report["tools"]:
            bar = make_bar(t["share_pct"], 14)
            out.append(f"  {t['name']:<20} {bar} {t['count']:>5} ({t['share_pct']:>4.1f}%)")
        out.append("")

    if (view in ("current", "all") or (view == "overview" and report["current_session"])) and report["current_session"]:
        cs = report["current_session"]
        out.append(f"{BOLD}{'当前会话 (Current Session)' if zh else 'Current Session'}{RESET}")
        out.append(f"  ID: {cs['conversation_id']}  Title: {cs['title']}")
        out.append(
            f"  Active: {cs['started_at']} -> {cs['last_active']}  "
            f"turns={cs['turns']} calls={cs['calls']} tools={cs['tool_calls']} "
            f"compactions={cs['compactions']} errors={cs['errors']}"
        )
        out.append(
            f"  NewIn={fmt_num(cs['input_tokens'], exact)}  CacheRd={fmt_num(cs['cache_read_tokens'], exact)} "
            f"({cs['cache_hit_pct']:.1f}%)  Out={fmt_num(cs['output_tokens'], exact)}  "
            f"Uncached={GREEN}{fmt_num(cs['uncached_tokens'], exact)}{RESET}  Total={fmt_num(cs['total_tokens'], exact)}"
        )
        out.append(
            f"  DecodeTPS={MAGENTA}{fmt_tps(cs['decode_tps'])}{RESET} (Peak {fmt_tps(cs['peak_decode_tps'])})  "
            f"E2E={fmt_tps(cs['e2e_tps'])}  AvgTTFT={fmt_sec(cs['avg_ttft_s'])} (P50 {fmt_sec(cs['p50_ttft_s'])})"
        )
        out.append("")

    if (view in ("errors", "all") or (view == "overview" and report["recent_errors"])) and report["recent_errors"]:
        s = report["summary"]
        out.append(
            f"{BOLD}{'异常记录 (Errors)' if zh else 'Recent Errors'} "
            f"(errors={s['errors']}, compactions={s['compactions']}){RESET}"
        )
        for e in report["recent_errors"][-5:]:
            out.append(f"  {e['created_at']} [{e['conversation_id'][:8]}] {e['error'][:100]}")
        out.append("")

    return "\n".join(out).rstrip() + "\n"


def render_csv(all_rows: List[Dict[str, Any]], range_name: str, since_str: Optional[str], until_str: Optional[str]) -> str:
    now_utc = datetime.now(timezone.utc)
    start_ts, end_ts, _ = resolve_range_bounds(range_name, since_str, until_str, now_utc)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "surface",
            "conversation_id",
            "step_index",
            "step_type",
            "created_at",
            "model",
            "model_display",
            "quota_group",
            "input_tokens",
            "cache_read_tokens",
            "output_tokens",
            "thinking_tokens",
            "response_tokens",
            "uncached_tokens",
            "total_tokens",
            "cost_usd",
            "ttft_ms",
            "decode_ms",
            "total_ms",
            "decode_tps",
            "e2e_tps",
            "tool_calls",
            "error_text",
        ]
    )
    for r in all_rows:
        if start_ts is not None and r["created_ts"] < start_ts:
            continue
        if end_ts is not None and r["created_ts"] > end_ts:
            continue
        in_tok = r["input_tokens"]
        cache_tok = r["cache_read_tokens"]
        out_tok = r["output_tokens"]
        dec_ms = r["decode_ms"]
        tot_ms = r["total_ms"]
        dec_tps = (
            round(out_tok / (dec_ms / 1000.0), 2)
            if (out_tok > 0 and dec_ms and dec_ms > 0 and not is_buffered_flush(out_tok, dec_ms))
            else ""
        )
        e2e_tps = round(out_tok / (tot_ms / 1000.0), 2) if (out_tok > 0 and tot_ms and tot_ms > 0) else ""
        writer.writerow(
            [
                r["surface"],
                r["conversation_id"],
                r["step_index"],
                r["step_type"],
                r["created_at"],
                r["model"],
                r["model_display"],
                r["quota_group"],
                in_tok,
                cache_tok,
                out_tok,
                r["thinking_tokens"],
                r["response_tokens"],
                in_tok + out_tok,
                in_tok + cache_tok + out_tok,
                round(common.step_cost_usd(r["model"], in_tok, cache_tok, out_tok, r["created_ts"]), 6),
                r["ttft_ms"] if r["ttft_ms"] is not None else "",
                dec_ms if dec_ms is not None else "",
                tot_ms if tot_ms is not None else "",
                dec_tps,
                e2e_tps,
                ";".join(r["tool_calls"]),
                r["error_text"],
            ]
        )
    return buf.getvalue()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="usage_stats.py",
        description="Detailed Antigravity token, TPS/latency, quota-window, model, session, and tool analytics.",
    )
    p.add_argument(
        "--range",
        dest="time_range",
        choices=["win", "win7d", "5h", "24h", "today", "7d", "30d", "all"],
        default="all",
        help="Time window for detailed sections: win (current 5h quota window), win7d (current weekly quota window), 5h, today, 24h, 7d, 30d, all (default: all).",
    )
    p.add_argument("--since", help="Custom start date (YYYY-MM-DD or ISO-8601)")
    p.add_argument("--until", help="Custom end date (YYYY-MM-DD or ISO-8601)")
    p.add_argument(
        "--view",
        choices=["overview", "tps", "models", "groups", "daily", "hourly", "sessions", "tools", "current", "errors", "all"],
        default="overview",
        help="Report section(s) to render (default: overview)",
    )
    p.add_argument("--model", help="Filter by model ID, display name, or quota group substring")
    p.add_argument("--workspace", help="Filter by workspace path substring")
    p.add_argument("--surface", choices=["all", "cli", "app", "ide"], default="all", help="Filter by Antigravity surface")
    p.add_argument("--current-cid", default=os.environ.get("ANTIGRAVITY_CONVERSATION_ID", ""), help="Current conversation ID")
    p.add_argument("--top", type=int, default=10, help="Max sessions/tools rows (default: 10)")
    p.add_argument("--format", dest="fmt", choices=["auto", "md", "tui", "json", "csv"], default="auto", help="Output format")
    p.add_argument("--lang", choices=["zh", "en"], default="zh", help="Report language (default: zh)")
    p.add_argument("--exact", action="store_true", help="Print exact comma-separated integers instead of K/M abbreviations")
    p.add_argument("--watch", nargs="?", const=2.0, type=float, default=None, help="Live refresh dashboard every N seconds (default 2s, Ctrl+C to stop)")
    p.add_argument("--db", help="Override SQLite archive database path")
    p.add_argument("--app-dir", action="append", help="Override Antigravity app data directory (repeatable)")
    p.add_argument("--no-sync", action="store_true", help="Skip scanning transcripts and read archive only")
    p.add_argument("--sync-only", action="store_true", help="Only sync transcripts into the persistent archive")
    p.add_argument("--reset-archive", action="store_true", help="Rebuild archive from scratch from all local transcripts")
    return p


def _run_once(args: argparse.Namespace, db_path: Path, reset_first: bool = False) -> str:
    if reset_first and db_path.exists():
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(db_path) + suffix)
            if p.exists():
                p.unlink()

    conn = open_archive_db(db_path)
    try:
        sync_info: Optional[Dict[str, int]] = None
        if not args.no_sync:
            sync_info = sync_all(conn, extra_app_dirs=args.app_dir, force=reset_first)

        if args.sync_only:
            return json.dumps({"db": str(db_path), **(sync_info or {})}, ensure_ascii=False, indent=2) + "\n"

        all_rows, convs = query_steps(
            conn,
            surface=args.surface,
            model_filter=args.model,
            workspace_filter=args.workspace,
        )

        fmt = args.fmt
        if fmt == "auto":
            fmt = "tui" if sys.stdout.isatty() else "md"

        if fmt == "csv":
            return render_csv(all_rows, args.time_range, args.since, args.until)

        report = compute_report(
            all_rows=all_rows,
            convs=convs,
            range_name=args.time_range,
            since_str=args.since,
            until_str=args.until,
            current_cid=args.current_cid or None,
            top_n=max(1, args.top),
        )
        if sync_info is not None:
            report["archive"] = {"db_path": str(db_path), **sync_info}

        if fmt == "json":
            return json.dumps(report, ensure_ascii=False, indent=2) + "\n"
        if fmt == "tui":
            return render_tui(report, args.view, exact=args.exact, lang=args.lang)
        return render_markdown(report, args.view, exact=args.exact, lang=args.lang)
    finally:
        conn.close()


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    db_path = Path(os.path.expanduser(args.db)) if args.db else default_db_path()

    if args.watch is not None and not args.sync_only:
        interval = max(0.5, float(args.watch))
        first = True
        try:
            while True:
                rendered = _run_once(args, db_path, reset_first=(args.reset_archive and first))
                first = False
                if sys.stdout.isatty():
                    sys.stdout.write("\033[2J\033[H")
                sys.stdout.write(rendered)
                sys.stdout.write(f"\n[Live watch: refreshing every {interval:.1f}s — Ctrl+C to exit]\n")
                sys.stdout.flush()
                time.sleep(interval)
        except KeyboardInterrupt:
            return 0

    sys.stdout.write(_run_once(args, db_path, reset_first=args.reset_archive))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
