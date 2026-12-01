# Usage Stats

Zero-token detailed usage, official quota-window alignment, API-equivalent USD cost, TPS/TTFT latency analytics, and configurable live statusLine plugin for Antigravity (`agy`).

While built-in `/usage` shows remaining quota percentages, **Usage Stats** provides exact numbers — **at 0 LLM tokens right inside Antigravity chat** via a `PreInvocation` hook:

- **0-Token In-Chat Execution**: Invoking `/usage-stats:usage-stats` (or `/usage-stats` / `/tps`) intercepts before the model is called, renders directly to the user, and terminates immediately — zero tokens spent and zero context bloat on subsequent turns.
- **Official Quota-Aligned Windows (`win` / `win7d`)**: Automatically derives the exact start & reset timestamps of your current **5h quota cycle** (`reset_time - 5h`) and **weekly quota cycle** (`reset_time - 7d`) from `/usage` quota snapshots, alongside rolling/calendar windows (`5h`, `today`, `24h`, `7d`, `30d`, `all`).
- **Configurable Live Two-Line StatusLine**: Real-time TUI footer showing live Decode TPS / TTFT, official Quota % & reset countdown, and your choice of 1–2 time windows (`win`, `win7d`, `5h`, `today`, `24h`, `7d`, `30d`, `all`) with separate Input / Cache / Output tokens and API-equivalent USD cost — switchable at **0 tokens right inside chat** via `/usage-stats bar ...`.
- **TPS & Latency Monitoring**: Extracts nanosecond-precision `created_at`, `first_token_at`, `completed_at`, and `thinking` vs `response` token splits from local conversation DBs to compute **Weighted Decode TPS**, **P50 / Peak TPS**, **E2E TPS**, and **Avg / P50 / P95 TTFT**.
- **Unified Persistent Archive**: `Stop` hook incrementally archives steps & timings into `~/.gemini/config/plugin-data/usage-stats/usage.db` across CLI, App, and IDE.

## Installation

### Via Antigravity CLI (Recommended)

```bash
agy plugin install https://github.com/beiqi7/agy-usage-stats
```

### Manual Installation (Git Clone)

```bash
mkdir -p ~/.gemini/config/plugins
git clone https://github.com/beiqi7/agy-usage-stats.git ~/.gemini/config/plugins/usage-stats
```

Requires `python3` (standard library only, no third-party dependencies).

## Optional: Enable Live Two-Line StatusLine in `agy` CLI

Add `statusLine` to `~/.gemini/antigravity-cli/settings.json`:

```json
{
  "statusLine": {
    "type": "command",
    "command": "python3 ~/.gemini/config/plugins/usage-stats/scripts/statusline.py",
    "enabled": true,
    "stack_with_default": true
  }
}
```

### Selecting StatusLine Windows

Choose any 1 or 2 windows from: `win` (current 5h quota window), `win7d` (current weekly quota window), `5h`, `today`, `24h`, `7d`, `30d`, `all`. Default: `win + win7d`.

- **In-chat instant switch (0 tokens, no restart)**:
  - `/usage-stats:usage-stats bar` — View current config & live preview
  - `/usage-stats:usage-stats bar win 24h` — Current 5h quota window + 24h
  - `/usage-stats:usage-stats bar win 7d` — Current 5h quota window + 7d
  - `/usage-stats:usage-stats bar win 30d` — Current 5h quota window + 30d
  - `/usage-stats:usage-stats bar 24h 30d` — 24h + 30d
  - `/usage-stats:usage-stats bar cost off` / `cache off` / `reset`
- **Or pin via CLI flag** in `settings.json`:
  - `"command": "python3 ~/.gemini/config/plugins/usage-stats/scripts/statusline.py --windows win,24h"`
- **Or via environment variable**:
  - `USAGE_STATS_WINDOWS=win,30d`

## Usage inside Antigravity (0 Tokens)

- `/usage-stats:usage-stats` — Full overview (quota cycles + rolling windows + ~cost + models + TPS + trends + sessions + tools)
- `/usage-stats:usage-stats win` / `窗口期内` — Strict current 5h official quota window
- `/usage-stats:usage-stats win7d` / `周窗口` — Strict current weekly official quota window
- `/usage-stats:usage-stats 5h` / `today` / `24h` / `7d` / `30d` — Rolling / calendar window (combinable, e.g. `win tps`, `24h models`)
- `/usage-stats:usage-stats tps` — Dedicated TPS & TTFT leaderboard + recent calls speed timeline
- `/usage-stats:usage-stats models` / `sessions` / `tools` / `current` / `errors` / `all` — Specific views
- `/usage-stats:usage-stats exact` / `md` / `json` / `csv` / `en` / `zh` / `help` — Formatting & language
- `/usage-stats:usage-stats --ai <question>` — Explicitly hand off to the LLM for AI analysis

## Direct Terminal & Live Watch Mode (0 Tokens)

```bash
# One-shot ANSI dashboard (all time or current quota window)
python3 ~/.gemini/config/plugins/usage-stats/scripts/usage_stats.py
python3 ~/.gemini/config/plugins/usage-stats/scripts/usage_stats.py --range win

# Live real-time TPS monitor (refreshes every 2s)
python3 ~/.gemini/config/plugins/usage-stats/scripts/usage_stats.py --range win --view tps --watch 2

# JSON / CSV export (includes API cost, thinking/response tokens, TTFT, decode_ms, decode_tps, e2e_tps)
python3 ~/.gemini/config/plugins/usage-stats/scripts/usage_stats.py --range 7d --format json
python3 ~/.gemini/config/plugins/usage-stats/scripts/usage_stats.py --format csv > usage.csv
```
