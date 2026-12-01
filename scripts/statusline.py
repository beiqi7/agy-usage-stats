#!/usr/bin/env python3
"""Antigravity CLI zero-token two-line custom statusLine script for usage-stats.

Line 1: Live decode TPS / TTFT + Official Quota remaining % & reset countdown + plan tier
Line 2: Configurable 1-2 time windows (quota-aligned `win` / `win7d`, or `5h`, `today`,
        `24h`, `7d`, `30d`, `all`) with separate Input / Cache / Output tokens & API USD cost

Window selection precedence:
  1. CLI flags: `--windows win,24h` (or `-w win,30d`)
  2. Environment variable: `USAGE_STATS_WINDOWS=win,24h`
  3. Persistent config: `~/.gemini/config/plugin-data/usage-stats/config.json`
     (modifiable at 0 tokens inside chat via `/usage-stats bar win 24h`)
  4. Default: `["win", "win7d"]` (aligned to official 5h & weekly quota reset cycles)

Always exits 0 with < 50ms warm latency.
"""

from __future__ import annotations

import argparse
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
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import common  # noqa: E402

DB_PATH = common.default_db_path()
CACHE_PATH = common.CACHE_PATH
QUOTA_SNAPSHOT_PATH = common.QUOTA_SNAPSHOT_PATH
CONFIG_PATH = common.CONFIG_PATH

CACHE_TTL_SEC = 2.5
QUOTA_MIN_WRITE_SEC = 15.0

# ANSI colors (supported by Antigravity CLI statusLine)
RESET = "\033[0m"
DIM = "\033[2m"
CYAN = "\033[36m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
RED = "\033[31m"
MAGENTA = "\033[35m"
BLUE = "\033[34m"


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


def is_buffered_flush(output_tokens: int, decode_ms: Optional[float]) -> bool:
    if not output_tokens or decode_ms is None or decode_ms <= 0:
        return True
    tps = output_tokens / (decode_ms / 1000.0)
    return decode_ms < 500.0 and tps > 800.0


def _atomic_write_compact_json(path: Path, data: Dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".tmp.{os.getpid()}")
        tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        pass


def resolve_effective_settings(cli_args: Optional[argparse.Namespace] = None) -> Dict[str, Any]:
    cfg = common.load_config(CONFIG_PATH)

    env_wins = os.environ.get("USAGE_STATS_WINDOWS", "").strip()
    if env_wins:
        parsed = common.parse_windows_spec(env_wins)
        if parsed:
            cfg["statusline_windows"] = parsed

    if cli_args is not None:
        if getattr(cli_args, "windows", None):
            parsed = common.parse_windows_spec(str(cli_args.windows))
            if parsed:
                cfg["statusline_windows"] = parsed
        if getattr(cli_args, "show_cost", None) is not None:
            cfg["show_cost"] = bool(cli_args.show_cost)
        if getattr(cli_args, "show_cache", None) is not None:
            cfg["show_cache"] = bool(cli_args.show_cache)

    return cfg


def compute_conv_sig(
    transcript_raw: str,
    cid: str,
    windows: List[str],
    win_bounds: List[Tuple[str, Optional[float], bool]],
    show_cost: bool,
    show_cache: bool,
) -> str:
    parts: List[str] = [
        "w:" + ",".join(windows),
        f"c:{int(show_cost)}{int(show_cache)}",
    ]
    for k, st, aligned in win_bounds:
        if k in ("win", "win7d"):
            bucket_min = int((st or 0.0) // 60)
            parts.append(f"{k}:{int(aligned)}:{bucket_min}")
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
    for tag, p in (("db", DB_PATH), ("cfg", CONFIG_PATH)):
        try:
            st = p.stat()
            parts.append(f"{tag}:{st.st_size}:{st.st_mtime_ns}")
        except OSError:
            parts.append(f"{tag}:0:0")
    return "|".join(parts)


def sync_current_conversation(transcript_raw: str, cid: str, workspace: str) -> None:
    if not transcript_raw or not cid:
        return
    tpath = Path(os.path.expanduser(transcript_raw))
    if not tpath.is_file():
        return
    try:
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


def _empty_win_metrics(key: str, aligned: bool) -> Dict[str, Any]:
    if key == "win" and not aligned:
        label = "5h"
    elif key == "win7d" and not aligned:
        label = "7d"
    else:
        label = common.WINDOW_SHORT_LABELS.get(key, key)
    return {
        "key": key,
        "label": label,
        "aligned": aligned,
        "calls": 0,
        "in_tok": 0,
        "cache_tok": 0,
        "out_tok": 0,
        "hit_pct": 0.0,
        "cost_usd": 0.0,
        "tps": None,
        "ttft": None,
    }


def query_db_metrics(
    now_ts: float,
    cid: str,
    win_bounds: List[Tuple[str, Optional[float], bool]],
) -> Dict[str, Any]:
    """Single-pass read-only SQLite query for all configured windows + latest call TPS/TTFT."""
    windows_out: List[Dict[str, Any]] = [_empty_win_metrics(k, aligned) for k, _, aligned in win_bounds]
    result: Dict[str, Any] = {
        "windows": windows_out,
        "last_tps": None,
        "last_ttft": None,
    }
    if not DB_PATH.is_file() or not win_bounds:
        return result

    has_all = any(st is None for _, st, _ in win_bounds)
    min_start: Optional[float] = None if has_all else min(float(st) for _, st, _ in win_bounds if st is not None)
    # Also ensure we look back at least 5h for `last_tps` / `last_ttft`
    lookback_min = now_ts - 5 * 3600
    query_start = None if min_start is None else min(min_start, lookback_min)

    try:
        uri = f"file:{urllib.parse.quote(str(DB_PATH))}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=0.35)
        try:
            if query_start is None:
                rows = conn.execute(
                    """
                    SELECT created_ts, conversation_id, model,
                           input_tokens, cache_read_tokens, output_tokens,
                           ttft_ms, decode_ms
                    FROM usage_steps
                    WHERE (input_tokens > 0 OR output_tokens > 0 OR cache_read_tokens > 0)
                    ORDER BY created_ts DESC
                    """
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT created_ts, conversation_id, model,
                           input_tokens, cache_read_tokens, output_tokens,
                           ttft_ms, decode_ms
                    FROM usage_steps
                    WHERE created_ts >= ?
                      AND (input_tokens > 0 OR output_tokens > 0 OR cache_read_tokens > 0)
                    ORDER BY created_ts DESC
                    """,
                    (query_start,),
                ).fetchall()

            n_win = len(win_bounds)
            acc_in = [0] * n_win
            acc_cr = [0] * n_win
            acc_out = [0] * n_win
            acc_calls = [0] * n_win
            acc_cost = [0.0] * n_win
            acc_dec_out = [0] * n_win
            acc_dec_ms = [0.0] * n_win
            acc_ttft_sum = [0.0] * n_win
            acc_ttft_cnt = [0] * n_win

            last_tps_any: Optional[float] = None
            last_ttft_any: Optional[float] = None
            last_tps_cur: Optional[float] = None
            last_ttft_cur: Optional[float] = None

            for r_ts, r_cid, r_model, r_in, r_cr, r_out, r_ttft, r_dec in rows:
                r_ts_f = float(r_ts or 0.0)
                r_in = int(r_in or 0)
                r_cr = int(r_cr or 0)
                r_out = int(r_out or 0)
                c_usd = common.step_cost_usd(str(r_model or ""), r_in, r_cr, r_out, r_ts_f)

                valid_ttft = r_ttft is not None and float(r_ttft) >= 0.0
                valid_dec = r_out > 0 and r_dec is not None and not is_buffered_flush(r_out, float(r_dec))

                if valid_ttft:
                    if last_ttft_any is None:
                        last_ttft_any = float(r_ttft) / 1000.0
                    if cid and r_cid == cid and last_ttft_cur is None:
                        last_ttft_cur = float(r_ttft) / 1000.0

                if valid_dec:
                    call_tps = r_out / (float(r_dec) / 1000.0)
                    if last_tps_any is None:
                        last_tps_any = call_tps
                    if cid and r_cid == cid and last_tps_cur is None:
                        last_tps_cur = call_tps

                for idx, (_, st_ts, _) in enumerate(win_bounds):
                    if st_ts is not None and r_ts_f < st_ts:
                        continue
                    acc_calls[idx] += 1
                    acc_in[idx] += r_in
                    acc_cr[idx] += r_cr
                    acc_out[idx] += r_out
                    acc_cost[idx] += c_usd
                    if valid_ttft:
                        acc_ttft_sum[idx] += float(r_ttft)
                        acc_ttft_cnt[idx] += 1
                    if valid_dec:
                        acc_dec_out[idx] += r_out
                        acc_dec_ms[idx] += float(r_dec)

            for idx in range(n_win):
                wm = windows_out[idx]
                wm["calls"] = acc_calls[idx]
                wm["in_tok"] = acc_in[idx]
                wm["cache_tok"] = acc_cr[idx]
                wm["out_tok"] = acc_out[idx]
                wm["cost_usd"] = round(acc_cost[idx], 4)
                denom = acc_in[idx] + acc_cr[idx]
                wm["hit_pct"] = round((acc_cr[idx] / denom) * 100.0, 1) if denom > 0 else 0.0
                if acc_dec_ms[idx] > 0 and acc_dec_out[idx] > 0:
                    wm["tps"] = round(acc_dec_out[idx] / (acc_dec_ms[idx] / 1000.0), 1)
                if acc_ttft_cnt[idx] > 0:
                    wm["ttft"] = round((acc_ttft_sum[idx] / acc_ttft_cnt[idx]) / 1000.0, 2)

            last_tps = last_tps_cur if last_tps_cur is not None else last_tps_any
            last_ttft = last_ttft_cur if last_ttft_cur is not None else last_ttft_any
            result["last_tps"] = round(last_tps, 1) if last_tps is not None else None
            result["last_ttft"] = round(last_ttft, 2) if last_ttft is not None else None
        finally:
            conn.close()
    except Exception:
        pass

    return result


def maybe_snapshot_quota(payload: Dict[str, Any], now_ts: float) -> None:
    """Persist live official quota / plan_tier / cost snapshots locally when updated."""
    quota = payload.get("quota")
    plan_tier = payload.get("plan_tier")
    cost = payload.get("cost")
    if not quota and not plan_tier and not cost:
        return

    prev = common.load_json_safe(QUOTA_SNAPSHOT_PATH) or {}
    prev_ts = float(prev.get("updated_ts") or 0.0)
    prev_quota = prev.get("quota")
    prev_cost = prev.get("cost")
    prev_tier = prev.get("plan_tier")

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
    _atomic_write_compact_json(QUOTA_SNAPSHOT_PATH, snap)


def get_cached_metrics(
    payload: Dict[str, Any],
    now_ts: float,
    settings: Dict[str, Any],
    quota_windows: Dict[str, Any],
) -> Dict[str, Any]:
    cid = str(payload.get("conversation_id") or payload.get("session_id") or "")
    transcript_raw = str(payload.get("transcript_path") or "")
    ws_obj = payload.get("workspace")
    workspace = (
        str(ws_obj.get("current_dir") or payload.get("cwd") or "")
        if isinstance(ws_obj, dict)
        else str(payload.get("cwd") or "")
    )

    windows: List[str] = list(settings.get("statusline_windows") or common.DEFAULT_STATUSLINE_WINDOWS)
    win_bounds: List[Tuple[str, Optional[float], bool]] = []
    for k in windows:
        st, aligned = common.compute_window_start_ts(k, now_ts, quota_windows)
        win_bounds.append((k, st, aligned))

    show_cost = bool(settings.get("show_cost", True))
    show_cache = bool(settings.get("show_cache", True))
    sig = compute_conv_sig(transcript_raw, cid, windows, win_bounds, show_cost, show_cache)

    cached = common.load_json_safe(CACHE_PATH)
    if cached and isinstance(cached.get("metrics"), dict) and isinstance(cached["metrics"].get("windows"), list):
        age = now_ts - float(cached.get("ts") or 0.0)
        if age < CACHE_TTL_SEC and cached.get("sig") == sig and cached.get("cid") == cid:
            return cached["metrics"]

    prev_sig = str(cached.get("sig") or "") if cached else ""
    if transcript_raw and cid and sig != prev_sig:
        sync_current_conversation(transcript_raw, cid, workspace)
        sig = compute_conv_sig(transcript_raw, cid, windows, win_bounds, show_cost, show_cache)

    metrics = query_db_metrics(now_ts, cid, win_bounds)
    _atomic_write_compact_json(CACHE_PATH, {"ts": now_ts, "sig": sig, "cid": cid, "metrics": metrics})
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
            rst = common.fmt_duration_short(v.get("reset_in_seconds"))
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


def _fmt_window_segment(
    w: Dict[str, Any],
    is_primary: bool,
    wide: bool,
    narrow: bool,
    show_cost: bool,
    show_cache: bool,
    use_color: bool = True,
) -> str:
    R = RESET if use_color else ""
    D = DIM if use_color else ""
    C = CYAN if use_color else ""
    G = GREEN if use_color else ""
    Y = YELLOW if use_color else ""

    lbl = str(w.get("label") or w.get("key") or "")
    in_t = int(w.get("in_tok") or 0)
    cr_t = int(w.get("cache_tok") or 0)
    out_t = int(w.get("out_tok") or 0)
    hit = float(w.get("hit_pct") or 0.0)
    cost = float(w.get("cost_usd") or 0.0)
    cost_s = f" {Y}~{common.fmt_usd(cost)}{R}" if show_cost else ""

    if wide:
        if is_primary:
            cache_s = f" {D}· Cache{R} {D}{fmt_num(cr_t)}({hit:.0f}%){R}" if show_cache else ""
            return (
                f"{D}{lbl}{R} "
                f"{D}In{R} {C}{fmt_num(in_t)}{R}"
                f"{cache_s} "
                f"{D}· Out{R} {G}{fmt_num(out_t)}{R}"
                f"{cost_s}"
            )
        return (
            f"{D}{lbl}{R} "
            f"{D}In{R} {C}{fmt_num(in_t)}{R} "
            f"{D}· Out{R} {G}{fmt_num(out_t)}{R}"
            f"{cost_s}"
        )

    if not narrow:
        if is_primary:
            cache_s = f" {D}· Cr{R} {D}{fmt_num(cr_t)}{R}" if show_cache else ""
            return (
                f"{D}{lbl}{R} "
                f"{D}In{R} {C}{fmt_num(in_t)}{R}"
                f"{cache_s} "
                f"{D}· Out{R} {G}{fmt_num(out_t)}{R}"
                f"{cost_s}"
            )
        return (
            f"{D}{lbl}{R} "
            f"{D}In{R} {C}{fmt_num(in_t)}{R} "
            f"{D}· Out{R} {G}{fmt_num(out_t)}{R}"
            f"{cost_s}"
        )

    # Narrow terminal
    if is_primary:
        return f"{D}{lbl}{R} {C}In {fmt_num(in_t)}{R} {G}Out {fmt_num(out_t)}{R}{cost_s}"
    if show_cost:
        return f"{D}{lbl}{R}{cost_s}"
    return f"{D}{lbl}{R} {C}{fmt_num(in_t)}{R}/{G}{fmt_num(out_t)}{R}"


def render_lines(
    payload: Dict[str, Any],
    metrics: Dict[str, Any],
    settings: Dict[str, Any],
    use_color: bool = True,
) -> str:
    width = int(payload.get("terminal_width") or 110)
    wide = width >= 102
    narrow = width < 80

    model_obj = payload.get("model") if isinstance(payload.get("model"), dict) else {}
    model_id = str(model_obj.get("id") or model_obj.get("display_name") or "")

    R = RESET if use_color else ""
    D = DIM if use_color else ""
    M = MAGENTA if use_color else ""
    B = BLUE if use_color else ""
    sep = f" {D}│{R} "

    win_list: List[Dict[str, Any]] = list(metrics.get("windows") or [])
    primary = win_list[0] if win_list else None
    secondary = win_list[1] if len(win_list) > 1 else None

    # ---------------- Line 1: TPS / TTFT + Official Quota + Tier ----------------
    line1: List[str] = []

    p_tps = primary.get("tps") if primary else None
    p_ttft = primary.get("ttft") if primary else None
    p_lbl = str(primary.get("label") or "") if primary else ""
    last_tps = metrics.get("last_tps")
    last_ttft = metrics.get("last_ttft")

    if p_tps is not None or last_tps is not None:
        head_tps = last_tps if last_tps is not None else p_tps
        tps_val_s = color_tps(float(head_tps)) if use_color else f"{float(head_tps):.1f}"
        tps_part = f"{M}⚡{R} {tps_val_s} {D}t/s{R}"
        if wide and last_tps is not None and p_tps is not None:
            tps_part += f" {D}({p_lbl} {p_tps:.1f}"
            if last_ttft is not None:
                tps_part += f" · TTFT {last_ttft:.1f}s"
            tps_part += f"){R}"
        elif not narrow and (last_ttft is not None or p_ttft is not None):
            t_show = last_ttft if last_ttft is not None else p_ttft
            tps_part += f" {D}(TTFT {t_show:.1f}s){R}"
        line1.append(tps_part)

    if use_color:
        q_seg = format_quota_segment(payload.get("quota"), model_id, wide=wide, narrow=narrow)
    else:
        q_seg = _strip_ansi(format_quota_segment(payload.get("quota"), model_id, wide=wide, narrow=narrow))
    if q_seg:
        line1.append(q_seg)

    tier_short = shorten_tier(payload.get("plan_tier"))
    if tier_short and not narrow:
        line1.append(f"{B}[{tier_short}]{R}")

    # ---------------- Line 2: Configurable Window(s) Tokens + API USD Cost ----------------
    line2: List[str] = []
    show_cost = bool(settings.get("show_cost", True))
    show_cache = bool(settings.get("show_cache", True))

    if primary is not None:
        line2.append(
            _fmt_window_segment(
                primary,
                is_primary=True,
                wide=wide,
                narrow=narrow,
                show_cost=show_cost,
                show_cache=show_cache,
                use_color=use_color,
            )
        )
    if secondary is not None:
        line2.append(
            _fmt_window_segment(
                secondary,
                is_primary=False,
                wide=wide,
                narrow=narrow,
                show_cost=show_cost,
                show_cache=show_cache,
                use_color=use_color,
            )
        )

    out_lines: List[str] = []
    if line1:
        out_lines.append(sep.join(line1))
    if line2:
        out_lines.append(sep.join(line2))
    return "\n".join(out_lines) if out_lines else f"{D}usage-stats ready{R}"


def _strip_ansi(text: str) -> str:
    import re

    return re.sub(r"\033\[[0-9;]*m", "", text)


def render_plain_preview(settings: Optional[Dict[str, Any]] = None, width: int = 110) -> str:
    """Render a plain-text (ANSI-stripped) preview using latest local snapshot + DB."""
    cfg = settings if settings is not None else common.load_config(CONFIG_PATH)
    now_ts = time.time()
    snap = common.load_json_safe(QUOTA_SNAPSHOT_PATH) or {}
    payload: Dict[str, Any] = {
        "terminal_width": width,
        "quota": snap.get("quota"),
        "plan_tier": snap.get("plan_tier"),
        "model": snap.get("model"),
    }
    model_obj = payload.get("model") if isinstance(payload.get("model"), dict) else {}
    model_id = str(model_obj.get("id") or model_obj.get("display_name") or "")
    qw = common.resolve_quota_windows(
        quota=payload.get("quota") if isinstance(payload.get("quota"), dict) else None,
        model_id=model_id,
        now_ts=now_ts,
        snap_ts=float(snap.get("updated_ts") or 0.0) or None,
    )
    windows = list(cfg.get("statusline_windows") or common.DEFAULT_STATUSLINE_WINDOWS)
    win_bounds = [(k, *common.compute_window_start_ts(k, now_ts, qw)) for k in windows]
    metrics = query_db_metrics(now_ts, "", win_bounds)
    return render_lines(payload, metrics, cfg, use_color=False)


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(add_help=False)
    p.add_argument("-w", "--windows", default=None)
    p.add_argument("--cost", dest="show_cost", action="store_true", default=None)
    p.add_argument("--no-cost", dest="show_cost", action="store_false")
    p.add_argument("--cache", dest="show_cache", action="store_true", default=None)
    p.add_argument("--no-cache", dest="show_cache", action="store_false")
    args, _ = p.parse_known_args(argv)
    return args


def main(argv: Optional[List[str]] = None) -> int:
    cli_args = parse_args(argv)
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
        settings = resolve_effective_settings(cli_args)
        model_obj = payload.get("model") if isinstance(payload.get("model"), dict) else {}
        model_id = str(model_obj.get("id") or model_obj.get("display_name") or "")
        live_quota = payload.get("quota") if isinstance(payload.get("quota"), dict) else None
        qw = common.resolve_quota_windows(
            quota=live_quota,
            model_id=model_id,
            now_ts=now_ts,
            snap_ts=now_ts if live_quota else None,
        )
        metrics = get_cached_metrics(payload, now_ts, settings, qw)
        text = render_lines(payload, metrics, settings, use_color=True)
        sys.stdout.write(text + "\n")
    except Exception:
        sys.stdout.write(f"{DIM}usage-stats{RESET}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
