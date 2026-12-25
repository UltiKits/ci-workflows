import argparse
import base64
import json
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote, urlencode


ORGANIZATION = "UltiKits"
EXCLUDED = {"ultitools-kotlin": "excluded by rollout scope", "UltiCore": "issues disabled"}
EXPECTED = (38, 29)
CHECK = "PR spec / Validate"
OWNER_CHECK = "Owner approval"
GITHUB_ACTIONS_APP = 15368
GITHUB_ACTIONS_BOT = 41898282
CALLER = ".github/workflows/pr-spec.yml"
CALLERS = (CALLER, ".github/workflows/owner-approval.yml", ".github/workflows/owner-approval-signal.yml")
OLD_RULESET = "Merge restriction"
LOCAL_TEMPLATE = ".github/pull_request_template.md"
KEEP_TEMPLATE = {".github", "UltiTools-Reborn", "UltiTools-Dev-Doc"}
BRANCH = "chore/shared-pr-checks"
TITLE = "Adopt the shared PR checks"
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


def workflow_host():
    """The repository that the PR spec caller uses, so renaming it there is enough."""
    text = (ROOT / "callers" / Path(CALLER).name).read_text(encoding="utf-8")
    match = re.search(rf"^\s*uses:\s*([\w.-]+/[\w.-]+)/{re.escape(CALLER)}@", text, re.MULTILINE)
    if not match:
        raise RolloutError(f"callers/{Path(CALLER).name}: cannot read the workflow repository from `uses:`")
    return match[1]


def is_workflow_host(repo):
    return repo["full_name"].casefold() == workflow_host().casefold()


def refuse_reusable(repo, branch, files):
    """A caller never declares workflow_call: such a file is a shared workflow that must not be overwritten."""
    for path, content in files.items():
        if content and re.search(rb"^(?![ \t]*#).*\bworkflow_call\b", content, re.MULTILINE):
            raise RolloutError(f"{repo['full_name']}:{branch}: {path} is a reusable workflow; refusing to overwrite it")


def caller_templates():
    return {path: (ROOT / "callers" / Path(path).name).read_bytes() for path in CALLERS}


def caller_paths(repo):
    """Owner approval goes only where rulesets can require it. The PR spec host keeps its path for itself."""
    paths = CALLERS if repo["visibility"] == "public" else (CALLER,)
    return [path for path in paths if not (path == CALLER and is_workflow_host(repo))]


def select(repositories, names):
    if not names:
        return repositories
    wanted = {name.casefold() for name in names}
    selected = [repo for repo in repositories if repo["name"].casefold() in wanted]
    unknown = wanted - {repo["name"].casefold() for repo in selected}
    if unknown:
        missing = ", ".join(name for name in names if name.casefold() in unknown)
        raise RolloutError(f"Not in the rollout inventory for this command: {missing}")
    return selected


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


def caller_pr_body(issue, paths, remove_template=False):
    approval = any(path != CALLER for path in paths)
    purpose = (f" `{OWNER_CHECK}` passes for pull requests opened by the owner and for pull requests whose current "
               "head the owner approved." if approval else "")
    threat = (" The workflow that runs from a pull request to signal a change has no permissions. The approval status "
              "is written from the default branch, which never checks out or runs pull request code." if approval else "")
    cleanup = (f" Remove `{LOCAL_TEMPLATE}` so GitHub uses the organization default PR template."
               if remove_template else "")
    return f"""Closes #{issue}

## What and why
Run the shared pull request checks. `{CHECK}` shows contributors which PR details are missing.{purpose}{cleanup}

## Threat model
Pull request text is untrusted data, and the validator reads it with a read-only token.{threat}

### Known limitation
Someone with write access can add or change a workflow that reports a required check. Maintainers must reject any PR that does. Enforcing the workflows with an organization-level workflows ruleset requires a paid GitHub plan and is outside this rollout.

## Tests
The unit tests of the shared workflows exercise the shared checks and the generated PR body.

UAT: not required — CI/repository metadata only; proved by the shared workflows' unit tests.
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


def open_issue(api, repo, target, paths):
    title = caller_issue_title(repo, target)
    payload = {"title": title, "body": f"Add the shared pull request workflows to `{target}`: "
                                       + ", ".join(f"`{path}`" for path in paths) + "."}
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


def apply_caller(api, repo, templates, target, remove_template=False):
    if is_workflow_host(repo):
        raise RolloutError(f"{repo['full_name']} hosts the reusable workflows; refusing to write callers.")
    base = branch_ref(api, repo, target)
    if base is None:
        raise RolloutError(f"{repo['full_name']}:{target}: target branch was not found")
    base_sha = base["object"]["sha"]
    branch = caller_branch(repo, target)
    existing = branch_ref(api, repo, branch)
    query = urlencode({"state": "open", "head": f"{ORGANIZATION}:{branch}", "per_page": 100})
    pulls = api.request(endpoint(repo, f"pulls?{query}"), pages=True)
    ref = existing["object"]["sha"] if existing else base_sha
    current = {path: contents(api, repo, ref, path) for path in templates}
    refuse_reusable(repo, branch if existing else target, {path: entry[0] for path, entry in current.items()})
    outdated = [path for path, template in templates.items() if current[path][0] != template]
    template_sha = contents(api, repo, ref, LOCAL_TEMPLATE)[1] if remove_template else None
    if existing and ref != base_sha:
        comparison = api.request(endpoint(repo, f"compare/{base_sha}...{ref}"))
        allowed = {path: {"added", "modified"} for path in templates if path not in outdated}
        if remove_template:
            allowed[LOCAL_TEMPLATE] = {"removed"}
        if (not 0 < comparison["ahead_by"] <= len(allowed) or not comparison["files"]
                or any(entry["status"] not in allowed.get(entry["filename"], ())
                       for entry in comparison["files"])):
            raise RolloutError(f"{repo['full_name']}: existing branch {branch} contains unrelated changes")
    if pulls:
        if (len(pulls) == 1 and pulls[0]["title"] == TITLE
                and pulls[0]["base"]["ref"] == target and not outdated and template_sha is None):
            print(f"  Reuse {pulls[0]['html_url']}")
            return
        raise RolloutError(f"{repo['full_name']}: an open PR already uses {branch} with different content or metadata")

    issue = open_issue(api, repo, target, templates)
    if not existing:
        api.request(endpoint(repo, "git/refs"), method="POST", payload={"ref": f"refs/heads/{branch}", "sha": base_sha})
    for path in outdated:
        payload = {"message": f"ci: adopt the shared {Path(path).name}", "branch": branch,
                   "content": base64.b64encode(templates[path]).decode("ascii")}
        if current[path][1]:
            payload["sha"] = current[path][1]
        api.request(endpoint(repo, f"contents/{path}"), method="PUT", payload=payload)
    if template_sha is not None:
        api.request(endpoint(repo, f"contents/{LOCAL_TEMPLATE}"), method="DELETE", payload={
            "message": "ci: use the organization PR template", "branch": branch, "sha": template_sha,
        })
    pr = api.request(endpoint(repo, "pulls"), method="POST", payload={
        "title": TITLE, "body": caller_pr_body(issue, templates, remove_template), "head": branch, "base": target,
    })
    print(f"  Opened {pr['html_url']}")


def callers(api, repositories, templates):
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
        wanted = {path: templates[path] for path in caller_paths(repo)}
        current = {target: {path: contents(api, repo, target, path)[0] for path in wanted}
                   for target in target_branches(repo)}
        for target, files in current.items():
            refuse_reusable(repo, target, files)
        for target, files in current.items():
            outdated = [path for path, template in wanted.items() if files[path] != template]
            remove_template = (repo["name"] not in KEEP_TEMPLATE
                               and contents(api, repo, target, LOCAL_TEMPLATE)[1] is not None)
            removals += remove_template
            if not outdated and not remove_template:
                print(f"{repo['full_name']}:{target}: callers already match")
            elif not api.apply:
                changes = [f"commit {path}" for path in outdated]
                if remove_template:
                    changes.append(f"delete {LOCAL_TEMPLATE}")
                print(f"{repo['full_name']}:{target}: would ensure issue {caller_issue_title(repo, target)!r}, "
                      f"{' and '.join(changes)} on {caller_branch(repo, target)}, and open a PR to {target}")
            else:
                print(f"{repo['full_name']}:{target}: adopting callers")
                apply_caller(api, repo, wanted, target, remove_template)
    if not api.apply:
        print(f"Local PR templates to remove: {removals}")


def target_branches(repo):
    default = repo["default_branch"]
    configured = CONFIG.get(repo["name"], {}).get("protected_branches", [])
    return [default, *(branch for branch in configured if branch != default)]


def required_checks(repo, evaluate=False):
    settings = CONFIG.get(repo["name"], {})
    conditions = {"ref_name": {"exclude": [], "include": [
        "~DEFAULT_BRANCH", *(f"refs/heads/{branch}" for branch in settings.get("protected_branches", [])),
    ]}}
    methods = [method for method, setting in (("merge", "allow_merge_commit"),
               ("squash", "allow_squash_merge"), ("rebase", "allow_rebase_merge")) if repo[setting]]
    if not methods:
        raise RolloutError(f"{repo['full_name']}: no merge methods enabled")
    contexts = [*([] if is_workflow_host(repo) else [CHECK]), OWNER_CHECK, *settings.get("checks", [])]
    return {"name": "Required checks", "target": "branch", "conditions": conditions,
            "enforcement": "evaluate" if evaluate else "active", "bypass_actors": [], "rules": [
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
        {"type": "required_status_checks", "parameters": {
            "do_not_enforce_on_create": False,
            "strict_required_status_checks_policy": False,
            "required_status_checks": [{"context": context, "integration_id": GITHUB_ACTIONS_APP}
                                       for context in contexts],
        }},
    ]}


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


def has_owner_status(api, repo):
    """Find a status that the Owner approval workflow really wrote in this repository."""
    query = urlencode({"state": "all", "base": repo["default_branch"], "sort": "updated",
                       "direction": "desc", "per_page": 30})
    for pull in api.request(endpoint(repo, f"pulls?{query}")):
        statuses = api.request(endpoint(repo, f"commits/{pull['head']['sha']}/statuses?per_page=100"), pages=True)
        if any(status["context"] == OWNER_CHECK and status["state"] in ("success", "pending")
               and (status["creator"] or {}).get("id") == GITHUB_ACTIONS_BOT for status in statuses):
            return True
    return False


def named_ruleset(api, repo, listed, name):
    matches = [entry for entry in listed if entry["name"] == name]
    if len(matches) > 1:
        raise RolloutError(f"{repo['full_name']}: ambiguous ruleset name {name!r}")
    return get_ruleset(api, repo, matches[0]["id"]) if matches else None


def rulesets(api, repositories, templates, evaluate):
    actions, problems = [], []
    for repo in repositories:
        details = require_admin(api, repo)
        if not details["has_issues"]:
            raise RolloutError(f"{repo['full_name']}: issues disabled; no rulesets were changed.")
        branches = target_branches(details)
        host = is_workflow_host(details)
        paths = caller_paths(details)
        own = CONFIG.get(repo["name"], {}).get("own_callers")
        for branch in branches:
            for path in paths:
                content = contents(api, details, branch, path)[0]
                if content is None if own else content != templates[path]:
                    problems.append(f"{repo['full_name']}:{branch}: {path} not merged")
        default = f"{repo['full_name']}:{details['default_branch']}"
        if not host and not has_successful_check(api, details):
            problems.append(f"{default}: no verified successful {CHECK} run")
        if not has_owner_status(api, details):
            problems.append(f"{default}: no verified {OWNER_CHECK} status")
        listed = ruleset_list(api, repo, parents=False)
        if repo["name"] == "UltiTools-Reborn" and any(item["id"] == 1272375 for item in listed):
            print(f"{repo['full_name']}: leave Main (1272375) in place; overlaps branch and required checks")
        if repo["name"] == "UltiTools-Dev-Doc":
            for branch in branches:
                if protection(api, repo, branch) is not None:
                    print(f"{repo['full_name']}:{branch}: leave classic protection in place")
        desired = required_checks(details, evaluate=evaluate)
        existing = named_ruleset(api, repo, listed, desired["name"])
        if existing and same_ruleset(existing, desired):
            print(f"{repo['full_name']}: {desired['name']} already matches")
            continue
        print(f"{repo['full_name']}: {'would ' if not api.apply else 'will '}{'update' if existing else 'create'} "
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


def remove_merge_restriction(api, repositories):
    removals, problems = [], []
    for repo in repositories:
        details = require_admin(api, repo)
        listed = ruleset_list(api, repo, parents=False)
        restriction = named_ruleset(api, repo, listed, OLD_RULESET)
        if restriction is None:
            print(f"{repo['full_name']}: no {OLD_RULESET} ruleset")
            continue
        if restriction["target"] != "branch" or restriction["rules"] != [{"type": "update"}]:
            problems.append(f"{repo['full_name']}: {OLD_RULESET} has rules this rollout did not create")
        desired = required_checks(details)
        current = named_ruleset(api, repo, listed, desired["name"])
        if current is None or not same_ruleset(current, desired):
            problems.append(f"{repo['full_name']}: active {desired['name']} with {OWNER_CHECK} is not in place")
        print(f"{repo['full_name']}: {'would' if not api.apply else 'will'} delete {OLD_RULESET} ({restriction['id']})")
        removals.append(endpoint(repo, f"rulesets/{restriction['id']}"))
    if problems:
        print("Removal preflight is not satisfied:")
        for problem in problems:
            print(f"  {problem}")
        if api.apply:
            raise RolloutError("Removal preflight failed; no rulesets were deleted.")
    if api.apply:
        for path in removals:
            api.request(path, method="DELETE")
            print(f"Deleted {path}")


def main():
    parser = argparse.ArgumentParser(description="Plan the UltiKits pull request check rollout (dry run by default).")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Print the plan without writing anything (default)")
    mode.add_argument("--apply", action="store_true", help="Carry out the selected command")
    parser.add_argument("--repo", action="append", metavar="NAME",
                        help="Limit the command to this repository (repeatable; default: the whole inventory)")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("callers", help="Open caller PRs without merging them")
    backup_parser = commands.add_parser("backup", help="Export existing repository rules and classic protection")
    backup_parser.add_argument("directory", type=Path)
    rules_parser = commands.add_parser("rulesets", help="Create or update the required checks on public repositories")
    rules_parser.add_argument("--evaluate", action="store_true", help="Use evaluate mode; fail if unsupported")
    commands.add_parser("remove-merge-restriction",
                        help=f"Delete the old {OLD_RULESET} ruleset where {OWNER_CHECK} is already required")
    args = parser.parse_args()
    api = GitHub(args.apply)
    print("Apply mode" if api.apply else "Dry run (read-only)", flush=True)
    try:
        repositories = inventory(api)
        public = [repo for repo in repositories if repo["visibility"] == "public"]
        templates = caller_templates()
        if args.command == "callers":
            callers(api, select(repositories, args.repo), templates)
        elif args.command == "backup":
            backup(api, select(public, args.repo), args.directory)
        elif args.command == "rulesets":
            rulesets(api, select(public, args.repo), templates, args.evaluate)
        else:
            remove_merge_restriction(api, select(public, args.repo))
    except (OSError, ValueError, RolloutError) as error:
        print(f"Rollout stopped: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
