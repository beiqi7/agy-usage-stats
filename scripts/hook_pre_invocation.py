#!/usr/bin/env python3
"""Antigravity PreInvocation hook: 0-token instant /usage-stats & /tps execution.

Intercepts `/usage-stats`, `/usage-stats:usage-stats`, and `/tps` BEFORE the LLM
is called, computes the latest token & TPS/latency report locally in Python,
injects a user-only `errorMessage` step (never sent to the model on future turns,
avoiding Antigravity's `ScrubInternalFields` panic on `systemMessage.metadata`
map<string, string>), and terminates the invocation cleanly
(`terminationBehavior: "terminate"`).

If the user passes `--ai` or a free-form natural-language prompt after the command,
the hook returns `{}` and lets the model handle it via the bundled skill.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import usage_stats  # noqa: E402

CMD_RE = re.compile(r"^/(?:usage-stats:usage-stats|usage-stats|tps)(?:\s+(.*))?$", re.IGNORECASE | re.DOTALL)
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

RANGE_ALIASES: Dict[str, str] = {
    "5h": "5h",
    "5小时": "5h",
    "today": "today",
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
    "all-time": "all",
    "全部时间": "all",
}

VIEW_ALIASES: Dict[str, str] = {
    "overview": "overview",
    "总览": "overview",
    "tps": "tps",
    "speed": "tps",
    "latency": "tps",
    "ttft": "tps",
    "速率": "tps",
    "速度": "tps",
    "延迟": "tps",
    "性能": "tps",
    "models": "models",
    "model": "models",
    "模型": "models",
    "groups": "groups",
    "分组": "groups",
    "daily": "daily",
    "每日": "daily",
    "按天": "daily",
    "hourly": "hourly",
    "每小时": "hourly",
    "按小时": "hourly",
    "sessions": "sessions",
    "session": "sessions",
    "会话": "sessions",
    "对话": "sessions",
    "tools": "tools",
    "tool": "tools",
    "工具": "tools",
    "current": "current",
    "当前": "current",
    "本次": "current",
    "errors": "errors",
    "error": "errors",
    "错误": "errors",
    "all": "all",
    "全部": "all",
    "完整": "all",
}


def extract_user_text(raw: str) -> str:
    if not raw:
        return ""
    m = usage_stats.USER_REQUEST_RE.search(raw)
    return (m.group(1) if m else raw).strip()


def help_text(zh: bool = True) -> str:
    if zh:
        return (
            "=== Usage Stats 0-Token 快捷命令说明 ===\n"
            "⚡ 在 PreInvocation 本地直出，0 LLM Token 消耗（不调用模型，不进入后续上下文）。\n\n"
            "  /usage-stats:usage-stats                     完整总览（5h/7d 窗口 + 模型 + TPS + 趋势 + 会话 + 工具）\n"
            "  /usage-stats:usage-stats tps                 TPS 与首字延迟 (TTFT) 专项监测 + 最近调用速度明细\n"
            "  /usage-stats:usage-stats 5h|today|7d|30d     按时间窗口过滤（可组合，如 5h tps、7d models）\n"
            "  /usage-stats:usage-stats models|sessions|tools|current|errors|all   查看指定视图\n"
            "  /usage-stats:usage-stats exact               显示精确整数（不使用 K/M 缩写）\n"
            "  /usage-stats:usage-stats en | zh             切换英文 / 中文\n"
            "  /usage-stats:usage-stats md | json | csv     切换输出格式（默认等宽终端表格）\n"
            "  /usage-stats:usage-stats --model neon --top 20  按模型过滤或调整条数\n"
            "  /usage-stats:usage-stats --ai 你的问题        显式交给模型分析（会消耗 token）\n\n"
            "终端实时刷新监控（同样 0 Token）：\n"
            "  python3 ~/.gemini/config/plugins/usage-stats/scripts/usage_stats.py --view tps --watch 2\n"
        )
    return (
        "=== Usage Stats 0-Token Command Help ===\n"
        "⚡ Executed locally in PreInvocation with 0 LLM tokens (no model call, zero context bloat).\n\n"
        "  /usage-stats:usage-stats                     Full overview (5h/7d + models + TPS + trends + sessions + tools)\n"
        "  /usage-stats:usage-stats tps                 Dedicated TPS & TTFT latency dashboard + recent calls\n"
        "  /usage-stats:usage-stats 5h|today|7d|30d     Filter by time window (e.g. 5h tps, 7d models)\n"
        "  /usage-stats:usage-stats models|sessions|tools|current|errors|all   Render specific section\n"
        "  /usage-stats:usage-stats exact               Exact integers (no K/M abbreviations)\n"
        "  /usage-stats:usage-stats en | zh             Switch language\n"
        "  /usage-stats:usage-stats md | json | csv     Switch output format (default: aligned plain-text table)\n"
        "  /usage-stats:usage-stats --model neon --top 20  Filter by model or adjust row limit\n"
        "  /usage-stats:usage-stats --ai <question>     Hand off to AI model for custom analysis\n"
    )


def parse_command(user_text: str) -> Optional[Tuple[str, Dict[str, object]]]:
    """Parse `/usage-stats...` or `/tps...`.

    Returns:
      - None if not a zero-token interceptable command (let the LLM handle it)
      - ("help", {"lang": ...}) for help
      - ("run", opts_dict) for zero-token execution
    """
    m = CMD_RE.match(user_text.strip())
    if not m:
        return None

    is_tps_cmd = user_text.strip().lower().startswith("/tps")
    arg_str = (m.group(1) or "").strip()

    opts: Dict[str, object] = {
        "range": "all",
        "view": "tps" if is_tps_cmd else "overview",
        "since": None,
        "until": None,
        "model": None,
        "workspace": None,
        "surface": "all",
        "top": 10,
        "fmt": "tui",
        "lang": "zh",
        "exact": False,
    }

    if not arg_str:
        return ("run", opts)

    try:
        tokens = shlex.split(arg_str)
    except ValueError:
        tokens = arg_str.split()

    i = 0
    while i < len(tokens):
        tok = tokens[i]
        low = tok.lower()

        if low in ("--ai", "ai"):
            return None

        if low in ("help", "-h", "--help", "帮助"):
            return ("help", {"lang": opts["lang"]})

        if low in ("--exact", "exact", "精确"):
            opts["exact"] = True
            i += 1
            continue

        if low in ("en", "english"):
            opts["lang"] = "en"
            i += 1
            continue
        if low in ("zh", "cn", "中文"):
            opts["lang"] = "zh"
            i += 1
            continue

        if low in ("md", "markdown", "tui", "text", "json", "csv"):
            opts["fmt"] = "md" if low == "markdown" else ("tui" if low == "text" else low)
            i += 1
            continue

        # Key=value shorthand
        if "=" in tok and not tok.startswith("-"):
            k, v = tok.split("=", 1)
            kl = k.lower()
            if kl in ("range", "view", "since", "until", "model", "workspace", "surface", "lang", "format"):
                if kl == "format":
                    opts["fmt"] = v.lower()
                elif kl == "range" and v.lower() in RANGE_ALIASES:
                    opts["range"] = RANGE_ALIASES[v.lower()]
                elif kl == "view" and v.lower() in VIEW_ALIASES:
                    opts["view"] = VIEW_ALIASES[v.lower()]
                else:
                    opts[kl] = v
                i += 1
                continue
            return None

        # Standard --flag value pairs
        if low in ("--range", "--view", "--since", "--until", "--model", "--workspace", "--surface", "--lang", "--format", "--top"):
            if i + 1 >= len(tokens):
                return None
            val = tokens[i + 1]
            if low == "--range":
                if val.lower() not in ("5h", "24h", "today", "7d", "30d", "all"):
                    return None
                opts["range"] = val.lower()
            elif low == "--view":
                if val.lower() not in ("overview", "tps", "models", "groups", "daily", "hourly", "sessions", "tools", "current", "errors", "all"):
                    return None
                opts["view"] = val.lower()
            elif low == "--format":
                if val.lower() not in ("tui", "text", "md", "markdown", "json", "csv"):
                    return None
                vlow = val.lower()
                opts["fmt"] = "md" if vlow == "markdown" else ("tui" if vlow == "text" else vlow)
            elif low == "--lang":
                if val.lower() not in ("zh", "en"):
                    return None
                opts["lang"] = val.lower()
            elif low == "--surface":
                if val.lower() not in ("all", "cli", "app", "ide"):
                    return None
                opts["surface"] = val.lower()
            elif low == "--top":
                try:
                    opts["top"] = max(1, int(val))
                except ValueError:
                    return None
            else:
                opts[low[2:]] = val
            i += 2
            continue

        if low in RANGE_ALIASES:
            opts["range"] = RANGE_ALIASES[low]
            i += 1
            continue

        if low in VIEW_ALIASES:
            opts["view"] = VIEW_ALIASES[low]
            i += 1
            continue

        if DATE_RE.match(tok):
            if opts["since"] is None:
                opts["since"] = tok
            elif opts["until"] is None:
                opts["until"] = tok
            else:
                return None
            i += 1
            continue

        # Any unrecognized free-form prose -> hand off to LLM for AI analysis
        return None

    return ("run", opts)


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
    except Exception:
        print("{}")
        return 0

    try:
        # Guard: only intercept on the initial invocation of a turn (0-indexed)
        inv_num = payload.get("invocationNum", 0)
        try:
            if int(inv_num) > 0:
                print("{}")
                return 0
        except (TypeError, ValueError):
            pass

        user_text = extract_user_text(str(payload.get("lastUserInput") or ""))
        parsed = parse_command(user_text)
        if parsed is None:
            print("{}")
            return 0

        action, opts = parsed
        lang = str(opts.get("lang") or "zh")
        zh = lang == "zh"

        if action == "help":
            body_text = help_text(zh=zh)
        else:
            cid = str(payload.get("conversationId") or "")
            db_path = usage_stats.default_db_path()
            conn = usage_stats.open_archive_db(db_path)
            try:
                usage_stats.sync_all(conn)
                all_rows, convs = usage_stats.query_steps(
                    conn,
                    surface=str(opts["surface"]),
                    model_filter=opts["model"],  # type: ignore[arg-type]
                    workspace_filter=opts["workspace"],  # type: ignore[arg-type]
                )
                fmt = str(opts["fmt"])
                if fmt == "csv":
                    body = usage_stats.render_csv(all_rows, str(opts["range"]), opts["since"], opts["until"])  # type: ignore[arg-type]
                    body_text = body.rstrip() + "\n"
                else:
                    report = usage_stats.compute_report(
                        all_rows=all_rows,
                        convs=convs,
                        range_name=str(opts["range"]),
                        since_str=opts["since"],  # type: ignore[arg-type]
                        until_str=opts["until"],  # type: ignore[arg-type]
                        current_cid=cid or None,
                        top_n=int(opts["top"]),
                    )
                    if fmt == "json":
                        body_text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
                    elif fmt == "md":
                        body_text = usage_stats.render_markdown(
                            report,
                            str(opts["view"]),
                            exact=bool(opts["exact"]),
                            lang=lang,
                        )
                    else:
                        # Plain-text aligned terminal table (no ANSI escapes inside errorMessage)
                        os.environ["NO_COLOR"] = "1"
                        body_text = usage_stats.render_tui(
                            report,
                            str(opts["view"]),
                            exact=bool(opts["exact"]),
                            lang=lang,
                        )
            finally:
                conn.close()

            footer = (
                "\n--------------------------------------------------------------------------------\n"
                "⚡ 0-Token 本地直出（未调用模型、不进入后续上下文）\n"
                "   参数：5h | today | 7d | 30d | tps | models | sessions | tools | all | exact | md | en | help | --ai"
                if zh
                else "\n--------------------------------------------------------------------------------\n"
                "⚡ 0-Token Instant Output (no model call, never sent to model)\n"
                "   Args: 5h | today | 7d | 30d | tps | models | sessions | tools | all | exact | md | zh | help | --ai"
            )
            body_text = body_text.rstrip() + footer + "\n"

        # Workaround for Antigravity CLI bug in utils.ScrubInternalFields (proto_utils.go:34):
        # systemMessage.metadata (map<string, string>) panics with
        # "type mismatch: cannot convert string to message".
        # Using errorMessage.userMessage + terminate bypasses the map field completely,
        # renders directly to the user, consumes 0 LLM tokens, and is never sent to the model.
        out = {
            "injectSteps": [
                {
                    "errorMessage": {
                        "userMessage": body_text,
                    }
                }
            ],
            "terminationBehavior": "terminate",
        }
        sys.stdout.write(json.dumps(out, ensure_ascii=False))
        return 0
    except Exception:
        # Fail open so the agent loop is never broken
        print("{}")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
