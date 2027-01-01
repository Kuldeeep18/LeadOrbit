import unittest
from datetime import datetime, timezone
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))

import community_automation as ca


class FakeClient:
    def __init__(
        self,
        *,
        stargazers=None,
        extra_stargazers=None,
        contributors=None,
        issues=None,
        comments=None,
        open_assigned=None,
        open_prs=None,
        pr_refresh_sequence=None,
        merged_today=None,
        check_runs=None,
        workflow_runs=None,
        issue_events=None,
        repo_owner="kuldeeep18",
    ):
        self._stargazers = {u.lower() for u in (stargazers or [])}
        self._stargazers.update(u.strip().lower() for u in (extra_stargazers or []) if u and u.strip())
        self._contributors = {u.lower() for u in (contributors or [])}
        self._issues = issues or {}
        self._comments = comments or {}
        self._open_assigned = open_assigned or {}
        self._open_prs = open_prs or []
        self._pr_refresh_sequence = dict(pr_refresh_sequence or {})
        self._merged_today = {k.lower(): v for k, v in (merged_today or {}).items()}
        self._check_runs = check_runs or {}
        self._workflow_runs = workflow_runs or {}
        self._issue_events = issue_events or {}
        self._repo_owner = repo_owner.lower()
        self.dry_run = False
        self.assigned_calls = []
        self.unassigned_calls = []
        self.posted_comments = []
        self.added_labels = []
        self.merged_prs = []
        self.closed_issues = []

    def wait_seconds(self, seconds):
        return None

    def is_stargazer(self, username):
        return username.lower() in self._stargazers

    def get_contributors(self):
        return self._contributors

    def has_raised_pr(self, username):
        return username.lower() in self._contributors

    def get_issue(self, number):
        return self._issues.get(number)

    def get_issue_comments(self, number):
        return self._comments.get(number, [])

    def get_open_assigned_issues(self, username):
        return self._open_assigned.get(username.lower(), [])

    def get_open_issues(self):
        return [i for i in self._issues.values() if i.get("state") == "open"]

    def get_issue_events(self, issue_number):
        return self._issue_events.get(issue_number, [])

    def assign_issue(self, issue_number, username):
        self.assigned_calls.append((issue_number, username))
        issue = self._issues.get(issue_number)
        if issue is not None:
            assignees = issue.setdefault("assignees", [])
            if not any((a.get("login") or "").lower() == username.lower() for a in assignees):
                assignees.append({"login": username})

    def unassign_issue(self, issue_number, username):
        self.unassigned_calls.append((issue_number, username))
        issue = self._issues.get(issue_number)
        if issue is not None:
            issue["assignees"] = [
                a for a in issue.get("assignees", [])
                if (a.get("login") or "").lower() != username.lower()
            ]

    def post_comment(self, number, body):
        self.posted_comments.append((number, body))
        self._comments.setdefault(number, []).append({"body": body})

    def get_open_prs(self, limit=50):
        return self._open_prs

    def get_pr(self, pr_number):
        seq = self._pr_refresh_sequence.get(pr_number)
        if seq:
            return seq.pop(0)
        for pr in self._open_prs:
            if pr["number"] == pr_number:
                return pr
        return None

    def get_merged_prs_today_count(self, username, utc_day):
        return self._merged_today.get(username.lower(), 0)

    def get_check_runs(self, sha):
        return self._check_runs.get(sha, [])

    def get_workflow_runs(self, sha):
        return self._workflow_runs.get(sha, [])

    def add_labels(self, number, labels):
        self.added_labels.append((number, labels))
        for pr in self._open_prs:
            if pr["number"] == number:
                existing = {str(lbl.get("name", "")) for lbl in pr.setdefault("labels", [])}
                for lbl in labels:
                    if lbl not in existing:
                        pr["labels"].append({"name": lbl})
                        existing.add(lbl)

    def merge_pr(self, pr_number):
        self.merged_prs.append(pr_number)

    def close_issue(self, issue_number):
        self.closed_issues.append(issue_number)
        if issue_number in self._issues:
            self._issues[issue_number]["state"] = "closed"


class ParsingHelperTests(unittest.TestCase):
    def test_wants_issue_assignment_patterns(self):
        self.assertTrue(ca.wants_issue_assignment("/assign"))
        self.assertTrue(ca.wants_issue_assignment("assign/"))
        self.assertTrue(ca.wants_issue_assignment("/claim"))
        self.assertTrue(ca.wants_issue_assignment("Hi @Kuldeeep18, please assign this issue to me"))
        self.assertTrue(ca.wants_issue_assignment("Hello, I would like to work on this issue. Could you please assign it to me?"))
        self.assertTrue(ca.wants_issue_assignment("I'd like to take this issue for WoCS 2026"))
        self.assertFalse(ca.wants_issue_assignment("Do not assign this yet"))
        self.assertFalse(ca.wants_issue_assignment("Looks good to me!"))

    def test_wants_issue_unassignment_patterns(self):
        self.assertTrue(ca.wants_issue_unassignment("/unassign"))
        self.assertTrue(ca.wants_issue_unassignment("unassign/"))
        self.assertTrue(ca.wants_issue_unassignment("Please unassign me from this issue"))
        self.assertFalse(ca.wants_issue_unassignment("/assign"))

    def test_extract_linked_issue_numbers(self):
        self.assertEqual(ca.extract_linked_issue_numbers("Closes #746\nFixes #747"), [746, 747])
        self.assertEqual(
            ca.extract_linked_issue_numbers("Resolves https://github.com/Kuldeeep18/LeadOrbit/issues/750"),
            [750],
        )
        self.assertEqual(ca.extract_linked_issue_numbers("", "feat: save shortcut (#699)"), [699])

    def test_infer_level_label(self):
        self.assertEqual(ca.infer_level_label({"title": "LO-135 [Easy]: Fix", "labels": []}), "level 1")
        self.assertEqual(
            ca.infer_level_label({"title": "Improve CSV", "labels": [{"name": "level:intermediate"}]}),
            "level 2",
        )
        self.assertEqual(
            ca.infer_level_label({"title": "LO-147 [Advanced]: Enforce", "labels": []}),
            "level 3",
        )


class IssueCommentAutomationTests(unittest.TestCase):
    def test_non_stargazer_is_assigned_with_priority_and_quick_merge_nudge(self):
        client = FakeClient(
            stargazers=[],
            issues={746: {"number": 746, "state": "open", "assignees": []}},
        )
        ca.handle_issue_comment(client, 746, "newuser", "User", "/assign")
        self.assertEqual(client.assigned_calls, [(746, "newuser")])
        self.assertEqual(len(client.posted_comments), 1)
        body = client.posted_comments[0][1]
        self.assertIn("You have been **assigned**", body)
        self.assertIn("quick merging", body.lower())
        self.assertIn("priority assignment", body.lower())
        self.assertNotIn("star verified", body.lower())

    def test_stargazer_gets_priority_assignment_over_non_stargazer_without_pr(self):
        now = datetime(2026, 12, 16, 15, 0, 0, tzinfo=timezone.utc)
        client = FakeClient(
            stargazers=["alice"],
            issues={746: {"number": 746, "state": "open", "assignees": [{"login": "newuser"}]}},
            issue_events={
                746: [{"event": "assigned", "assignee": {"login": "newuser"}, "created_at": "2026-12-16T14:00:00Z"}]
            },
        )
        ca.handle_issue_comment(client, 746, "alice", "User", "/assign", now=now)
        self.assertEqual(client.unassigned_calls, [(746, "newuser")])
        self.assertEqual(client.assigned_calls, [(746, "alice")])
        self.assertIn("stargazer priority", client.posted_comments[0][1].lower())
        self.assertIn("You have been **assigned**", client.posted_comments[0][1])

    def test_stargazer_does_not_bump_non_stargazer_who_already_opened_pr(self):
        now = datetime(2026, 12, 16, 15, 0, 0, tzinfo=timezone.utc)
        client = FakeClient(
            stargazers=["alice"],
            issues={746: {"number": 746, "state": "open", "assignees": [{"login": "newuser"}]}},
            issue_events={
                746: [{"event": "assigned", "assignee": {"login": "newuser"}, "created_at": "2026-12-16T14:00:00Z"}]
            },
            open_prs=[{"number": 902, "title": "fix: thing", "author": {"login": "newuser"}, "body": "Closes #746"}],
        )
        ca.handle_issue_comment(client, 746, "alice", "User", "/assign", now=now)
        self.assertEqual(client.unassigned_calls, [])
        self.assertEqual(client.assigned_calls, [])
        self.assertIn("already assigned to @newuser", client.posted_comments[0][1])

    def test_ineligible_stargazer_with_active_pr_does_not_bump_non_stargazer(self):
        now = datetime(2026, 12, 16, 15, 0, 0, tzinfo=timezone.utc)
        client = FakeClient(
            stargazers=["alice"],
            issues={
                745: {"number": 745, "state": "open", "assignees": [{"login": "alice"}]},
                746: {"number": 746, "state": "open", "assignees": [{"login": "newuser"}]},
            },
            issue_events={
                746: [{"event": "assigned", "assignee": {"login": "newuser"}, "created_at": "2026-12-16T14:00:00Z"}]
            },
            open_assigned={"alice": [{"number": 745}]},
            open_prs=[{"number": 901, "title": "fix: earlier", "author": {"login": "alice"}, "body": "Closes #745"}],
        )
        ca.handle_issue_comment(client, 746, "alice", "User", "/assign", now=now)
        self.assertEqual(client.unassigned_calls, [])
        self.assertEqual(client.assigned_calls, [])
        self.assertIn("active PR", client.posted_comments[0][1])

    def test_stargazer_with_no_open_issues_is_assigned_immediately(self):
        client = FakeClient(
            stargazers=["alice"],
            issues={746: {"number": 746, "state": "open", "assignees": []}},
        )
        ca.handle_issue_comment(client, 746, "alice", "User", "/assign")
        self.assertEqual(client.assigned_calls, [(746, "alice")])
        self.assertIn("You have been **assigned**", client.posted_comments[0][1])

    def test_assigned_user_can_unassign_via_comment(self):
        client = FakeClient(
            stargazers=["alice"],
            issues={406: {"number": 406, "state": "open", "assignees": [{"login": "alice"}]}},
        )
        ca.handle_issue_comment(client, 406, "alice", "User", "/unassign")
        self.assertEqual(client.unassigned_calls, [(406, "alice")])
        self.assertIn("unassigned", client.posted_comments[0][1])

    def test_stargazer_requesting_new_issue_cancels_previous_without_pr_and_switches(self):
        client = FakeClient(
            stargazers=["alice"],
            issues={
                746: {"number": 746, "state": "open", "assignees": [{"login": "alice"}]},
                747: {"number": 747, "state": "open", "assignees": []},
            },
            open_assigned={"alice": [{"number": 746}]},
        )
        ca.handle_issue_comment(client, 747, "alice", "User", "/assign")
        self.assertEqual(client.unassigned_calls, [(746, "alice")])
        self.assertEqual(client.assigned_calls, [(747, "alice")])
        self.assertTrue(any(n == 746 and "cancelled" in body for n, body in client.posted_comments))
        self.assertTrue(any(n == 747 and "You have been **assigned**" in body and "#746" in body for n, body in client.posted_comments))

    def test_stargazer_with_open_pr_keeps_first_issue_and_is_not_switched(self):
        client = FakeClient(
            stargazers=["alice"],
            issues={
                746: {"number": 746, "state": "open", "assignees": [{"login": "alice"}]},
                747: {"number": 747, "state": "open", "assignees": []},
            },
            open_assigned={"alice": [{"number": 746}]},
            open_prs=[{"number": 902, "title": "fix: thing", "author": {"login": "alice"}, "body": "Closes #746"}],
        )
        ca.handle_issue_comment(client, 747, "alice", "User", "/assign")
        self.assertEqual(client.unassigned_calls, [])
        self.assertEqual(client.assigned_calls, [])
        self.assertIn("active PR", client.posted_comments[0][1])

    def test_non_assign_comment_on_other_issue_does_not_cancel_assignment(self):
        client = FakeClient(
            stargazers=["alice"],
            contributors=["alice"],
            issues={
                746: {"number": 746, "state": "open", "assignees": [{"login": "alice"}]},
                747: {"number": 747, "state": "open", "assignees": []},
            },
            open_assigned={"alice": [{"number": 746}]},
        )
        ca.handle_issue_comment(client, 747, "alice", "User", "Nice issue, good catch!")
        self.assertEqual(client.unassigned_calls, [])
        self.assertEqual(client.assigned_calls, [])

    def test_assign_request_on_already_assigned_issue_does_not_cancel_existing(self):
        now = datetime(2026, 12, 16, 15, 0, 0, tzinfo=timezone.utc)
        client = FakeClient(
            stargazers=["alice", "bob"],
            issues={
                746: {"number": 746, "state": "open", "assignees": [{"login": "alice"}]},
                747: {"number": 747, "state": "open", "assignees": [{"login": "bob"}]},
            },
            issue_events={
                747: [{"event": "assigned", "assignee": {"login": "bob"}, "created_at": "2026-12-16T10:00:00Z"}]
            },
            open_assigned={"alice": [{"number": 746}]},
        )
        ca.handle_issue_comment(client, 747, "alice", "User", "/assign", now=now)
        self.assertEqual(client.unassigned_calls, [])
        self.assertEqual(client.assigned_calls, [])
        self.assertIn("already assigned to @bob", client.posted_comments[0][1])

    def test_unstarred_assign_request_switches_when_no_open_pr(self):
        client = FakeClient(
            stargazers=[],
            issues={
                746: {"number": 746, "state": "open", "assignees": [{"login": "alice"}]},
                747: {"number": 747, "state": "open", "assignees": []},
            },
            open_assigned={"alice": [{"number": 746}]},
        )
        ca.handle_issue_comment(client, 747, "alice", "User", "/assign")
        self.assertEqual(client.unassigned_calls, [(746, "alice")])
        self.assertEqual(client.assigned_calls, [(747, "alice")])
        self.assertTrue(any(n == 746 and "cancelled" in body for n, body in client.posted_comments))
        self.assertTrue(any(n == 747 and "quick merging" in body.lower() and "priority assignment" in body.lower() for n, body in client.posted_comments))

    def test_issue_held_under_24h_is_not_reassigned(self):
        now = datetime(2026, 12, 16, 15, 0, 0, tzinfo=timezone.utc)
        client = FakeClient(
            stargazers=["alice", "bob"],
            issues={815: {"number": 815, "state": "open", "assignees": [{"login": "alice"}]}},
            issue_events={
                815: [{"event": "assigned", "assignee": {"login": "alice"}, "created_at": "2026-12-16T05:00:00Z"}]
            },
        )
        ca.handle_issue_comment(client, 815, "bob", "User", "/assign", now=now)
        self.assertEqual(client.unassigned_calls, [])
        self.assertEqual(client.assigned_calls, [])
        self.assertIn("already assigned to @alice", client.posted_comments[0][1])

    def test_issue_held_over_24h_without_pr_is_reassigned_on_assign_request(self):
        now = datetime(2026, 12, 16, 15, 0, 0, tzinfo=timezone.utc)
        client = FakeClient(
            stargazers=["alice", "bob"],
            issues={815: {"number": 815, "state": "open", "assignees": [{"login": "alice"}]}},
            issue_events={
                815: [{"event": "assigned", "assignee": {"login": "alice"}, "created_at": "2026-12-15T10:00:00Z"}]
            },
        )
        ca.handle_issue_comment(client, 815, "bob", "User", "/assign", now=now)
        self.assertEqual(client.unassigned_calls, [(815, "alice")])
        self.assertEqual(client.assigned_calls, [(815, "bob")])
        self.assertIn("@alice", client.posted_comments[0][1])
        self.assertIn("You have been **assigned**", client.posted_comments[0][1])

    def test_issue_held_over_24h_with_open_pr_keeps_original_assignee(self):
        now = datetime(2026, 12, 16, 15, 0, 0, tzinfo=timezone.utc)
        client = FakeClient(
            stargazers=["alice", "bob"],
            issues={815: {"number": 815, "state": "open", "assignees": [{"login": "alice"}]}},
            issue_events={
                815: [{"event": "assigned", "assignee": {"login": "alice"}, "created_at": "2026-12-14T10:00:00Z"}]
            },
            open_prs=[{"number": 900, "title": "fix: decodeJwt", "author": {"login": "alice"}, "body": "Closes #815"}],
        )
        ca.handle_issue_comment(client, 815, "bob", "User", "/assign", now=now)
        self.assertEqual(client.unassigned_calls, [])
        self.assertEqual(client.assigned_calls, [])
        self.assertIn("already assigned to @alice", client.posted_comments[0][1])

    def test_issue_held_over_24h_assigns_non_stargazer_when_no_stargazer_waiting(self):
        now = datetime(2026, 12, 16, 15, 0, 0, tzinfo=timezone.utc)
        client = FakeClient(
            stargazers=["alice"],
            issues={815: {"number": 815, "state": "open", "assignees": [{"login": "alice"}]}},
            issue_events={
                815: [{"event": "assigned", "assignee": {"login": "alice"}, "created_at": "2026-12-15T10:00:00Z"}]
            },
        )
        ca.handle_issue_comment(client, 815, "newuser", "User", "/assign", now=now)
        self.assertEqual(client.unassigned_calls, [(815, "alice")])
        self.assertEqual(client.assigned_calls, [(815, "newuser")])
        self.assertTrue(any("quick merging" in body.lower() and "priority assignment" in body.lower() for _, body in client.posted_comments))

    def test_issue_held_over_24h_prioritizes_waiting_stargazer_over_new_non_stargazer(self):
        now = datetime(2026, 12, 16, 15, 0, 0, tzinfo=timezone.utc)
        client = FakeClient(
            stargazers=["alice", "carol"],
            issues={815: {"number": 815, "state": "open", "assignees": [{"login": "alice"}]}},
            issue_events={
                815: [{"event": "assigned", "assignee": {"login": "alice"}, "created_at": "2026-12-15T10:00:00Z"}]
            },
            comments={
                815: [
                    {"user": {"login": "carol", "type": "User"}, "body": "/assign", "created_at": "2026-12-15T18:00:00Z"},
                ]
            },
        )
        ca.handle_issue_comment(client, 815, "newuser", "User", "/assign", now=now)
        self.assertEqual(client.unassigned_calls, [(815, "alice")])
        self.assertEqual(client.assigned_calls, [(815, "carol")])
        self.assertTrue(any("priority assignment" in body.lower() for _, body in client.posted_comments))

    def test_sweep_waiting_queue_prioritizes_stargazer_who_asked_later_than_non_stargazer(self):
        now = datetime(2026, 12, 16, 15, 0, 0, tzinfo=timezone.utc)
        client = FakeClient(
            stargazers=["alice", "carol"],
            issues={815: {"number": 815, "state": "open", "assignees": [{"login": "alice"}]}},
            issue_events={
                815: [{"event": "assigned", "assignee": {"login": "alice"}, "created_at": "2026-12-15T10:00:00Z"}]
            },
            comments={
                815: [
                    {"user": {"login": "newuser", "type": "User"}, "body": "/assign", "created_at": "2026-12-15T12:00:00Z"},
                    {"user": {"login": "carol", "type": "User"}, "body": "/assign", "created_at": "2026-12-15T14:00:00Z"},
                ]
            },
        )
        released, reassigned = ca.release_stale_issue_assignments(client, open_prs=[], now=now)
        self.assertEqual((released, reassigned), (1, 1))
        self.assertEqual(client.unassigned_calls, [(815, "alice")])
        self.assertEqual(client.assigned_calls, [(815, "carol")])

    def test_sweep_falls_back_to_waiting_non_stargazer_when_no_stargazer_waiting(self):
        now = datetime(2026, 12, 16, 15, 0, 0, tzinfo=timezone.utc)
        client = FakeClient(
            stargazers=["alice"],
            issues={815: {"number": 815, "state": "open", "assignees": [{"login": "alice"}]}},
            issue_events={
                815: [{"event": "assigned", "assignee": {"login": "alice"}, "created_at": "2026-12-15T10:00:00Z"}]
            },
            comments={
                815: [
                    {"user": {"login": "newuser", "type": "User"}, "body": "/assign", "created_at": "2026-12-15T12:00:00Z"},
                ]
            },
        )
        released, reassigned = ca.release_stale_issue_assignments(client, open_prs=[], now=now)
        self.assertEqual((released, reassigned), (1, 1))
        self.assertEqual(client.assigned_calls, [(815, "newuser")])
        self.assertIn("quick merging", client.posted_comments[0][1].lower())
        self.assertIn("priority assignment", client.posted_comments[0][1].lower())

    def test_sweep_releases_stale_issue_and_reassigns_waiting_stargazer(self):
        now = datetime(2026, 12, 16, 15, 0, 0, tzinfo=timezone.utc)
        client = FakeClient(
            stargazers=["alice", "bob"],
            issues={
                815: {"number": 815, "state": "open", "assignees": [{"login": "alice"}]},
                816: {"number": 816, "state": "open", "assignees": [{"login": "carol"}]},
                817: {"number": 817, "state": "open", "assignees": [{"login": "dave"}]},
            },
            issue_events={
                815: [{"event": "assigned", "assignee": {"login": "alice"}, "created_at": "2026-12-15T12:00:00Z"}],
                816: [{"event": "assigned", "assignee": {"login": "carol"}, "created_at": "2026-12-15T12:00:00Z"}],
                817: [{"event": "assigned", "assignee": {"login": "dave"}, "created_at": "2026-12-14T12:00:00Z"}],
            },
            comments={
                815: [
                    {"user": {"login": "bob", "type": "User"}, "body": "/assign", "created_at": "2026-12-16T01:00:00Z"},
                ],
                816: [],
                817: [],
            },
            open_prs=[{"number": 901, "title": "fix: guard send_email_step (#817)", "author": {"login": "dave"}, "body": ""}],
        )
        released, reassigned = ca.release_stale_issue_assignments(client, open_prs=client.get_open_prs(), now=now)
        self.assertEqual((released, reassigned), (2, 1))
        self.assertEqual(client.unassigned_calls, [(815, "alice"), (816, "carol")])
        self.assertEqual(client.assigned_calls, [(815, "bob")])
        self.assertIn("You have been **assigned**", client.posted_comments[0][1])
        self.assertIn("has been **unassigned**", client.posted_comments[1][1])

    def test_stale_detection_falls_back_to_assigned_marker_comment_timestamp(self):
        now = datetime(2026, 12, 16, 15, 0, 0, tzinfo=timezone.utc)
        client = FakeClient(
            stargazers=["alice", "bob"],
            issues={818: {"number": 818, "state": "open", "assignees": [{"login": "alice"}]}},
            comments={
                818: [{
                    "user": {"login": "github-actions[bot]", "type": "Bot"},
                    "body": "<!-- leadorbit-bot:assigned:@alice -->\nAssigned!",
                    "created_at": "2026-12-15T10:00:00Z",
                }],
            },
        )
        released, reassigned = ca.release_stale_issue_assignments(client, open_prs=[], now=now)
        self.assertEqual((released, reassigned), (1, 0))
        self.assertEqual(client.unassigned_calls, [(818, "alice")])


class PrAutomationTests(unittest.TestCase):
    def setUp(self):
        self._orig_auto_merge = ca.AUTO_MERGE_ENABLED
        ca.AUTO_MERGE_ENABLED = True

    def tearDown(self):
        ca.AUTO_MERGE_ENABLED = self._orig_auto_merge

    def _make_pr(
        self,
        number=760,
        author="alice",
        body="Closes #746\n\nRemoved duplicate title tags from head.",
        created="2026-11-28T10:00:00Z",
        merge_state="CLEAN",
    ):
        return {
            "number": number,
            "title": "fix: remove duplicate title tags",
            "author": {"login": author, "is_bot": False},
            "body": body,
            "state": "OPEN",
            "createdAt": created,
            "isDraft": False,
            "mergeable": "MERGEABLE",
            "mergeStateStatus": merge_state,
            "labels": [],
            "headRefOid": "abc123456789",
        }

    def _passing_checks(self):
        return [
            {"name": "backend-tests", "status": "completed", "conclusion": "success"},
            {"name": "frontend-checks", "status": "completed", "conclusion": "success"},
            {"name": "CodeRabbit", "status": "in_progress", "conclusion": None},
        ]

    def test_eligible_stargazer_pr_gets_labeled_and_merged(self):
        pr = self._make_pr()
        client = FakeClient(
            stargazers=["alice"],
            issues={746: {"number": 746, "state": "open", "title": "LO-135 [Easy]: Title", "assignees": [{"login": "alice"}], "labels": [{"name": "level:beginner"}], "user": {"login": "kuldeeep18"}}},
            open_prs=[pr],
            check_runs={"abc123456789": self._passing_checks()},
        )
        merged = ca.process_open_prs(client)
        self.assertEqual(merged, 1)
        self.assertEqual(client.added_labels, [(760, ["wocs", "level 1"])])
        self.assertEqual(client.merged_prs, [760])
        self.assertEqual(client.closed_issues, [746])

    def test_third_pr_same_day_is_held_under_two_per_day_limit(self):
        pr = self._make_pr(number=762)
        client = FakeClient(
            stargazers=["alice"],
            issues={746: {"number": 746, "state": "open", "title": "LO-135 [Easy]: Title", "assignees": [{"login": "alice"}], "labels": [], "user": {"login": "kuldeeep18"}}},
            open_prs=[pr],
            merged_today={"alice": 2},
            check_runs={"abc123456789": self._passing_checks()},
        )
        merged = ca.process_open_prs(client)
        self.assertEqual(merged, 0)
        self.assertEqual(client.merged_prs, [])
        self.assertIn("2 merged PRs per day", client.posted_comments[0][1])

    def test_pr_without_linked_issue_is_blocked(self):
        pr = self._make_pr(body="Just a random refactor with no issue link")
        client = FakeClient(
            stargazers=["alice"],
            open_prs=[pr],
            check_runs={"abc123456789": self._passing_checks()},
        )
        merged = ca.process_open_prs(client)
        self.assertEqual(merged, 0)
        self.assertIn("Issue-First Workflow", client.posted_comments[0][1])

    def test_pr_referencing_closed_issue_is_blocked(self):
        pr = self._make_pr(body="Closes #703\n\nFixing a closed issue again.")
        client = FakeClient(
            stargazers=["alice"],
            issues={703: {"number": 703, "state": "closed", "title": "Old issue", "assignees": [{"login": "alice"}], "labels": [], "user": {"login": "kuldeeep18"}}},
            open_prs=[pr],
            check_runs={"abc123456789": self._passing_checks()},
        )
        merged = ca.process_open_prs(client)
        self.assertEqual(merged, 0)
        self.assertIn("already **closed**", client.posted_comments[0][1])

    def test_pr_with_trivial_empty_description_is_blocked(self):
        pr = self._make_pr(body="Closes #746")
        client = FakeClient(
            stargazers=["alice"],
            issues={746: {"number": 746, "state": "open", "title": "LO-135 [Easy]: Title", "assignees": [{"login": "alice"}], "labels": [], "user": {"login": "kuldeeep18"}}},
            open_prs=[pr],
            check_runs={"abc123456789": self._passing_checks()},
        )
        merged = ca.process_open_prs(client)
        self.assertEqual(merged, 0)
        self.assertIn("Pull Request template", client.posted_comments[0][1])

    def test_old_gssoc_pr_before_active_epoch_is_ignored(self):
        pr = self._make_pr(number=682, created="2026-07-14T12:51:14Z")
        client = FakeClient(stargazers=["alice"], open_prs=[pr])
        merged = ca.process_open_prs(client)
        self.assertEqual(merged, 0)
        self.assertEqual(client.posted_comments, [])

    def test_failed_ci_blocks_merge(self):
        pr = self._make_pr()
        client = FakeClient(
            stargazers=["alice"],
            issues={746: {"number": 746, "state": "open", "title": "LO-135 [Easy]: Title", "assignees": [{"login": "alice"}], "labels": [], "user": {"login": "kuldeeep18"}}},
            open_prs=[pr],
            check_runs={
                "abc123456789": [
                    {"name": "backend-tests", "status": "completed", "conclusion": "failure"},
                    {"name": "frontend-checks", "status": "completed", "conclusion": "success"},
                ]
            },
        )
        merged = ca.process_open_prs(client)
        self.assertEqual(merged, 0)
        self.assertEqual(client.merged_prs, [])

    def test_non_stargazer_with_unstable_ci_gets_star_reminder(self):
        pr = self._make_pr(number=765, author="newdev", merge_state="UNSTABLE")
        client = FakeClient(
            stargazers=[],
            issues={746: {"number": 746, "state": "open", "title": "LO-135 [Easy]: Title", "assignees": [{"login": "newdev"}], "labels": [], "user": {"login": "kuldeeep18"}}},
            open_prs=[pr],
            workflow_runs={
                "abc123456789": [{"name": "CI", "conclusion": "action_required", "html_url": "https://github.com/run/1"}]
            },
        )
        merged = ca.process_open_prs(client)
        self.assertEqual(merged, 0)
        self.assertEqual(len(client.posted_comments), 1)
        self.assertIn("LeadOrbit Bot here!", client.posted_comments[0][1])

    def test_pre_cutoff_pr_merges_without_ci_once_author_stars(self):
        pr = self._make_pr(number=744, author="emam2006", created="2026-11-24T10:23:41Z")
        client = FakeClient(
            stargazers=["emam2006"],
            issues={746: {"number": 746, "state": "open", "title": "LO-108 [Easy]: Fix", "assignees": [], "labels": [], "user": {"login": "kuldeeep18"}}},
            open_prs=[pr],
            check_runs={"abc123456789": [{"name": "CodeRabbit", "status": "completed", "conclusion": "neutral"}]},
        )
        merged = ca.process_open_prs(client)
        self.assertEqual(merged, 1)
        self.assertEqual(client.added_labels, [(744, ["wocs", "level 1"])])
        self.assertEqual(client.merged_prs, [744])

    def test_post_cutoff_unassigned_issue_is_blocked(self):
        pr = self._make_pr(number=766, author="bob", created="2026-11-28T10:00:00Z")
        client = FakeClient(
            stargazers=["bob"],
            issues={746: {"number": 746, "state": "open", "title": "LO-135 [Easy]: Title", "assignees": [], "labels": [], "user": {"login": "kuldeeep18"}}},
            open_prs=[pr],
            check_runs={"abc123456789": self._passing_checks()},
        )
        merged = ca.process_open_prs(client)
        self.assertEqual(merged, 0)
        self.assertIn("comment `/assign` on issue #746 first", client.posted_comments[0][1])

    def test_action_required_ci_posts_approval_notice(self):
        pr = self._make_pr(number=759, author="wiwiwi2708", merge_state="UNSTABLE")
        client = FakeClient(
            stargazers=["wiwiwi2708"],
            issues={746: {"number": 746, "state": "open", "title": "LO-138 [Easy]: Title", "assignees": [{"login": "wiwiwi2708"}], "labels": [], "user": {"login": "kuldeeep18"}}},
            open_prs=[pr],
            workflow_runs={
                "abc123456789": [{"name": "CI", "conclusion": "action_required", "html_url": "https://github.com/run/46033247720"}]
            },
        )
        merged = ca.process_open_prs(client)
        self.assertEqual(merged, 0)
        self.assertIn("Approve and run", client.posted_comments[0][1])
        self.assertIn("https://github.com/run/46033247720", client.posted_comments[0][1])

    def test_failed_ci_workflow_run_posts_failure_notice(self):
        pr = self._make_pr(number=767, author="alice", merge_state="UNSTABLE")
        client = FakeClient(
            stargazers=["alice"],
            issues={746: {"number": 746, "state": "open", "title": "LO-135 [Easy]: Title", "assignees": [{"login": "alice"}], "labels": [], "user": {"login": "kuldeeep18"}}},
            open_prs=[pr],
            workflow_runs={
                "abc123456789": [{"name": "CI", "conclusion": "failure", "html_url": "https://github.com/run/999"}]
            },
        )
        merged = ca.process_open_prs(client)
        self.assertEqual(merged, 0)
        self.assertIn("`CI` checks failed", client.posted_comments[0][1])
        self.assertIn("https://github.com/run/999", client.posted_comments[0][1])

    def test_pr_raised_before_starring_merges_when_author_stars_via_extra_stargazer(self):
        pr = self._make_pr(number=768, author="late_star")
        issues = {746: {"number": 746, "state": "open", "title": "LO-135 [Easy]: Title", "assignees": [{"login": "late_star"}], "labels": [], "user": {"login": "kuldeeep18"}}}
        checks = {"abc123456789": self._passing_checks()}

        first_client = FakeClient(stargazers=[], issues=issues, open_prs=[pr], check_runs=checks)
        self.assertEqual(ca.process_open_prs(first_client), 0)
        self.assertEqual(len(first_client.posted_comments), 1)
        self.assertIn("haven't starred the repository yet", first_client.posted_comments[0][1])

        # Author sees reminder and stars; watch passes sender via extra_stargazers immediately.
        comments = {768: [{"body": first_client.posted_comments[0][1]}]}
        second_client = FakeClient(
            stargazers=[],
            extra_stargazers={"late_star"},
            issues=issues,
            comments=comments,
            open_prs=[pr],
            check_runs=checks,
        )
        self.assertEqual(ca.process_open_prs(second_client), 1)
        self.assertEqual(second_client.merged_prs, [768])

    def test_pre_cutoff_pr_without_linked_issue_merges_once_author_stars(self):
        pr = self._make_pr(
            number=731,
            author="srnsksyp",
            body="## Summary\n\nImplements account deactivation functionality for the Settings page.",
            created="2026-11-20T12:03:42Z",
        )
        client = FakeClient(
            stargazers=["srnsksyp"],
            open_prs=[pr],
            check_runs={"abc123456789": [{"name": "CodeRabbit", "status": "completed", "conclusion": "success"}]},
        )
        self.assertEqual(ca.process_open_prs(client), 1)
        self.assertEqual(client.added_labels, [(731, ["wocs", "level 1"])])
        self.assertEqual(client.merged_prs, [731])

    def test_unknown_mergeability_retries_and_merges(self):
        pr_unknown = self._make_pr(number=769, author="alice", merge_state="UNKNOWN")
        pr_unknown["mergeable"] = "UNKNOWN"
        pr_ready = self._make_pr(number=769, author="alice", merge_state="CLEAN")
        client = FakeClient(
            stargazers=["alice"],
            issues={746: {"number": 746, "state": "open", "title": "LO-135 [Easy]: Title", "assignees": [{"login": "alice"}], "labels": [], "user": {"login": "kuldeeep18"}}},
            open_prs=[pr_unknown],
            pr_refresh_sequence={769: [pr_ready]},
            check_runs={"abc123456789": self._passing_checks()},
        )
        self.assertEqual(ca.process_open_prs(client), 1)
        self.assertEqual(client.merged_prs, [769])

    def test_unstable_merge_state_with_passing_required_ci_merges(self):
        pr = self._make_pr(number=770, author="alice", merge_state="UNSTABLE")
        client = FakeClient(
            stargazers=["alice"],
            issues={746: {"number": 746, "state": "open", "title": "LO-135 [Easy]: Title", "assignees": [{"login": "alice"}], "labels": [], "user": {"login": "kuldeeep18"}}},
            open_prs=[pr],
            check_runs={
                "abc123456789": [
                    {"name": "backend-tests", "status": "completed", "conclusion": "success"},
                    {"name": "frontend-checks", "status": "completed", "conclusion": "success"},
                    {"name": "CodeRabbit", "status": "completed", "conclusion": "failure"},
                ]
            },
        )
        self.assertEqual(ca.process_open_prs(client), 1)
        self.assertEqual(client.merged_prs, [770])

    def test_unstable_merge_state_with_pending_required_ci_waits(self):
        pr = self._make_pr(number=771, author="alice", merge_state="UNSTABLE")
        client = FakeClient(
            stargazers=["alice"],
            issues={746: {"number": 746, "state": "open", "title": "LO-135 [Easy]: Title", "assignees": [{"login": "alice"}], "labels": [], "user": {"login": "kuldeeep18"}}},
            open_prs=[pr],
            check_runs={
                "abc123456789": [
                    {"name": "backend-tests", "status": "in_progress", "conclusion": None},
                    {"name": "frontend-checks", "status": "completed", "conclusion": "success"},
                ]
            },
        )
        self.assertEqual(ca.process_open_prs(client), 0)
        self.assertEqual(client.merged_prs, [])

    def test_lightweight_open_pr_without_mergeable_fetches_pr_details_before_merge(self):
        light_pr = self._make_pr(number=772, author="alice")
        light_pr.pop("mergeable", None)
        light_pr.pop("mergeStateStatus", None)
        full_pr = self._make_pr(number=772, author="alice", merge_state="CLEAN")
        client = FakeClient(
            stargazers=["alice"],
            issues={746: {"number": 746, "state": "open", "title": "LO-135 [Easy]: Title", "assignees": [{"login": "alice"}], "labels": [], "user": {"login": "kuldeeep18"}}},
            open_prs=[light_pr],
            pr_refresh_sequence={772: [full_pr]},
            check_runs={"abc123456789": self._passing_checks()},
        )
        self.assertEqual(ca.process_open_prs(client), 1)
        self.assertEqual(client.merged_prs, [772])

    def test_run_gh_retry_retries_transient_502(self):
        client = ca.GitHubClient(repo="Kuldeeep18/LeadOrbit", dry_run=True)
        calls = {"n": 0}
        sleeps = []

        def fake_run_gh(args):
            calls["n"] += 1
            if calls["n"] < 3:
                raise RuntimeError("HTTP 502: 502 Bad Gateway (https://api.github.com/graphql)")
            return "[]"

        client.run_gh = fake_run_gh
        client.wait_seconds = sleeps.append
        self.assertEqual(client.run_gh_retry(["pr", "list"]), "[]")
        self.assertEqual(calls["n"], 3)
        self.assertEqual(sleeps, [2, 4])

    def test_workflow_file_merge_permission_error_posts_notice_and_continues_sweep(self):
        pr1 = self._make_pr(number=791, author="alice")
        pr2 = self._make_pr(number=792, author="bob", body="Closes #747\n\nAdded SMTP test connection endpoint.")
        client = FakeClient(
            stargazers=["alice", "bob"],
            issues={
                746: {"number": 746, "state": "open", "title": "LO-064 [Advanced]: Playwright E2E", "assignees": [{"login": "alice"}], "labels": [], "user": {"login": "kuldeeep18"}},
                747: {"number": 747, "state": "open", "title": "LO-065 [Advanced]: SMTP Test", "assignees": [{"login": "bob"}], "labels": [], "user": {"login": "kuldeeep18"}},
            },
            open_prs=[pr1, pr2],
            check_runs={"abc123456789": self._passing_checks()},
        )
        orig_merge = client.merge_pr

        def fake_merge(num):
            if num == 791:
                raise RuntimeError(
                    "GraphQL: refusing to allow a GitHub App to create or update workflow `.github/workflows/e2e.yml` without `workflows` permission (mergePullRequest)"
                )
            orig_merge(num)

        client.merge_pr = fake_merge
        merged = ca.process_open_prs(client)
        self.assertEqual(merged, 1)
        self.assertEqual(client.merged_prs, [792])
        self.assertTrue(any("workflow-approval-needed" in body for n, body in client.posted_comments if n == 791))
        self.assertTrue(any("leadorbit-bot:merged" in body for n, body in client.posted_comments if n == 792))

    def test_unexpected_merge_error_in_sweep_continues_to_next_pr(self):
        pr1 = self._make_pr(number=793, author="alice")
        pr2 = self._make_pr(number=794, author="bob", body="Closes #747\n\nAdded SMTP test connection endpoint.")
        client = FakeClient(
            stargazers=["alice", "bob"],
            issues={
                746: {"number": 746, "state": "open", "title": "LO-135 [Easy]: Title", "assignees": [{"login": "alice"}], "labels": [], "user": {"login": "kuldeeep18"}},
                747: {"number": 747, "state": "open", "title": "LO-136 [Easy]: Title", "assignees": [{"login": "bob"}], "labels": [], "user": {"login": "kuldeeep18"}},
            },
            open_prs=[pr1, pr2],
            check_runs={"abc123456789": self._passing_checks()},
        )
        orig_merge = client.merge_pr

        def fake_merge(num):
            if num == 793:
                raise RuntimeError("Transient conflict during merge")
            orig_merge(num)

        client.merge_pr = fake_merge
        merged = ca.process_open_prs(client)
        self.assertEqual(merged, 1)
        self.assertEqual(client.merged_prs, [794])

    def test_validate_wocs_merge_labels(self):
        self.assertEqual(ca.validate_wocs_merge_labels(["wocs", "level 1"]), (True, "level 1"))
        self.assertEqual(ca.validate_wocs_merge_labels(["wocs", "level 2", "bug"]), (True, "level 2"))
        self.assertFalse(ca.validate_wocs_merge_labels(["WOCS", "level 1"])[0])
        self.assertFalse(ca.validate_wocs_merge_labels(["wocs"])[0])
        self.assertFalse(ca.validate_wocs_merge_labels(["wocs", "level1"])[0])
        self.assertFalse(ca.validate_wocs_merge_labels(["wocs", "level 1", "level 2"])[0])

    def test_refuses_merge_when_multiple_level_labels_present(self):
        pr = self._make_pr(number=795, author="alice")
        pr["labels"] = [{"name": "wocs"}, {"name": "level 1"}, {"name": "level 2"}]
        client = FakeClient(
            stargazers=["alice"],
            issues={746: {"number": 746, "state": "open", "title": "LO-135 [Easy]: Title", "assignees": [{"login": "alice"}], "labels": [], "user": {"login": "kuldeeep18"}}},
            open_prs=[pr],
            check_runs={"abc123456789": self._passing_checks()},
        )
        merged = ca.process_open_prs(client)
        self.assertEqual(merged, 0)
        self.assertEqual(client.merged_prs, [])
        self.assertTrue(any("invalid-wocs-labels" in body for _, body in client.posted_comments))

    def test_refuses_merge_if_labels_not_persisted(self):
        pr = self._make_pr(number=796, author="alice")
        pr["labels"] = []
        client = FakeClient(
            stargazers=["alice"],
            issues={746: {"number": 746, "state": "open", "title": "LO-135 [Easy]: Title", "assignees": [{"login": "alice"}], "labels": [{"name": "level 2"}], "user": {"login": "kuldeeep18"}}},
            open_prs=[pr],
            check_runs={"abc123456789": self._passing_checks()},
        )
        client.add_labels = lambda num, labels: client.added_labels.append((num, labels))
        merged = ca.process_open_prs(client)
        self.assertEqual(merged, 0)
        self.assertEqual(client.merged_prs, [])
        self.assertEqual(client.added_labels, [(796, ["wocs", "level 2"])])

    def test_auto_merge_disabled_by_default_posts_ready_for_review_without_merging(self):
        ca.AUTO_MERGE_ENABLED = False
        pr = self._make_pr(number=797, author="alice")
        client = FakeClient(
            stargazers=["alice"],
            issues={746: {"number": 746, "state": "open", "title": "LO-135 [Easy]: Title", "assignees": [{"login": "alice"}], "labels": [{"name": "level 2"}], "user": {"login": "kuldeeep18"}}},
            open_prs=[pr],
            check_runs={"abc123456789": self._passing_checks()},
        )
        self.assertFalse(self._orig_auto_merge)
        self.assertEqual(ca.process_open_prs(client), 0)
        self.assertEqual(client.merged_prs, [])
        self.assertEqual(client.added_labels, [])
        self.assertTrue(any("ready-for-review" in body for n, body in client.posted_comments if n == 797))
        # Second run does not duplicate the comment
        self.assertEqual(ca.process_open_prs(client), 0)
        self.assertEqual(sum(1 for n, body in client.posted_comments if n == 797 and "ready-for-review" in body), 1)

    def test_process_open_prs_evaluates_stargazer_prs_before_non_stargazers(self):
        pr_non_star = self._make_pr(number=700, author="newuser")
        pr_star = self._make_pr(number=705, author="alice", body="Closes #747\n\nStargazer fix.")
        client = FakeClient(
            stargazers=["alice"],
            issues={
                746: {"number": 746, "state": "open", "title": "LO-1 [Easy]: A", "assignees": [{"login": "newuser"}], "labels": [], "user": {"login": "kuldeeep18"}},
                747: {"number": 747, "state": "open", "title": "LO-2 [Easy]: B", "assignees": [{"login": "alice"}], "labels": [], "user": {"login": "kuldeeep18"}},
            },
            open_prs=[pr_non_star, pr_star],
            check_runs={"abc123456789": self._passing_checks()},
        )
        merged = ca.process_open_prs(client)
        self.assertEqual(merged, 1)
        self.assertEqual(client.merged_prs, [705])
        # First comment posted must belong to stargazer PR #705, ahead of lower-numbered #700.
        self.assertEqual(client.posted_comments[0][0], 705)
        self.assertEqual(client.posted_comments[1][0], 700)


if __name__ == "__main__":
    unittest.main()
