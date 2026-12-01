#!/usr/bin/env python3
"""Antigravity PreInvocation hook: 0-token instant /usage-stats & /tps execution.

Intercepts `/usage-stats`, `/usage-stats:usage-stats`, and `/tps` BEFORE the LLM
is called, computes the latest token, quota-window, API-cost & TPS/latency report
(or updates persistent statusLine window preferences via `/usage-stats bar ...`)
locally in Python, renders a user-only message, and terminates cleanly with 0 LLM
tokens spent and zero context bloat.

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
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import common  # noqa: E402
import statusline  # noqa: E402
import usage_stats  # noqa: E402

CMD_RE = re.compile(r"^/(?:usage-stats:usage-stats|usage-stats|tps)(?:\s+(.*))?$", re.IGNORECASE | re.DOTALL)
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

RANGE_ALIASES: Dict[str, str] = dict(common.WINDOW_ALIASES)

BAR_SUBCOMMANDS = {"bar", "statusline", "status", "状态栏", "底栏", "config", "配置"}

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
            "【报表查询】\n"
            "  /usage-stats:usage-stats                       完整总览（官方额度窗口 + 滚动窗口 + 折算费用 + 模型 + TPS）\n"
            "  /usage-stats:usage-stats win | 窗口期内         严格按当前 5h 官方额度重置周期统计\n"
            "  /usage-stats:usage-stats win7d | 周窗口         严格按当前周官方额度重置周期统计\n"
            "  /usage-stats:usage-stats 5h|today|24h|7d|30d   按滚动/日历时间窗口过滤（可组合，如 win tps、24h models）\n"
            "  /usage-stats:usage-stats tps                   TPS 与首字延迟 (TTFT) 专项监测 + 最近调用速度明细\n"
            "  /usage-stats:usage-stats models|sessions|tools|current|errors|all   查看指定视图\n"
            "  /usage-stats:usage-stats exact | md | json | csv | en | zh          精度 / 格式 / 语言切换\n"
            "  /usage-stats:usage-stats --model neon --top 20                      按模型过滤或调整条数\n"
            "  /usage-stats:usage-stats --ai 你的问题                              显式交给模型分析（会消耗 token）\n\n"
            "【状态栏窗口热切换（实时生效，无需重启 agy）】\n"
            "  /usage-stats:usage-stats bar                   查看当前状态栏配置与实时预览\n"
            "  /usage-stats:usage-stats bar win 24h           切换为「当前5h窗口期内 + 24h」\n"
            "  /usage-stats:usage-stats bar win 7d            切换为「当前5h窗口期内 + 7d」\n"
            "  /usage-stats:usage-stats bar win 30d           切换为「当前5h窗口期内 + 30d」\n"
            "  /usage-stats:usage-stats bar win win7d         切换为「当前5h窗口期内 + 当前周窗口期内」（默认）\n"
            "  /usage-stats:usage-stats bar 24h 30d           任意 1~2 个窗口自由组合（支持 win/win7d/5h/today/24h/7d/30d/all）\n"
            "  /usage-stats:usage-stats bar cost off|on       隐藏/显示 API 折算美元费用\n"
            "  /usage-stats:usage-stats bar cache off|on      隐藏/显示缓存读取详情\n"
            "  /usage-stats:usage-stats bar reset             恢复默认配置\n\n"
            "终端实时刷新监控（同样 0 Token）：\n"
            "  python3 ~/.gemini/config/plugins/usage-stats/scripts/usage_stats.py --range win --view tps --watch 2\n"
        )
    return (
        "=== Usage Stats 0-Token Command Help ===\n"
        "⚡ Executed locally in PreInvocation with 0 LLM tokens (no model call, zero context bloat).\n\n"
        "[Analytics Reports]\n"
        "  /usage-stats:usage-stats                       Full overview (quota cycles + rolling windows + ~cost + TPS)\n"
        "  /usage-stats:usage-stats win                   Current 5h official quota reset window\n"
        "  /usage-stats:usage-stats win7d                 Current weekly official quota reset window\n"
        "  /usage-stats:usage-stats 5h|today|24h|7d|30d   Rolling/calendar window (combinable, e.g. win tps, 24h models)\n"
        "  /usage-stats:usage-stats tps                   Dedicated TPS & TTFT latency dashboard + recent calls\n"
        "  /usage-stats:usage-stats models|sessions|tools|current|errors|all   Render specific section\n"
        "  /usage-stats:usage-stats exact | md | json | csv | en | zh          Exact ints / format / language\n"
        "  /usage-stats:usage-stats --ai <question>       Hand off to AI model for custom analysis\n\n"
        "[StatusLine Live Window Switcher (instant, no restart)]\n"
        "  /usage-stats:usage-stats bar                   Show current statusline config & live preview\n"
        "  /usage-stats:usage-stats bar win 24h           Set Line 2 to Quota 5h Window + 24h\n"
        "  /usage-stats:usage-stats bar win 7d            Set Line 2 to Quota 5h Window + 7d\n"
        "  /usage-stats:usage-stats bar win 30d           Set Line 2 to Quota 5h Window + 30d\n"
        "  /usage-stats:usage-stats bar win win7d         Set Line 2 to Quota 5h + Quota Weekly (default)\n"
        "  /usage-stats:usage-stats bar cost off|on       Toggle API-equivalent USD cost\n"
        "  /usage-stats:usage-stats bar cache off|on      Toggle cache detail\n"
        "  /usage-stats:usage-stats bar reset             Reset to defaults\n"
    )


def handle_bar_command(tokens: List[str], zh: bool = True) -> str:
    """Handle `/usage-stats bar ...` 0-token statusLine configuration."""
    cfg = common.load_config()
    changed = False
    note = ""

    # Separate language flags from bar arguments
    args: List[str] = []
    for t in tokens:
        low = t.lower()
        if low in ("en", "english"):
            zh = False
        elif low in ("zh", "cn", "中文"):
            zh = True
        else:
            args.append(t)

    if args:
        first_low = args[0].lower()
        if first_low in ("reset", "default", "重置", "默认"):
            cfg = common.save_config(common.default_config())
            changed = True
            note = "已恢复默认状态栏配置。" if zh else "StatusLine config reset to defaults."
        else:
            picked_windows: List[str] = []
            i = 0
            while i < len(args):
                tok = args[i]
                low = tok.lower()
                if low in ("cost", "费用", "价格", "--cost", "--no-cost"):
                    if low == "--cost":
                        cfg["show_cost"] = True
                        changed = True
                        i += 1
                        continue
                    if low == "--no-cost":
                        cfg["show_cost"] = False
                        changed = True
                        i += 1
                        continue
                    if i + 1 < len(args) and args[i + 1].lower() in ("on", "true", "1", "开", "开启", "显示"):
                        cfg["show_cost"] = True
                        changed = True
                        i += 2
                        continue
                    if i + 1 < len(args) and args[i + 1].lower() in ("off", "false", "0", "关", "关闭", "隐藏"):
                        cfg["show_cost"] = False
                        changed = True
                        i += 2
                        continue
                if low in ("cache", "缓存", "--cache", "--no-cache"):
                    if low == "--cache":
                        cfg["show_cache"] = True
                        changed = True
                        i += 1
                        continue
                    if low == "--no-cache":
                        cfg["show_cache"] = False
                        changed = True
                        i += 1
                        continue
                    if i + 1 < len(args) and args[i + 1].lower() in ("on", "true", "1", "开", "开启", "显示"):
                        cfg["show_cache"] = True
                        changed = True
                        i += 2
                        continue
                    if i + 1 < len(args) and args[i + 1].lower() in ("off", "false", "0", "关", "关闭", "隐藏"):
                        cfg["show_cache"] = False
                        changed = True
                        i += 2
                        continue
                # Try parsing as one or more window keys (supports `win,24h` or `win 24h` or `窗口期内 30d`)
                parsed_chunk = common.parse_windows_spec(tok)
                if parsed_chunk:
                    for k in parsed_chunk:
                        if k not in picked_windows and len(picked_windows) < 2:
                            picked_windows.append(k)
                    i += 1
                    continue
                # Unknown token
                valid_str = ", ".join(common.VALID_WINDOWS)
                if zh:
                    return (
                        f"无法识别状态栏参数：{tok!r}\n"
                        f"可选时间窗口：{valid_str}（支持中文：窗口期内、周窗口、今日、24小时、7天、30天、累计）\n"
                        f"示例：/usage-stats bar win 24h | /usage-stats bar win 7d | /usage-stats bar win 30d | /usage-stats bar reset\n"
                    )
                return (
                    f"Unrecognized statusline option: {tok!r}\n"
                    f"Valid windows: {valid_str}\n"
                    f"Examples: /usage-stats bar win 24h | /usage-stats bar win 7d | /usage-stats bar win 30d | /usage-stats bar reset\n"
                )

            if picked_windows:
                cfg["statusline_windows"] = picked_windows
                changed = True
            if changed:
                cfg = common.save_config(cfg)
                note = "状态栏配置已更新，下次刷新立即生效！" if zh else "StatusLine config saved; active on next refresh!"

    preview = statusline.render_plain_preview(cfg, width=110)
    win_str = " + ".join(cfg["statusline_windows"])
    cost_s = ("开" if cfg["show_cost"] else "关") if zh else ("on" if cfg["show_cost"] else "off")
    cache_s = ("开" if cfg["show_cache"] else "关") if zh else ("on" if cfg["show_cache"] else "off")

    if zh:
        lines = [
            "=== Usage Stats 状态栏配置 (StatusLine) ===",
        ]
        if note:
            lines.append(f"✔ {note}")
        lines.extend(
            [
                f"当前窗口：{win_str}  |  API 折算费用：{cost_s}  |  缓存详情：{cache_s}",
                f"配置文件：{common.CONFIG_PATH}",
                "",
                "【实时预览】",
                *[f"  {ln}" for ln in preview.splitlines()],
                "",
                "【可选窗口（任选 1~2 个）】",
                "  win (窗口期内)  当前 5h 官方额度周期（按 /usage 重置时间对齐）",
                "  win7d (周窗口)  当前周官方额度周期（按 /usage 周重置时间对齐）",
                "  5h / today / 24h / 7d / 30d / all   滚动或日历统计窗口",
                "",
                "【快捷切换示例】",
                "  /usage-stats bar win 24h      # 窗口期内 + 24h",
                "  /usage-stats bar win 7d       # 窗口期内 + 7d",
                "  /usage-stats bar win 30d      # 窗口期内 + 30d",
                "  /usage-stats bar win win7d    # 窗口期内 + 周窗口期内（默认）",
                "  /usage-stats bar 24h 7d       # 24h + 7d",
                "  /usage-stats bar cost off     # 隐藏折算费用",
            ]
        )
        return "\n".join(lines) + "\n"

    lines = [
        "=== Usage Stats StatusLine Config ===",
    ]
    if note:
        lines.append(f"✔ {note}")
    lines.extend(
        [
            f"Active windows: {win_str}  |  ~Cost: {cost_s}  |  Cache detail: {cache_s}",
            f"Config file: {common.CONFIG_PATH}",
            "",
            "[Live Preview]",
            *[f"  {ln}" for ln in preview.splitlines()],
            "",
            "[Available Windows (pick 1 or 2)]",
            "  win     Current 5h official quota reset window",
            "  win7d   Current weekly official quota reset window",
            "  5h / today / 24h / 7d / 30d / all   Rolling / calendar windows",
            "",
            "[Quick Examples]",
            "  /usage-stats bar win 24h      # Quota 5h window + 24h",
            "  /usage-stats bar win 7d       # Quota 5h window + 7d",
            "  /usage-stats bar win 30d      # Quota 5h window + 30d",
            "  /usage-stats bar win win7d    # Quota 5h + Weekly (default)",
            "  /usage-stats bar cost off     # Hide USD cost estimate",
        ]
    )
    return "\n".join(lines) + "\n"


def parse_command(user_text: str) -> Optional[Tuple[str, Dict[str, Any]]]:
    """Parse `/usage-stats...` or `/tps...`.

    Returns:
      - None if not a zero-token interceptable command (let the LLM handle it)
      - ("help", {"lang": ...}) for help
      - ("bar", {"tokens": [...], "lang": ...}) for statusline configuration
      - ("run", opts_dict) for zero-token analytics execution
    """
    m = CMD_RE.match(user_text.strip())
    if not m:
        return None

    is_tps_cmd = user_text.strip().lower().startswith("/tps")
    arg_str = (m.group(1) or "").strip()

    opts: Dict[str, Any] = {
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

    if not is_tps_cmd and tokens and tokens[0].lower() in BAR_SUBCOMMANDS:
        return ("bar", {"tokens": tokens[1:], "lang": "zh"})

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
                norm = RANGE_ALIASES.get(val.lower())
                if not norm:
                    return None
                opts["range"] = norm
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

        # Note: 'all' is both a view and a range; keep VIEW_ALIASES priority for 'all'
        if low in VIEW_ALIASES and low == "all":
            opts["view"] = "all"
            i += 1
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
        elif action == "bar":
            body_text = handle_bar_command(list(opts.get("tokens") or []), zh=zh)
        else:
            cid = str(payload.get("conversationId") or "")
            db_path = usage_stats.default_db_path()
            conn = usage_stats.open_archive_db(db_path)
            try:
                usage_stats.sync_all(conn)
                all_rows, convs = usage_stats.query_steps(
                    conn,
                    surface=str(opts["surface"]),
                    model_filter=opts["model"],
                    workspace_filter=opts["workspace"],
                )
                fmt = str(opts["fmt"])
                if fmt == "csv":
                    body = usage_stats.render_csv(all_rows, str(opts["range"]), opts["since"], opts["until"])
                    body_text = body.rstrip() + "\n"
                else:
                    report = usage_stats.compute_report(
                        all_rows=all_rows,
                        convs=convs,
                        range_name=str(opts["range"]),
                        since_str=opts["since"],
                        until_str=opts["until"],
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
                "   窗口：win(窗口期内) | win7d(周窗口) | 5h | today | 24h | 7d | 30d\n"
                "   功能：bar <窗口1> [窗口2] (切换状态栏) | tps | models | sessions | tools | exact | md | help | --ai"
                if zh
                else "\n--------------------------------------------------------------------------------\n"
                "⚡ 0-Token Instant Output (no model call, never sent to model)\n"
                "   Windows: win (quota 5h) | win7d (quota weekly) | 5h | today | 24h | 7d | 30d\n"
                "   Views: bar <w1> [w2] (statusline) | tps | models | sessions | tools | exact | md | help | --ai"
            )
            body_text = body_text.rstrip() + footer + "\n"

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
        print("{}")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
