import http.client
import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path


CONTEXT = "Owner approval"
OWNER_ID = 41609381
OWNER_LOGIN = "wisdommen"  # Shown to people; accounts are compared by OWNER_ID only.
EFFECTIVE = {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}
# The owner approved a different change if one of these happened after the review.
REPLACED = {"head_ref_force_pushed", "base_ref_changed", "automatic_base_change_succeeded"}
API_ERRORS = (OSError, http.client.HTTPException)
ATTEMPTS = 3


def is_owner(user):
    return bool(user) and user["id"] == OWNER_ID


def decide(pull, reviews, events):
    number = pull["number"]
    if is_owner(pull["user"]):
        return "success", f"#{number} was opened by {OWNER_LOGIN}"
    head = pull["head"]["sha"]
    effective = [review for review in reviews if is_owner(review["user"]) and review["state"] in EFFECTIVE]
    latest = max(effective, key=lambda review: (review["submitted_at"], review["id"]), default=None)
    if latest and latest["state"] == "APPROVED" and latest["commit_id"] == head:
        # GitHub can move an existing review to the new head after a force push, so commit_id is not enough.
        if not any(event["event"] in REPLACED and event["created_at"] >= latest["submitted_at"] for event in events):
            return "success", f"{OWNER_LOGIN} approved #{number} at {head[:7]}"
    return "pending", f"#{number} waits for {OWNER_LOGIN} to approve {head[:7]}"


class GitHub:
    def __init__(self, repository, token):
        self.repository = repository
        self.token = token

    def request(self, path, payload=None):
        request = urllib.request.Request(
            f"https://api.github.com/repos/{self.repository}/{path}",
            data=json.dumps(payload).encode() if payload is not None else None,
            headers={"Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json",
                     "User-Agent": "UltiKits-owner-approval"},
        )
        for attempt in range(1, ATTEMPTS + 1):
            try:
                with urllib.request.urlopen(request, timeout=10) as response:
                    return json.load(response)
            except API_ERRORS as error:
                rejected = isinstance(error, urllib.error.HTTPError) and error.code < 500
                if rejected or attempt == ATTEMPTS:
                    raise
                time.sleep(attempt)

    def pages(self, path):
        page = 1
        while True:
            entries = self.request(f"{path}{'&' if '?' in path else '?'}per_page=100&page={page}")
            yield from entries
            if len(entries) < 100:
                return
            page += 1


def evaluate(api, sha):
    """Judge every open pull request at this commit, because they all share its status."""
    pulls = [pull for pull in api.pages("pulls?state=open") if pull["head"]["sha"] == sha]
    if not pulls:
        pulls = [pull for pull in api.pages(f"commits/{sha}/pulls")
                 if pull["head"]["sha"] == sha and pull["base"]["repo"]["full_name"] == api.repository]
    results = []
    for pull in pulls:
        reviews, events = [], []
        if not is_owner(pull["user"]):
            # Read the events last, so that they cover every change made after the reviews.
            reviews = list(api.pages(f"pulls/{pull['number']}/reviews"))
            events = list(api.pages(f"issues/{pull['number']}/timeline"))
        results.append(decide(pull, reviews, events))
        print(f"#{pull['number']}: {results[-1][0]} ({results[-1][1]})")
    waiting = [result for result in results if result[0] != "success"]
    return next(iter(waiting or results), None)


def main():
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    repository = os.environ["GITHUB_REPOSITORY"]
    api = GitHub(repository, os.environ["GH_TOKEN"])
    # The triggering run may come from a fork. Take only the commit that GitHub recorded for it;
    # pull requests, authors, and reviews are read from the API.
    sha = event["workflow_run"]["head_sha"]
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("The event has no valid head commit")

    failed = False
    try:
        result = evaluate(api, sha)
        if result is None:
            print(f"No pull request has {sha} as its head; nothing to update.")
            return 0
        state, description = result
    except (*API_ERRORS, ValueError, KeyError, TypeError) as error:
        # Replace any earlier success: an approval that cannot be verified must not stay green.
        print(f"::error::Could not verify the approval: {type(error).__name__}: {error}")
        state, description, failed = "error", "Could not verify the approval; rerun this job", True
    run_url = f"{os.environ['GITHUB_SERVER_URL']}/{repository}/actions/runs/{os.environ['GITHUB_RUN_ID']}"
    try:
        api.request(f"statuses/{sha}", {"state": state, "context": CONTEXT,
                                        "description": description, "target_url": run_url})
    except (*API_ERRORS, ValueError) as error:
        print(f"::error::Could not write the status: {type(error).__name__}: {error}")
        return 1
    print(f"{sha}: {state} ({description})")
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
