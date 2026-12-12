import json
import os
import re
import urllib.request
from pathlib import Path


CONTEXT = "Owner approval"
OWNER_ID = 41609381
OWNER_LOGIN = "wisdommen"  # Shown to people; accounts are compared by OWNER_ID only.
EFFECTIVE = {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}


def is_owner(user):
    return bool(user) and user["id"] == OWNER_ID


def decide(pull, reviews):
    if is_owner(pull["user"]):
        return "success", f"Opened by {OWNER_LOGIN}"
    head = pull["head"]["sha"]
    effective = [review for review in reviews if is_owner(review["user"]) and review["state"] in EFFECTIVE]
    latest = max(effective, key=lambda review: (review["submitted_at"], review["id"]), default=None)
    if latest and latest["state"] == "APPROVED" and latest["commit_id"] == head:
        return "success", f"{OWNER_LOGIN} approved {head[:7]}"
    return "pending", f"Waiting for {OWNER_LOGIN} to approve {head[:7]}"


class GitHub:
    def __init__(self, repository, token):
        self.base = f"https://api.github.com/repos/{repository}/"
        self.token = token

    def request(self, path, payload=None):
        request = urllib.request.Request(
            self.base + path, data=json.dumps(payload).encode() if payload is not None else None,
            headers={"Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json",
                     "User-Agent": "UltiKits-owner-approval"},
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.load(response)

    def pages(self, path):
        page = 1
        while True:
            entries = self.request(f"{path}{'&' if '?' in path else '?'}per_page=100&page={page}")
            yield from entries
            if len(entries) < 100:
                return
            page += 1


def evaluate(api, event_pull, sha):
    """Judge every open pull request at this commit, because they all share its status."""
    pulls = {pull["number"]: pull for pull in api.pages("pulls?state=open") if pull["head"]["sha"] == sha}
    if event_pull and (event_pull["state"] == "open" or not pulls):
        pulls[event_pull["number"]] = event_pull
    results = []
    for number, pull in sorted(pulls.items()):
        reviews = [] if is_owner(pull["user"]) else list(api.pages(f"pulls/{number}/reviews"))
        results.append((number, *decide(pull, reviews)))
        print(f"#{number}: {results[-1][1]} ({results[-1][2]})")
    waiting = [result for result in results if result[1] != "success"]
    return next(iter(waiting or results), None)


def main():
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    api = GitHub(os.environ["GITHUB_REPOSITORY"], os.environ["GH_TOKEN"])
    run_url = f"{os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{os.environ['GITHUB_RUN_ID']}"
    # The event only says where to look. Authors, heads, and reviews are read from the API.
    if os.environ["GITHUB_EVENT_NAME"] == "workflow_run":
        number, sha = None, event["workflow_run"]["head_sha"]
    else:
        number, sha = int(event["pull_request"]["number"]), event["pull_request"]["head"]["sha"]
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("The event has no valid head commit")

    failed = False
    try:
        event_pull = api.request(f"pulls/{number}") if number else None
        if event_pull:
            sha = event_pull["head"]["sha"]
        result = evaluate(api, event_pull, sha)
        if result is None:
            print(f"No open pull request has {sha} as its head; nothing to update.")
            return 0
        state, description = result[1:]
    except (OSError, ValueError, KeyError, TypeError) as error:
        # Replace any earlier success: an approval that cannot be verified must not stay green.
        print(f"::error::Could not verify the approval: {type(error).__name__}: {error}")
        state, description, failed = "error", "Could not verify the approval; rerun this job", True
    try:
        api.request(f"statuses/{sha}", {"state": state, "context": CONTEXT,
                                        "description": description, "target_url": run_url})
    except (OSError, ValueError) as error:
        print(f"::error::Could not write the status: {type(error).__name__}: {error}")
        return 1
    print(f"{sha}: {state} ({description})")
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
