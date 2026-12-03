"""Decide whether the keep-awake workflow should visit the app now (W78-1).

The throttle counts only VERIFIED visits: runs of keep-app-awake.yml whose job named ``visit``
finished with conclusion ``success``. Runs that only checked the throttle (their ``visit`` job is
``skipped``) and runs whose visit failed never count, so frequent triggers cannot postpone a real
visit. Manual dispatch always visits. Pausing is handled by the workflow's job condition.

CLI (GitHub Actions): reads GH_TOKEN, REPO, EVENT, THROTTLE_HOURS; writes ``visit=true|false`` and
``last_visit=...`` to $GITHUB_OUTPUT. Standard library only.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.request
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta

VISIT_JOB = "visit"
MAX_RUNS = 50  # recent successful runs inspected for a verified visit


def _ts(raw: str | None) -> datetime | None:
    return datetime.fromisoformat(raw.replace("Z", "+00:00")) if raw else None


def last_verified_visit(runs: Iterable[dict], jobs_of: Callable[[dict], list[dict]]) -> datetime | None:
    """Newest completion time of a successful ``visit`` job among ``runs`` (newest first)."""
    for run in runs:
        for job in jobs_of(run):
            if job.get("name") == VISIT_JOB and job.get("conclusion") == "success":
                return _ts(job.get("completed_at"))
    return None


def should_visit(now: datetime, last_visit: datetime | None, event: str, hours: float) -> bool:
    if event == "workflow_dispatch":
        return True
    return last_visit is None or now - last_visit >= timedelta(hours=hours)


def _get(url: str, token: str) -> dict:
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}",
                                               "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 - fixed https API host
        return json.load(resp)


def main() -> int:
    token, repo = os.environ["GH_TOKEN"], os.environ["REPO"]
    event, hours = os.environ.get("EVENT", ""), float(os.environ.get("THROTTLE_HOURS", "3"))
    api = f"https://api.github.com/repos/{repo}/actions"
    try:
        runs = _get(f"{api}/workflows/keep-app-awake.yml/runs?status=success&per_page={MAX_RUNS}", token)["workflow_runs"]
        last = last_verified_visit(runs, lambda r: _get(f"{api}/runs/{r['id']}/jobs", token)["jobs"])
    except Exception as exc:  # unknown state: visit (an extra visit is harmless, a missed one is not)
        print(f"could not read previous runs ({type(exc).__name__}); visiting", file=sys.stderr)
        last = None
    visit = should_visit(datetime.now(UTC), last, event, hours)
    print(f"last verified visit: {last}; visit now: {visit}")
    with open(os.environ.get("GITHUB_OUTPUT", os.devnull), "a", encoding="utf-8") as fh:
        fh.write(f"visit={'true' if visit else 'false'}\nlast_visit={last.isoformat() if last else ''}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
