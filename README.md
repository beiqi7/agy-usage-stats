# Usage Stats

Zero-token detailed usage, TPS/TTFT latency, quota, and API-equivalent cost analytics plugin for Antigravity (`agy`).

While built-in `/usage` shows remaining quota percentages, **Usage Stats** provides exact numbers — **at 0 LLM tokens right inside Antigravity chat** via a `PreInvocation` hook:

- **0-Token In-Chat Execution**: Invoking `/usage-stats:usage-stats` (or `/usage-stats` / `/tps`) intercepts before the model is called, renders inline user-only markdown (`metadata.user_markdown`, empty `systemMessage`), and terminates immediately — zero tokens spent and zero context bloat on subsequent turns.
- **TPS & Latency Monitoring**: Extracts nanosecond-precision `created_at`, `first_token_at`, `completed_at`, and `thinking` vs `response` token splits from local conversation DBs to compute **Weighted Decode TPS**, **P50 / Peak TPS**, **E2E TPS**, and **Avg / P50 / P95 TTFT** per model, window, session, and individual call.
- **Rolling Quota Windows**: Side-by-side **5h**, **Today**, **24h**, **7d**, **30d**, and **All Time** tables mirroring `/usage`.
- **Token Breakdown**: Exact **New Input**, **Cache Read**, **Output (Thinking / Response)**, **Uncached Total**, **Grand Total**, **Cache Hit Rate %**, and **Peak Context**.
- **Optional Live StatusLine**: Two-line real-time TUI status bar showing live Decode TPS / TTFT, official quota % & reset countdown, separate 5h/7d Input / Cache / Output tokens, and per-model API-equivalent USD cost.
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

## Usage inside Antigravity (0 Tokens)

- `/usage-stats:usage-stats` — Full overview (5h/7d windows + models + TPS + daily trend + sessions + tools)
- `/usage-stats:usage-stats tps` — Dedicated TPS & TTFT leaderboard + recent calls speed timeline
- `/usage-stats:usage-stats 5h` / `today` / `24h` / `7d` / `30d` — Filter by time window (combinable, e.g. `5h tps`, `7d models`)
- `/usage-stats:usage-stats models` / `sessions` / `tools` / `current` / `errors` / `all` — Specific views
- `/usage-stats:usage-stats exact` / `en` / `zh` / `help` — Exact numbers, language toggle, or cheatsheet
- `/usage-stats:usage-stats --ai <question>` — Explicitly hand off to the LLM for AI analysis

## Direct Terminal & Live Watch Mode (0 Tokens)

```bash
# One-shot ANSI dashboard
python3 ~/.gemini/config/plugins/usage-stats/scripts/usage_stats.py

# Live real-time TPS monitor (refreshes every 2s)
python3 ~/.gemini/config/plugins/usage-stats/scripts/usage_stats.py --view tps --watch 2

# JSON / CSV export (includes thinking/response tokens, TTFT, decode_ms, decode_tps, e2e_tps)
python3 ~/.gemini/config/plugins/usage-stats/scripts/usage_stats.py --range 7d --format json
python3 ~/.gemini/config/plugins/usage-stats/scripts/usage_stats.py --format csv > usage.csv
```
