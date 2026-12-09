import argparse
import base64
import json
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote, urlencode


ORGANIZATION = "UltiKits"
WORKFLOW_HOST = f"{ORGANIZATION}/ci-workflows"
MAINTAINER = "wisdommen"
EXCLUDED = {"ultitools-kotlin": "excluded by rollout scope", "UltiCore": "issues disabled"}
EXPECTED = (38, 29)
CHECK = "PR spec / Validate"
GITHUB_ACTIONS_APP = 15368
CALLER = ".github/workflows/pr-spec.yml"
LOCAL_TEMPLATE = ".github/pull_request_template.md"
KEEP_TEMPLATE = {".github", "UltiTools-Reborn", "UltiTools-Dev-Doc"}
BRANCH = "chore/pr-spec-check"
TITLE = "Adopt the PR spec check"
ROOT = Path(__file__).resolve().parents[2]
CONFIG = json.loads(Path(__file__).with_name("config.json").read_text(encoding="utf-8"))


class RolloutError(RuntimeError):
    pass


class GitHub:
    def __init__(self, apply):
        self.apply = apply

    def request(self, path, *, method="GET", payload=None, pages=False, items="", missing=()):
        if method != "GET" and not self.apply:
            raise RolloutError(f"Dry run refused {method} {path}")
        command = ["gh", "api", "--hostname", "github.com", "--method", method, path]
        if pages:
            command.extend(["--paginate", "--jq", f".{items}[]"])
        if payload is not None:
            command.extend(["--input", "-"])
        result = subprocess.run(command, input=json.dumps(payload) if payload is not None else "",
                                capture_output=True, text=True, check=False)
        if result.returncode:
            status = re.search(r"\(HTTP (\d{3})\)", result.stderr)
            if status and int(status[1]) in missing:
                return None
            raise RolloutError(f"{method} {path}: {result.stderr.strip()}")
        if pages:
            return [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
        return json.loads(result.stdout) if result.stdout else None


def endpoint(repo, suffix):
    return f"repos/{repo['full_name']}/{suffix}"


def is_workflow_host(repo):
    return repo["full_name"].casefold() == WORKFLOW_HOST.casefold()


def filter_repositories(repositories, has_commit):
    included, excluded = [], {}
    for repo in sorted(repositories, key=lambda value: value["name"].casefold()):
        if repo["archived"]:
            reason = "archived"
        elif repo["name"] in EXCLUDED:
            reason = EXCLUDED[repo["name"]]
        elif not repo["default_branch"] or not has_commit(repo):
            reason = "no default-branch commit"
        else:
            included.append(repo)
            continue
        excluded[repo["full_name"]] = reason
    return included, excluded


def inventory(api):
    repositories = api.request(f"orgs/{ORGANIZATION}/repos?type=all&per_page=100", pages=True)

    def has_commit(repo):
        query = urlencode({"sha": repo["default_branch"], "per_page": 1})
        return bool(api.request(endpoint(repo, f"commits?{query}"), missing=(409,)))

    included, excluded = filter_repositories(repositories, has_commit)
    public = sum(repo["visibility"] == "public" for repo in included)
    print(f"Eligible: {len(included)} repositories ({public} public, {len(included) - public} non-public)")
    for repo in included:
        print(f"  {repo['full_name']} ({repo['visibility']}; {repo['default_branch']})")
    for name, reason in excluded.items():
        print(f"  Excluded {name}: {reason}")
    if (len(included), public) != EXPECTED:
        print(f"Inventory differs from expected {EXPECTED[0]} total / {EXPECTED[1]} public: "
              f"{len(repositories)} visible via the API minus {len(excluded)} exclusions listed above.")
    return included


def caller_pr_body(issue, remove_template=False):
    cleanup = (f" Remove `{LOCAL_TEMPLATE}` so GitHub uses the organization default PR template."
               if remove_template else "")
    return f"""Closes #{issue}

## What and why
Run the shared PR spec check so contributors can see which PR details are missing.{cleanup}

## Threat model
Pull request text is untrusted data. The shared validator uses read-only permissions and treats the body as data.

### Known limitation
A PR can change `{CALLER}` and spoof the required check. Once the check is required, maintainers must reject any PR that changes this file. Enforcing the workflow with an organization-level workflows ruleset requires a paid GitHub plan and is outside this rollout.

## Tests
The shared workflow's PR spec and rollout unit tests exercise the validator and the generated PR body.

UAT: not required — CI/repository metadata only; proved by PR spec and rollout unit tests.
Breaking: none
Docs: none
"""


def contents(api, repo, branch, path=CALLER):
    query = urlencode({"ref": branch})
    entry = api.request(endpoint(repo, f"contents/{path}?{query}"), missing=(404,))
    if entry is None:
        return None, None
    if not isinstance(entry, dict) or entry.get("type") != "file" or entry.get("encoding") != "base64":
        raise RolloutError(f"{repo['full_name']}:{branch}: {path} is not a regular file")
    return base64.b64decode(entry["content"]), entry["sha"]


def branch_ref(api, repo, branch):
    return api.request(endpoint(repo, f"git/ref/heads/{quote(branch)}"), missing=(404,))


def caller_issue_title(repo, target):
    return TITLE if target == repo["default_branch"] else f"{TITLE} on {target}"


def open_issue(api, repo, target):
    title = caller_issue_title(repo, target)
    payload = {"title": title, "body": f"Add the shared PR spec workflow to `{target}` to validate PR bodies, "
                                       "with diagnostics in GitHub Actions and a read-only token."}
    issues = api.request(endpoint(repo, "issues?state=open&per_page=100"), pages=True)
    matches = [issue for issue in issues if issue["title"] == title and "pull_request" not in issue]
    if len(matches) > 1:
        raise RolloutError(f"{repo['full_name']}: multiple open issues titled {title!r}")
    if matches:
        print(f"  Reuse issue #{matches[0]['number']}")
        return matches[0]["number"]
    issue = api.request(endpoint(repo, "issues"), method="POST", payload=payload)
    print(f"  Opened {issue['html_url']}")
    return issue["number"]


def caller_branch(repo, target):
    return BRANCH if target == repo["default_branch"] else f"{BRANCH}-{target}"


def apply_caller(api, repo, template, target, remove_template=False):
    if is_workflow_host(repo):
        raise RolloutError(f"{repo['full_name']} hosts the reusable workflow; refusing to write a caller.")
    base = branch_ref(api, repo, target)
    if base is None:
        raise RolloutError(f"{repo['full_name']}:{target}: target branch was not found")
    base_sha = base["object"]["sha"]
    branch = caller_branch(repo, target)
    existing = branch_ref(api, repo, branch)
    query = urlencode({"state": "open", "head": f"{ORGANIZATION}:{branch}", "per_page": 100})
    pulls = api.request(endpoint(repo, f"pulls?{query}"), pages=True)
    ref = existing["object"]["sha"] if existing else base_sha
    branch_content, blob_sha = contents(api, repo, ref)
    template_sha = contents(api, repo, ref, LOCAL_TEMPLATE)[1] if remove_template else None
    if existing and ref != base_sha:
        comparison = api.request(endpoint(repo, f"compare/{base_sha}...{ref}"))
        allowed = {CALLER: {"added", "modified"} if branch_content == template else set()}
        if remove_template:
            allowed[LOCAL_TEMPLATE] = {"removed"}
        if (not 0 < comparison["ahead_by"] <= len(allowed) or not comparison["files"]
                or any(entry["status"] not in allowed.get(entry["filename"], ())
                       for entry in comparison["files"])):
            raise RolloutError(f"{repo['full_name']}: existing branch {branch} contains unrelated changes")
    if pulls:
        if (len(pulls) == 1 and pulls[0]["title"] == TITLE
                and pulls[0]["base"]["ref"] == target and branch_content == template and template_sha is None):
            print(f"  Reuse {pulls[0]['html_url']}")
            return
        raise RolloutError(f"{repo['full_name']}: an open PR already uses {branch} with different content or metadata")

    issue = open_issue(api, repo, target)
    if not existing:
        api.request(endpoint(repo, "git/refs"), method="POST", payload={"ref": f"refs/heads/{branch}", "sha": base_sha})
    if branch_content != template:
        payload = {"message": "ci: adopt the shared PR spec check", "branch": branch,
                   "content": base64.b64encode(template).decode("ascii")}
        if blob_sha:
            payload["sha"] = blob_sha
        api.request(endpoint(repo, f"contents/{CALLER}"), method="PUT", payload=payload)
    if template_sha is not None:
        api.request(endpoint(repo, f"contents/{LOCAL_TEMPLATE}"), method="DELETE", payload={
            "message": "ci: use the organization PR template", "branch": branch, "sha": template_sha,
        })
    pr = api.request(endpoint(repo, "pulls"), method="POST", payload={
        "title": TITLE, "body": caller_pr_body(issue, remove_template), "head": branch, "base": target,
    })
    print(f"  Opened {pr['html_url']}")


def callers(api, repositories, template):
    targets = []
    for repo in repositories:
        exclusion = CONFIG.get(repo["name"], {}).get("caller_exclusion")
        if is_workflow_host(repo):
            exclusion = exclusion or "hosts the reusable workflow"
        if exclusion:
            print(f"{repo['full_name']}: skip caller ({exclusion})")
        else:
            targets.append(repo)
    disabled = [repo["full_name"] for repo in targets if not repo["has_issues"]]
    if disabled:
        raise RolloutError(f"Issue creation is disabled for {', '.join(disabled)}; confirm the rollout scope.")
    removals = 0
    for repo in targets:
        for target in target_branches(repo):
            current, _ = contents(api, repo, target)
            remove_template = (repo["name"] not in KEEP_TEMPLATE
                               and contents(api, repo, target, LOCAL_TEMPLATE)[1] is not None)
            removals += remove_template
            if current == template and not remove_template:
                print(f"{repo['full_name']}:{target}: caller already matches")
            elif not api.apply:
                changes = [f"commit {CALLER}"] if current != template else []
                if remove_template:
                    changes.append(f"delete {LOCAL_TEMPLATE}")
                print(f"{repo['full_name']}:{target}: would ensure issue {caller_issue_title(repo, target)!r}, "
                      f"{' and '.join(changes)} on {caller_branch(repo, target)}, and open a PR to {target}")
            else:
                print(f"{repo['full_name']}:{target}: adopting caller")
                apply_caller(api, repo, template, target, remove_template)
    if not api.apply:
        print(f"Local PR templates to remove: {removals}")


def target_branches(repo):
    return [repo["default_branch"], *CONFIG.get(repo["name"], {}).get("extra_branches", [])]


def ruleset_payloads(repo, user_id, evaluate=False):
    settings = CONFIG.get(repo["name"], {})
    conditions = {"ref_name": {"exclude": [], "include": [
        "~DEFAULT_BRANCH", *(f"refs/heads/{branch}" for branch in settings.get("extra_branches", [])),
    ]}}
    common = {"target": "branch", "conditions": conditions, "enforcement": "evaluate" if evaluate else "active"}
    methods = [method for method, setting in (("merge", "allow_merge_commit"),
               ("squash", "allow_squash_merge"), ("rebase", "allow_rebase_merge")) if repo[setting]]
    if not methods:
        raise RolloutError(f"{repo['full_name']}: no merge methods enabled")
    restriction = dict(common, name="Merge restriction", rules=[{"type": "update"}], bypass_actors=[{
        "actor_type": "User", "actor_id": user_id, "bypass_mode": "pull_request",
    }])
    required = dict(common, name="Required checks", bypass_actors=[], rules=[
        {"type": "deletion"},
        {"type": "non_fast_forward"},
        {"type": "pull_request", "parameters": {
            "allowed_merge_methods": methods,
            "dismiss_stale_reviews_on_push": False,
            "dismissal_restriction": {"allowed_actors": [], "enabled": False},
            "require_code_owner_review": False,
            "require_extra_approval_for_unattributed_changes": True,
            "require_last_push_approval": False,
            "required_approving_review_count": 0,
            "required_review_thread_resolution": False,
            "required_reviewers": [],
        }},
    ])
    contexts = ([] if is_workflow_host(repo) else [CHECK]) + settings.get("checks", [])
    if contexts:
        required["rules"].append({"type": "required_status_checks", "parameters": {
            "do_not_enforce_on_create": False,
            "strict_required_status_checks_policy": False,
            "required_status_checks": [{"context": context, "integration_id": GITHUB_ACTIONS_APP}
                                       for context in contexts],
        }})
    return restriction, required


def normalized(value):
    if isinstance(value, dict):
        return {key: normalized(item) for key, item in value.items()}
    if isinstance(value, list):
        return sorted((normalized(item) for item in value), key=lambda item: json.dumps(item, sort_keys=True))
    return value


def same_ruleset(existing, desired):
    return normalized({key: existing.get(key) for key in desired}) == normalized(desired)


def ruleset_list(api, repo, parents):
    return api.request(endpoint(repo, f"rulesets?includes_parents={str(parents).lower()}&per_page=100"), pages=True)


def get_ruleset(api, repo, ruleset_id, parents=False):
    return api.request(endpoint(repo, f"rulesets/{ruleset_id}?includes_parents={str(parents).lower()}"))


def protection(api, repo, branch):
    return api.request(endpoint(repo, f"branches/{quote(branch, safe='')}/protection"), missing=(404,))


def require_admin(api, repo):
    details = api.request(f"repos/{repo['full_name']}")
    if not details.get("permissions", {}).get("admin"):
        raise RolloutError(f"{repo['full_name']}: use a GitHub login with repository admin access")
    return details


def backup(api, repositories, directory):
    if not api.apply:
        for repo in repositories:
            print(f"{repo['full_name']}: would export expanded rulesets and classic branch protection to "
                  f"{directory / (repo['name'] + '.json')}")
        return
    directory.mkdir(parents=True, exist_ok=True)
    if any((directory / (repo["name"] + ".json")).exists() for repo in repositories):
        raise RolloutError(f"{directory}: refusing to overwrite an existing backup")
    for repo in repositories:
        require_admin(api, repo)
        existing = ruleset_list(api, repo, parents=True)
        branches = api.request(endpoint(repo, "branches?protected=true&per_page=100"), pages=True)
        names = sorted(set(target_branches(repo)) | {branch["name"] for branch in branches})
        data = {"repository": repo["full_name"],
                "rulesets": [get_ruleset(api, repo, entry["id"], parents=True) for entry in existing],
                "classic_branch_protection": {name: protection(api, repo, name) for name in names}}
        path = directory / (repo["name"] + ".json")
        with path.open("x", encoding="utf-8") as output:
            json.dump(data, output, ensure_ascii=False, indent=2)
            output.write("\n")
        print(f"{repo['full_name']}: exported {path}")


def has_successful_check(api, repo):
    query = urlencode({"event": "pull_request", "status": "success", "per_page": 100})
    runs = api.request(endpoint(repo, f"actions/workflows/{Path(CALLER).name}/runs?{query}"),
                       pages=True, items="workflow_runs", missing=(404,))
    for run in runs or []:
        pull_requests = run["pull_requests"]
        if not pull_requests:
            head_sha = run["head_sha"]
            associated_prs = api.request(endpoint(repo, f"commits/{head_sha}/pulls?per_page=100"),
                                         pages=True, missing=(404, 422))
            pull_requests = [pr for pr in associated_prs or [] if pr["head"]["sha"] == head_sha]
        if not any(pr["base"]["ref"] == repo["default_branch"] and pr["base"]["repo"]["id"] == repo["id"]
                   for pr in pull_requests):
            continue
        path = f"actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs?per_page=100"
        jobs = api.request(endpoint(repo, path), pages=True, items="jobs")
        if any(job["name"] == CHECK and job["conclusion"] == "success" for job in jobs):
            return True
    return False


def rulesets(api, repositories, template, evaluate):
    maintainer_id = api.request(f"users/{MAINTAINER}")["id"]
    actions, problems = [], []
    for repo in repositories:
        details = require_admin(api, repo)
        if not details["has_issues"]:
            raise RolloutError(f"{repo['full_name']}: issues disabled; no rulesets were changed.")
        branches = target_branches(details)
        if not is_workflow_host(details):
            missing_callers = [branch for branch in branches if contents(api, details, branch)[0] != template]
            for branch in missing_callers:
                problems.append(f"{repo['full_name']}:{branch}: matching caller not merged")
            if details["default_branch"] in missing_callers or not has_successful_check(api, details):
                problems.append(f"{repo['full_name']}:{details['default_branch']}: no verified successful {CHECK} run")
        listed = ruleset_list(api, repo, parents=False)
        if repo["name"] == "UltiTools-Reborn" and any(item["id"] == 1272375 for item in listed):
            print(f"{repo['full_name']}: leave Main (1272375) in place; overlaps branch and required checks")
        if repo["name"] == "UltiTools-Dev-Doc":
            for branch in branches:
                if protection(api, repo, branch) is not None:
                    print(f"{repo['full_name']}:{branch}: leave classic protection in place")
        for desired in ruleset_payloads(details, maintainer_id, evaluate=evaluate):
            matches = [entry for entry in listed if entry["name"] == desired["name"]]
            if len(matches) > 1:
                raise RolloutError(f"{repo['full_name']}: ambiguous ruleset name {desired['name']!r}")
            existing = matches[0] if matches else None
            if existing and same_ruleset(get_ruleset(api, repo, existing["id"]), desired):
                print(f"{repo['full_name']}: {desired['name']} already matches")
                continue
            action = "update" if existing else "create"
            print(f"{repo['full_name']}: {'would ' if not api.apply else 'will '}{action} "
                  f"{desired['name']} ({desired['enforcement']})")
            if not api.apply:
                print(f"  {json.dumps(desired, ensure_ascii=False)}")
            suffix = f"rulesets/{existing['id']}" if existing else "rulesets"
            actions.append((endpoint(repo, suffix), "PUT" if existing else "POST", desired))
    if problems:
        print("Ruleset preflight is not satisfied:")
        for problem in problems:
            print(f"  {problem}")
        if api.apply:
            raise RolloutError("Ruleset preflight failed; no rulesets were changed.")
    if api.apply:
        for path, method, desired in actions:
            api.request(path, method=method, payload=desired)
            print(f"Applied {desired['name']} to {path}")


def main():
    parser = argparse.ArgumentParser(description="Plan the UltiKits PR spec rollout (dry run by default).")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Print the plan without writing anything (default)")
    mode.add_argument("--apply", action="store_true", help="Carry out the selected command")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("callers", help="Open caller PRs without merging them")
    backup_parser = commands.add_parser("backup", help="Export existing repository rules and classic protection")
    backup_parser.add_argument("directory", type=Path)
    rules_parser = commands.add_parser("rulesets", help="Create or update both named rulesets on public repositories")
    rules_parser.add_argument("--evaluate", action="store_true", help="Use evaluate mode; fail if unsupported")
    args = parser.parse_args()
    api = GitHub(args.apply)
    print("Apply mode" if api.apply else "Dry run (read-only)", flush=True)
    try:
        repositories = inventory(api)
        public = [repo for repo in repositories if repo["visibility"] == "public"]
        template = (ROOT / "callers/pr-spec.yml").read_bytes()
        if args.command == "callers":
            callers(api, repositories, template)
        elif args.command == "backup":
            backup(api, public, args.directory)
        else:
            rulesets(api, public, template, args.evaluate)
    except (OSError, ValueError, RolloutError) as error:
        print(f"Rollout stopped: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
