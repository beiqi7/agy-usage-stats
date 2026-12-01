#!/usr/bin/env python3
"""Antigravity Stop hook: incrementally archive current conversation usage & TPS timings.

Runs silently at turn end, fails open (always exits 0 with `{}` on stdout),
so it never interrupts or slows down the agent loop.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import usage_stats  # noqa: E402


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
    except Exception:
        print("{}")
        return 0

    try:
        # Skip redundant archive pass when PreInvocation just short-circuited with 0 tokens
        if payload.get("terminationReason") == "TERMINAL_CUSTOM_HOOK":
            print("{}")
            return 0

        transcript_raw = payload.get("transcriptPath") or ""
        conversation_id = payload.get("conversationId") or ""
        workspace_paths = payload.get("workspacePaths") or []
        workspace = str(workspace_paths[0]) if isinstance(workspace_paths, list) and workspace_paths else ""

        if transcript_raw:
            tpath = Path(os.path.expanduser(str(transcript_raw)))
            surface = usage_stats.infer_surface_from_path(tpath)
            cid = conversation_id or usage_stats.infer_cid_from_transcript_path(tpath) or ""
            if cid and tpath.is_file():
                conv_meta = {"workspace": workspace}
                surface_root = usage_stats.find_surface_root_from_transcript(tpath)
                if surface_root and (surface_root / "conversation_summaries.db").is_file():
                    smeta = usage_stats.load_surface_metadata(surface_root).get(cid)
                    if smeta:
                        conv_meta = dict(smeta)
                        if not conv_meta.get("workspace") and workspace:
                            conv_meta["workspace"] = workspace

                db_path = usage_stats.default_db_path()
                conn = usage_stats.open_archive_db(db_path)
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

    print("{}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
