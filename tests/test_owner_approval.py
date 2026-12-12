import json
import re
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from scripts import owner_approval
from scripts.owner_approval import decide, main


ROOT = Path(__file__).resolve().parents[1]
OWNER = {"login": "wisdommen", "id": 41609381}
OTHER = {"login": "contributor", "id": 7}
HEAD = "a" * 40
OLD = "b" * 40


def pull(number=5, user=OTHER, sha=HEAD, state="open"):
    return {"number": number, "user": user, "state": state, "head": {"sha": sha, "repo": None}}


def review(state, commit=HEAD, user=OWNER, at=1, **overrides):
    return {"id": at, "state": state, "commit_id": commit, "user": user,
            "submitted_at": f"2026-12-12T00:00:{at:02}Z", **overrides}


class DecideTest(unittest.TestCase):
    def state(self, *reviews, user=OTHER):
        return decide(pull(user=user), list(reviews))[0]

    def test_owner_pull_request_needs_no_review(self):
        self.assertEqual("success", self.state(user=OWNER))

    def test_identity_is_the_account_id_and_not_the_login(self):
        impostor = {"login": "wisdommen", "id": 8}
        renamed = {"login": "renamed", "id": OWNER["id"]}
        self.assertEqual("pending", self.state(user=impostor))
        self.assertEqual("pending", self.state(review("APPROVED", user=impostor)))
        self.assertEqual("success", self.state(user=renamed))
        self.assertEqual("success", self.state(review("APPROVED", user=renamed)))

    def test_deleted_accounts_are_not_the_owner(self):
        self.assertEqual("pending", self.state(review("APPROVED", user=None), user=None))

    def test_approval_of_the_current_head(self):
        self.assertEqual("success", self.state(review("APPROVED")))

    def test_pending_names_the_approver_and_the_commit(self):
        for reviews in ([], [review("APPROVED", commit=OLD)]):
            state, description = decide(pull(), reviews)
            self.assertEqual("pending", state)
            self.assertIn("wisdommen", description)
            self.assertIn(HEAD[:7], description)

    def test_reviews_that_do_not_approve_the_current_head(self):
        for reviews in (
            [review("CHANGES_REQUESTED")],
            [review("DISMISSED")],
            [review("COMMENTED")],
            [review("PENDING", submitted_at=None)],
            [review("APPROVED", user=OTHER)],
            [review("APPROVED", commit=OLD)],
            [review("APPROVED", commit=None)],
        ):
            with self.subTest(reviews=reviews):
                self.assertEqual("pending", self.state(*reviews))

    def test_the_latest_effective_owner_review_decides(self):
        for reviews, expected in (
            ([review("APPROVED", at=1), review("COMMENTED", at=2)], "success"),
            ([review("APPROVED", at=1), review("CHANGES_REQUESTED", at=2)], "pending"),
            ([review("APPROVED", at=1), review("DISMISSED", at=2)], "pending"),
            ([review("CHANGES_REQUESTED", at=1), review("APPROVED", at=2)], "success"),
            ([review("APPROVED", at=1), review("CHANGES_REQUESTED", at=2, user=OTHER)], "success"),
            ([review("APPROVED", commit=OLD, at=1), review("APPROVED", at=2)], "success"),
        ):
            with self.subTest(reviews=[entry["state"] for entry in reviews]):
                self.assertEqual(expected, self.state(*reviews))
                self.assertEqual(expected, self.state(*reversed(reviews)))


class FakeGitHub:
    """Serves the REST paths the script may use and records the statuses it writes."""

    def __init__(self, pulls=(), reviews=None, fail=(), listed=None):
        self.pulls = {entry["number"]: entry for entry in pulls}
        self.listed = [entry for entry in pulls if entry["state"] == "open"] if listed is None else listed
        self.reviews = reviews or {}
        self.fail = fail
        self.statuses = []

    def __call__(self, request, timeout):
        path = request.full_url.removeprefix("https://api.github.com/repos/UltiKits/Example/")
        for pattern in self.fail:
            if re.search(pattern, f"{request.get_method()} {path}"):
                raise urllib.error.HTTPError(request.full_url, 502, "Bad Gateway", {}, None)
        if request.get_method() == "POST":
            self.statuses.append((path.removeprefix("statuses/"), json.loads(request.data)))
            return StringIO("{}")
        page = int((re.search(r"[?&]page=(\d+)", path) or [0, 1])[1])
        window = slice((page - 1) * 100, page * 100)
        if match := re.fullmatch(r"pulls/(\d+)/reviews\?.*", path):
            return StringIO(json.dumps(self.reviews.get(int(match[1]), [])[window]))
        if match := re.fullmatch(r"pulls/(\d+)", path):
            return StringIO(json.dumps(self.pulls[int(match[1])]))
        if path.startswith("pulls?state=open&"):
            return StringIO(json.dumps(self.listed[window]))
        raise AssertionError(f"Unexpected request: {path}")


class MainTest(unittest.TestCase):
    def run_main(self, github, name="pull_request_target", event=None):
        if event is None:
            event = {"pull_request": {"number": 5, "head": {"sha": HEAD}, "user": OWNER}}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "event.json")
            path.write_text(json.dumps(event), encoding="utf-8")
            environment = {"GITHUB_EVENT_PATH": str(path), "GITHUB_EVENT_NAME": name, "GH_TOKEN": "token",
                           "GITHUB_REPOSITORY": "UltiKits/Example", "GITHUB_RUN_ID": "99",
                           "GITHUB_SERVER_URL": "https://github.com"}
            with patch.dict("os.environ", environment), redirect_stdout(StringIO()), \
                    patch.object(owner_approval.urllib.request, "urlopen", github):
                return main()

    def review_event(self, sha=HEAD, **overrides):
        return {"workflow_run": {"event": "pull_request_review", "head_sha": sha, "pull_requests": [], **overrides}}

    def states(self, github):
        return [(sha, payload["state"]) for sha, payload in github.statuses]

    def test_status_contract(self):
        github = FakeGitHub([pull()])
        self.assertEqual(0, self.run_main(github))
        [(sha, payload)] = github.statuses
        self.assertEqual(HEAD, sha)
        self.assertEqual("Owner approval", payload["context"])
        self.assertEqual("https://github.com/UltiKits/Example/actions/runs/99", payload["target_url"])
        self.assertLessEqual(len(payload["description"]), 140)

    def test_author_comes_from_the_api_and_not_from_the_event(self):
        github = FakeGitHub([pull()])
        self.run_main(github)
        self.assertEqual([(HEAD, "pending")], self.states(github))

    def test_head_comes_from_the_api_and_not_from_the_event(self):
        github = FakeGitHub([pull(user=OWNER, sha=OLD)])
        self.run_main(github)
        self.assertEqual([(OLD, "success")], self.states(github))

    def test_an_approval_on_a_later_page_is_found(self):
        noise = [review("COMMENTED", user=OTHER, at=1) for _ in range(100)]
        github = FakeGitHub([pull()], {5: noise + [review("APPROVED", at=2)]})
        self.run_main(github)
        self.assertEqual([(HEAD, "success")], self.states(github))

    def test_review_event_finds_a_fork_pull_request_by_head_commit(self):
        others = [pull(number, sha=OLD) for number in range(100, 200)]
        github = FakeGitHub([*others, pull()], {5: [review("APPROVED")]})
        self.assertEqual(0, self.run_main(github, "workflow_run", self.review_event()))
        self.assertEqual([(HEAD, "success")], self.states(github))

    def test_review_event_ignores_the_pull_requests_claimed_by_the_run(self):
        event = self.review_event(pull_requests=[{"number": 6}])
        github = FakeGitHub([pull(), pull(6, user=OWNER, sha=OLD)])
        self.run_main(github, "workflow_run", event)
        self.assertEqual([(HEAD, "pending")], self.states(github))

    def test_review_event_for_an_outdated_head_writes_nothing(self):
        github = FakeGitHub([pull(sha=OLD, user=OWNER)])
        self.assertEqual(0, self.run_main(github, "workflow_run", self.review_event()))
        self.assertEqual([], github.statuses)

    def test_every_open_pull_request_at_the_commit_must_qualify(self):
        # A commit status belongs to the commit, so one approved pull request must not vouch for another.
        pulls = [pull(5, user=OWNER), pull(6)]
        for reviews, expected in (({}, "pending"), ({6: [review("APPROVED")]}, "success")):
            with self.subTest(expected=expected):
                github = FakeGitHub(pulls, reviews)
                self.run_main(github)
                self.assertEqual([(HEAD, expected)], self.states(github))

    def test_a_new_pull_request_missing_from_the_listing_is_still_evaluated(self):
        github = FakeGitHub([pull()], listed=[pull(6, user=OWNER)])
        self.run_main(github)
        self.assertEqual([(HEAD, "pending")], self.states(github))

    def test_a_closed_pull_request_no_longer_holds_back_its_siblings(self):
        github = FakeGitHub([pull(5, state="closed"), pull(6, user=OWNER)])
        self.run_main(github)
        self.assertEqual([(HEAD, "success")], self.states(github))

    def test_a_closed_pull_request_alone_is_evaluated(self):
        github = FakeGitHub([pull(5, user=OWNER, state="closed")])
        self.run_main(github)
        self.assertEqual([(HEAD, "success")], self.states(github))

    def test_read_failures_replace_the_status_with_an_error(self):
        for name, event, fail in (
            ("pull_request_target", None, r"GET pulls/5$"),
            ("pull_request_target", None, r"GET pulls\?"),
            ("pull_request_target", None, r"GET pulls/5/reviews"),
            ("workflow_run", self.review_event(), r"GET pulls\?"),
            ("workflow_run", self.review_event(), r"GET pulls/5/reviews"),
        ):
            with self.subTest(event=name, fail=fail):
                github = FakeGitHub([pull()], {5: [review("APPROVED")]}, fail=[fail])
                self.assertEqual(1, self.run_main(github, name, event))
                self.assertEqual([(HEAD, "error")], self.states(github))

    def test_a_failure_on_a_later_review_page_does_not_approve(self):
        reviews = [review("APPROVED", at=1)] * 100
        github = FakeGitHub([pull()], {5: reviews}, fail=[r"reviews.*[?&]page=2"])
        self.assertEqual(1, self.run_main(github))
        self.assertEqual([(HEAD, "error")], self.states(github))

    def test_malformed_api_data_does_not_approve(self):
        github = FakeGitHub([pull()], {5: [{"state": "APPROVED", "user": OWNER}]})
        self.assertEqual(1, self.run_main(github))
        self.assertEqual([(HEAD, "error")], self.states(github))

    def test_a_failed_write_fails_the_job(self):
        github = FakeGitHub([pull(user=OWNER)], fail=["POST"])
        self.assertEqual(1, self.run_main(github))
        self.assertEqual([], github.statuses)


class WorkflowTest(unittest.TestCase):
    def read(self, path):
        return (ROOT / path).read_text(encoding="utf-8")

    def test_this_repository_uses_its_own_callers(self):
        for name in ("owner-approval.yml", "owner-approval-review.yml"):
            with self.subTest(name=name):
                self.assertEqual(self.read(f"callers/{name}"), self.read(f".github/workflows/{name}"))

    def test_no_job_shares_the_status_context(self):
        # A skipped job reports success under its own name and would satisfy the required check.
        for path in ("callers/owner-approval.yml", "callers/owner-approval-review.yml",
                     ".github/workflows/owner-approval-status.yml"):
            names = re.findall(r"^    name: *(.+)$", self.read(path), re.MULTILINE)
            with self.subTest(path=path):
                self.assertTrue(names)
                self.assertNotIn(owner_approval.CONTEXT, names)

    def test_the_review_workflow_is_the_one_the_gate_listens_to(self):
        name = re.search(r"^name: (.+)$", self.read("callers/owner-approval-review.yml"), re.MULTILINE)[1]
        self.assertIn(f"workflows: [{name}]", self.read("callers/owner-approval.yml"))

    def test_the_review_workflow_has_no_permissions(self):
        self.assertRegex(self.read("callers/owner-approval-review.yml"), r"(?m)^permissions: \{\}$")

    def test_scripts_do_not_interpolate_expressions(self):
        for path in ("callers/owner-approval-review.yml", ".github/workflows/owner-approval-status.yml"):
            for command in re.findall(r"^ *(?:- )?run: (.+)$", self.read(path), re.MULTILINE):
                self.assertNotIn("${{", command)
                self.assertNotIn("|", command)


if __name__ == "__main__":
    unittest.main()
