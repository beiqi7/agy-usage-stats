---
name: usage-stats
description: >-
  Generate detailed Antigravity usage, official quota-cycle window (5h/weekly), API cost,
  and TPS/TTFT latency statistics beyond /usage, plus live 0-token statusLine window switching
  (win, win7d, 5h, today, 24h, 7d, 30d, all). Direct slash commands run with 0 LLM tokens via
  PreInvocation hook; pass --ai or ask naturally for AI analysis.
---

# Detailed Usage Stats, Quota Windows & TPS Monitor (`/usage-stats`)

> Direct `/usage-stats:usage-stats [filters]` and `/usage-stats:usage-stats bar <windows>` invocations are handled locally at **0 LLM tokens** by the bundled `PreInvocation` hook. This skill runs only when the user asks a natural-language question about usage/TPS or explicitly passes `--ai`.

## Steps

1. Resolve the analyzer script at `~/.gemini/config/plugins/usage-stats/scripts/usage_stats.py`.
2. Map filters from the user's request:
   - **Time window**: `win` (current 5h official quota reset window), `win7d` (current weekly official quota reset window), `5h` / `today` / `24h` / `7d` / `30d` / `all` (`--range ...`), or `--since` / `--until YYYY-MM-DD`.
   - **View**: `overview` (default), `tps` (speed & TTFT latency + recent calls), `models`, `groups`, `daily`, `hourly`, `sessions`, `tools`, `current`, `errors`, `all`.
   - **Options**: `--model <filter>`, `--workspace <filter>`, `--exact`, `--format md|json|csv`, `--lang zh|en`.
3. Run in a single command (always pass `--current-cid "$ANTIGRAVITY_CONVERSATION_ID"`):

   ```bash
   python3 ~/.gemini/config/plugins/usage-stats/scripts/usage_stats.py \
     --range <range> --view <view> --format md --lang <zh|en> \
     --current-cid "$ANTIGRAVITY_CONVERSATION_ID"
   ```

4. Present the rendered tables intact without dropping numbers/columns, and answer the user's analysis question concisely.
