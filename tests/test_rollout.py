import copy
import subprocess
import unittest
from contextlib import redirect_stdout
from io import StringIO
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

    def test_merge_restriction_has_only_the_named_user(self):
        restriction, checks = rollout.ruleset_payloads(repository("Active"), 123)
        self.assertEqual([{"actor_id": 123, "actor_type": "User", "bypass_mode": "pull_request"}],
                         restriction["bypass_actors"])
        self.assertEqual([{"type": "update"}], restriction["rules"])
        self.assertEqual([], checks["bypass_actors"])
        self.assertEqual(["~DEFAULT_BRANCH"], restriction["conditions"]["ref_name"]["include"])
        self.assertEqual("active", restriction["enforcement"])

    def test_required_checks_and_merge_methods_are_configured(self):
        repo = repository("UltiTools-Dev-Doc", default_branch="master")
        restriction, checks = rollout.ruleset_payloads(repo, 123, evaluate=True)
        self.assertEqual("evaluate", checks["enforcement"])
        self.assertEqual(["~DEFAULT_BRANCH", "refs/heads/alpha"],
                         checks["conditions"]["ref_name"]["include"])
        self.assertEqual(restriction["conditions"], checks["conditions"])
        rules = {rule["type"]: rule.get("parameters") for rule in checks["rules"]}
        self.assertEqual({"deletion", "non_fast_forward", "pull_request", "required_status_checks"},
                         set(rules))
        self.assertEqual(0, rules["pull_request"]["required_approving_review_count"])
        self.assertEqual(["merge", "squash"], rules["pull_request"]["allowed_merge_methods"])
        contexts = rules["required_status_checks"]["required_status_checks"]
        self.assertIn({"context": "PR spec / Validate", "integration_id": 15368}, contexts)
        self.assertIn({"context": "Site builds with dead-link checking", "integration_id": 15368}, contexts)
        self.assertTrue(all(context["integration_id"] == 15368 for context in contexts))

    def test_ruleset_comparison_ignores_server_metadata_and_order_but_not_policy(self):
        _, desired = rollout.ruleset_payloads(repository("UltiTools-Reborn"), 123)
        existing = copy.deepcopy(desired)
        existing.update(id=123, source="UltiKits/UltiTools-Reborn", created_at="2026-12-09")
        existing["rules"].reverse()
        existing["rules"][0]["parameters"]["required_status_checks"].reverse()
        self.assertTrue(rollout.same_ruleset(existing, desired))
        existing["rules"][0]["parameters"]["required_status_checks"][0]["integration_id"] = 99
        self.assertFalse(rollout.same_ruleset(existing, desired))

    def test_workflow_host_keeps_merge_restriction_without_required_status_checks(self):
        restriction, checks = rollout.ruleset_payloads(repository("ci-workflows"), 123)
        self.assertEqual("Merge restriction", restriction["name"])
        self.assertEqual([{"type": "update"}], restriction["rules"])
        self.assertEqual([{"actor_id": 123, "actor_type": "User", "bypass_mode": "pull_request"}],
                         restriction["bypass_actors"])
        self.assertEqual({"deletion", "non_fast_forward", "pull_request"},
                         {rule["type"] for rule in checks["rules"]})

    def test_callers_skip_the_workflow_host_even_without_its_config(self):
        host = repository("ci-workflows")
        other = repository("Active")
        api = Mock(apply=True)
        for config in (rollout.CONFIG, {}):
            with self.subTest(configured=bool(config)), patch.object(rollout, "CONFIG", config), \
                    patch.object(rollout, "contents", return_value=(None, None)) as contents, \
                    patch.object(rollout, "apply_caller") as apply_caller, redirect_stdout(StringIO()) as output:
                rollout.callers(api, [host, other], b"caller")
                self.assertIn("UltiKits/ci-workflows: skip caller", output.getvalue())
                self.assertTrue(all(call.args[1] == other for call in contents.call_args_list))
                apply_caller.assert_called_once_with(api, other, b"caller", "main", False)

    def test_apply_caller_refuses_direct_calls_for_the_workflow_host(self):
        api = Mock(apply=True)
        api.request.side_effect = AssertionError("caller guard must run before any API request")
        with self.assertRaisesRegex(rollout.RolloutError, "hosts the reusable workflow"):
            rollout.apply_caller(api, repository("ci-workflows"), b"caller", "main")
        api.request.assert_not_called()

    def test_rulesets_do_not_require_caller_evidence_for_the_workflow_host(self):
        repo = repository("ci-workflows")
        api = Mock(apply=True)
        api.request.return_value = {"id": 42}
        with patch.object(rollout, "require_admin", return_value=repo), \
                patch.object(rollout, "contents", return_value=(b"reusable", "sha")) as contents, \
                patch.object(rollout, "has_successful_check", return_value=False) as successful_check, \
                patch.object(rollout, "ruleset_list", return_value=[]), redirect_stdout(StringIO()):
            rollout.rulesets(api, [repo], b"caller", evaluate=False)
        contents.assert_not_called()
        successful_check.assert_not_called()
        self.assertEqual(["Merge restriction", "Required checks"], [
            call.kwargs["payload"]["name"] for call in api.request.call_args_list
            if call.kwargs.get("method") == "POST"
        ])

    def test_rollout_pr_body_passes_checker(self):
        result = check(rollout.caller_pr_body(42), "maintainer", lambda number: {"state": "open"})
        self.assertEqual([], result.errors)

    def test_callers_plan_includes_alpha_and_deletes_only_incompatible_templates(self):
        repos = [repository("UltiChat"), repository("UltiTools-Reborn"),
                 repository("UltiTools-Dev-Doc", default_branch="master")]
        api = Mock(apply=False)
        output = StringIO()
        with patch.object(rollout, "contents", return_value=(b"caller", "sha")), redirect_stdout(output):
            rollout.callers(api, repos, b"caller")
        plan = output.getvalue()
        self.assertIn("UltiKits/UltiChat:main: would", plan)
        self.assertIn("delete .github/pull_request_template.md", plan)
        self.assertIn("UltiKits/UltiTools-Reborn:main: caller already matches", plan)
        self.assertIn("UltiKits/UltiTools-Dev-Doc:master: caller already matches", plan)
        self.assertIn("UltiKits/UltiTools-Dev-Doc:alpha: caller already matches", plan)
        api.request.assert_not_called()

    def test_callers_plan_uses_distinct_head_branches_for_dev_doc(self):
        output = StringIO()
        with patch.object(rollout, "contents", return_value=(None, None)), redirect_stdout(output):
            rollout.callers(Mock(apply=False), [repository("UltiTools-Dev-Doc", default_branch="master")],
                            b"caller")
        plan = output.getvalue()
        self.assertIn("on chore/pr-spec-check, and open a PR to master", plan)
        self.assertIn("on chore/pr-spec-check-alpha, and open a PR to alpha", plan)

    def test_caller_apply_deletes_template_and_resumes_a_partial_branch(self):
        repo = repository("UltiChat")
        api = Mock(apply=True)
        api.request.side_effect = [[], {"ahead_by": 1, "files": [
            {"filename": ".github/workflows/pr-spec.yml", "status": "added"},
        ]}, None, {"html_url": "https://example.org/pr"}]
        with patch.object(rollout, "branch_ref", side_effect=[{"object": {"sha": "base"}},
                                                               {"object": {"sha": "head"}}]), \
                patch.object(rollout, "contents", side_effect=[(b"caller", "caller-blob"),
                                                               (b"old", "template-blob")]), \
                patch.object(rollout, "open_issue", return_value=42), redirect_stdout(StringIO()):
            rollout.apply_caller(api, repo, b"caller", "main", remove_template=True)
        deletion, pull = api.request.call_args_list[-2:]
        self.assertEqual(("repos/UltiKits/UltiChat/contents/.github/pull_request_template.md",), deletion.args)
        self.assertEqual("DELETE", deletion.kwargs["method"])
        self.assertEqual("template-blob", deletion.kwargs["payload"]["sha"])
        self.assertEqual("main", pull.kwargs["payload"]["base"])

    def test_rulesets_refuse_issues_disabled_before_writing(self):
        repo = repository("Active")
        details = {**repo, "has_issues": False}
        api = Mock(apply=True)
        api.request.return_value = {"id": 42}
        with patch.object(rollout, "require_admin", return_value=details), redirect_stdout(StringIO()):
            with self.assertRaisesRegex(rollout.RolloutError, "issues disabled"):
                rollout.rulesets(api, [repo], b"caller", evaluate=False)
        self.assertTrue(all(call.kwargs.get("method", "GET") == "GET" for call in api.request.call_args_list))

    def test_rulesets_require_all_target_callers_and_a_successful_run_before_any_write(self):
        repo = repository("UltiTools-Dev-Doc", default_branch="master")
        for evaluate, alpha, success in ((False, b"caller", False), (True, None, True)):
            with self.subTest(evaluate=evaluate), redirect_stdout(StringIO()):
                api = Mock(apply=True)
                api.request.return_value = {"id": 42}
                with patch.object(rollout, "require_admin", return_value=repo), \
                        patch.object(rollout, "contents", side_effect=[(b"caller", "sha"), (alpha, None)]), \
                        patch.object(rollout, "has_successful_check", return_value=success, create=True), \
                        patch.object(rollout, "ruleset_list", return_value=[]), \
                        patch.object(rollout, "protection", return_value=None):
                    with self.assertRaisesRegex(rollout.RolloutError, "no rulesets were changed"):
                        rollout.rulesets(api, [repo], b"caller", evaluate=evaluate)
                self.assertTrue(all(call.kwargs.get("method", "GET") == "GET" for call in api.request.call_args_list))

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
