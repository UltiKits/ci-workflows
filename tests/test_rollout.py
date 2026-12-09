import copy
import subprocess
import unittest
from unittest.mock import patch

from scripts.pr_spec import check
from scripts.rollout import rollout


def repository(name, **overrides):
    return {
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

    def test_rollout_pr_body_passes_checker(self):
        result = check(rollout.caller_pr_body(42), "maintainer", lambda number: {"state": "open"})
        self.assertEqual([], result.errors)


if __name__ == "__main__":
    unittest.main()
