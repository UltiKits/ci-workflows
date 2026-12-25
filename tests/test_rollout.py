import copy
import re
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

from scripts.pr_spec import check
from scripts.rollout import rollout


def repository(name, **overrides):
    return {
        "id": 1234,
        "name": name,
        "full_name": f"UltiKits/{name}",
        "archived": False,
        "visibility": "public",
        "default_branch": "main",
        "has_issues": True,
        "allow_merge_commit": True,
        "allow_squash_merge": True,
        "allow_rebase_merge": False,
        **overrides,
    }


PR_SPEC = ".github/workflows/pr-spec.yml"
GATE = ".github/workflows/owner-approval.yml"
SIGNAL = ".github/workflows/owner-approval-signal.yml"
TEMPLATES = {PR_SPEC: b"spec", GATE: b"gate", SIGNAL: b"signal"}


def merged_contents(api, repo, branch, path=PR_SPEC):
    return (TEMPLATES[path], "sha") if path in TEMPLATES else (None, None)


class RolloutTest(unittest.TestCase):
    def test_paginated_results_are_decoded_without_slurp(self):
        with patch.object(rollout.subprocess, "run", return_value=subprocess.CompletedProcess(
                [], 0, '{"id":1}\n{"id":2}\n', '')) as command:
            client = rollout.GitHub(apply=False)
            self.assertEqual([{"id": 1}, {"id": 2}], client.request("example", pages=True))
            args = command.call_args.args[0]
            self.assertIn("--paginate", args)
            self.assertNotIn("--slurp", args)

    def test_paginated_actions_results_use_the_nested_array(self):
        with patch.object(rollout.subprocess, "run", return_value=subprocess.CompletedProcess(
                [], 0, '{"id":1}\n', '')) as command:
            client = rollout.GitHub(apply=False)
            self.assertEqual([{"id": 1}], client.request("example", pages=True, items="jobs"))
            self.assertIn(".jobs[]", command.call_args.args[0])

    def test_dry_run_rejects_writes_before_invoking_gh(self):
        with patch.object(rollout.subprocess, "run") as command:
            with self.assertRaisesRegex(rollout.RolloutError, "Dry run refused"):
                rollout.GitHub(apply=False).request("example", method="POST", payload={})
            command.assert_not_called()

    def test_repository_inventory_exclusions(self):
        repositories = [
            repository("Active"),
            repository("Closed", archived=True),
            repository("ultitools-kotlin"),
            repository("UltiCore", visibility="private", has_issues=False),
            repository("Empty"),
            repository("Private", visibility="private"),
        ]
        probed = []

        def has_commit(repo):
            probed.append(repo["name"])
            return repo["name"] != "Empty"

        included, excluded = rollout.filter_repositories(repositories, has_commit)
        self.assertEqual(["Active", "Private"], [repo["name"] for repo in included])
        self.assertEqual(["Active", "Empty", "Private"], probed)
        self.assertEqual("issues disabled", excluded["UltiKits/UltiCore"])
        self.assertEqual("no default-branch commit", excluded["UltiKits/Empty"])

    def test_required_checks_and_merge_methods_are_configured(self):
        repo = repository("UltiTools-Dev-Doc", default_branch="master")
        checks = rollout.required_checks(repo, evaluate=True)
        self.assertEqual("evaluate", checks["enforcement"])
        self.assertEqual([], checks["bypass_actors"])
        rules = {rule["type"]: rule.get("parameters") for rule in checks["rules"]}
        self.assertEqual({"deletion", "non_fast_forward", "pull_request", "required_status_checks"},
                         set(rules))
        self.assertEqual(0, rules["pull_request"]["required_approving_review_count"])
        self.assertEqual(["merge", "squash"], rules["pull_request"]["allowed_merge_methods"])
        contexts = rules["required_status_checks"]["required_status_checks"]
        self.assertIn({"context": "PR spec / Validate", "integration_id": 15368}, contexts)
        self.assertIn({"context": "Owner approval", "integration_id": 15368}, contexts)
        self.assertIn({"context": "Site builds with dead-link checking", "integration_id": 15368}, contexts)
        self.assertTrue(all(context["integration_id"] == 15368 for context in contexts))

    def test_ruleset_comparison_ignores_server_metadata_and_order_but_not_policy(self):
        desired = rollout.required_checks(repository("UltiTools-Reborn"))
        existing = copy.deepcopy(desired)
        existing.update(id=123, source="UltiKits/UltiTools-Reborn", created_at="2026-12-09")
        existing["rules"].reverse()
        existing["rules"][0]["parameters"]["required_status_checks"].reverse()
        self.assertTrue(rollout.same_ruleset(existing, desired))
        existing["rules"][0]["parameters"]["required_status_checks"][0]["integration_id"] = 99
        self.assertFalse(rollout.same_ruleset(existing, desired))

    def test_workflow_host_requires_owner_approval_but_not_the_pr_spec(self):
        checks = rollout.required_checks(repository("ci-workflows"))
        [status_checks] = [rule for rule in checks["rules"] if rule["type"] == "required_status_checks"]
        self.assertEqual([{"context": "Owner approval", "integration_id": 15368}],
                         status_checks["parameters"]["required_status_checks"])

    def test_templates_cover_every_caller(self):
        self.assertEqual({PR_SPEC, GATE, SIGNAL}, set(rollout.caller_templates()))

    def test_callers_skip_the_workflow_host_even_without_its_config(self):
        host = repository("ci-workflows")
        other = repository("Active")
        api = Mock(apply=True)
        for config in (rollout.CONFIG, {}):
            with self.subTest(configured=bool(config)), patch.object(rollout, "CONFIG", config), \
                    patch.object(rollout, "contents", return_value=(None, None)) as contents, \
                    patch.object(rollout, "apply_caller") as apply_caller, redirect_stdout(StringIO()) as output:
                rollout.callers(api, [host, other], TEMPLATES)
                self.assertIn("UltiKits/ci-workflows: skip caller", output.getvalue())
                self.assertTrue(all(call.args[1] == other for call in contents.call_args_list))
                apply_caller.assert_called_once_with(api, other, TEMPLATES, "main", False)

    def test_apply_caller_refuses_direct_calls_for_the_workflow_host(self):
        api = Mock(apply=True)
        api.request.side_effect = AssertionError("caller guard must run before any API request")
        with self.assertRaisesRegex(rollout.RolloutError, "hosts the reusable workflow"):
            rollout.apply_caller(api, repository("ci-workflows"), TEMPLATES, "main")
        api.request.assert_not_called()

    def test_workflow_host_needs_owner_approval_evidence_only(self):
        repo = repository("ci-workflows")
        for proven in (True, False):
            api = Mock(apply=True)
            with self.subTest(proven=proven), patch.object(rollout, "require_admin", return_value=repo), \
                    patch.object(rollout, "contents", side_effect=merged_contents) as contents, \
                    patch.object(rollout, "has_successful_check") as successful_check, \
                    patch.object(rollout, "has_owner_status", return_value=proven), \
                    patch.object(rollout, "ruleset_list", return_value=[]), redirect_stdout(StringIO()):
                if proven:
                    rollout.rulesets(api, [repo], TEMPLATES, evaluate=False)
                else:
                    with self.assertRaisesRegex(rollout.RolloutError, "no rulesets were changed"):
                        rollout.rulesets(api, [repo], TEMPLATES, evaluate=False)
                successful_check.assert_not_called()
                self.assertEqual({GATE, SIGNAL}, {call.args[3] for call in contents.call_args_list})
            self.assertEqual(["Required checks"] if proven else [],
                             [call.kwargs["payload"]["name"] for call in api.request.call_args_list])

    def test_rollout_pr_body_passes_checker(self):
        for paths in (TEMPLATES, [PR_SPEC]):
            body = rollout.caller_pr_body(42, paths)
            result = check(body, "maintainer", lambda number: {"state": "open"})
            self.assertEqual([], result.errors)
            self.assertEqual(GATE in paths, "Owner approval" in body)

    def template_root(self, directory, text):
        (Path(directory) / "callers").mkdir()
        (Path(directory) / "callers" / "pr-spec.yml").write_text(text, encoding="utf-8")
        return patch.object(rollout, "ROOT", Path(directory))

    def test_the_workflow_host_is_read_from_the_pr_spec_caller(self):
        text = "jobs:\n  pr-spec:\n    uses: UltiKits/shared/.github/workflows/pr-spec.yml@main\n"
        with tempfile.TemporaryDirectory() as directory, self.template_root(directory, text):
            self.assertEqual([GATE, SIGNAL], rollout.caller_paths(repository("shared")))
            self.assertIn(PR_SPEC, rollout.caller_paths(repository("ci-workflows")))
            api = Mock(apply=True)
            with self.assertRaisesRegex(rollout.RolloutError, "hosts the reusable workflow"):
                rollout.apply_caller(api, repository("shared"), TEMPLATES, "main")
            api.request.assert_not_called()

    def test_an_unreadable_workflow_host_stops_the_rollout(self):
        with tempfile.TemporaryDirectory() as directory, self.template_root(directory, "jobs: {}\n"):
            with self.assertRaisesRegex(rollout.RolloutError, "cannot read the workflow repository"):
                rollout.is_workflow_host(repository("Active"))

    def test_callers_refuse_to_overwrite_a_reusable_workflow(self):
        reusable = (b"on:\n  workflow_call:\n", b"on: [push, workflow_call]\n",
                    b"on: {push: {branches: ['a#b']}, workflow_call: {}}\n")
        for apply in (True, False):
            for body in reusable:
                # The second protected branch holds it: the first one must not be written either.
                repo = repository("UltiTools-Dev-Doc", default_branch="master")
                api = Mock(apply=apply)
                with self.subTest(apply=apply, body=body), \
                        patch.object(rollout, "contents", side_effect=lambda _api, _repo, branch, path: (
                            (body, "sha") if (branch, path) == ("alpha", GATE) else (None, None))), \
                        patch.object(rollout, "apply_caller") as apply_caller, redirect_stdout(StringIO()):
                    with self.assertRaisesRegex(rollout.RolloutError, f"alpha: {GATE} is a reusable workflow"):
                        rollout.callers(api, [repo], TEMPLATES)
                    apply_caller.assert_not_called()
                    api.request.assert_not_called()

    def test_apply_caller_writes_nothing_over_a_reusable_workflow(self):
        api = Mock(apply=True)
        api.request.side_effect = lambda path, **kwargs: [] if "/pulls?" in path else {"html_url": "pr"}
        with patch.object(rollout, "branch_ref", side_effect=[{"object": {"sha": "base"}}, None]), \
                patch.object(rollout, "contents", return_value=(b"on:\n  workflow_call:\n", "sha")), \
                patch.object(rollout, "open_issue", return_value=42) as open_issue, redirect_stdout(StringIO()):
            with self.assertRaisesRegex(rollout.RolloutError, "is a reusable workflow"):
                rollout.apply_caller(api, repository("UltiChat"), TEMPLATES, "main")
        open_issue.assert_not_called()
        self.assertTrue(all(call.kwargs.get("method", "GET") == "GET" for call in api.request.call_args_list))

    def test_a_comment_about_workflow_call_is_not_a_trigger(self):
        with patch.object(rollout, "contents", return_value=(b"# not workflow_call\non: push\n", "sha")), \
                patch.object(rollout, "apply_caller") as apply_caller, redirect_stdout(StringIO()):
            rollout.callers(Mock(apply=True), [repository("Private", visibility="private")], TEMPLATES)
        apply_caller.assert_called_once()

    def test_callers_skip_a_repository_that_keeps_its_own_callers(self):
        api = Mock(apply=True)
        with patch.object(rollout, "contents") as contents, \
                patch.object(rollout, "apply_caller") as apply_caller, redirect_stdout(StringIO()) as output:
            rollout.callers(api, [repository("UltiTools-Reborn")], TEMPLATES)
        self.assertIn("UltiKits/UltiTools-Reborn: skip caller (keeps its own callers", output.getvalue())
        contents.assert_not_called()
        apply_caller.assert_not_called()

    def preflight(self, name, files, check_ran=True, status_seen=True):
        repo, api, output = repository(name), Mock(apply=True), StringIO()
        with patch.object(rollout, "require_admin", return_value=repo), \
                patch.object(rollout, "contents", side_effect=lambda *args: (
                    (files[args[3]], "sha") if args[3] in files else (None, None))), \
                patch.object(rollout, "has_successful_check", return_value=check_ran), \
                patch.object(rollout, "has_owner_status", return_value=status_seen), \
                patch.object(rollout, "ruleset_list", return_value=[]), redirect_stdout(output):
            try:
                rollout.rulesets(api, [repo], TEMPLATES, evaluate=False)
            except rollout.RolloutError:
                api.request.assert_not_called()
                return output.getvalue()
        api.request.assert_called_once()
        return None

    def test_rulesets_only_require_own_callers_to_exist_and_still_require_evidence(self):
        own = {path: b"own" for path in TEMPLATES}
        self.assertIsNone(self.preflight("UltiTools-Reborn", own))
        for path in TEMPLATES:
            with self.subTest(missing=path):
                files = {key: value for key, value in own.items() if key != path}
                self.assertIn(f"{path} not merged", self.preflight("UltiTools-Reborn", files))
        self.assertIn("no verified successful", self.preflight("UltiTools-Reborn", own, check_ran=False))
        self.assertIn("no verified Owner approval status",
                      self.preflight("UltiTools-Reborn", own, status_seen=False))

    def test_rulesets_still_compare_callers_elsewhere(self):
        for name, path in (("Active", PR_SPEC), ("ci-workflows", GATE)):
            with self.subTest(name=name):
                self.assertIn(f"{path} not merged", self.preflight(name, {**TEMPLATES, path: b"own"}))

    def test_private_repositories_only_get_the_pr_spec_caller(self):
        private, api = repository("Private", visibility="private"), Mock(apply=True)
        with patch.object(rollout, "contents", return_value=(None, None)), \
                patch.object(rollout, "apply_caller") as apply_caller, redirect_stdout(StringIO()):
            rollout.callers(api, [private], TEMPLATES)
        apply_caller.assert_called_once_with(api, private, {PR_SPEC: b"spec"}, "main", False)

    def test_the_maven_plugin_keeps_its_build_check(self):
        rule = rollout.required_checks(repository("ultitools-maven-plugin"))["rules"][-1]
        self.assertIn({"context": "build", "integration_id": 15368}, rule["parameters"]["required_status_checks"])

    def test_callers_plan_includes_alpha_and_deletes_only_incompatible_templates(self):
        repos = [repository("UltiChat"), repository("UltiTools-Reborn"),
                 repository("UltiTools-Dev-Doc", default_branch="master")]
        api = Mock(apply=False)
        output = StringIO()
        with patch.object(rollout, "contents", side_effect=lambda *args: (
                TEMPLATES.get(args[3], b"old"), "sha")), redirect_stdout(output):
            rollout.callers(api, repos, TEMPLATES)
        plan = output.getvalue()
        self.assertIn("UltiKits/UltiChat:main: would", plan)
        self.assertIn("delete .github/pull_request_template.md", plan)
        self.assertIn("UltiKits/UltiTools-Reborn: skip caller", plan)
        self.assertIn("UltiKits/UltiTools-Dev-Doc:master: callers already match", plan)
        self.assertIn("UltiKits/UltiTools-Dev-Doc:alpha: callers already match", plan)
        api.request.assert_not_called()

    def test_callers_plan_uses_distinct_head_branches_for_dev_doc(self):
        output = StringIO()
        with patch.object(rollout, "contents", return_value=(None, None)), redirect_stdout(output):
            rollout.callers(Mock(apply=False), [repository("UltiTools-Dev-Doc", default_branch="master")],
                            TEMPLATES)
        plan = output.getvalue()
        self.assertIn("on chore/shared-pr-checks, and open a PR to master", plan)
        self.assertIn("on chore/shared-pr-checks-alpha, and open a PR to alpha", plan)

    def test_dev_doc_protects_both_branches_whichever_is_the_default(self):
        for default, other in (("alpha", "master"), ("master", "alpha")):
            with self.subTest(default=default):
                repo = repository("UltiTools-Dev-Doc", default_branch=default)
                self.assertEqual([default, other], rollout.target_branches(repo))
                include = rollout.required_checks(repo)["conditions"]["ref_name"]["include"]
                self.assertEqual({"~DEFAULT_BRANCH", "refs/heads/alpha", "refs/heads/master"}, set(include))

    def test_callers_plan_lists_only_the_missing_files(self):
        output = StringIO()
        with patch.object(rollout, "contents", side_effect=lambda *args: (
                (b"spec", "sha") if args[3] == PR_SPEC else (None, None))), redirect_stdout(output):
            rollout.callers(Mock(apply=False), [repository("UltiMenu")], TEMPLATES)
        self.assertIn(GATE, output.getvalue())
        self.assertIn(SIGNAL, output.getvalue())
        self.assertNotIn(PR_SPEC, output.getvalue())

    def apply_to_branch(self, branch, comparison, remove_template=False):
        """Run apply_caller on an existing branch whose files are given by path."""
        api = Mock(apply=True)

        def request(path, method="GET", **kwargs):
            if "/compare/" in path:
                return {"ahead_by": len(comparison), "files": [
                    {"filename": name, "status": status} for name, status in comparison.items()]}
            return [] if "/pulls?" in path else {"html_url": "https://example.org/pr"}

        api.request.side_effect = request
        with patch.object(rollout, "branch_ref", side_effect=[{"object": {"sha": "base"}},
                                                               {"object": {"sha": "head"}}]), \
                patch.object(rollout, "contents", side_effect=lambda *args: (
                    (branch[args[3]], f"{args[3]}-blob") if args[3] in branch else (None, None))), \
                patch.object(rollout, "open_issue", return_value=42), redirect_stdout(StringIO()):
            rollout.apply_caller(api, repository("UltiChat"), TEMPLATES, "main", remove_template)
        return [(call.kwargs["method"], call.args[0].removeprefix("repos/UltiKits/UltiChat/"), call.kwargs["payload"])
                for call in api.request.call_args_list if call.kwargs.get("method", "GET") != "GET"]

    def test_caller_apply_deletes_template_and_resumes_a_partial_branch(self):
        template = ".github/pull_request_template.md"
        writes = self.apply_to_branch({PR_SPEC: b"spec", GATE: b"gate", template: b"old"}, {GATE: "added"},
                                      remove_template=True)
        self.assertEqual([("PUT", f"contents/{SIGNAL}"), ("DELETE", f"contents/{template}"), ("POST", "pulls")],
                         [write[:2] for write in writes])
        self.assertEqual(f"{template}-blob", writes[1][2]["sha"])
        self.assertEqual("main", writes[2][2]["base"])

    def test_caller_apply_updates_an_outdated_caller(self):
        writes = self.apply_to_branch({PR_SPEC: b"spec", GATE: b"older", SIGNAL: b"signal"}, {SIGNAL: "added"})
        self.assertEqual([("PUT", f"contents/{GATE}"), ("POST", "pulls")], [write[:2] for write in writes])
        self.assertEqual(f"{GATE}-blob", writes[0][2]["sha"])

    def test_caller_apply_refuses_a_branch_with_other_changes(self):
        merged = {PR_SPEC: b"spec", GATE: b"gate", SIGNAL: b"signal"}
        for branch, comparison in ((merged, {GATE: "added", "README.md": "modified"}),
                                   ({**merged, GATE: b"tampered"}, {GATE: "added"})):
            with self.subTest(comparison=comparison), \
                    self.assertRaisesRegex(rollout.RolloutError, "unrelated changes"):
                self.apply_to_branch(branch, comparison)

    def ruleset_api(self, restriction=None, checks=None, apply=True):
        """Serve the live rulesets of one repository and record what is written."""
        live = {}
        if restriction is not None:
            live[1] = {"id": 1, "name": "Merge restriction", "target": "branch", **restriction}
        if checks is not None:
            live[2] = {"id": 2, **checks}
        api = Mock(apply=apply)

        def request(path, method="GET", **kwargs):
            if method == "DELETE":
                del live[int(path.rsplit("/", 1)[1])]
                return None
            if "/rulesets?" in path:
                return [{"id": key, "name": value["name"]} for key, value in live.items()]
            return copy.deepcopy(live[int(re.search(r"rulesets/(\d+)", path)[1])])

        api.request.side_effect = request
        return api

    def remove(self, api, repo):
        output = StringIO()
        with patch.object(rollout, "require_admin", return_value=repo), redirect_stdout(output):
            rollout.remove_merge_restriction(api, [repo])
        return output.getvalue()

    def deleted(self, api):
        return [call.args[0] for call in api.request.call_args_list if call.kwargs.get("method") == "DELETE"]

    def test_merge_restriction_is_removed_once_owner_approval_is_enforced(self):
        repo = repository("Active")
        restriction = {"rules": [{"type": "update"}], "enforcement": "disabled"}
        api = self.ruleset_api(restriction, rollout.required_checks(repo))
        self.remove(api, repo)
        self.assertEqual(["repos/UltiKits/Active/rulesets/1"], self.deleted(api))
        self.assertIn("no Merge restriction", self.remove(api, repo))

    def test_merge_restriction_dry_run_only_reads(self):
        repo = repository("Active")
        api = self.ruleset_api({"rules": [{"type": "update"}]}, rollout.required_checks(repo), apply=False)
        self.assertIn("would delete Merge restriction (1)", self.remove(api, repo))
        self.assertEqual([], self.deleted(api))

    def test_merge_restriction_stays_while_owner_approval_is_not_enforced(self):
        repo = repository("Active")
        restriction = {"rules": [{"type": "update"}]}
        without_owner = rollout.required_checks(repo)
        without_owner["rules"][-1]["parameters"]["required_status_checks"].pop()
        for checks in (None, rollout.required_checks(repo, evaluate=True), without_owner):
            with self.subTest(checks=checks):
                api = self.ruleset_api(restriction, checks)
                with self.assertRaisesRegex(rollout.RolloutError, "no rulesets were deleted"):
                    self.remove(api, repo)
                self.assertEqual([], self.deleted(api))

    def test_an_unrelated_ruleset_with_the_same_name_is_not_deleted(self):
        repo = repository("Active")
        api = self.ruleset_api({"rules": [{"type": "update"}, {"type": "creation"}]}, rollout.required_checks(repo))
        with self.assertRaisesRegex(rollout.RolloutError, "no rulesets were deleted"):
            self.remove(api, repo)
        self.assertEqual([], self.deleted(api))

    def test_owner_status_must_come_from_actions_on_a_default_branch_pull_request(self):
        repo = repository("Active")
        good = {"context": "Owner approval", "state": "pending", "creator": {"id": 41898282}}
        for status, expected in ((good, True), ({**good, "state": "success"}, True),
                                 ({**good, "state": "error"}, False),
                                 ({**good, "context": "Other"}, False),
                                 ({**good, "creator": {"id": 7}}, False),
                                 ({**good, "creator": None}, False)):
            with self.subTest(status=status):
                api = Mock(apply=False)
                api.request.side_effect = [[{"head": {"sha": "abc"}}], [status]]
                self.assertEqual(expected, rollout.has_owner_status(api, repo))
                pulls, statuses = api.request.call_args_list
                self.assertIn("pulls?state=all&base=main&", pulls.args[0])
                self.assertIn("commits/abc/statuses", statuses.args[0])

    def test_repository_selection(self):
        repos = [repository("Active"), repository("Other")]
        self.assertEqual(repos, rollout.select(repos, None))
        self.assertEqual([repos[1]], rollout.select(repos, ["other"]))
        with self.assertRaisesRegex(rollout.RolloutError, "Missing"):
            rollout.select(repos, ["Active", "Missing"])

    def test_rulesets_refuse_issues_disabled_before_writing(self):
        repo = repository("Active")
        details = {**repo, "has_issues": False}
        api = Mock(apply=True)
        api.request.return_value = {"id": 42}
        with patch.object(rollout, "require_admin", return_value=details), redirect_stdout(StringIO()):
            with self.assertRaisesRegex(rollout.RolloutError, "issues disabled"):
                rollout.rulesets(api, [repo], TEMPLATES, evaluate=False)
        self.assertTrue(all(call.kwargs.get("method", "GET") == "GET" for call in api.request.call_args_list))

    def test_rulesets_require_all_callers_and_evidence_before_any_write(self):
        repo = repository("UltiTools-Dev-Doc", default_branch="master")
        for missing, check_ran, status_seen, problem in (
            (None, False, True, "master: no verified successful PR spec / Validate run"),
            (None, True, False, "master: no verified Owner approval status"),
            (("alpha", PR_SPEC), True, True, f"alpha: {PR_SPEC} not merged"),
            (("alpha", SIGNAL), True, True, f"alpha: {SIGNAL} not merged"),
            (("master", GATE), True, True, f"master: {GATE} not merged"),
        ):
            with self.subTest(problem=problem):
                api, output = Mock(apply=True), StringIO()
                with patch.object(rollout, "require_admin", return_value=repo), \
                        patch.object(rollout, "contents", side_effect=lambda _api, _repo, branch, path: (
                            (None, None) if (branch, path) == missing else (TEMPLATES[path], "sha"))), \
                        patch.object(rollout, "has_successful_check", return_value=check_ran), \
                        patch.object(rollout, "has_owner_status", return_value=status_seen), \
                        patch.object(rollout, "ruleset_list", return_value=[]), \
                        patch.object(rollout, "protection", return_value=None), redirect_stdout(output):
                    with self.assertRaisesRegex(rollout.RolloutError, "no rulesets were changed"):
                        rollout.rulesets(api, [repo], TEMPLATES, evaluate=False)
                self.assertIn(problem, output.getvalue())
                api.request.assert_not_called()

    def test_successful_check_requires_the_exact_job_and_a_pr_into_the_default_branch(self):
        repo = repository("UltiTools-Dev-Doc", default_branch="master")
        api = Mock(apply=True)
        other_branch = {"id": 1, "pull_requests": [{"base": {"ref": "alpha", "repo": {"id": 1234}}}]}
        default = {"id": 3, "run_attempt": 1,
                   "pull_requests": [{"base": {"ref": "master", "repo": {"id": 1234}}}]}
        almost = [{"name": "PR spec / Validate", "conclusion": "skipped"},
                  {"name": "Validate", "conclusion": "success"}]
        for jobs, expected in ((almost, False), (almost + [{"name": "PR spec / Validate",
                                                            "conclusion": "success"}], True)):
            with self.subTest(expected=expected):
                api.reset_mock()
                api.request.side_effect = [[other_branch, default], jobs]
                self.assertEqual(expected, rollout.has_successful_check(api, repo))
                runs, job_list = api.request.call_args_list
                self.assertIn("actions/workflows/pr-spec.yml/runs?", runs.args[0])
                self.assertIn("event=pull_request", runs.args[0])
                self.assertIn("runs/3/", job_list.args[0])

    def test_successful_check_recovers_the_pr_from_the_run_head_commit(self):
        repo = repository("UltiMenu", default_branch="master")
        head_sha = "26a198a38ec264d0288f04677d778b3bb583b50b"
        run = {"id": 4, "run_attempt": 2, "head_sha": head_sha, "pull_requests": []}
        api = Mock(apply=False)
        api.request.side_effect = [
            [run],
            [{"base": {"ref": "master", "repo": {"id": 1234}}, "head": {"sha": head_sha}}],
            [{"name": "PR spec / Validate", "conclusion": "success"}],
        ]
        self.assertTrue(rollout.has_successful_check(api, repo))
        _, commit_pulls, jobs = api.request.call_args_list
        self.assertEqual(f"repos/UltiKits/UltiMenu/commits/{head_sha}/pulls?per_page=100",
                         commit_pulls.args[0])
        self.assertTrue(commit_pulls.kwargs["pages"])
        self.assertIn("runs/4/attempts/2/jobs?", jobs.args[0])

    def test_successful_check_rejects_unrelated_prs_found_via_commit(self):
        repo = repository("UltiMenu", default_branch="master")
        head_sha = "26a198a38ec264d0288f04677d778b3bb583b50b"
        run = {"id": 4, "run_attempt": 2, "head_sha": head_sha, "pull_requests": []}
        unrelated_prs = [
            {"base": {"ref": "alpha", "repo": {"id": 1234}}, "head": {"sha": head_sha}},
            {"base": {"ref": "master", "repo": {"id": 5678}}, "head": {"sha": head_sha}},
        ]
        api = Mock(apply=False)
        api.request.side_effect = [[run], unrelated_prs]
        self.assertFalse(rollout.has_successful_check(api, repo))
        self.assertEqual(2, api.request.call_count)
        self.assertIn(f"commits/{head_sha}/pulls?", api.request.call_args.args[0])

    def test_successful_check_rejects_a_commit_pr_with_a_different_head(self):
        repo = repository("UltiTools-Dev-Doc", default_branch="master")
        run = {"id": 4, "run_attempt": 1, "head_sha": "validated-sha", "pull_requests": []}
        associated_prs = [
            {"base": {"ref": "alpha", "repo": {"id": 1234}}, "head": {"sha": "validated-sha"}},
            {"base": {"ref": "master", "repo": {"id": 1234}}, "head": {"sha": "release-sha"}},
        ]
        api = Mock(apply=False)
        api.request.side_effect = [[run], associated_prs, [{"name": "PR spec / Validate", "conclusion": "success"}]]
        self.assertFalse(rollout.has_successful_check(api, repo))
        self.assertEqual(2, api.request.call_count)

    def test_successful_check_continues_after_an_unavailable_commit_lookup(self):
        repo = repository("UltiMenu", default_branch="master")
        unavailable = {"id": 4, "head_sha": "unavailable-sha", "pull_requests": []}
        eligible = {"id": 5, "run_attempt": 1,
                    "pull_requests": [{"base": {"ref": "master", "repo": {"id": 1234}}}]}
        api = Mock(apply=False)
        api.request.side_effect = [[unavailable, eligible], None,
                                   [{"name": "PR spec / Validate", "conclusion": "success"}]]
        self.assertTrue(rollout.has_successful_check(api, repo))
        _, commit_pulls, jobs = api.request.call_args_list
        self.assertEqual((404, 422), commit_pulls.kwargs["missing"])
        self.assertIn("runs/5/", jobs.args[0])


if __name__ == "__main__":
    unittest.main()
