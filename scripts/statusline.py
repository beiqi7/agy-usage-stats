#!/usr/bin/env python3
"""Antigravity CLI zero-token two-line custom statusLine script for usage-stats.

Line 1: Live decode TPS / TTFT + Official Quota remaining % & reset countdown + plan tier
Line 2: Separate Input / Cache / Output tokens (5h & 7d) + per-model API-equivalent USD cost

Reads the live JSON session state piped to stdin by `agy` (official `statusLine`
contract), combines it with fast cached/incremental metrics from the local
`usage.db` SQLite archive, and snapshots official `quota` / `plan_tier` / `cost`
locally. Always exits 0 with < 50ms warm latency.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
DATA_DIR = Path.home() / ".gemini" / "config" / "plugin-data" / "usage-stats"
DB_PATH = (
    Path(os.path.expanduser(os.environ.get("USAGE_STATS_DB", "").strip()))
    if os.environ.get("USAGE_STATS_DB", "").strip()
    else (DATA_DIR / "usage.db")
)
CACHE_PATH = DATA_DIR / "statusline_cache.json"
QUOTA_SNAPSHOT_PATH = DATA_DIR / "quota_snapshot.json"

CACHE_TTL_SEC = 2.5
QUOTA_MIN_WRITE_SEC = 15.0

# Timestamps for scheduled introductory->standard pricing transitions (UTC)
DEC_1_2026_UTC = datetime(2026, 12, 1, 0, 0, 0, tzinfo=timezone.utc).timestamp()
JAN_1_2027_UTC = datetime(2027, 1, 1, 0, 0, 0, tzinfo=timezone.utc).timestamp()

# ANSI colors (supported by Antigravity CLI statusLine)
RESET = "\033[0m"
DIM = "\033[2m"
CYAN = "\033[36m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
RED = "\033[31m"
MAGENTA = "\033[35m"
BLUE = "\033[34m"


def get_model_rates_usd_per_m(model_id: str, created_ts: float = 0.0, prompt_tokens: int = 0) -> Tuple[float, float, float]:
    """Return (input_per_1m, cache_read_per_1m, output_per_1m) in USD.

    Rates reflect published 2026 Developer API pricing (including thinking tokens in output):
      - Gemini 4 Neon:        $3.00 / $0.15 / $15.00  (95% cache read discount)
      - Gemini 4 Carbon:      $2.00 / $0.10 / $10.00  (intro through 2026-11-30; $4/$0.20/$20 from 2026-12-01)
      - Gemini 4 Argon:       $2.00 / $0.10 / $10.00  (intro; $4/$0.20/$20 standard)
      - Gemini 4 Hydrogen:    $1.50 / $0.075 / $7.50
      - Gemini 3.8/3.6 Flash: $0.75 / $0.075 / $3.75  (intro through 2026-12-31; $1.50/$0.15/$7.50 from 2027-01-01)
      - Gemini 3.5 Flash-Lite:$0.30 / $0.03 / $2.50
      - Gemini 3.1 Pro:       $2.00 / $0.20 / $12.00  (>200K context: $4.00 / $0.40 / $18.00)
      - Claude Opus 5.5:      $4.00 / $0.20 / $20.00
      - Claude Sonnet 5.5:    $2.00 / $0.10 / $10.00
      - GPT-OSS 120B:         $0.15 / $0.075 / $0.60
    """
    low = (model_id or "").lower()
    ts = created_ts if created_ts > 0 else time.time()

    if "neon" in low:
        return (3.00, 0.15, 15.00)
    if "carbon" in low or low == "gemini-pro-orchestrator":
        if ts >= DEC_1_2026_UTC:
            return (4.00, 0.20, 20.00)
        return (2.00, 0.10, 10.00)
    if "argon" in low:
        if ts >= DEC_1_2026_UTC:
            return (4.00, 0.20, 20.00)
        return (2.00, 0.10, 10.00)
    if "hydrogen" in low:
        return (1.50, 0.075, 7.50)
    if "flash-lite" in low:
        return (0.30, 0.03, 2.50)
    if "flash" in low or "checkpoint" in low:
        if ts >= JAN_1_2027_UTC:
            return (1.50, 0.15, 7.50)
        return (0.75, 0.075, 3.75)
    if "claude-opus" in low or "opus" in low:
        return (4.00, 0.20, 20.00)
    if "claude-sonnet" in low or "sonnet" in low:
        return (2.00, 0.10, 10.00)
    if "gpt-oss" in low:
        return (0.15, 0.075, 0.60)
    if "gemini" in low or "orchestrator" in low:
        if prompt_tokens > 200_000:
            return (4.00, 0.40, 18.00)
        return (2.00, 0.20, 12.00)
    return (2.00, 0.20, 12.00)


def step_cost_usd(model_id: str, in_tok: int, cr_tok: int, out_tok: int, created_ts: float = 0.0) -> float:
    pin, pcr, pout = get_model_rates_usd_per_m(model_id, created_ts, in_tok + cr_tok)
    return (in_tok * pin + cr_tok * pcr + out_tok * pout) / 1_000_000.0


def fmt_num(n: Optional[float]) -> str:
    if n is None:
        return "0"
    v = float(n)
    av = abs(v)
    if av >= 1_000_000_000:
        return f"{v / 1_000_000_000:.2f}B"
    if av >= 1_000_000:
        return f"{v / 1_000_000:.2f}M" if av < 10_000_000 else f"{v / 1_000_000:.1f}M"
    if av >= 1_000:
        return f"{v / 1_000:.1f}K" if av < 100_000 else f"{v / 1_000:.0f}K"
    return str(int(round(v)))


def fmt_usd(val: float) -> str:
    if val >= 100.0:
        return f"${val:.0f}"
    if val >= 10.0:
        return f"${val:.1f}"
    return f"${val:.2f}"


def fmt_duration(sec: Optional[float]) -> str:
    if sec is None or sec <= 0:
        return ""
    s = int(sec)
    days, rem = divmod(s, 86400)
    hours, rem = divmod(rem, 3600)
    mins, _ = divmod(rem, 60)
    if days > 0:
        return f"{days}d{hours:02d}h"
    if hours > 0:
        return f"{hours}h{mins:02d}m"
    if mins > 0:
        return f"{mins}m"
    return f"{s}s"


def is_buffered_flush(output_tokens: int, decode_ms: Optional[float]) -> bool:
    if not output_tokens or decode_ms is None or decode_ms <= 0:
        return True
    tps = output_tokens / (decode_ms / 1000.0)
    return decode_ms < 500.0 and tps > 800.0


def atomic_write_json(path: Path, data: Dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".tmp.{os.getpid()}")
        tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        pass


def load_json_safe(path: Path) -> Optional[Dict[str, Any]]:
    try:
        if not path.is_file():
            return None
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def compute_conv_sig(transcript_raw: str, cid: str) -> str:
    parts: List[str] = []
    if transcript_raw:
        tpath = Path(os.path.expanduser(transcript_raw))
        candidates = [tpath]
        for parent in tpath.parents:
            if (parent / "conversations").is_dir() and cid:
                cdb = parent / "conversations" / f"{cid}.db"
                candidates.append(cdb)
                candidates.append(Path(str(cdb) + "-wal"))
                break
        for p in candidates:
            try:
                st = p.stat()
                parts.append(f"{st.st_size}:{st.st_mtime_ns}")
            except OSError:
                parts.append("0:0")
    try:
        st_db = DB_PATH.stat()
        parts.append(f"db:{st_db.st_size}:{st_db.st_mtime_ns}")
    except OSError:
        parts.append("db:0:0")
    return "|".join(parts)


def sync_current_conversation(transcript_raw: str, cid: str, workspace: str) -> None:
    if not transcript_raw or not cid:
        return
    tpath = Path(os.path.expanduser(transcript_raw))
    if not tpath.is_file():
        return
    try:
        if str(SCRIPT_DIR) not in sys.path:
            sys.path.insert(0, str(SCRIPT_DIR))
        import usage_stats  # noqa: E402

        surface = usage_stats.infer_surface_from_path(tpath)
        surface_root = usage_stats.find_surface_root_from_transcript(tpath)
        conv_meta: Dict[str, Any] = {"workspace": workspace}
        conn = usage_stats.open_archive_db(DB_PATH)
        try:
            usage_stats.sync_transcript_file(
                conn,
                tpath,
                surface,
                cid,
                conv_meta,
                force=False,
                surface_root=surface_root,
            )
        finally:
            conn.close()
    except Exception:
        pass


def query_db_metrics(now_ts: float, cid: str) -> Dict[str, Any]:
    """Fast indexed read-only query of 5h/7d separate token totals, API USD cost, and TPS/TTFT."""
    metrics: Dict[str, Any] = {
        "calls_5h": 0,
        "in_5h": 0,
        "cache_5h": 0,
        "out_5h": 0,
        "hit_5h": 0.0,
        "cost_5h": 0.0,
        "tps_5h": None,
        "ttft_5h": None,
        "in_7d": 0,
        "cache_7d": 0,
        "out_7d": 0,
        "cost_7d": 0.0,
        "last_tps": None,
        "last_ttft": None,
    }
    if not DB_PATH.is_file():
        return metrics

    cut_5h = now_ts - 5 * 3600
    cut_7d = now_ts - 7 * 86400

    try:
        uri = f"file:{urllib.parse.quote(str(DB_PATH))}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=0.35)
        try:
            rows7 = conn.execute(
                """
                SELECT created_ts, conversation_id, model,
                       input_tokens, cache_read_tokens, output_tokens,
                       ttft_ms, decode_ms
                FROM usage_steps
                WHERE created_ts >= ?
                  AND (input_tokens > 0 OR output_tokens > 0 OR cache_read_tokens > 0)
                ORDER BY created_ts DESC
                """,
                (cut_7d,),
            ).fetchall()

            in5 = cr5 = out5 = calls5 = 0
            in7 = cr7 = out7 = 0
            cost5 = cost7 = 0.0
            dec_out_sum = 0
            dec_ms_sum = 0.0
            ttft_vals: List[float] = []
            last_tps_any: Optional[float] = None
            last_ttft_any: Optional[float] = None
            last_tps_cur: Optional[float] = None
            last_ttft_cur: Optional[float] = None

            for r_ts, r_cid, r_model, r_in, r_cr, r_out, r_ttft, r_dec in rows7:
                r_ts_f = float(r_ts or 0.0)
                r_in = int(r_in or 0)
                r_cr = int(r_cr or 0)
                r_out = int(r_out or 0)
                c_usd = step_cost_usd(str(r_model or ""), r_in, r_cr, r_out, r_ts_f)

                in7 += r_in
                cr7 += r_cr
                out7 += r_out
                cost7 += c_usd

                if r_ts_f >= cut_5h:
                    calls5 += 1
                    in5 += r_in
                    cr5 += r_cr
                    out5 += r_out
                    cost5 += c_usd

                    if r_ttft is not None and r_ttft >= 0:
                        ttft_vals.append(float(r_ttft))
                        if last_ttft_any is None:
                            last_ttft_any = float(r_ttft) / 1000.0
                        if cid and r_cid == cid and last_ttft_cur is None:
                            last_ttft_cur = float(r_ttft) / 1000.0

                    if r_out > 0 and r_dec is not None and not is_buffered_flush(r_out, float(r_dec)):
                        dec_out_sum += r_out
                        dec_ms_sum += float(r_dec)
                        call_tps = r_out / (float(r_dec) / 1000.0)
                        if last_tps_any is None:
                            last_tps_any = call_tps
                        if cid and r_cid == cid and last_tps_cur is None:
                            last_tps_cur = call_tps

            metrics["calls_5h"] = calls5
            metrics["in_5h"] = in5
            metrics["cache_5h"] = cr5
            metrics["out_5h"] = out5
            metrics["cost_5h"] = round(cost5, 4)
            denom5 = in5 + cr5
            metrics["hit_5h"] = round((cr5 / denom5) * 100.0, 1) if denom5 > 0 else 0.0
            if dec_ms_sum > 0 and dec_out_sum > 0:
                metrics["tps_5h"] = round(dec_out_sum / (dec_ms_sum / 1000.0), 1)
            if ttft_vals:
                metrics["ttft_5h"] = round((sum(ttft_vals) / len(ttft_vals)) / 1000.0, 2)

            metrics["in_7d"] = in7
            metrics["cache_7d"] = cr7
            metrics["out_7d"] = out7
            metrics["cost_7d"] = round(cost7, 4)

            last_tps = last_tps_cur if last_tps_cur is not None else last_tps_any
            last_ttft = last_ttft_cur if last_ttft_cur is not None else last_ttft_any
            metrics["last_tps"] = round(last_tps, 1) if last_tps is not None else None
            metrics["last_ttft"] = round(last_ttft, 2) if last_ttft is not None else None
        finally:
            conn.close()
    except Exception:
        pass

    return metrics


def maybe_snapshot_quota(payload: Dict[str, Any], now_ts: float) -> None:
    """Persist live official quota / plan_tier / cost snapshots locally when updated."""
    quota = payload.get("quota")
    plan_tier = payload.get("plan_tier")
    cost = payload.get("cost")
    if not quota and not plan_tier and not cost:
        return

    prev = load_json_safe(QUOTA_SNAPSHOT_PATH) or {}
    prev_ts = float(prev.get("updated_ts") or 0.0)
    prev_quota = prev.get("quota")
    prev_cost = prev.get("cost")
    prev_tier = prev.get("plan_tier")

    # Normalize quota for change detection (ignore ticking reset_time on 100%-unused buckets)
    def quota_sig(q: Any) -> Any:
        if not isinstance(q, dict):
            return q
        out = {}
        for k, v in sorted(q.items()):
            if isinstance(v, dict):
                frac = v.get("remaining_fraction")
                rst = v.get("reset_time") if (frac is not None and float(frac) < 1.0) else None
                out[k] = (frac, v.get("remaining_amount"), rst, v.get("disabled"))
            else:
                out[k] = v
        return out

    changed = (
        quota_sig(quota) != quota_sig(prev_quota)
        or plan_tier != prev_tier
        or (isinstance(cost, dict) and isinstance(prev_cost, dict) and cost.get("total_usd") != prev_cost.get("total_usd"))
        or (bool(cost) != bool(prev_cost))
    )
    if not changed and (now_ts - prev_ts) < QUOTA_MIN_WRITE_SEC:
        return

    now_iso = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    history = prev.get("history") if isinstance(prev.get("history"), list) else []
    if changed and quota:
        history.append(
            {
                "ts": round(now_ts, 1),
                "at": now_iso,
                "quota": quota,
                "cost": cost,
                "conversation_id": payload.get("conversation_id") or "",
            }
        )
        history = history[-100:]

    snap = {
        "updated_at": now_iso,
        "updated_ts": round(now_ts, 1),
        "plan_tier": plan_tier,
        "model": payload.get("model"),
        "quota": quota,
        "cost": cost,
        "history": history,
    }
    atomic_write_json(QUOTA_SNAPSHOT_PATH, snap)


def get_cached_metrics(payload: Dict[str, Any], now_ts: float) -> Dict[str, Any]:
    cid = str(payload.get("conversation_id") or payload.get("session_id") or "")
    transcript_raw = str(payload.get("transcript_path") or "")
    ws_obj = payload.get("workspace")
    workspace = (
        str(ws_obj.get("current_dir") or payload.get("cwd") or "")
        if isinstance(ws_obj, dict)
        else str(payload.get("cwd") or "")
    )

    sig = compute_conv_sig(transcript_raw, cid)
    cached = load_json_safe(CACHE_PATH)
    if cached and isinstance(cached.get("metrics"), dict) and "cost_5h" in cached["metrics"]:
        age = now_ts - float(cached.get("ts") or 0.0)
        if age < CACHE_TTL_SEC and cached.get("sig") == sig and cached.get("cid") == cid:
            return cached["metrics"]

    prev_sig = str(cached.get("sig") or "") if cached else ""
    if transcript_raw and cid and sig != prev_sig:
        sync_current_conversation(transcript_raw, cid, workspace)
        sig = compute_conv_sig(transcript_raw, cid)

    metrics = query_db_metrics(now_ts, cid)
    atomic_write_json(CACHE_PATH, {"ts": now_ts, "sig": sig, "cid": cid, "metrics": metrics})
    return metrics


def _bucket_sort_key(bucket_id: str) -> Tuple[int, int, str]:
    low = bucket_id.lower()
    grp_rank = 0 if "gemini" in low else (1 if ("3p" in low or "claude" in low or "gpt" in low) else 2)
    win_rank = 0 if ("5h" in low or "hour" in low or "short" in low) else (1 if ("week" in low or "7d" in low) else 2)
    return (grp_rank, win_rank, low)


def _short_bucket_label(bucket_id: str, multi_group: bool) -> str:
    low = bucket_id.lower()
    prefix = ""
    if multi_group:
        if "gemini" in low:
            prefix = "G-"
        elif "3p" in low or "claude" in low or "gpt" in low:
            prefix = "3P-"
    if "5h" in low or "five" in low or "hour" in low:
        return f"{prefix}5h"
    if "week" in low or "7d" in low:
        return f"{prefix}7d"
    if "day" in low or "24h" in low:
        return f"{prefix}24h"
    return bucket_id[:10]


def format_quota_segment(quota: Any, model_id: str, wide: bool, narrow: bool) -> str:
    if not isinstance(quota, dict) or not quota:
        return ""

    active_items: List[Tuple[str, Dict[str, Any]]] = []
    for k, v in quota.items():
        if not isinstance(v, dict) or v.get("disabled"):
            continue
        if v.get("remaining_fraction") is None and v.get("remaining_amount") is None:
            continue
        active_items.append((str(k), v))
    if not active_items:
        return ""

    # Match the active model's quota group when multiple groups exist
    mlow = (model_id or "").lower()
    if len(active_items) > 2:
        if "claude" in mlow or "gpt" in mlow:
            matched = [it for it in active_items if any(t in it[0].lower() for t in ("3p", "claude", "gpt"))]
        elif "gemini" in mlow or "orchestrator" in mlow:
            matched = [it for it in active_items if "gemini" in it[0].lower()]
        else:
            matched = []
        if matched:
            active_items = matched

    active_items.sort(key=lambda it: _bucket_sort_key(it[0]))
    groups_seen = {
        ("gemini" if "gemini" in k.lower() else ("3p" if any(t in k.lower() for t in ("3p", "claude", "gpt")) else "other"))
        for k, _ in active_items
    }
    multi_group = len(groups_seen) > 1

    parts: List[str] = []
    for idx, (k, v) in enumerate(active_items[:2]):
        lbl = _short_bucket_label(k, multi_group)
        frac = v.get("remaining_fraction")
        if frac is not None:
            pct = max(0.0, min(100.0, float(frac) * 100.0))
            col = GREEN if pct >= 50.0 else (YELLOW if pct >= 20.0 else RED)
            pct_str = f"{pct:.2f}%" if (98.0 <= pct < 100.0 and not narrow) else f"{pct:.1f}%"
            item = f"{DIM}{lbl}{RESET} {col}{pct_str}{RESET}"
        else:
            amt = v.get("remaining_amount")
            item = f"{DIM}{lbl}{RESET} {GREEN}{amt}{RESET}"

        if not narrow and (wide or idx == 0):
            rst = fmt_duration(v.get("reset_in_seconds"))
            if rst:
                item += f" {DIM}({rst}){RESET}"
        parts.append(item)

    prefix = f"{DIM}Quota{RESET} " if not narrow else f"{DIM}Q{RESET} "
    return prefix + f" {DIM}·{RESET} ".join(parts)


def shorten_tier(tier: Any) -> str:
    if not tier:
        return ""
    s = str(tier).strip()
    low = s.lower()
    if "starter" in low:
        return "Starter"
    if "ultra" in low:
        return "Ultra"
    if "pro" in low:
        return "Pro"
    if "enterprise" in low:
        return "Enterprise"
    if "free" in low:
        return "Free"
    return s[:16]


def color_tps(tps: float) -> str:
    col = GREEN if tps >= 120.0 else (YELLOW if tps >= 60.0 else RED)
    return f"{col}{tps:.1f}{RESET}"


def render_lines(payload: Dict[str, Any], m: Dict[str, Any]) -> str:
    width = int(payload.get("terminal_width") or 110)
    wide = width >= 102
    narrow = width < 80

    model_obj = payload.get("model") if isinstance(payload.get("model"), dict) else {}
    model_id = str(model_obj.get("id") or model_obj.get("display_name") or "")

    sep = f" {DIM}│{RESET} "

    # ---------------- Line 1: TPS / TTFT + Official Quota + Tier ----------------
    line1: List[str] = []

    tps_5h = m.get("tps_5h")
    last_tps = m.get("last_tps")
    last_ttft = m.get("last_ttft")
    ttft_5h = m.get("ttft_5h")
    if tps_5h is not None or last_tps is not None:
        primary_tps = last_tps if last_tps is not None else tps_5h
        tps_part = f"{MAGENTA}⚡{RESET} {color_tps(float(primary_tps))} {DIM}t/s{RESET}"
        if wide and last_tps is not None and tps_5h is not None:
            tps_part += f" {DIM}(5h {tps_5h:.1f}"
            if last_ttft is not None:
                tps_part += f" · TTFT {last_ttft:.1f}s"
            tps_part += f"){RESET}"
        elif not narrow and (last_ttft is not None or ttft_5h is not None):
            t_show = last_ttft if last_ttft is not None else ttft_5h
            tps_part += f" {DIM}(TTFT {t_show:.1f}s){RESET}"
        line1.append(tps_part)

    q_seg = format_quota_segment(payload.get("quota"), model_id, wide=wide, narrow=narrow)
    if q_seg:
        line1.append(q_seg)

    tier_short = shorten_tier(payload.get("plan_tier"))
    if tier_short and not narrow:
        line1.append(f"{BLUE}[{tier_short}]{RESET}")

    # ---------------- Line 2: Separate In / Cache / Out Tokens + API USD Cost ----------------
    line2: List[str] = []

    in5 = int(m.get("in_5h") or 0)
    cr5 = int(m.get("cache_5h") or 0)
    out5 = int(m.get("out_5h") or 0)
    hit5 = float(m.get("hit_5h") or 0.0)
    cost5 = float(m.get("cost_5h") or 0.0)

    in7 = int(m.get("in_7d") or 0)
    cr7 = int(m.get("cache_7d") or 0)
    out7 = int(m.get("out_7d") or 0)
    cost7 = float(m.get("cost_7d") or 0.0)

    if wide:
        seg5 = (
            f"{DIM}Tok 5h{RESET} "
            f"{DIM}In{RESET} {CYAN}{fmt_num(in5)}{RESET} "
            f"{DIM}· Cache{RESET} {DIM}{fmt_num(cr5)}({hit5:.0f}%){RESET} "
            f"{DIM}· Out{RESET} {GREEN}{fmt_num(out5)}{RESET} "
            f"{YELLOW}~{fmt_usd(cost5)}{RESET}"
        )
        line2.append(seg5)
        if in7 != in5 or out7 != out5 or cr7 != cr5:
            seg7 = (
                f"{DIM}7d{RESET} "
                f"{DIM}In{RESET} {CYAN}{fmt_num(in7)}{RESET} "
                f"{DIM}· Out{RESET} {GREEN}{fmt_num(out7)}{RESET} "
                f"{YELLOW}~{fmt_usd(cost7)}{RESET}"
            )
            line2.append(seg7)
    elif not narrow:
        seg5 = (
            f"{DIM}5h{RESET} "
            f"{DIM}In{RESET} {CYAN}{fmt_num(in5)}{RESET} "
            f"{DIM}· Cr{RESET} {DIM}{fmt_num(cr5)}{RESET} "
            f"{DIM}· Out{RESET} {GREEN}{fmt_num(out5)}{RESET} "
            f"{YELLOW}~{fmt_usd(cost5)}{RESET}"
        )
        line2.append(seg5)
        if in7 != in5 or out7 != out5:
            seg7 = (
                f"{DIM}7d{RESET} "
                f"{DIM}In{RESET} {CYAN}{fmt_num(in7)}{RESET} "
                f"{DIM}· Out{RESET} {GREEN}{fmt_num(out7)}{RESET} "
                f"{YELLOW}~{fmt_usd(cost7)}{RESET}"
            )
            line2.append(seg7)
    else:
        seg5 = (
            f"{DIM}5h{RESET} {CYAN}In {fmt_num(in5)}{RESET} "
            f"{GREEN}Out {fmt_num(out5)}{RESET} {YELLOW}~{fmt_usd(cost5)}{RESET}"
        )
        line2.append(seg5)
        if in7 != in5 or out7 != out5:
            line2.append(f"{DIM}7d{RESET} {YELLOW}~{fmt_usd(cost7)}{RESET}")

    out_lines: List[str] = []
    if line1:
        out_lines.append(sep.join(line1))
    if line2:
        out_lines.append(sep.join(line2))
    return "\n".join(out_lines) if out_lines else f"{DIM}usage-stats ready{RESET}"


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
    except Exception:
        payload = {}

    try:
        now_ts = time.time()
        maybe_snapshot_quota(payload, now_ts)
        metrics = get_cached_metrics(payload, now_ts)
        text = render_lines(payload, metrics)
        sys.stdout.write(text + "\n")
    except Exception:
        sys.stdout.write(f"{DIM}usage-stats{RESET}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
