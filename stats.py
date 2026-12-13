#!/usr/bin/env python3
"""Usage stats for the CyberTribe FPGA Testbench API.

Counts the structured log lines the service emits ({"kind": "meta"} for
GET / and GET /openapi.json, {"kind": "run"} for POST /v1/run and MCP
tools/call) from Cloud Logging and prints per-day (JST) and total counts.
Prints 0 when there are no entries.

Usage: python3 stats.py [--days 30]
Auth: uses the gcloud CLI (activate a service account or ADC first).
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone

PROJECT = "cyber-tribe-muse"
SERVICE = "fpga-testbench-api"
JST = timezone(timedelta(hours=9))


def find_gcloud():
    path = shutil.which("gcloud")
    if path:
        return path
    candidate = os.path.expanduser(
        "~/workspace/tools/google-cloud-sdk/bin/gcloud"
    )
    if os.path.exists(candidate):
        return candidate
    return None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--days", type=int, default=30)
    args = parser.parse_args()

    gcloud = find_gcloud()
    if not gcloud:
        print("gcloud CLI not found (PATH or ~/workspace/tools)", file=sys.stderr)
        return 1

    filt = (
        'resource.type="cloud_run_revision" '
        f'AND resource.labels.service_name="{SERVICE}"'
    )
    cmd = [
        gcloud,
        "logging",
        "read",
        filt,
        f"--project={PROJECT}",
        f"--freshness={args.days}d",
        "--limit=10000",
        "--order=asc",
        "--format=json",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    if proc.returncode != 0:
        print(f"gcloud logging read failed:\n{proc.stderr}", file=sys.stderr)
        return 1
    try:
        entries = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError:
        print("could not parse gcloud output", file=sys.stderr)
        return 1

    per_day = defaultdict(lambda: {"meta": 0, "run": 0})
    totals = {"meta": 0, "run": 0}
    for entry in entries:
        kind = None
        payload = entry.get("jsonPayload")
        if isinstance(payload, dict):
            kind = payload.get("kind")
        if kind is None and isinstance(entry.get("textPayload"), str):
            try:
                kind = json.loads(entry["textPayload"]).get("kind")
            except Exception:
                kind = None
        if kind not in ("meta", "run"):
            continue
        ts = entry.get("timestamp", "")
        try:
            when = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except ValueError:
            continue
        day = when.astimezone(JST).strftime("%Y-%m-%d")
        per_day[day][kind] += 1
        totals[kind] += 1

    print(f"FPGA Testbench API usage (last {args.days} days, JST)")
    print(f"{'date':<12}{'meta':>6}{'run':>6}")
    for day in sorted(per_day):
        print(f"{day:<12}{per_day[day]['meta']:>6}{per_day[day]['run']:>6}")
    print(f"{'total':<12}{totals['meta']:>6}{totals['run']:>6}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
