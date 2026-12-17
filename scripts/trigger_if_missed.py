#!/opt/homebrew/bin/python3
"""Idempotent daily watchdog for xiao10ma/zotero-arxiv-feishu main.yml.

Checks whether GitHub Actions already ran (or is currently running) main.yml
today in Asia/Shanghai time. If not, triggers workflow_dispatch via gh CLI.
"""

from __future__ import annotations

import datetime
import json
import subprocess
import sys

REPO = "xiao10ma/zotero-arxiv-feishu"
WORKFLOW = "main.yml"
GH_BIN = "/opt/homebrew/bin/gh"
TZ_CN = datetime.timezone(datetime.timedelta(hours=8))


def main() -> int:
    now_cn = datetime.datetime.now(TZ_CN)
    today_str = now_cn.strftime("%Y-%m-%d")
    ts = now_cn.strftime("%Y-%m-%d %H:%M:%S+08:00")

    proc = subprocess.run(
        [
            GH_BIN,
            "run",
            "list",
            "-R",
            REPO,
            "-w",
            WORKFLOW,
            "--limit",
            "5",
            "--json",
            "databaseId,createdAt,status,conclusion,event",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        print(f"[{ts}] ERROR querying runs: {proc.stderr.strip()}", file=sys.stderr)
        return proc.returncode

    runs = json.loads(proc.stdout or "[]")
    for run in runs:
        created_raw = run.get("createdAt", "")
        if not created_raw:
            continue
        created_utc = datetime.datetime.fromisoformat(created_raw.replace("Z", "+00:00"))
        created_cn_date = created_utc.astimezone(TZ_CN).strftime("%Y-%m-%d")
        status = run.get("status")
        conclusion = run.get("conclusion")
        if created_cn_date == today_str and (
            status in ("queued", "in_progress", "waiting", "pending")
            or conclusion == "success"
        ):
            print(
                f"[{ts}] Already triggered today ({today_str}): "
                f"run={run.get('databaseId')} event={run.get('event')} "
                f"status={status} conclusion={conclusion}. Skipping."
            )
            return 0

    print(f"[{ts}] No successful/active run found for {today_str}; triggering {WORKFLOW} on {REPO}...")
    trig = subprocess.run(
        [GH_BIN, "workflow", "run", WORKFLOW, "-R", REPO],
        capture_output=True,
        text=True,
        check=False,
    )
    if trig.returncode != 0:
        print(f"[{ts}] ERROR triggering workflow: {trig.stderr.strip()}", file=sys.stderr)
        return trig.returncode

    print(f"[{ts}] Triggered successfully: {trig.stdout.strip()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
