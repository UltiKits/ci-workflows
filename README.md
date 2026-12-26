# UltiKits CI Workflows

Central reusable GitHub Actions CI workflows for the UltiKits Minecraft plugin monorepo.
Implements the **Candidate D contract family**: two member types sharing one reusable workflow.

---

## Contract Family Members

| Member | Who uses it | JDK matrix | Spigot BuildTools |
|--------|-------------|------------|-------------------|
| **Non-NMS** | Pure Spigot-API modules (no NMS submodules) | 17, 21 | No |
| **NMS** | Modules with an NMS submodule (e.g. UltiBot with `*-v1_21_R1`) | 21 only | Yes (cache-gated) |

Both members are served by the single reusable workflow at
`.github/workflows/maven-ci.yml`. The `needs-nms` boolean input switches
between the `verify-non-nms` and `verify-nms` jobs.

---

## Caller Templates

Copy the appropriate file from `callers/` into your module repo as
`.github/workflows/maven-ci.yml`. Both templates pin to the floating major tag
`@v1` to auto-receive security re-pins; immutable tags (e.g. `v1.1.0`) remain
available if you need strict pinning.

### Non-NMS module

```yaml
name: Maven CI
on:
  push:
    branches: ['**']
  pull_request:
permissions:
  contents: read
jobs:
  ci:
    uses: UltiKits/ci-workflows/.github/workflows/maven-ci.yml@v1
    with:
      needs-nms: false
```

### NMS module (e.g. UltiBot)

```yaml
name: Maven CI
on:
  push:
    branches: ['**']
  pull_request:
permissions:
  contents: read
jobs:
  ci:
    uses: UltiKits/ci-workflows/.github/workflows/maven-ci.yml@v1
    with:
      needs-nms: true
      mc-version: '1.21.1'
    secrets: inherit
```

> `secrets: inherit` is required for the NMS path so that any Nexus
> credentials (dim-9 fallback) reach the reusable workflow.

---

## PR Spec Check

Copy [`callers/pr-spec.yml`](callers/pr-spec.yml) to `.github/workflows/pr-spec.yml`.
The required GitHub Actions check context is **`PR spec / Validate`**. Keep the
caller job name (`PR spec`) and the reusable job name (`Validate`) unchanged.
The caller uses `@main`; the reusable job checks out the exact commit of
`UltiKits/ci-workflows` that defines the running workflow. The validator uses
Python's standard library so it can be tested locally without installing
dependencies. Run `python3 -B -m unittest discover -s tests`.

The body must contain a local closing reference to at least one **open issue**
(not a PR or a cross-repository reference), three non-empty sections (`##` or
`###`, with an optional trailing colon), and one line for each of `UAT`,
`Breaking`, and `Docs`. For example:

```markdown
Closes #123

## What and why
Run the shared check so contributors see missing PR details early.

## Threat model
PR text is untrusted data. The shared validator treats it as data.

## Tests
Ran the PR spec unit tests; all passed.

UAT: not required — CI metadata only; proved by the PR spec unit tests.
Breaking: none
Docs: none
```

- `Closes`, `Fixes`, and `Resolves` are case-insensitive. Closing an issue on
  merge still follows GitHub's default-branch behavior.
- `UAT` must say `required` or `not required` (case-insensitive), followed by
  `—`, `–`, or `-` and a reason.
- `Breaking` and `Docs` each take `none` or an explanation; for `Docs` that
  includes a link or a note such as `README, CHANGELOG`. HTML comments,
  template placeholders, and declarations in code examples do not satisfy
  the fields. An unclosed `<!--` is stripped only to the end of its line.
  The check verifies presence, not the quality of explanations or whether a
  documentation link resolves.
- Drafts are checked. Only PRs authored by `dependabot[bot]` or `renovate[bot]`
  are exempt. The exemption is recorded in the check summary.
- The default caller uses a read-only token and reports failures with error
  annotations and a job summary. It does not post comments. A comment-writing
  variant would require `pull-requests: write` and still could not write on
  ordinary fork PRs; no such variant is included. Fork runs remain subject to
  repository Actions policies, including any required maintainer approval.
- A linked issue that was transferred to another repository still passes, and
  closing a linked issue after the check passed does not change the result;
  editing the PR body reruns it. `Closes #N` on a heading line does not count.

### Known limitation

In repositories that use the caller, a PR can change its
`.github/workflows/pr-spec.yml` and spoof `PR spec / Validate`. After rollout,
maintainers must reject any PR that changes that caller, even if the check is
green. An organization-level workflows ruleset requires a paid GitHub plan and
is outside this rollout.

---

## Owner Approval Check

The required context **`Owner approval`** lets a normal merge go through when the
owner (`wisdommen`) stands behind the change. It is a commit status, so the
latest result replaces the previous one.

| Pull request | Status |
|---|---|
| Opened by the owner | `success` |
| The owner's latest review approves the current head | `success` |
| No review, changes requested, approval dismissed, or approval of an older commit | `pending` |
| The head was force-pushed or the base branch changed after the approval | `pending` |
| GitHub API could not be read | `error`; rerun the failed `Owner approval` run |

Comment-only reviews do not change the result. A rebase needs a new approval even if
the diff stays the same, because GitHub may move an existing review to the
rebased commit. Only the author matters for the owner's own pull requests:
commits that others push to their branches pass as well. Accounts are compared by numeric
ID, not by login. Anyone with write access can merge once every required check
passes.

Copy both callers to `.github/workflows/`:

- [`callers/owner-approval-signal.yml`](callers/owner-approval-signal.yml) runs
  on `pull_request` and `pull_request_review` with **no permissions**. It only
  signals that something changed. It must exist on every protected branch.
- [`callers/owner-approval.yml`](callers/owner-approval.yml) runs on
  `workflow_run`, which always uses the default branch. It calls
  `owner-approval-status.yml`, the only job with `statuses: write`.

The status job never checks out or runs pull request code. It takes only the
head commit from the triggering run, then reads pull requests, authors, reviews,
and later changes from the API. `pull_request_target` is not used: GitHub
[blocks it by default](https://docs.github.com/en/actions/reference/security/securely-using-pull_request_target)
in public repositories, and this design needs no exception to that policy.

Keep every job name different from `Owner approval`. GitHub reports a skipped
job as successful under its own name, which would satisfy the required check.

### When the status is missing

Pull requests opened before the callers were merged have no status and stay
blocked. Submit a review (a comment is enough for the owner's own pull request),
push a commit, or close and reopen the pull request. GitHub does not run
`pull_request` workflows while a pull request has merge conflicts, so do the
same if a conflict disappears without a new push.

### Known limitations

- Someone with write access can add or change a workflow that reports the same
  context. Maintainers must reject any PR that does. Preventing it requires a
  dedicated GitHub App or an organization-level workflows ruleset.
- A commit status belongs to a commit, not a pull request. If several open pull
  requests share a head commit, all of them must qualify. The description names
  the one that is waiting; approve or close it to release the others.
- The status follows a change by several seconds. Until then the earlier result
  applies, for example after a new base branch, a dismissed approval, or a force
  push back to a commit that was approved before.
- **To withdraw an approval reliably, close the pull request.** Review events use
  the pull request's own copy of the signal workflow, so a pull request that
  removes `dismissed` from it keeps its `success` after a dismissal. Reject pull
  requests that change either caller.
- Runs for fork pull requests remain subject to the repository's Actions
  approval policy. The status stays missing until the run is approved.

---

## Organization Rollout

Use Python 3.10+ and an authenticated `gh` CLI. Every command defaults to a
read-only dry run; place `--apply` **before** the command to make changes. Add
`--repo NAME` (repeatable, also before the command) to work on selected
repositories instead of the whole inventory.

```sh
python3 scripts/rollout/rollout.py callers
python3 scripts/rollout/rollout.py backup ./ruleset-backup
python3 scripts/rollout/rollout.py rulesets
python3 scripts/rollout/rollout.py remove-merge-restriction
```

1. After the shared workflows and organization default PR template are merged,
   apply `callers` to open caller PRs. Each PR adds or updates only the files
   that differ from [`callers/`](callers/). The command creates or reuses
   tracking issues and does not merge any PRs. Dev-Doc gets separate PRs to
   `master` and `alpha`. Private repositories get only the PR spec caller,
   because they cannot require `Owner approval`. The dry run lists local PR templates that the caller
   PRs will remove so the organization default takes effect. The organization
   template and the aligned Reborn and Dev-Doc templates are preserved.
   The token must be able to write workflow files, issues, and PRs. `UltiCore`
   is excluded because issues are disabled; the expected inventory is 38
   repositories, 29 of them public. `callers` skips repositories with their own
   callers (see `own_callers` below) and `ci-workflows`, which keeps
   its own copies of the owner approval callers: its reusable PR spec workflow
   occupies that caller's path.
2. With repository admin access, apply `backup` to export existing rulesets
   and classic branch protection to a new backup directory. Keep the backup
   before applying any rulesets. `--apply backup` writes only local JSON.
3. Merge the callers onto every protected branch **before** applying
   `rulesets`. The preflight requires issues to be enabled, all callers to
   match on every protected branch (with `own_callers`, only to exist), a successful `PR spec / Validate` job on a
   PR targeting the default branch, and an `Owner approval` status written by
   GitHub Actions on such a PR. Merging the caller PR itself produces that
   status. If any selected repository fails the preflight, nothing changes.
   A successful run on a PR from a fork counts too, if it targets the default
   branch. `ci-workflows` does not require `PR spec / Validate`.
   `rulesets --evaluate` requests evaluation instead of enforcement and stops
   if GitHub rejects it; it does not fall back to a different mode.
4. Apply `remove-merge-restriction` to delete the `Merge restriction` ruleset
   that earlier versions created. It limited updates to one account, so GitHub
   showed every PR as blocked. The command refuses to delete anything unless
   the active `Required checks` ruleset already matches, including
   `Owner approval`, and the old ruleset contains only the rule this rollout
   created.

Only public repositories receive rulesets. The required-checks ruleset has no
bypass actors. Extra contexts are listed in
[`scripts/rollout/config.json`](scripts/rollout/config.json). Other rulesets
and classic branch protection are not removed.

A repository that maintains its own callers is registered there with
`caller_exclusion` (the reason) and `"own_callers": true`: `callers` skips it,
and the `rulesets` preflight only requires the caller files to exist, with the
same check and status evidence. `callers` also refuses to overwrite a file that
declares `workflow_call`.

Runs with matching rulesets or
caller PRs do not recreate them; if an apply is interrupted, inspect the
reported operations before rerunning.

---

## Workflow Inputs Reference

| Input | Type | Default | Description |
|-------|------|---------|-------------|
| `needs-nms` | boolean | `false` | Enable NMS path (BuildTools + single-JDK 21 run) |
| `mc-version` | string | `"1.21.1"` | Minecraft version passed to BuildTools |
| `nms-java` | string | `"21"` | JDK for BuildTools and NMS reactor compilation |
| `non-nms-java` | string | `'["17","21"]'` | JSON array of JDK versions for non-NMS matrix |
| `provisioning` | string | `"buildtools"` | `buildtools` (primary) or `nexus` (dim-9 fallback) |
| `working-directory` | string | `"."` | Maven project root relative to repo root |
| `maven-args` | string | `""` | Extra flags appended to `mvn test` and `mvn package` |

---

## Adding a New Minecraft Version (Dim 2)

Change the `mc-version` input in your NMS caller:

```yaml
    with:
      needs-nms: true
      mc-version: '1.21.4'   # ← bump here only
```

The reusable workflow passes this directly to BuildTools and into the cache
key. No changes to `ci-workflows` are required unless the BuildTools action
itself needs an update.

---

## Rollback Path — Nexus Fallback (Dim 9)

If BuildTools is broken or unavailable (e.g. Spigot servers down), switch the
NMS caller to use the private Nexus mirror that already holds the
`remapped-mojang` artifacts:

```yaml
    with:
      needs-nms: true
      mc-version: '1.21.1'
      provisioning: nexus
```

The `verify-nms` job will skip the BuildTools step entirely and resolve
`org.spigotmc:spigot:<ver>:remapped-mojang` as a normal Maven dependency from
`maven.wisdommee.com`. Your caller's `settings.xml` (via `secrets: inherit`)
must supply the Nexus credentials. Mirror population is a separate gate and
not managed here.

---

## Maintenance Boundary / When to Open a Redesign (Dim 10)

The current design handles:
- Single-module and multi-module pure-Spigot modules (non-NMS).
- Single-MC-version NMS submodules built with BuildTools or a Nexus mirror.
- JDK matrix for non-NMS (configurable via `non-nms-java`).

**Open a redesign issue** if any of the following arise:
- A module needs **multiple concurrent NMS versions** (e.g. both `1.20.4`
  and `1.21.1` in the same run) — the current NMS job is single-version.
- A module needs **publish/deploy** steps beyond test+package — extend the
  contract with a `publish` job or a separate reusable workflow.
- The `SpraxDev/Action-SpigotMC` action is no longer maintained or its
  pinned SHA (`6419bc4…`) needs updating — re-resolve and update the SHA
  here, then cut a new semver release.
- A module requires **Windows or macOS runners** — the current contract
  hard-codes `ubuntu-latest`.
- Dependency scanning, SBOM generation, or other security gates are added
  org-wide — those belong in a separate reusable workflow, not here.

---

## Supply-Chain Pinning

All `uses:` references are pinned to immutable commit SHAs:

| Action | Tag | Pinned SHA |
|--------|-----|-----------|
| `actions/checkout` | v5.0.1 | `93cb6efe18208431cddfb8368fd83d5badbf9bfd` |
| `actions/setup-java` | v5.2.0 | `be666c2fcd27ec809703dec50e508c2fdc7f6654` |
| `actions/cache` | v5.0.5 | `27d5ce7f107fe9357f9df03efb73ab90386fccae` |
| `SpraxDev/Action-SpigotMC` | v5.3.0 | `6419bc4cdfb60d37bd3f541f6c8d5be60e6e0933` |

> The `actions/*` steps run on the **node24** runtime (v5 major line). Callers
> pinned to `@v1` self-heal across future security re-pins.

When updating a pinned action, resolve the new SHA, update the workflow, and
cut a new semver release of `ci-workflows`.

---

## Security Notes

- The `maven-args` input is passed through an `env:` variable (`MAVEN_ARGS`)
  and referenced as `$MAVEN_ARGS` in shell, not interpolated directly into the
  `run:` script. This prevents shell injection from caller-supplied flags.
- The `working-directory:` key uses GitHub Actions' native field, not shell
  interpolation, so it is safe as-is.
- This workflow is `workflow_call`-only (no `push`/`pull_request` trigger of
  its own), so the only untrusted-input surface is caller repos — limit who
  can create callers in the org.
- Callers should specify `permissions: contents: read` (shown in templates
  above) to apply least-privilege to the calling workflow's token.

---

## Versioning

Callers should pin to the floating major tag `@v1` (recommended — auto-receives
security re-pins) or, for strict pinning, an immutable tag (`@v1.1.0`) or full
commit SHA. Tag `@main` is **not** recommended for production callers — `main`
moves with every fix.

Current stable tags: floating **@v1** → **v1.1.0**
