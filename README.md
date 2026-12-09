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
- `Breaking` takes `none` or an explanation. `Docs` takes `none`
  (case-insensitive), an HTTP(S) link, or `owner/repo#123`. HTML comments,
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

### Known limitation

In repositories that use the caller, a PR can change its
`.github/workflows/pr-spec.yml` and spoof `PR spec / Validate`. After rollout,
maintainers must reject any PR that changes that caller, even if the check is
green. An organization-level workflows ruleset requires a paid GitHub plan and
is outside this rollout.

### Organization rollout

Use Python 3.10+ and an authenticated `gh` CLI. Every command defaults to a
read-only dry run; place `--apply` **before** the command to make changes.

```sh
python3 scripts/rollout/rollout.py callers
python3 scripts/rollout/rollout.py backup ./ruleset-backup
python3 scripts/rollout/rollout.py rulesets
```

1. After the shared workflow and organization default PR template are merged,
   apply `callers` to open caller PRs. It creates or reuses tracking issues and
   does not merge any PRs. Dev-Doc gets separate PRs to `master` and `alpha`.
   The dry run lists local PR templates that the caller PRs will remove so
   the organization default takes effect. The organization template and the
   aligned Reborn and Dev-Doc templates are preserved.
   The token must be able to write workflow files, issues, and PRs. `UltiCore`
   is excluded because issues are disabled; the expected inventory is 38
   repositories, 29 of them public. `ci-workflows` stays in the inventory for
   rulesets and backups but is skipped by `callers`: its reusable workflow
   occupies the caller path.
2. With repository admin access, apply `backup` to export existing rulesets
   and classic branch protection to a new backup directory. Keep the backup
   before applying any rulesets. `--apply backup` writes only local JSON.
3. On caller repositories, merge the caller onto every protected branch
   **before** applying `rulesets`. The preflight requires issues to be enabled
   and, on caller repositories, a successful `PR spec / Validate` job on a PR
   targeting the default branch (such as the caller PR itself). GitHub must
   associate the run with the PR. `ci-workflows` retains its merge restriction
   and branch protections without requiring `PR spec / Validate`.
   `rulesets --evaluate` requests evaluation instead of enforcement and stops
   if GitHub rejects it; it does not fall back to a different mode.

Only public repositories receive rulesets. The separate merge-restriction
ruleset allows `wisdommen` to bypass updates through a PR, not a direct push.
The required-checks ruleset has no bypass actors. Extra contexts are listed in
[`scripts/rollout/config.json`](scripts/rollout/config.json). Existing rulesets
and classic branch protection are not removed. Runs with matching named
rulesets or caller PRs do not recreate them; if an apply is interrupted,
inspect the reported operations before rerunning.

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
