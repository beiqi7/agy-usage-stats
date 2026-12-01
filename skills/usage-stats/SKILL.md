---
name: usage-stats
description: >-
  Generate detailed Antigravity usage & TPS/TTFT latency statistics beyond /usage:
  exact token breakdown (new input, cache read, thinking/response output, cache hit),
  real-time decode/E2E TPS and TTFT latency, rolling 5h/7d/30d windows, per-model
  attribution, daily/hourly trends, top sessions, and tools. Direct slash commands
  run with 0 LLM tokens via PreInvocation hook; pass --ai or ask naturally for AI analysis.
---

# Detailed Usage Stats & TPS Monitor (`/usage-stats`)

> Direct `/usage-stats:usage-stats [filters]` invocations are handled locally at **0 LLM tokens** by the bundled `PreInvocation` hook. This skill runs only when the user asks a natural-language question about usage/TPS or explicitly passes `--ai`.

## Steps

1. Resolve the analyzer script at `~/.gemini/config/plugins/usage-stats/scripts/usage_stats.py`.
2. Map filters from the user's request:
   - **Time window**: `5h` / `today` / `24h` / `7d` / `30d` / `all` (`--range ...`), or `--since` / `--until YYYY-MM-DD`.
   - **View**: `overview` (default), `tps` (speed & TTFT latency + recent calls), `models`, `groups`, `daily`, `hourly`, `sessions`, `tools`, `current`, `errors`, `all`.
   - **Options**: `--model <filter>`, `--workspace <filter>`, `--exact`, `--format md|json|csv`, `--lang zh|en`.
3. Run in a single command (always pass `--current-cid "$ANTIGRAVITY_CONVERSATION_ID"`):

   ```bash
   python3 ~/.gemini/config/plugins/usage-stats/scripts/usage_stats.py \
     --range <range> --view <view> --format md --lang <zh|en> \
     --current-cid "$ANTIGRAVITY_CONVERSATION_ID"
   ```

4. Present the rendered tables intact without dropping numbers/columns, and answer the user's analysis question concisely.
