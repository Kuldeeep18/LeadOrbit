#!/usr/bin/env python3
"""
LeadOrbit Community & Maintainer Automation.

Enforces repository contribution rules for Winter of Code Social (WoCS):
1. Issue comments:
   - Welcomes new contributors who haven't contributed yet.
   - Fast auto-assignment when a user requests assignment (/assign, assign/, /claim, etc.):
       * Stargazers get priority assignment (including bumping a non-stargazer hold that has no open PR yet, and winning ties in waiting queues).
       * Non-stargazers may still be assigned to an open unassigned issue, with a polite reminder to kindly star the repo for quick merging and priority assignment.
       * The issue is open and unassigned (or held > 24h with no open linked PR, or held by a non-stargazer without an open PR when a stargazer requests it).
       * If they already hold another open assigned issue with no open linked PR, that earlier assignment is cancelled and switched to the new issue (1 issue at a time).
   - Releases/reassigns open issues held >= ISSUE_HOLD_TIMEOUT_HOURS (24h) without an open linked PR.
2. Pull requests:
   - Evaluates open PRs created on or after ACTIVE_EPOCH_ISO (2026-11-01T00:00:00Z).
   - Verifies author starred the repository (posts a reminder once if not).
   - Verifies an open/linked issue exists (`Closes #...`) and respects assignment.
   - Verifies CI checks pass and PR is clean/mergeable (no `hold` / `do-not-merge` label).
   - Enforces the maximum 2 merged PRs per contributor per UTC day rule.
   - Applies `wocs` + `level 1` / `level 2` / `level 3` labels from the linked issue (when auto-merge is explicitly enabled).
   - Auto-merge is disabled by default (`LEADORBIT_AUTO_MERGE=false`): once all checks pass, posts a ready-for-review comment for a human maintainer to label and merge so every WOCS contribution counts on the leaderboard.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
import re
import subprocess
import sys
import time
from typing import Any


DEFAULT_REPO = os.environ.get("GITHUB_REPOSITORY", "Kuldeeep18/LeadOrbit")
ACTIVE_EPOCH_ISO = os.environ.get("LEADORBIT_ACTIVE_EPOCH", "2026-11-01T00:00:00Z")
WORKFLOW_CUTOFF_ISO = os.environ.get("LEADORBIT_WORKFLOW_CUTOFF", "2026-11-27T14:35:00Z")
MAX_MERGES_PER_DAY = int(os.environ.get("LEADORBIT_MAX_PRS_PER_DAY", "2"))
AUTO_MERGE_ENABLED = os.environ.get("LEADORBIT_AUTO_MERGE", "false").strip().lower() == "true"
ISSUE_HOLD_TIMEOUT_HOURS = int(os.environ.get("LEADORBIT_ISSUE_HOLD_HOURS", "24"))
REQUIRED_CI_CHECK_NAMES = tuple(
    name.strip()
    for name in os.environ.get("LEADORBIT_REQUIRED_CHECKS", "backend-tests,frontend-checks").split(",")
    if name.strip()
)
ADVISORY_CHECK_SUBSTRINGS = ("coderabbit",)
MIN_PR_BODY_LENGTH = 15
BLOCKING_LABELS = frozenset({"hold", "do-not-merge", "wip", "needs-human-review"})
BOT_LOGINS = frozenset({"github-actions", "github-actions[bot]", "web-flow", "coderabbitai[bot]", "dependabot[bot]"})

ASSIGN_COMMAND_RE = re.compile(
    r"(?:^|\s)(?:/assign|assign/|/claim|claim/)(?:\s|$|[.,!?])",
    re.IGNORECASE,
)
UNASSIGN_COMMAND_RE = re.compile(
    r"(?:^|\s)(?:/unassign|unassign/|unassign\s+me)(?:\s|$|[.,!?])",
    re.IGNORECASE,
)
ASSIGN_PHRASE_RE = re.compile(
    r"\b(?:please\s+assign|assign\s+(?:(?:this|the)\s+)?(?:issue\s+|it\s+)?to\s+me|assign\s+me|"
    r"i(?:'d| would)\s+like\s+to\s+(?:take|work\s+on)|can\s+i\s+(?:work\s+on|take)|"
    r"want\s+to\s+work\s+on)\b",
    re.IGNORECASE,
)
NEGATIVE_ASSIGN_RE = re.compile(r"\b(?:do\s+not|don't|unassign|already\s+assigned)\b", re.IGNORECASE)

ISSUE_LINK_RE = re.compile(
    r"(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s*:?\s+"
    r"(?:https?://github\.com/[^/\s]+/[^/\s]+/issues/|#)(\d+)\b",
    re.IGNORECASE,
)
TITLE_ISSUE_RE = re.compile(r"\(#(\d+)\)")
TRANSIENT_GH_ERROR_TERMS = ("502", "503", "504", "bad gateway", "timed out", "timeout", "eof")


class GitHubClient:
    """Thin wrapper over `gh` CLI so API calls are easily testable."""

    def __init__(
        self,
        repo: str = DEFAULT_REPO,
        dry_run: bool = False,
        extra_stargazers: set[str] | None = None,
    ):
        self.repo = repo
        self.dry_run = dry_run
        self._extra_stargazers = {u.strip().lower() for u in (extra_stargazers or ()) if u and u.strip()}
        self._stargazers_cache: set[str] | None = None
        self._contributors_cache: set[str] | None = None
        self._repo_owner: str = repo.split("/", 1)[0].lower()

    def wait_seconds(self, seconds: float) -> None:
        if seconds > 0:
            time.sleep(seconds)

    def run_gh(self, args: list[str]) -> str:
        cmd = ["gh"] + args
        res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8")
        if res.returncode != 0:
            raise RuntimeError(f"Command {' '.join(cmd)} failed: {res.stderr.strip()}")
        return res.stdout

    def run_gh_retry(self, args: list[str], attempts: int = 3) -> str:
        last_err: RuntimeError | None = None
        for attempt in range(attempts):
            try:
                return self.run_gh(args)
            except RuntimeError as exc:
                last_err = exc
                msg = str(exc).lower()
                if attempt + 1 >= attempts or not any(term in msg for term in TRANSIENT_GH_ERROR_TERMS):
                    raise
                self.wait_seconds(2 * (attempt + 1))
        assert last_err is not None
        raise last_err

    def api_json(self, endpoint: str, paginate: bool = False) -> Any:
        args = ["api"]
        if paginate:
            args.append("--paginate")
            # Ensure paginated array merges cleanly via --slurp if needed, or jq
            args.extend(["--slurp", endpoint])
            raw = self.run_gh_retry(args)
            pages = json.loads(raw) if raw.strip() else []
            merged: list[Any] = []
            for page in pages:
                if isinstance(page, list):
                    merged.extend(page)
                elif isinstance(page, dict):
                    merged.append(page)
            return merged
        args.append(endpoint)
        raw = self.run_gh_retry(args)
        return json.loads(raw) if raw.strip() else None

    def get_stargazers(self) -> set[str]:
        if self._stargazers_cache is None:
            raw = self.run_gh_retry(["api", "--paginate", f"repos/{self.repo}/stargazers", "--jq", ".[].login"])
            self._stargazers_cache = {line.strip().lower() for line in raw.splitlines() if line.strip()}
            self._stargazers_cache.update(self._extra_stargazers)
        return self._stargazers_cache

    def is_stargazer(self, username: str) -> bool:
        return username.lower() in self.get_stargazers()

    def get_contributors(self) -> set[str]:
        if self._contributors_cache is None:
            try:
                raw = self.run_gh(["api", "--paginate", f"repos/{self.repo}/contributors", "--jq", ".[].login"])
                self._contributors_cache = {line.strip().lower() for line in raw.splitlines() if line.strip()}
            except RuntimeError:
                self._contributors_cache = set()
        return self._contributors_cache

    def has_raised_pr(self, username: str) -> bool:
        try:
            raw = self.run_gh([
                "api",
                f"search/issues?q=repo:{self.repo}+type:pr+author:{username}",
                "--jq",
                ".total_count",
            ])
            return int(raw.strip() or "0") > 0
        except (RuntimeError, ValueError):
            return False

    def get_issue(self, issue_number: int) -> dict[str, Any] | None:
        try:
            return self.api_json(f"repos/{self.repo}/issues/{issue_number}")
        except RuntimeError:
            return None

    def get_issue_comments(self, issue_number: int) -> list[dict[str, Any]]:
        try:
            data = self.api_json(f"repos/{self.repo}/issues/{issue_number}/comments", paginate=True)
            return data if isinstance(data, list) else []
        except RuntimeError:
            return []

    def get_open_assigned_issues(self, username: str) -> list[dict[str, Any]]:
        items = self.api_json(f"repos/{self.repo}/issues?state=open&assignee={username}&per_page=100") or []
        return [item for item in items if "pull_request" not in item]

    def get_open_issues(self) -> list[dict[str, Any]]:
        items = self.api_json(f"repos/{self.repo}/issues?state=open&per_page=100", paginate=True) or []
        return [item for item in items if isinstance(item, dict) and "pull_request" not in item]

    def get_issue_events(self, issue_number: int) -> list[dict[str, Any]]:
        try:
            data = self.api_json(f"repos/{self.repo}/issues/{issue_number}/events", paginate=True)
            return data if isinstance(data, list) else []
        except RuntimeError:
            return []

    def assign_issue(self, issue_number: int, username: str) -> None:
        if self.dry_run:
            print(f"[DRY-RUN] Assign #{issue_number} to @{username}")
            return
        self.run_gh(["issue", "edit", str(issue_number), "--repo", self.repo, "--add-assignee", username])

    def unassign_issue(self, issue_number: int, username: str) -> None:
        if self.dry_run:
            print(f"[DRY-RUN] Unassign @{username} from #{issue_number}")
            return
        self.run_gh(["issue", "edit", str(issue_number), "--repo", self.repo, "--remove-assignee", username])

    def post_comment(self, number: int, body: str) -> None:
        if self.dry_run:
            first_line = body.strip().splitlines()[0] if body.strip() else ""
            print(f"[DRY-RUN] Comment on #{number}: {first_line}")
            return
        self.run_gh(["issue", "comment", str(number), "--repo", self.repo, "--body", body])

    def get_open_prs(self, limit: int = 50) -> list[dict[str, Any]]:
        # Omit computed mergeability/rollup fields here so GraphQL won't 502 on 100+ stale PRs.
        raw = self.run_gh_retry([
            "pr", "list", "--repo", self.repo, "--state", "open", "--limit", str(limit),
            "--json", "number,title,author,body,createdAt,isDraft,labels,headRefOid",
        ])
        return json.loads(raw)

    def get_pr(self, pr_number: int) -> dict[str, Any] | None:
        try:
            raw = self.run_gh_retry([
                "pr", "view", str(pr_number), "--repo", self.repo,
                "--json", "number,title,author,body,state,createdAt,isDraft,mergeable,mergeStateStatus,labels,headRefOid",
            ])
            return json.loads(raw)
        except RuntimeError:
            return None

    def get_merged_prs_today_count(self, username: str, utc_day: str) -> int:
        raw = self.run_gh_retry([
            "pr", "list", "--repo", self.repo, "--state", "merged", "--author", username,
            "--limit", "20", "--json", "number,mergedAt",
        ])
        prs = json.loads(raw)
        return sum(1 for pr in prs if (pr.get("mergedAt") or "").startswith(utc_day))

    def get_check_runs(self, commit_sha: str) -> list[dict[str, Any]]:
        if not commit_sha:
            return []
        try:
            data = self.api_json(f"repos/{self.repo}/commits/{commit_sha}/check-runs")
            return data.get("check_runs", []) if isinstance(data, dict) else []
        except RuntimeError:
            return []

    def get_workflow_runs(self, commit_sha: str) -> list[dict[str, Any]]:
        if not commit_sha:
            return []
        try:
            data = self.api_json(f"repos/{self.repo}/actions/runs?head_sha={commit_sha}")
            return data.get("workflow_runs", []) if isinstance(data, dict) else []
        except RuntimeError:
            return []

    def add_labels(self, number: int, labels: list[str]) -> None:
        if not labels:
            return
        if self.dry_run:
            print(f"[DRY-RUN] Add labels {labels} to #{number}")
            return
        self.run_gh(["pr", "edit", str(number), "--repo", self.repo, "--add-label", ",".join(labels)])

    def merge_pr(self, pr_number: int) -> None:
        if self.dry_run:
            print(f"[DRY-RUN] Merge PR #{pr_number}")
            return
        self.run_gh(["pr", "merge", str(pr_number), "--repo", self.repo, "--merge"])

    def close_issue(self, issue_number: int) -> None:
        if self.dry_run:
            print(f"[DRY-RUN] Close linked issue #{issue_number}")
            return
        self.run_gh([
            "api",
            "-X",
            "PATCH",
            f"repos/{self.repo}/issues/{issue_number}",
            "-f",
            "state=closed",
            "-f",
            "state_reason=completed",
        ])


def is_bot_user(username: str, user_type: str = "User") -> bool:
    return (
        not username
        or user_type == "Bot"
        or username.lower() in BOT_LOGINS
        or username.lower().endswith("[bot]")
    )


def wants_issue_assignment(comment_body: str) -> bool:
    text = (comment_body or "").strip()
    if not text or NEGATIVE_ASSIGN_RE.search(text):
        return False
    return bool(ASSIGN_COMMAND_RE.search(text) or ASSIGN_PHRASE_RE.search(text))


def wants_issue_unassignment(comment_body: str) -> bool:
    text = (comment_body or "").strip()
    return bool(text and UNASSIGN_COMMAND_RE.search(text))


def extract_linked_issue_numbers(pr_body: str, pr_title: str = "") -> list[int]:
    """Extract issue numbers referenced via `Closes #N`, `Fixes #N`, `Resolves #N`, or `(#N)` in title."""
    numbers: list[int] = []
    seen: set[int] = set()
    for match in ISSUE_LINK_RE.finditer(pr_body or ""):
        num = int(match.group(1))
        if num not in seen:
            seen.add(num)
            numbers.append(num)
    for match in TITLE_ISSUE_RE.finditer(pr_title or ""):
        num = int(match.group(1))
        if num not in seen:
            seen.add(num)
            numbers.append(num)
    return numbers


def validate_wocs_merge_labels(label_names: list[str]) -> tuple[bool, str]:
    """Verify exact WOCS pre-merge labels (`wocs` + exactly one `level 1`/`level 2`/`level 3`)."""
    exact = set(label_names)
    has_wocs = "wocs" in exact
    levels = [lbl for lbl in ("level 1", "level 2", "level 3") if lbl in exact]
    if not has_wocs:
        return False, "Missing exact lowercase label `wocs`."
    if len(levels) == 0:
        return False, "Missing exact level label (`level 1`, `level 2`, or `level 3`)."
    if len(levels) > 1:
        return False, f"Multiple level labels found ({', '.join(levels)}); keep exactly one."
    return True, levels[0]


def infer_level_label(issue: dict[str, Any] | None) -> str:
    """Map an issue's labels or title difficulty tag to `level 1`, `level 2`, or `level 3`."""
    if not issue:
        return "level 1"
    label_names = {str(lbl.get("name", "")).lower() for lbl in issue.get("labels", [])}
    title = str(issue.get("title", "")).lower()

    if any(k in label_names for k in ("level 3", "level:advanced", "level:critical", "challenging")) or "[advanced]" in title or "[hard]" in title:
        return "level 3"
    if any(k in label_names for k in ("level 2", "level:intermediate")) or "[intermediate]" in title or "[medium]" in title:
        return "level 2"
    return "level 1"


def has_comment_marker(comments: list[dict[str, Any]], marker: str) -> bool:
    return any(marker in (c.get("body") or "") for c in comments)


def parse_iso_datetime(value: str | None) -> datetime | None:
    raw = (value or "").strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def get_issue_assigned_at(
    client: Any,
    issue: dict[str, Any],
    assignee: str,
    comments: list[dict[str, Any]],
) -> datetime | None:
    """Return the latest assignment UTC timestamp for `assignee` on `issue`."""
    target = assignee.lower()
    issue_num = issue["number"]

    events = client.get_issue_events(issue_num)
    latest_event_ts: datetime | None = None
    for event in events:
        if event.get("event") != "assigned":
            continue
        ev_user = ((event.get("assignee") or {}).get("login") or "").lower()
        if ev_user != target:
            continue
        ts = parse_iso_datetime(event.get("created_at"))
        if ts and (latest_event_ts is None or ts > latest_event_ts):
            latest_event_ts = ts
    if latest_event_ts is not None:
        return latest_event_ts

    # Fallback to our assignment bot marker comment timestamp when events are unavailable.
    marker = f"<!-- leadorbit-bot:assigned:@{target} -->"
    latest_comment_ts: datetime | None = None
    for comment in comments:
        if marker not in (comment.get("body") or ""):
            continue
        ts = parse_iso_datetime(comment.get("created_at"))
        if ts and (latest_comment_ts is None or ts > latest_comment_ts):
            latest_comment_ts = ts
    return latest_comment_ts


def assignee_has_open_pr_for_issue(
    open_prs: list[dict[str, Any]],
    issue_number: int,
    username: str,
) -> bool:
    """True when `username` has an open PR explicitly linking `issue_number`."""
    target = username.lower()
    for pr in open_prs:
        author = ((pr.get("author") or {}).get("login") or "").lower()
        if author != target:
            continue
        linked = extract_linked_issue_numbers(pr.get("body") or "", pr.get("title") or "")
        if issue_number in linked:
            return True
    return False


def find_stale_assignees(
    client: Any,
    issue: dict[str, Any],
    comments: list[dict[str, Any]],
    open_prs: list[dict[str, Any]],
    *,
    now: datetime | None = None,
    hold_hours: int = ISSUE_HOLD_TIMEOUT_HOURS,
) -> tuple[list[str], datetime | None]:
    """Return (stale_assignee_logins, latest_stale_assigned_at) when hold_hours elapsed without an open PR."""
    if hold_hours <= 0:
        return [], None
    now = now or datetime.now(timezone.utc)
    issue_num = issue["number"]
    cutoff = timedelta(hours=hold_hours)

    stale: list[str] = []
    latest_stale_at: datetime | None = None
    for assignee in issue.get("assignees", []):
        login = (assignee.get("login") or "").strip()
        if not login:
            continue
        if assignee_has_open_pr_for_issue(open_prs, issue_num, login):
            continue
        assigned_at = get_issue_assigned_at(client, issue, login, comments)
        if assigned_at is None:
            continue
        if now - assigned_at >= cutoff:
            stale.append(login)
            if latest_stale_at is None or assigned_at > latest_stale_at:
                latest_stale_at = assigned_at
    return stale, latest_stale_at


def _build_assigned_comment(
    issue_number: int,
    username: str,
    *,
    is_starred: bool = True,
    previous_holders: list[str] | None = None,
    priority_bumped: list[str] | None = None,
    switched_from: list[int] | None = None,
) -> str:
    marker = f"<!-- leadorbit-bot:assigned:@{username.lower()} -->"
    handoff_note = ""
    if previous_holders:
        prev_mentions = ", ".join(f"@{u}" for u in previous_holders)
        handoff_note += (
            f"*(Released after being held over {ISSUE_HOLD_TIMEOUT_HOURS}h without an open PR by {prev_mentions}.)*\n\n"
        )
    if priority_bumped:
        bumped_mentions = ", ".join(f"@{u}" for u in priority_bumped)
        handoff_note += (
            f"*(Assigned under **stargazer priority** — {bumped_mentions} had not starred the repo or opened a PR yet. "
            "Kindly ⭐ star the repo for quick merging and priority assignment!)*\n\n"
        )
    if switched_from:
        prev_issues = ", ".join(f"#{n}" for n in switched_from)
        handoff_note += (
            f"*(Your previous assignment on {prev_issues} without an open PR was automatically cancelled and switched here.)*\n\n"
        )
    if is_starred:
        lead_line = "You have been **assigned** to this issue! ✅ (Repository ⭐ star verified — thank you!)\n\n"
    else:
        lead_line = (
            "You have been **assigned** to this issue!\n\n"
            "⭐ **Quick Merging & Priority Assignment Notice:**\n"
            "Kindly ⭐ **star** the repository for **quick merging** and **priority assignment**! "
            "Please note that **stargazers receive priority** — if a stargazer requests this issue before you open a PR, "
            "it may be reassigned to them, and stargazer PRs are prioritized for review and merging.\n\n"
        )
    return (
        f"{marker}\n"
        f"Hi @{username} 👋\n\n"
        f"{handoff_note}"
        f"{lead_line}"
        "Before opening your Pull Request:\n"
        "- 🍴 Work on a dedicated branch from your fork (never commit directly to `main`)\n"
        "- 🧪 Test your changes locally and verify every line yourself (no purely automated/AI-dumped PRs)\n"
        f"- 🔗 Include `Closes #{issue_number}` in your PR description\n"
        f"- ⏳ Submit a PR within **{ISSUE_HOLD_TIMEOUT_HOURS} hours** (1 day), otherwise the issue may be reassigned to another contributor\n"
        "- ⏱️ Note our **max 2 PRs merged per day** limit per contributor\n\n"
        "Happy coding! 🚀"
    )


def _post_stale_unassigned_comment(
    client: Any,
    issue_number: int,
    stale_logins: list[str],
    *,
    hold_hours: int = ISSUE_HOLD_TIMEOUT_HOURS,
    open_for_assign: bool = False,
) -> None:
    prev_mentions = ", ".join(f"@{u}" for u in stale_logins)
    suffix = (
        "\n\nAny contributor without another active issue can comment `/assign` to pick it up (⭐ stargazers get priority!)."
        if open_for_assign
        else ""
    )
    client.post_comment(
        issue_number,
        f"<!-- leadorbit-bot:stale-unassigned:{issue_number} -->\n"
        f"Hi {prev_mentions} 👋 — this issue was held for over **{hold_hours} hours** (1 day) without an open linked PR, "
        f"so it has been **unassigned** to keep issues moving.{suffix}",
    )


def _find_waiting_eligible_requester(
    client: Any,
    issue_number: int,
    comments: list[dict[str, Any]],
    *,
    after: datetime | None,
    exclude_users: set[str],
    stargazers_only: bool = False,
) -> str | None:
    """Return earliest waiting eligible requester after `after`, always prioritizing stargazers."""
    non_star_fallback: str | None = None
    for comment in comments:
        user = comment.get("user") or {}
        login = (user.get("login") or "").strip()
        user_type = user.get("type") or "User"
        if is_bot_user(login, user_type) or login.lower() == client._repo_owner:
            continue
        if login.lower() in exclude_users:
            continue
        ts = parse_iso_datetime(comment.get("created_at"))
        if after is not None and ts is not None and ts <= after:
            continue
        if not wants_issue_assignment(comment.get("body") or ""):
            continue
        starred = client.is_stargazer(login)
        if not starred and (stargazers_only or non_star_fallback is not None):
            continue
        other_assigned = [i for i in client.get_open_assigned_issues(login) if i.get("number") != issue_number]
        if other_assigned:
            continue
        if starred:
            return login
        non_star_fallback = login
    return non_star_fallback


def release_stale_issue_assignments(
    client: Any,
    *,
    open_prs: list[dict[str, Any]] | None = None,
    now: datetime | None = None,
    hold_hours: int = ISSUE_HOLD_TIMEOUT_HOURS,
) -> tuple[int, int]:
    """Unassign issues held >= hold_hours without an open PR, and assign to the next eligible requester if waiting."""
    if hold_hours <= 0:
        return 0, 0
    now = now or datetime.now(timezone.utc)
    assigned_issues = [i for i in client.get_open_issues() if i.get("assignees")]
    if not assigned_issues:
        return 0, 0

    if open_prs is None:
        open_prs = client.get_open_prs(limit=200)

    released_count = 0
    reassigned_count = 0
    for issue in sorted(assigned_issues, key=lambda item: item.get("number", 0)):
        num = issue["number"]
        assignees = [a.get("login", "") for a in issue.get("assignees", []) if a.get("login")]
        comments = client.get_issue_comments(num)
        stale_logins, latest_stale_at = find_stale_assignees(
            client, issue, comments, open_prs, now=now, hold_hours=hold_hours,
        )
        if not stale_logins or len(stale_logins) < len(assignees):
            continue

        for login in stale_logins:
            client.unassign_issue(num, login)
        released_count += 1

        next_member = _find_waiting_eligible_requester(
            client,
            num,
            comments,
            after=latest_stale_at,
            exclude_users={u.lower() for u in stale_logins},
        )
        if next_member:
            client.assign_issue(num, next_member)
            client.post_comment(
                num,
                _build_assigned_comment(
                    num,
                    next_member,
                    is_starred=client.is_stargazer(next_member),
                    previous_holders=stale_logins,
                ),
            )
            reassigned_count += 1
        else:
            _post_stale_unassigned_comment(client, num, stale_logins, hold_hours=hold_hours, open_for_assign=True)
    return released_count, reassigned_count


def evaluate_ci_checks(
    check_runs: list[dict[str, Any]],
    required_checks: tuple[str, ...] = REQUIRED_CI_CHECK_NAMES,
) -> tuple[bool, str]:
    """Ensure required CI check runs completed with success and no repo check failed."""
    by_name: dict[str, dict[str, Any]] = {}
    for run in check_runs:
        name = str(run.get("name") or "")
        lowered = name.lower()
        # Ignore our own automation workflow and advisory third-party bots.
        if "community automation" in lowered or any(sub in lowered for sub in ADVISORY_CHECK_SUBSTRINGS):
            continue
        by_name[name] = run

    for name, run in by_name.items():
        status = run.get("status")
        conclusion = run.get("conclusion")
        if status != "completed":
            return False, f"CI check '{name}' is still {status}."
        if conclusion not in ("success", "neutral", "skipped"):
            return False, f"CI check '{name}' finished with conclusion '{conclusion}'."

    for req in required_checks:
        run = by_name.get(req)
        if not run:
            return False, f"Required CI check '{req}' has not reported yet."
        if run.get("status") != "completed" or run.get("conclusion") != "success":
            return False, f"Required CI check '{req}' status={run.get('status')} conclusion={run.get('conclusion')}."

    return True, "All CI checks passed."


def handle_issue_comment(
    client: GitHubClient,
    issue_number: int,
    commenter: str,
    commenter_type: str,
    comment_body: str,
    *,
    now: datetime | None = None,
) -> None:
    if is_bot_user(commenter, commenter_type):
        print(f"Skipping bot comment by @{commenter}.")
        return

    if commenter.lower() == client._repo_owner:
        print(f"Skipping maintainer comment by @{commenter}.")
        return

    issue = client.get_issue(issue_number)
    if not issue or "pull_request" in issue or issue.get("state") != "open":
        print(f"Issue #{issue_number} is closed or a PR. Skipping.")
        return

    comments = client.get_issue_comments(issue_number)
    is_starred = client.is_stargazer(commenter)
    asks_unassign = wants_issue_unassignment(comment_body)
    asks_assign = not asks_unassign and wants_issue_assignment(comment_body)

    # 1. Welcome first-time commenters who haven't contributed yet (unless they are about to get an assign message).
    contributors = client.get_contributors()
    is_newcomer = (
        commenter.lower() not in contributors
        and not client.has_raised_pr(commenter)
    )
    welcome_marker = f"<!-- leadorbit-bot:welcome:@{commenter.lower()} -->"
    legacy_welcome = f"Hi @{commenter}, **LeadOrbit Bot** here!"
    already_welcomed = has_comment_marker(comments, welcome_marker) or any(legacy_welcome in (c.get("body") or "") for c in comments)

    if is_newcomer and not asks_assign and not asks_unassign and not already_welcomed:
        client.post_comment(
            issue_number,
            f"{welcome_marker}\n"
            f"👋 Hi @{commenter}, **LeadOrbit Bot** here!\n\n"
            "Welcome to **LeadOrbit**! Before starting:\n\n"
            "- ⭐ **Star** this repository\n"
            "- 🍴 **Fork** the repository\n"
            "- 📖 Read the [CONTRIBUTING.md](https://github.com/Kuldeeep18/LeadOrbit/blob/main/CONTRIBUTING.md) guide\n\n"
            "Want to work on this issue? Kindly ⭐ **star** the repo for **quick merging** and **priority assignment**, "
            "and comment `/assign` to pick it up (one open issue per contributor at a time)!\n\n"
            "Happy coding! 🚀",
        )
        return

    assignees = [a.get("login", "") for a in issue.get("assignees", []) if a.get("login")]
    if asks_unassign:
        if any(a.lower() == commenter.lower() for a in assignees):
            client.unassign_issue(issue_number, commenter)
            client.post_comment(
                issue_number,
                f"<!-- leadorbit-bot:unassigned:@{commenter.lower()} -->\n"
                f"Hi @{commenter} 👋 — you have been **unassigned** from issue #{issue_number}.\n\n"
                "Feel free to comment `/assign` on another open unassigned issue whenever you're ready! 🚀",
            )
        else:
            print(f"@{commenter} is not assigned to #{issue_number}; ignoring unassign.")
        return

    if not asks_assign:
        print(f"Comment by @{commenter} on #{issue_number} is not an assignment request.")
        return

    # 2. Handle assignment request.
    if any(a.lower() == commenter.lower() for a in assignees):
        print(f"@{commenter} is already assigned to #{issue_number}.")
        return

    previous_holders: list[str] = []
    latest_stale_at: datetime | None = None
    priority_bump_candidates: list[str] = []
    open_prs: list[dict[str, Any]] | None = None
    if assignees:
        open_prs = client.get_open_prs(limit=200)
        stale_logins, latest_stale_at = find_stale_assignees(client, issue, comments, open_prs, now=now)
        if stale_logins and len(stale_logins) == len(assignees):
            for login in stale_logins:
                client.unassign_issue(issue_number, login)
            previous_holders = stale_logins
            assignees = []
        elif (
            is_starred
            and all(not client.is_stargazer(a) for a in assignees)
            and not any(assignee_has_open_pr_for_issue(open_prs, issue_number, a) for a in assignees)
        ):
            # Stargazers take priority assignment over non-stargazers who haven't opened a PR yet
            # (deferred until after confirming the requester has no blocking active-PR issue).
            priority_bump_candidates = list(assignees)
        else:
            marker = f"<!-- leadorbit-bot:already-assigned:@{commenter.lower()} -->"
            if not has_comment_marker(comments, marker):
                assignee_list = ", ".join(f"@{a}" for a in assignees)
                star_tip = (
                    "\n\nKindly ⭐ **star** the repo for **quick merging** and **priority assignment**!"
                    if not is_starred
                    else ""
                )
                client.post_comment(
                    issue_number,
                    f"{marker}\n"
                    f"Hi @{commenter} 👋 — this issue is already assigned to {assignee_list}. "
                    f"Please pick another open unassigned issue so everyone has a fair chance to contribute! "
                    f"(Assigned issues held over **{ISSUE_HOLD_TIMEOUT_HOURS} hours** without an open PR are automatically released.)"
                    f"{star_tip}",
                )
            return

    if not is_starred and previous_holders:
        waiting_stargazer = _find_waiting_eligible_requester(
            client,
            issue_number,
            comments,
            after=latest_stale_at,
            exclude_users={u.lower() for u in previous_holders} | {commenter.lower()},
            stargazers_only=True,
        )
        if waiting_stargazer:
            client.assign_issue(issue_number, waiting_stargazer)
            client.post_comment(
                issue_number,
                _build_assigned_comment(
                    issue_number,
                    waiting_stargazer,
                    is_starred=True,
                    previous_holders=previous_holders,
                ),
            )
            marker = f"<!-- leadorbit-bot:already-assigned:@{commenter.lower()} -->"
            if not has_comment_marker(comments, marker):
                client.post_comment(
                    issue_number,
                    f"{marker}\n"
                    f"Hi @{commenter} 👋 — waiting repository stargazer @{waiting_stargazer} received **priority assignment** here.\n\n"
                    "Kindly ⭐ **star** the repo for **quick merging** and **priority assignment**, and feel free to comment `/assign` on another open unassigned issue!",
                )
            return

    open_assigned = [i for i in client.get_open_assigned_issues(commenter) if i.get("number") != issue_number]
    switched_from: list[int] = []
    if open_assigned:
        if open_prs is None:
            open_prs = client.get_open_prs(limit=200)
        with_pr = [i for i in open_assigned if assignee_has_open_pr_for_issue(open_prs, i["number"], commenter)]
        without_pr = [i for i in open_assigned if not assignee_has_open_pr_for_issue(open_prs, i["number"], commenter)]
        if with_pr:
            if previous_holders:
                _post_stale_unassigned_comment(client, issue_number, previous_holders, open_for_assign=True)
            marker = f"<!-- leadorbit-bot:one-issue-limit:@{commenter.lower()} -->"
            if not has_comment_marker(comments, marker):
                existing_nums = ", ".join(f"#{i['number']}" for i in with_pr[:3])
                client.post_comment(
                    issue_number,
                    f"{marker}\n"
                    f"Hi @{commenter} 👋 — you already have an open assigned issue with an active PR ({existing_nums}).\n\n"
                    "To keep contributions fair across the community, we assign **one issue at a time**. "
                    "Please finish that PR first, and then comment `/assign` here!",
                )
            return
        for old_issue in without_pr:
            old_num = old_issue["number"]
            client.unassign_issue(old_num, commenter)
            switched_from.append(old_num)
            client.post_comment(
                old_num,
                f"<!-- leadorbit-bot:switched-from:@{commenter.lower()}:{issue_number} -->\n"
                f"Hi @{commenter} 👋 — because you requested assignment on **#{issue_number}** without an open PR here, "
                f"your assignment on **#{old_num}** has been automatically **cancelled** so another contributor can pick it up.\n\n"
                "*(Per our 1-issue-at-a-time rule in `MERGING_RULES.md`.)*",
            )

    priority_bumped: list[str] = []
    for old_holder in priority_bump_candidates:
        client.unassign_issue(issue_number, old_holder)
        priority_bumped.append(old_holder)

    # Eligible! Assign immediately.
    client.assign_issue(issue_number, commenter)
    assigned_marker = f"<!-- leadorbit-bot:assigned:@{commenter.lower()} -->"
    if previous_holders or priority_bumped or switched_from or not has_comment_marker(comments, assigned_marker):
        client.post_comment(
            issue_number,
            _build_assigned_comment(
                issue_number,
                commenter,
                is_starred=is_starred,
                previous_holders=previous_holders or None,
                priority_bumped=priority_bumped or None,
                switched_from=switched_from or None,
            ),
        )


def evaluate_pr(
    client: GitHubClient,
    pr: dict[str, Any],
    merged_today_cache: dict[str, int],
    utc_day: str,
) -> bool:
    """Evaluate one open PR against all repo rules; returns True if merged."""
    pr_num = pr["number"]
    author = (pr.get("author") or {}).get("login", "")
    author_type = "Bot" if (pr.get("author") or {}).get("is_bot") else "User"
    created_at = pr.get("createdAt") or ""

    if is_bot_user(author, author_type):
        print(f"PR #{pr_num}: skipping bot author @{author}.")
        return False

    if created_at and created_at < ACTIVE_EPOCH_ISO:
        print(f"PR #{pr_num}: created before active epoch ({created_at} < {ACTIVE_EPOCH_ISO}); skipping.")
        return False

    if pr.get("isDraft"):
        print(f"PR #{pr_num}: draft PR; skipping.")
        return False

    pr_labels = {str(lbl.get("name", "")).lower() for lbl in pr.get("labels", [])}
    if pr_labels & BLOCKING_LABELS:
        print(f"PR #{pr_num}: has blocking label {pr_labels & BLOCKING_LABELS}; skipping.")
        return False

    comments = client.get_issue_comments(pr_num)

    # Rule 1: Stargazer check
    if author.lower() != client._repo_owner and not client.is_stargazer(author):
        marker = f"<!-- leadorbit-bot:pr-star-required:@{author.lower()} -->"
        already_notified = (
            has_comment_marker(comments, marker)
            or any("We noticed that you haven't starred the repository yet" in (c.get("body") or "") for c in comments)
        )
        if not already_notified:
            client.post_comment(
                pr_num,
                f"{marker}\n"
                f"Hi @{author} 👋\n\n"
                "**LeadOrbit Bot here!**\n\n"
                "Thanks for opening a pull request and contributing to the project.\n\n"
                "⭐ **Repository Star Encouraged for Quick Merging**:\n"
                "We noticed that you haven't starred the repository yet. Kindly ⭐ **star** the repository for **quick merging** and **priority assignment** — "
                "once you've starred it, the workflow will automatically detect your star "
                "(or you can comment on this PR to trigger an instant re-check) and prioritize your PR for review and merging!\n\n"
                "Thanks for contributing! 🚀",
            )
        else:
            print(f"PR #{pr_num}: @{author} still has not starred (already reminded).")
        return False

    # Rule 2: Issue-first check (must reference a valid issue; cannot hijack someone else's assigned issue)
    is_pre_cutoff = bool(created_at and created_at < WORKFLOW_CUTOFF_ISO)
    linked_nums = extract_linked_issue_numbers(pr.get("body") or "", pr.get("title") or "")
    linked_issue: dict[str, Any] | None = None
    for num in linked_nums:
        candidate = client.get_issue(num)
        if candidate and "pull_request" not in candidate:
            linked_issue = candidate
            break

    if not is_pre_cutoff and not linked_issue and author.lower() != client._repo_owner:
        marker = f"<!-- leadorbit-bot:missing-issue:{pr.get('headRefOid', '')[:12]} -->"
        if not has_comment_marker(comments, marker):
            client.post_comment(
                pr_num,
                f"{marker}\n"
                f"Hi @{author} 👋\n\n"
                "Per our [CONTRIBUTING.md](https://github.com/Kuldeeep18/LeadOrbit/blob/main/CONTRIBUTING.md) **Issue-First Workflow**, "
                "every Pull Request must reference an open, approved issue (for example `Closes #123` in the PR description).\n\n"
                "Please open an issue first or get assigned to an existing issue, then update your PR description with `Closes #<issue-number>`.",
            )
        return False

    if linked_issue and author.lower() != client._repo_owner:
        if linked_issue.get("state") != "open":
            marker = f"<!-- leadorbit-bot:closed-issue:{linked_issue['number']} -->"
            if not has_comment_marker(comments, marker):
                client.post_comment(
                    pr_num,
                    f"{marker}\n"
                    f"Hi @{author} 👋 — linked issue #{linked_issue['number']} is already **closed**.\n\n"
                    "Please open a new issue or reference an active open issue before requesting review/merge.",
                )
            return False
        issue_assignees = [a.get("login", "").lower() for a in linked_issue.get("assignees", []) if a.get("login")]
        issue_author = (linked_issue.get("user") or {}).get("login", "").lower()
        if issue_assignees and author.lower() not in issue_assignees:
            marker = f"<!-- leadorbit-bot:wrong-assignee:{linked_issue['number']} -->"
            if not has_comment_marker(comments, marker):
                assigned_names = ", ".join(f"@{a}" for a in issue_assignees)
                client.post_comment(
                    pr_num,
                    f"{marker}\n"
                    f"Hi @{author} 👋 — linked issue #{linked_issue['number']} is currently assigned to {assigned_names}.\n\n"
                    "Please make sure you are assigned to an issue before submitting a PR for it.",
                )
            return False
        if not is_pre_cutoff and not issue_assignees and issue_author != author.lower():
            marker = f"<!-- leadorbit-bot:issue-not-assigned:{linked_issue['number']} -->"
            if not has_comment_marker(comments, marker):
                client.post_comment(
                    pr_num,
                    f"{marker}\n"
                    f"Hi @{author} 👋 — please comment `/assign` on issue #{linked_issue['number']} first so it is assigned to you "
                    "(per our Issue-First & 1-issue-at-a-time policy) before this PR can be reviewed and merged.",
                )
            return False

    if author.lower() != client._repo_owner and len((pr.get("body") or "").strip()) < MIN_PR_BODY_LENGTH:
        marker = f"<!-- leadorbit-bot:pr-description-needed:{pr.get('headRefOid', '')[:12]} -->"
        if not has_comment_marker(comments, marker):
            client.post_comment(
                pr_num,
                f"{marker}\n"
                f"Hi @{author} 👋 — please fill out the Pull Request template with a brief summary of your changes and how you tested them locally.",
            )
        return False

    # Rule 3: Merge conflict / branch cleanliness check (fetch mergeability lazily & retry transient UNKNOWN)
    mergeable = pr.get("mergeable")
    merge_state = pr.get("mergeStateStatus")
    head_sha = pr.get("headRefOid") or ""
    if mergeable is None or merge_state is None:
        refreshed = client.get_pr(pr_num)
        if refreshed:
            pr = refreshed
            mergeable = pr.get("mergeable")
            merge_state = pr.get("mergeStateStatus")
            head_sha = pr.get("headRefOid") or head_sha
    for _ in range(2):
        if mergeable != "UNKNOWN" and merge_state != "UNKNOWN":
            break
        client.wait_seconds(3)
        refreshed = client.get_pr(pr_num)
        if not refreshed:
            break
        pr = refreshed
        mergeable = pr.get("mergeable")
        merge_state = pr.get("mergeStateStatus")
        head_sha = pr.get("headRefOid") or head_sha

    if mergeable == "CONFLICTING" or merge_state == "DIRTY":
        marker = f"<!-- leadorbit-bot:conflict:{head_sha[:12]} -->"
        if not has_comment_marker(comments, marker):
            client.post_comment(
                pr_num,
                f"{marker}\n"
                f"Hi @{author} 👋 — this PR currently has merge conflicts with `main`. "
                "Please pull/rebase the latest `main` and push the resolved changes so CI can re-run.",
            )
        return False

    # Rule 4: CI check runs / fork workflow approval status
    workflow_runs = client.get_workflow_runs(head_sha)
    action_required_runs = [
        run for run in workflow_runs
        if str(run.get("name") or "").upper() == "CI" and run.get("conclusion") == "action_required"
    ]
    if action_required_runs:
        run_url = action_required_runs[0].get("html_url") or ""
        marker = f"<!-- leadorbit-bot:ci-approval-needed:{head_sha[:12]} -->"
        if not has_comment_marker(comments, marker):
            link_part = f" ([workflow run]({run_url}))" if run_url else ""
            client.post_comment(
                pr_num,
                f"{marker}\n"
                f"Hi @{author} 👋 — ⭐ star and issue checks passed! "
                f"Because this is a first-time fork contribution, GitHub is waiting for a maintainer to click **Approve and run** on the `CI` workflow{link_part}. "
                "Once `CI` finishes passing, a maintainer will review, label, and merge this PR!",
            )
        return False

    failed_ci_runs = [
        run for run in workflow_runs
        if str(run.get("name") or "").upper() == "CI" and run.get("conclusion") in ("failure", "timed_out", "cancelled")
    ]
    if failed_ci_runs:
        run_url = failed_ci_runs[0].get("html_url") or ""
        marker = f"<!-- leadorbit-bot:ci-failed:{head_sha[:12]} -->"
        if not has_comment_marker(comments, marker):
            link_part = f" ([CI logs]({run_url}))" if run_url else ""
            client.post_comment(
                pr_num,
                f"{marker}\n"
                f"Hi @{author} 👋 — the `CI` checks failed on commit `{head_sha[:7]}`{link_part}. "
                "Please fix the failing checks and push a new commit so the workflow can re-evaluate and merge this PR.",
            )
        return False

    check_runs = client.get_check_runs(head_sha)
    required = () if is_pre_cutoff else REQUIRED_CI_CHECK_NAMES
    ci_ok, ci_msg = evaluate_ci_checks(check_runs, required_checks=required)
    if not ci_ok:
        print(f"PR #{pr_num}: {ci_msg}")
        return False

    if mergeable != "MERGEABLE" or merge_state not in ("CLEAN", "HAS_HOOKS", "UNSTABLE"):
        print(f"PR #{pr_num}: not ready yet (mergeable={mergeable}, mergeStateStatus={merge_state}).")
        return False

    # Rule 5: 2 PRs merged per day cap per contributor (UTC day)
    author_key = author.lower()
    if author_key not in merged_today_cache:
        merged_today_cache[author_key] = client.get_merged_prs_today_count(author, utc_day)

    if author_key != client._repo_owner and merged_today_cache[author_key] >= MAX_MERGES_PER_DAY:
        marker = f"<!-- leadorbit-bot:daily-limit:{utc_day} -->"
        if not has_comment_marker(comments, marker):
            client.post_comment(
                pr_num,
                f"{marker}\n"
                f"Hi @{author} 👋\n\n"
                f"Your PR passes all checks, but you have reached the **{MAX_MERGES_PER_DAY} merged PRs per day** limit for `{utc_day}` (UTC).\n\n"
                "This PR will remain queued for maintainer review on the next UTC day!",
            )
        return False

    # Bot auto-merge is disabled by default so every WOCS PR receives human maintainer review and counts on the leaderboard.
    if not AUTO_MERGE_ENABLED:
        ready_marker = f"<!-- leadorbit-bot:ready-for-review:{head_sha[:12]} -->"
        if not has_comment_marker(comments, ready_marker):
            client.post_comment(
                pr_num,
                f"{ready_marker}\n"
                f"Hi @{author} 👋 — all automated checks passed!\n\n"
                "- ⭐ Verified repository star\n"
                "- 🔗 Valid issue link & assignment check passed\n"
                "- ✅ No merge conflicts and CI checks passed\n"
                f"- 📊 Daily merge count (`{utc_day}` UTC): **{merged_today_cache[author_key]}/{MAX_MERGES_PER_DAY}**\n\n"
                "Bot auto-merge is **disabled** so every WOCS contribution receives a human maintainer review and counts on the leaderboard. "
                "A maintainer will review, apply exact `wocs` + single `level 1`/`level 2`/`level 3` labels, and merge this PR!",
            )
        print(f"PR #{pr_num}: ready for human maintainer review/merge (auto-merge disabled).")
        return False

    # Rule 6: Apply and verify exact WOCS + single Level label BEFORE merging!
    exact_pr_labels = [str(lbl.get("name", "")) for lbl in pr.get("labels", [])]
    existing_exact_levels = [lbl for lbl in ("level 1", "level 2", "level 3") if lbl in exact_pr_labels]
    if len(existing_exact_levels) > 1:
        marker = f"<!-- leadorbit-bot:invalid-wocs-labels:{head_sha[:12]} -->"
        if not has_comment_marker(comments, marker):
            client.post_comment(
                pr_num,
                f"{marker}\n"
                f"Hi @{author} — this PR currently has multiple WOCS level labels ({', '.join(f'`{l}`' for l in existing_exact_levels)}). "
                "Per `MERGING_RULES.md`, keep **exactly one** of `level 1`, `level 2`, or `level 3` before merging.",
            )
        return False

    level_label = existing_exact_levels[0] if existing_exact_levels else infer_level_label(linked_issue)
    desired_labels = [lbl for lbl in ("wocs", level_label) if lbl not in exact_pr_labels]
    if desired_labels:
        client.add_labels(pr_num, desired_labels)
        if not client.dry_run:
            refreshed = client.get_pr(pr_num)
            if refreshed is not None:
                exact_pr_labels = [str(lbl.get("name", "")) for lbl in refreshed.get("labels", [])]
        else:
            exact_pr_labels = exact_pr_labels + [l for l in desired_labels if l not in exact_pr_labels]

    labels_ok, labels_detail = validate_wocs_merge_labels(exact_pr_labels)
    if not labels_ok:
        print(f"PR #{pr_num}: refusing to merge — pre-merge WOCS label check failed ({labels_detail}).")
        return False

    try:
        client.merge_pr(pr_num)
    except RuntimeError as exc:
        msg = str(exc).lower()
        if "workflows permission" in msg or "create or update workflow" in msg:
            wf_marker = f"<!-- leadorbit-bot:workflow-approval-needed:{head_sha[:12]} -->"
            if not has_comment_marker(comments, wf_marker):
                client.post_comment(
                    pr_num,
                    f"{wf_marker}\n"
                    f"Hi @{author} 👋 — ⭐ star, issue, and CI checks all passed! "
                    "Because this PR creates or updates a `.github/workflows/` file, GitHub Actions' default `GITHUB_TOKEN` cannot merge it automatically. "
                    "A maintainer needs to merge this PR via `gh` or the GitHub UI.",
                )
            return False
        raise
    if linked_issue and linked_issue.get("state") == "open":
        client.close_issue(linked_issue["number"])
    merged_today_cache[author_key] += 1
    new_count = merged_today_cache[author_key]

    merged_marker = "<!-- leadorbit-bot:merged -->"
    if not has_comment_marker(comments, merged_marker):
        client.post_comment(
            pr_num,
            f"{merged_marker}\n"
            f"Thank you @{author} for your contribution to **LeadOrbit** under **Winter of Code Social**! 🎉\n\n"
            f"- ⭐ Verified repository star\n"
            f"- ✅ All CI checks passed\n"
            f"- 🏷️ Applied labels: `wocs`, `{level_label}`\n"
            f"- 📊 Daily merge count (`{utc_day}` UTC): **{new_count}/{MAX_MERGES_PER_DAY}**\n\n"
            "Merged automatically! 🚀",
        )
    return True


def process_open_prs(client: GitHubClient, pr_number: int | None = None) -> int:
    utc_day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    merged_today_cache: dict[str, int] = {}

    if pr_number is not None:
        pr = client.get_pr(pr_number)
        if not pr or pr.get("state") != "OPEN":
            print(f"PR #{pr_number} is not open or not found.")
            return 0
        prs = [pr]
    else:
        prs = client.get_open_prs(limit=200)
        # Process stargazer PRs first (priority quick merging), then oldest PR numbers first.
        prs = sorted(
            prs,
            key=lambda item: (
                0 if client.is_stargazer(((item.get("author") or {}).get("login") or "")) else 1,
                item.get("number", 0),
            ),
        )

    merged_count = 0
    for pr in prs:
        num = pr["number"]
        # Re-fetch individual PR if a prior merge in this run advanced `main`.
        if merged_count > 0:
            client.wait_seconds(2)
            refreshed = client.get_pr(num)
            if not refreshed or refreshed.get("state") != "OPEN":
                continue
            pr = refreshed
        try:
            if evaluate_pr(client, pr, merged_today_cache, utc_day):
                merged_count += 1
        except RuntimeError as exc:
            print(f"PR #{num}: error during evaluation ({exc}); continuing sweep.")
    return merged_count


def main() -> int:
    parser = argparse.ArgumentParser(description="LeadOrbit GitHub automation runner.")
    parser.add_argument("--mode", choices=("issue_comment", "pr", "sweep"), required=True)
    parser.add_argument("--issue", type=int, help="Issue number (for issue_comment mode)")
    parser.add_argument("--user", type=str, help="Commenter GitHub username (for issue_comment mode)")
    parser.add_argument("--user-type", type=str, default="User", help="GitHub account type")
    parser.add_argument("--comment-body", type=str, default="", help="Comment body text")
    parser.add_argument("--pr", type=int, help="Pull Request number (for pr mode)")
    parser.add_argument("--starred-user", type=str, default="", help="GitHub login from watch/star event")
    parser.add_argument("--dry-run", action="store_true", help="Print actions without mutating GitHub")
    args = parser.parse_args()

    starred_user = (args.starred_user or os.environ.get("STARRED_USER", "")).strip()
    extra_stargazers = {starred_user} if starred_user else None
    client = GitHubClient(repo=DEFAULT_REPO, dry_run=args.dry_run, extra_stargazers=extra_stargazers)

    if args.mode == "issue_comment":
        if not args.issue or not args.user:
            print("--issue and --user are required in issue_comment mode.", file=sys.stderr)
            return 2
        comment_body = args.comment_body or os.environ.get("COMMENT_BODY", "")
        handle_issue_comment(client, args.issue, args.user, args.user_type, comment_body)
        return 0

    if args.mode == "pr":
        if not args.pr:
            print("--pr is required in pr mode.", file=sys.stderr)
            return 2
        merged = process_open_prs(client, pr_number=args.pr)
        print(f"Processed PR #{args.pr}; merged={merged}")
        return 0

    open_prs = client.get_open_prs(limit=200)
    released, reassigned = release_stale_issue_assignments(client, open_prs=open_prs)
    merged = process_open_prs(client, pr_number=None)
    print(f"Sweep complete; released={released}, reassigned={reassigned}, merged={merged} PR(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
