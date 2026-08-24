#!/usr/bin/env python3
"""
Reconstruct historical status data for the Technology Intake project from the
Jira changelog. This is a standalone, one-off backfill tool -- it does not
use the mailbox pipeline (config.py / jira_client / panels) since it needs
full changelog history, not just live "ticket moved" transition emails.

Outputs two CSVs (into output/, already gitignored):
  output/transitions.csv - week, from_status, to_status, count   (flow: what moved where)
  output/snapshots.csv   - date, status, count                    (stock: distribution on each date)

Setup:
  pip install -r requirements.txt
  copy .env.example to .env and fill in JIRA_BASE_URL, JIRA_EMAIL, JIRA_API_TOKEN
  (same credentials the main pipeline uses; see docs/OPEN_QUESTIONS.md #2 for
  where to find an API token)

Run:
  python scripts/ti_history.py
"""

import csv
import os
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parents[1]
load_dotenv(REPO_ROOT / ".env")

# ---------------------------------------------------------------- config

SITE = os.environ.get("JIRA_BASE_URL", "").rstrip("/")
EMAIL = os.environ.get("JIRA_EMAIL", "")
TOKEN = os.environ.get("JIRA_API_TOKEN", "")

JQL = 'project = "Technology Intake"'

WEEKS_BACK = 26          # how far to reconstruct
SNAPSHOT_DAY = 0         # 0 = Monday, 6 = Sunday

OUTPUT_DIR = REPO_ROOT / "output"
OUT_TRANSITIONS = OUTPUT_DIR / "transitions.csv"
OUT_SNAPSHOTS = OUTPUT_DIR / "snapshots.csv"

# ---------------------------------------------------------------- helpers


def parse_ts(s):
    """Jira timestamps: 2026-08-24T14:03:22.123-0700"""
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%S.%f%z")


def week_start(dt):
    """Monday of the week containing dt, as a date."""
    d = dt.date()
    return d - timedelta(days=d.weekday())


def session():
    if not (SITE and EMAIL and TOKEN):
        sys.exit(
            "Set JIRA_BASE_URL, JIRA_EMAIL and JIRA_API_TOKEN in .env first "
            "(copy .env.example to .env). See scripts/ti_history.py docstring."
        )
    s = requests.Session()
    s.auth = (EMAIL, TOKEN)
    s.headers.update({"Accept": "application/json"})
    return s


# ---------------------------------------------------------------- fetch


def fetch_issues(s):
    """All issues matching JQL. Handles both the new and legacy search endpoints."""
    issues, token, start = [], None, 0

    while True:
        # Newer Jira Cloud endpoint (token pagination)
        r = s.get(
            f"{SITE}/rest/api/3/search/jql",
            params={
                "jql": JQL,
                "fields": "status,created,assignee,issuetype,parent,summary",
                "maxResults": 100,
                **({"nextPageToken": token} if token else {}),
            },
        )

        if r.status_code == 404:
            # Fall back to the legacy endpoint (offset pagination)
            r = s.get(
                f"{SITE}/rest/api/3/search",
                params={
                    "jql": JQL,
                    "fields": "status,created,assignee,issuetype,parent,summary",
                    "maxResults": 100,
                    "startAt": start,
                },
            )
            r.raise_for_status()
            data = r.json()
            batch = data.get("issues", [])
            issues.extend(batch)
            start += len(batch)
            print(f"  fetched {len(issues)} issues", end="\r")
            if start >= data.get("total", 0) or not batch:
                break
            continue

        r.raise_for_status()
        data = r.json()
        issues.extend(data.get("issues", []))
        print(f"  fetched {len(issues)} issues", end="\r")

        token = data.get("nextPageToken")
        if data.get("isLast", True) or not token:
            break

    print(f"  fetched {len(issues)} issues      ")
    return issues


def fetch_changelog(s, key):
    """
    Full status-change history for one issue.

    Uses the dedicated changelog endpoint rather than expand=changelog on search,
    because expand truncates at 100 entries per issue with no warning.
    """
    entries, start = [], 0

    while True:
        r = s.get(
            f"{SITE}/rest/api/3/issue/{key}/changelog",
            params={"startAt": start, "maxResults": 100},
        )
        r.raise_for_status()
        data = r.json()

        for entry in data.get("values", []):
            for item in entry.get("items", []):
                if item.get("field") == "status":
                    entries.append(
                        {
                            "at": parse_ts(entry["created"]),
                            "from": item.get("fromString"),
                            "to": item.get("toString"),
                        }
                    )

        start += len(data.get("values", []))
        if data.get("isLast", True) or start >= data.get("total", 0):
            break

    entries.sort(key=lambda e: e["at"])
    return entries


# ---------------------------------------------------------------- transform


def build_intervals(issue, changes):
    """
    Turn an issue + its status changes into a list of
    (start, end, status) intervals. end is None for the current status.
    """
    created = parse_ts(issue["fields"]["created"])
    current = issue["fields"]["status"]["name"]

    if not changes:
        return [(created, None, current)]

    # The status the issue was created in = what the first transition moved away from
    initial = changes[0]["from"] or current

    intervals, cursor, status = [], created, initial
    for ch in changes:
        intervals.append((cursor, ch["at"], status))
        cursor, status = ch["at"], ch["to"]
    intervals.append((cursor, None, status))

    return intervals


def status_on(intervals, when):
    """Status of an issue at a given moment, or None if it didn't exist yet."""
    for start, end, status in intervals:
        if start <= when and (end is None or when < end):
            return status
    return None


# ---------------------------------------------------------------- main


def main():
    s = session()

    print("Fetching issues...")
    issues = fetch_issues(s)
    if not issues:
        sys.exit("No issues returned. Check your JQL and that you can see the project.")

    print("Fetching changelogs...")
    records = []
    for i, issue in enumerate(issues, 1):
        changes = fetch_changelog(s, issue["key"])
        records.append(
            {
                "key": issue["key"],
                "changes": changes,
                "intervals": build_intervals(issue, changes),
                "assignee": (issue["fields"].get("assignee") or {}).get(
                    "displayName", "Unassigned"
                ),
            }
        )
        print(f"  {i}/{len(issues)}", end="\r")
    print(f"  {len(issues)}/{len(issues)}      ")

    # ---- transitions: flow, bucketed by week
    flow = Counter()
    for rec in records:
        for ch in rec["changes"]:
            flow[(week_start(ch["at"]), ch["from"] or "(created)", ch["to"])] += 1

    OUTPUT_DIR.mkdir(exist_ok=True)

    with open(OUT_TRANSITIONS, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["week", "from_status", "to_status", "count"])
        for (week, frm, to), n in sorted(flow.items(), key=lambda x: (x[0][0], -x[1])):
            w.writerow([week.isoformat(), frm, to, n])

    # ---- snapshots: stock, one distribution per week
    today = datetime.now(timezone.utc)
    anchor = today - timedelta(days=(today.weekday() - SNAPSHOT_DAY) % 7)
    dates = [anchor - timedelta(weeks=w) for w in range(WEEKS_BACK)][::-1]

    with open(OUT_SNAPSHOTS, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["date", "status", "count"])
        for when in dates:
            counts = Counter()
            for rec in records:
                st = status_on(rec["intervals"], when)
                if st:
                    counts[st] += 1
            for status, n in sorted(counts.items(), key=lambda x: -x[1]):
                w.writerow([when.date().isoformat(), status, n])

    print(f"\nWrote {OUT_TRANSITIONS} and {OUT_SNAPSHOTS}")
    print(f"  {len(records)} issues, {sum(flow.values())} status transitions")
    print(f"  {len(dates)} weekly snapshots back to {dates[0].date().isoformat()}")


if __name__ == "__main__":
    main()
