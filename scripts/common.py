#!/usr/bin/env python3
"""Shared configuration, pricing, and quota-window helpers for usage-stats.

Kept lightweight (stdlib only) so statusline.py can import it with < 5ms overhead.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

DATA_DIR = Path.home() / ".gemini" / "config" / "plugin-data" / "usage-stats"
CONFIG_PATH = DATA_DIR / "config.json"
QUOTA_SNAPSHOT_PATH = DATA_DIR / "quota_snapshot.json"
CACHE_PATH = DATA_DIR / "statusline_cache.json"

DEFAULT_STATUSLINE_WINDOWS: List[str] = ["win", "win7d"]

VALID_WINDOWS: Tuple[str, ...] = ("win", "win7d", "5h", "today", "24h", "7d", "30d", "all")

WINDOW_ALIASES: Dict[str, str] = {
    "win": "win",
    "win5h": "win",
    "window": "win",
    "quota": "win",
    "quota5h": "win",
    "5h-win": "win",
    "窗口": "win",
    "窗口期": "win",
    "窗口期内": "win",
    "当前窗口": "win",
    "本窗口": "win",
    "本周期": "win",
    "额度窗口": "win",
    "5h窗口": "win",
    "win7d": "win7d",
    "win-7d": "win7d",
    "winwk": "win7d",
    "weekly": "win7d",
    "week-win": "win7d",
    "quota7d": "win7d",
    "周窗口": "win7d",
    "本周窗口": "win7d",
    "周窗口期内": "win7d",
    "周额度": "win7d",
    "5h": "5h",
    "5小时": "5h",
    "today": "today",
    "1d": "today",
    "今天": "today",
    "今日": "today",
    "24h": "24h",
    "24小时": "24h",
    "7d": "7d",
    "7天": "7d",
    "本周": "7d",
    "周": "7d",
    "30d": "30d",
    "30天": "30d",
    "本月": "30d",
    "月": "30d",
    "all": "all",
    "all-time": "all",
    "全部时间": "all",
    "累计": "all",
}

WINDOW_SHORT_LABELS: Dict[str, str] = {
    "win": "Win",
    "win7d": "Win7d",
    "5h": "5h",
    "today": "Today",
    "24h": "24h",
    "7d": "7d",
    "30d": "30d",
    "all": "All",
}

# Scheduled introductory -> standard API pricing transition dates (UTC)
DEC_1_2026_UTC = datetime(2026, 12, 1, 0, 0, 0, tzinfo=timezone.utc).timestamp()
JAN_1_2027_UTC = datetime(2027, 1, 1, 0, 0, 0, tzinfo=timezone.utc).timestamp()


def default_db_path() -> Path:
    env_db = os.environ.get("USAGE_STATS_DB", "").strip()
    if env_db:
        return Path(os.path.expanduser(env_db))
    return DATA_DIR / "usage.db"


def normalize_window_key(raw: str) -> Optional[str]:
    if not raw:
        return None
    return WINDOW_ALIASES.get(raw.strip().lower())


def parse_windows_spec(spec: str) -> List[str]:
    """Parse comma/space-separated window spec (e.g. 'win,24h') into 1-2 unique valid keys."""
    if not spec:
        return []
    parts = [p for chunk in spec.replace("+", ",").replace("/", ",").split(",") for p in chunk.split()]
    out: List[str] = []
    for p in parts:
        key = normalize_window_key(p)
        if key and key not in out:
            out.append(key)
        if len(out) >= 2:
            break
    return out


def atomic_write_json(path: Path, data: Dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".tmp.{os.getpid()}")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        pass


def load_json_safe(path: Path) -> Optional[Dict[str, Any]]:
    try:
        if not path.is_file():
            return None
        obj = json.loads(path.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def default_config() -> Dict[str, Any]:
    return {
        "statusline_windows": list(DEFAULT_STATUSLINE_WINDOWS),
        "show_cost": True,
        "show_cache": True,
    }


def load_config(path: Path = CONFIG_PATH) -> Dict[str, Any]:
    cfg = default_config()
    raw = load_json_safe(path)
    if not raw:
        return cfg
    wins = raw.get("statusline_windows")
    if isinstance(wins, list):
        parsed: List[str] = []
        for item in wins:
            k = normalize_window_key(str(item))
            if k and k not in parsed:
                parsed.append(k)
            if len(parsed) >= 2:
                break
        if parsed:
            cfg["statusline_windows"] = parsed
    elif isinstance(wins, str):
        parsed = parse_windows_spec(wins)
        if parsed:
            cfg["statusline_windows"] = parsed
    if isinstance(raw.get("show_cost"), bool):
        cfg["show_cost"] = raw["show_cost"]
    if isinstance(raw.get("show_cache"), bool):
        cfg["show_cache"] = raw["show_cache"]
    return cfg


def save_config(cfg: Dict[str, Any], path: Path = CONFIG_PATH) -> Dict[str, Any]:
    clean = default_config()
    wins = cfg.get("statusline_windows")
    if isinstance(wins, list):
        parsed: List[str] = []
        for item in wins:
            k = normalize_window_key(str(item))
            if k and k not in parsed:
                parsed.append(k)
            if len(parsed) >= 2:
                break
        if parsed:
            clean["statusline_windows"] = parsed
    if isinstance(cfg.get("show_cost"), bool):
        clean["show_cost"] = cfg["show_cost"]
    if isinstance(cfg.get("show_cache"), bool):
        clean["show_cache"] = cfg["show_cache"]
    atomic_write_json(path, clean)
    try:
        if CACHE_PATH.exists():
            CACHE_PATH.unlink()
    except OSError:
        pass
    return clean


def get_model_rates_usd_per_m(
    model_id: str,
    created_ts: float = 0.0,
    prompt_tokens: int = 0,
) -> Tuple[float, float, float]:
    """Return (input_per_1m, cache_read_per_1m, output_per_1m) in USD.

    Rates reflect published 2026 Developer API pricing (thinking tokens billed as output):
      - Gemini 4 Neon:        $3.00 / $0.15 / $15.00
      - Gemini 4 Carbon:      $2.00 / $0.10 / $10.00  ($4.00/$0.20/$20.00 from 2026-12-01)
      - Gemini 4 Argon:       $2.00 / $0.10 / $10.00  ($4.00/$0.20/$20.00 from 2026-12-01)
      - Gemini 4 Hydrogen:    $1.50 / $0.075 / $7.50
      - Gemini 3.8/3.6 Flash: $0.75 / $0.075 / $3.75  ($1.50/$0.15/$7.50 from 2027-01-01)
      - Gemini 3.5 Flash-Lite:$0.30 / $0.03 / $2.50
      - Gemini 3.1 Pro:       $2.00 / $0.20 / $12.00  (>200K context: $4.00/$0.40/$18.00)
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


def step_cost_usd(
    model_id: str,
    in_tok: int,
    cr_tok: int,
    out_tok: int,
    created_ts: float = 0.0,
) -> float:
    pin, pcr, pout = get_model_rates_usd_per_m(model_id, created_ts, in_tok + cr_tok)
    return (in_tok * pin + cr_tok * pcr + out_tok * pout) / 1_000_000.0


def _parse_reset_ts(bucket: Dict[str, Any], snap_ts: float) -> Optional[float]:
    rt = bucket.get("reset_time")
    if isinstance(rt, str) and rt.strip():
        s = rt.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            pass
    ris = bucket.get("reset_in_seconds")
    if ris is not None and snap_ts > 0:
        try:
            return snap_ts + float(ris)
        except (TypeError, ValueError):
            pass
    return None


def _bucket_group(bucket_id: str) -> str:
    low = bucket_id.lower()
    if "gemini" in low:
        return "gemini"
    if any(t in low for t in ("3p", "claude", "gpt")):
        return "3p"
    return "other"


def _bucket_period_sec(bucket_id: str) -> Optional[int]:
    low = bucket_id.lower()
    if "5h" in low or "five" in low or "hour" in low or "short" in low:
        return 5 * 3600
    if "week" in low or "7d" in low:
        return 7 * 86400
    if "day" in low or "24h" in low:
        return 86400
    return None


def resolve_quota_windows(
    quota: Optional[Dict[str, Any]] = None,
    model_id: str = "",
    now_ts: Optional[float] = None,
    snap_ts: Optional[float] = None,
    snapshot_path: Path = QUOTA_SNAPSHOT_PATH,
) -> Dict[str, Any]:
    """Resolve official quota-aligned 5h (`win`) and weekly (`win7d`) cycle boundaries.

    Uses live `quota` payload if supplied, otherwise falls back to persisted
    `quota_snapshot.json`. Handles stale snapshots safely (if a reset timestamp
    has already passed, falls back gracefully instead of returning stale bounds).
    """
    now = now_ts if now_ts is not None else time.time()
    snap_obj: Optional[Dict[str, Any]] = None
    if not isinstance(quota, dict) or not quota:
        snap_obj = load_json_safe(snapshot_path)
        if snap_obj:
            quota = snap_obj.get("quota") if isinstance(snap_obj.get("quota"), dict) else None
            if snap_ts is None:
                snap_ts = float(snap_obj.get("updated_ts") or 0.0)
            if not model_id and isinstance(snap_obj.get("model"), dict):
                model_id = str(snap_obj["model"].get("id") or snap_obj["model"].get("display_name") or "")

    ref_ts = snap_ts if (snap_ts is not None and snap_ts > 0) else now
    plan_tier = str(snap_obj.get("plan_tier") or "") if snap_obj else ""

    result: Dict[str, Any] = {
        "has_snapshot": bool(isinstance(quota, dict) and quota),
        "plan_tier": plan_tier,
        "updated_at": str(snap_obj.get("updated_at") or "") if snap_obj else "",
        "win": None,
        "win7d": None,
        "buckets": [],
    }
    if not isinstance(quota, dict) or not quota:
        return result

    parsed_buckets: List[Dict[str, Any]] = []
    for k, v in quota.items():
        if not isinstance(v, dict) or v.get("disabled"):
            continue
        period = _bucket_period_sec(str(k))
        if period is None:
            continue
        reset_ts = _parse_reset_ts(v, ref_ts)
        if reset_ts is None:
            continue
        frac_raw = v.get("remaining_fraction")
        frac = float(frac_raw) if frac_raw is not None else None
        is_stale = reset_ts <= now
        start_ts = reset_ts - period
        # Guard against negative/future start_ts due to small clock skew on fresh 100% buckets
        if start_ts > now:
            start_ts = now
        parsed_buckets.append(
            {
                "id": str(k),
                "group": _bucket_group(str(k)),
                "period_sec": period,
                "kind": "win" if period == 5 * 3600 else ("win7d" if period == 7 * 86400 else "other"),
                "start_ts": start_ts,
                "reset_ts": reset_ts,
                "reset_in_seconds": max(0.0, reset_ts - now),
                "remaining_fraction": frac,
                "is_stale": is_stale,
            }
        )

    result["buckets"] = parsed_buckets

    # Determine preferred quota group based on active model or active non-100% usage
    mlow = (model_id or "").lower()
    preferred_group: Optional[str] = None
    if "claude" in mlow or "gpt" in mlow:
        preferred_group = "3p"
    elif "gemini" in mlow or "orchestrator" in mlow:
        preferred_group = "gemini"
    else:
        used_groups = [
            b["group"]
            for b in parsed_buckets
            if not b["is_stale"] and b["remaining_fraction"] is not None and b["remaining_fraction"] < 0.999999
        ]
        if used_groups:
            preferred_group = used_groups[0]
        else:
            preferred_group = "gemini"

    for kind in ("win", "win7d"):
        candidates = [b for b in parsed_buckets if b["kind"] == kind and not b["is_stale"]]
        if not candidates:
            continue
        matched = [b for b in candidates if b["group"] == preferred_group]
        chosen = matched[0] if matched else candidates[0]
        result[kind] = chosen

    return result


def compute_window_start_ts(
    key: str,
    now_ts: float,
    quota_windows: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[float], bool]:
    """Return (start_ts_or_None, is_quota_aligned) for a window key.

    `is_quota_aligned` is True when `win` or `win7d` resolved to a live official
    quota reset window rather than falling back to rolling 5h/7d.
    """
    if key == "win":
        qw = (quota_windows or {}).get("win")
        if isinstance(qw, dict) and qw.get("start_ts") is not None:
            return (float(qw["start_ts"]), True)
        return (now_ts - 5 * 3600, False)
    if key == "win7d":
        qw = (quota_windows or {}).get("win7d")
        if isinstance(qw, dict) and qw.get("start_ts") is not None:
            return (float(qw["start_ts"]), True)
        return (now_ts - 7 * 86400, False)
    if key == "5h":
        return (now_ts - 5 * 3600, False)
    if key == "today":
        now_local = datetime.fromtimestamp(now_ts, tz=timezone.utc).astimezone()
        start_local = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
        return (start_local.timestamp(), False)
    if key == "24h":
        return (now_ts - 24 * 3600, False)
    if key == "7d":
        return (now_ts - 7 * 86400, False)
    if key == "30d":
        return (now_ts - 30 * 86400, False)
    if key == "all":
        return (None, False)
    return (now_ts - 5 * 3600, False)


def fmt_usd(val: float) -> str:
    if val >= 100.0:
        return f"${val:.0f}"
    if val >= 10.0:
        return f"${val:.1f}"
    return f"${val:.2f}"


def fmt_duration_short(sec: Optional[float]) -> str:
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
