import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path


EXAMPLES = {
    "Issue": "`Closes #123` pointing to an open issue in this repository (not a pull request).",
    "What and why": "`## What and why` followed by what changed and why.",
    "Threat model": "`## Threat model` followed by risks and mitigations, or why none apply.",
    "Tests": "`## Tests` followed by commands and actual results.",
    "UAT": "`UAT: not required — CI metadata only` (or `UAT: required — changes player login`).",
    "Breaking": "`Breaking: none` (or `Breaking: removes the legacy configuration key`).",
    "Docs": "`Docs: none`, `Docs: https://example.org/guide`, or `Docs: owner/repo#123`.",
}
SECTIONS = ("What and why", "Threat model", "Tests")
BOTS = {"dependabot[bot]", "renovate[bot]"}
ISSUE = re.compile(r"\b(?:closes|fixes|resolves)[ \t]+#([1-9][0-9]*)(?![\w/#-])", re.IGNORECASE)
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*$")
METADATA = re.compile(r"^ {0,3}((?i:UAT)|Breaking|Docs):[ \t]*(.*)$")
UAT = re.compile(r"(?:required|not required)[ \t]+[—–-][ \t]+(.+)", re.IGNORECASE)
URL = r"https?://[^\s/<>()]+[^\s<>()]*"
DOCS = re.compile(rf"(?:(?i:none)|{URL}|<{URL}>|\[[^\]\n]+\]\({URL}\)|[\w-]+/[\w.-]+#[1-9][0-9]*)")
PLACEHOLDER = re.compile(r"(?:todo|tbd|<[^<>:/]+>|\.{3}|…)", re.IGNORECASE)


@dataclass
class Result:
    errors: list[str]
    exempt: bool = False


def meaningful(text):
    text = re.sub(r"^[-*+]\s+", "", text.strip())
    text = re.sub(r"^\[[ xX]\]\s*", "", text).strip()
    return bool(text) and not PLACEHOLDER.fullmatch(text)


def parse(body):
    body = re.sub(r"<!--.*?-->|<!--[^\r\n]*", "", body or "", flags=re.DOTALL)
    issues, sections = set(), set()
    metadata = {name: [] for name in ("UAT", "Breaking", "Docs")}
    section, fence = None, None
    section_level = 0
    for line in body.splitlines():
        delimiter = FENCE.fullmatch(line)
        if fence:
            if delimiter and delimiter[1].startswith(fence) and not delimiter[2].strip():
                fence = None
            elif section and meaningful(line):
                sections.add(section)
            continue
        if delimiter:
            fence = delimiter[1]
            continue
        if line.startswith(("    ", "\t")):
            if section and meaningful(line):
                sections.add(section)
            continue
        heading = HEADING.fullmatch(line)
        if heading:
            level = len(heading[1])
            title = heading[2].removesuffix(":").rstrip()
            if level in (2, 3) and title in SECTIONS:
                section, section_level = title, level
            elif level <= section_level:
                section = None
            elif section and meaningful(heading[2]):
                sections.add(section)
            continue
        field = METADATA.fullmatch(line)
        if field:
            name = "UAT" if field[1].casefold() == "uat" else field[1]
            metadata[name].append(field[2].strip())
            continue
        if not line.lstrip().startswith(">"):
            prose = re.sub(r"(`+).*?\1", "", line)
            matches = list(ISSUE.finditer(prose))
            issues.update(int(match[1]) for match in matches if len(match[1]) <= 18)
            if matches and not meaningful(ISSUE.sub("", prose).strip(" ,.;")):
                continue
        if section and meaningful(line):
            sections.add(section)
    return sorted(issues), sections, metadata


def check(body, author, issue_lookup):
    if author.casefold() in BOTS:
        return Result([], exempt=True)
    issues, sections, metadata = parse(body)
    errors = []
    for number in issues:
        issue = issue_lookup(number)
        if issue and issue.get("state") == "open" and "pull_request" not in issue:
            break
    else:
        errors.append("Issue")
    errors.extend(section for section in SECTIONS if section not in sections)

    uat = UAT.fullmatch(metadata["UAT"][0]) if len(metadata["UAT"]) == 1 else None
    if not uat or not meaningful(uat[1]):
        errors.append("UAT")
    if len(metadata["Breaking"]) != 1 or not meaningful(metadata["Breaking"][0]):
        errors.append("Breaking")
    if len(metadata["Docs"]) != 1 or not DOCS.fullmatch(metadata["Docs"][0]):
        errors.append("Docs")
    return Result(errors)


def main():
    with Path(os.environ["GITHUB_EVENT_PATH"]).open(encoding="utf-8") as event_file:
        pull_request = json.load(event_file)["pull_request"]
    repository = os.environ["GITHUB_REPOSITORY"]
    token = os.environ["GH_TOKEN"]
    verification_failed = False

    def lookup(number):
        nonlocal verification_failed
        request = urllib.request.Request(
            f"https://api.github.com/repos/{repository}/issues/{number}",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                     "User-Agent": "UltiKits-pr-spec"},
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            verification_failed |= error.code != 404
        except (OSError, ValueError):
            verification_failed = True
        return None

    author = pull_request["user"]["login"]
    result = check(pull_request.get("body"), author, lookup)
    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as summary:
        print("## PR spec", file=summary)
        if result.exempt:
            print(f"Exempt: `{author.casefold()}` is a supported dependency update bot.", file=summary)
        elif result.errors:
            for field in result.errors:
                details = EXAMPLES[field]
                if field == "Issue" and verification_failed:
                    details += " The GitHub API did not verify a candidate issue; check the API and rerun."
                print(f"::error::{field}: expected {details.replace('`', '')}")
                print(f"- **{field}:** Expected {details}", file=summary)
        else:
            print("All required fields are present.", file=summary)
    return int(bool(result.errors))


if __name__ == "__main__":
    raise SystemExit(main())
