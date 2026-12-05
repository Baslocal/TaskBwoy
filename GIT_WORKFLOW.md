# GIT_WORKFLOW.md — TaskBwoy Git & GitHub Workflow

> This document is authoritative for **repository, commit, and GitHub publication operations** in TaskBwoy.
> Read it before any Git mutation.
>
> It owns only the mechanical workflow: working-tree inspection → change review → staging → testing → commit creation → commit verification → optional authorized publication → remote verification, plus repository bootstrap.
>
> It does **not** own product architecture, implementation milestones, database semantics, runtime or deployment architecture, application security policy, or state-machine behavior. Those belong to `docs/01_*`–`06_*` and `CLAUDE.md`.

---

## Non-negotiable invariants

1. The Git identity configured for the `claude` execution account is **authoritative**. The expected author name is **`Baslocal`**. Use it exactly as configured.
2. Never set or override `user.name`, `user.email`, `GIT_AUTHOR_NAME`, `GIT_AUTHOR_EMAIL`, `GIT_COMMITTER_NAME`, or `GIT_COMMITTER_EMAIL` — not globally, not per-commit.
3. Never add AI or co-author attribution. Specifically never add `Co-authored-by: Claude`, `Co-authored-by: Anthropic`, `Co-authored-by: AI`, `Claude-Session:`, or any equivalent trailer.
4. Never commit credentials, tokens, or runtime state.
5. The GitHub token value is never displayed, logged, or persisted anywhere.
6. Commit creation and GitHub publication are **separate** operations. A local commit never authorizes a push.
7. Repository bootstrap (`git init`, remote, first push) is a distinct operator-authorized operation. This document does not grant it.
8. No force-push, `--all`, or `--mirror` under the normal workflow.
9. Local-only engineering (working-tree inspection, editing, testing, diff/patch generation, and the creation of bounded local commits with the configured identity) requires **no** GitHub authentication and is never blocked by an absent `GITHUB_TOKEN`. Only authenticated remote operations (fetch/pull/`ls-remote` against a private remote, push, publication, and post-push remote verification) require the credential. The credential STOP rule is scoped to those remote operations and does not stop local engineering. This scoping never weakens the publication safeguards.

---

## Local-only engineering vs authenticated remote operations

TaskBwoy Git work divides into two classes, and only the second needs the GitHub credential.

**Local-only engineering** — needs no GitHub authentication, and proceeds normally even when `GITHUB_TOKEN` is absent:

- Inspecting the working tree, history, branches, and tracking refs (`git status`, `git log`, `git rev-parse`, `git branch`, `git diff`, `git show`, `git diff-tree`).
- Editing source, running tests and quality gates, and generating diffs/patches (`git diff`, `git format-patch`, `git archive`).
- Reviewing and **staging** bounded changes, and **creating bounded local commits** with the configured identity (see *Commit boundaries and creation*), and local commit verification.

**Authenticated remote operations** — require the operator-provisioned `GITHUB_TOKEN` (`/etc/taskbwoy/github.env`) and, for publication, a separate explicit operator authorization:

- Fetching or querying private remote state when the server demands authentication (`git fetch`, `git pull`, `git ls-remote`).
- Publication (`git push`) and post-push remote verification.

The credential **STOP rule** in *GitHub token handling* (`STOP — TASKBWOY GITHUB CREDENTIAL UNAVAILABLE`) is scoped to **authenticated remote operations**. An absent token stops a push, a remote fetch/query, or remote verification — it does **not** stop local-only engineering or the creation of bounded local commits, which proceed with the configured `Baslocal` identity.

This scoping changes **nothing** about the publication safeguards: publication still requires both the credential and a separate explicit operator authorization (*Commit versus publication*, *Publication*); a local commit never authorizes a push; the configured remote stays credential-free; the Git identity is never changed; no persistent credential helper is added; the authentication method is never switched; and `git push --force` / `--force-with-lease` / `--all` / `--mirror` remain prohibited without a separate explicit operator directive.

---

## Repository discovery

Once a repository exists, determine its actual state before changing anything:

```
cd "$(git rev-parse --show-toplevel)"
git status --short
git branch --show-current
git rev-parse HEAD
git remote -v
```

Do not assume repository path, branch, HEAD, remote, remote branch, or a clean working tree. Understand existing changes before modifying the tree.

Never run destructive cleanup merely because unrelated files exist. Do not casually use `git clean` or `git reset --hard`. Do not discard unrelated operator work. If unexpected changes are present, classify them before proceeding, and leave anything outside the current scope untouched.

---

## Git identity

The execution-account / repository-configured identity is authoritative; expected author name `Baslocal`. Do not change identity configuration. Do not override author or committer metadata for any commit. Do not add AI/Claude co-author trailers.

---

## GitHub token handling

The operator-provisioned credential environment is `/etc/taskbwoy/github.env`, providing `GITHUB_TOKEN`. The `claude` login environment already loads it. This is operator-owned **host** configuration, not repository configuration; do not modify it.

Verify **presence only**:

```
test -n "${GITHUB_TOKEN:-}"
```

Never `echo "$GITHUB_TOKEN"`, never print the environment, never read the credential file to "prove" the token, never log it. Never place it in repository files, `CLAUDE.md`, `GIT_WORKFLOW.md`, remote URLs, commit messages, test fixtures, shell history, reports, source code, or Git configuration.

If `GITHUB_TOKEN` is unexpectedly absent, load **only** the known operator environment, then test presence again:

```
set +x
set -a
source /etc/taskbwoy/github.env
set +a
test -n "${GITHUB_TOKEN:-}"
```

If still unavailable, STOP and report exactly:

```
STOP — TASKBWOY GITHUB CREDENTIAL UNAVAILABLE
```

Do not search the filesystem, shell history, or `/root` for another token. Do not invent another credential source. Do not switch to SSH, account-password auth, or a new PAT.

---

## Authenticated Git operations

Authentication must be non-interactive (`GIT_TERMINAL_PROMPT=0`). The configured remote must stay **credential-free**: the token must never appear in `https://TOKEN@github.com/...` or any equivalent URL, and never in an `Authorization` header passed as a command argument.

Supply an **ephemeral** credential helper that reads the already-loaded `GITHUB_TOKEN` from the process environment, only for the single authenticated command. Do not persist it in `.gitconfig`:

```
GIT_TERMINAL_PROMPT=0 git \
  -c credential.helper= \
  -c 'credential.helper=!f() {
      if [ "$1" = get ]; then
          printf "username=x-access-token\n"
          printf "password=%s\n" "$GITHUB_TOKEN"
      fi
  }; f' \
  <operation>
```

The leading empty `credential.helper=` clears any inherited helper so only this one applies. If authentication fails, STOP and report the failure; do not improvise another mechanism.

---

## Change review

Before staging any bounded change:

```
git diff --check
git diff --stat
git diff
```

Know what changed, why, which milestone or correction owns it, and whether unrelated work is present. Leave unrelated changes untouched.

---

## Staging

Stage intentionally, by explicit path:

```
git add path/to/file1 path/to/file2
```

Avoid `git add .` when anything outside the current scope is present. Then review the staged result, which is the final source of truth for the commit:

```
git diff --cached --check
git diff --cached --stat
git diff --cached
```

Commit nothing that has not been reviewed in the staged diff.

---

## Testing before commit

Run the milestone's required tests and quality checks (ruff, mypy `--strict`, pytest, coverage) and confirm they pass **before** committing. Do not claim a milestone is complete until its acceptance criteria and required tests pass.

---

## Commit boundaries and creation

One commit = one implementation milestone, or one clearly bounded correction. Do not combine unrelated work because it happens to be in the tree. Commit subjects describe the actual bounded result:

```
m1: implement coordinator foundation
fix(m1): reject migration checksum drift
```

Create the commit with the configured identity and no attribution flags:

```
git commit -m "<bounded commit subject>"
```

Do not pass `--author`, do not set `GIT_AUTHOR_*` / `GIT_COMMITTER_*`, do not add co-author trailers.

---

## Commit verification

After every commit:

```
git status --short
git branch --show-current
git rev-parse HEAD
git rev-parse HEAD^
git log -1 --format='%H%n%P%n%s'
git diff-tree --no-commit-id --name-status -r HEAD
```

Confirm the expected branch, commit, parent, subject, and exact changed-file set, with no accidental credential/config/runtime files and no unrelated changes. When useful, verify attribution:

```
git show -s --format='%an <%ae>%n%cn <%ce>%n%B' HEAD
```

Author/committer must be the configured identity (`Baslocal`). No Claude/Anthropic/AI trailer may appear.

---

## Commit versus publication

```
SOURCE CHANGE → TEST → COMMIT → VERIFY → (optional) PUBLICATION → VERIFY REMOTE
```

A local commit does **not** authorize a push. Implementation authorization does **not** authorize GitHub publication. A commit may sit locally while publication is held. Do not push unless the operator explicitly authorizes publication.

---

## Publication

When publication is explicitly authorized, know the exact local source commit, the exact remote, and the exact destination branch/ref. Do not guess a branch, do not assume `main`, and do not infer authority from a previous push.

Verify the remote state first (without changing it: `git remote -v`), authenticate via the ephemeral helper above, then push fast-forward only. Never use `git push --force`, `--force-with-lease`, `--all`, or `--mirror` without a separate explicit operator directive authorizing that exact operation.

After the push, independently verify the authorized destination now points to the intended commit — do not treat `git push` output alone as proof.

---

## Repository bootstrap

This repository is already initialized: `main` carries the architecture baseline
and the M1 history, and `origin` points at the existing GitHub repository.

Bootstrap remains a **distinct, separately authorized** operation for any *new*
workspace. In a workspace with no `.git`, do **not** automatically run `git init`,
create a GitHub repository, or add a remote; wait for the operator to authorize
bootstrap and supply the exact existing remote URL. This document does not itself
grant that authorization.

---

## Reporting

After a local commit, report:

```
COMMIT:        <sha>
PARENT:        <sha>
SUBJECT:       <subject>
FILES:         <exact committed files>
BRANCH:        <branch>
WORKING TREE:  <state>
GITHUB TOKEN:  AVAILABLE / UNAVAILABLE   (value never displayed)
PUBLICATION:   NOT PERFORMED / PERFORMED
```

If publication occurred, also report:

```
REMOTE:        <credential-free remote>
DESTINATION:   <branch/ref>
REMOTE COMMIT: <sha>
```

Never include credential values in any report.
