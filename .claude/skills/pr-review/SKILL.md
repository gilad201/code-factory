---
name: pr-review
description: Review a GitHub pull request in an isolated git worktree — load the repo's context, analyse the diff, assess risk, decide what testing is required before merge, then post the review to the PR only after the user approves it. Use whenever given a PR url or asked to review, re-review, or check a PR.
---

# PR review

Reviews a PR in a throwaway git worktree, so your own checkout and branch are never touched.

Never merge anything. Never push to the PR branch. Never post without explicit approval.

One source: people run this by hand, and code-factory runs it headless for its review step
(`src/cfl/prompts/review.md` skips Steps 0, 5, 6 and 7 by number), so keep the step numbers and
headings stable. To use it in your own Claude Code, symlink this folder into `~/.claude/skills/`.

## Step 0 — Bootstrap

Resolve the PR and put its head in a detached worktree beside your checkout. Run this from inside a
checkout of the PR's repo (`cd` there first). It is idempotent: a second run moves the worktree to
the PR's current head, so a re-review always sees the latest push.

```bash
URL=<pr-url>
eval "$(gh pr view "$URL" --json number,headRefOid,baseRefName,title,author,state,isDraft,url \
  --jq '"NUMBER=\(.number) PR_SHA=\(.headRefOid) BASE=\(.baseRefName) STATE=\(.state) DRAFT=\(.isDraft)"')"
OWNER_REPO=$(gh repo view --json nameWithOwner --jq .nameWithOwner)
REPO_DIR=$(git rev-parse --show-toplevel)
REVIEWS="${PR_REVIEW_HOME:-$HOME/.pr-reviews}"
WORKTREE="$REVIEWS/worktrees/${OWNER_REPO//\//-}-pr-$NUMBER"
REVIEW_FILE="$REVIEWS/${OWNER_REPO//\//-}-pr-$NUMBER.md"
mkdir -p "$REVIEWS/worktrees"

git -C "$REPO_DIR" fetch -q origin "pull/$NUMBER/head" "$BASE"
if [ -d "$WORKTREE" ]; then git -C "$WORKTREE" checkout -q --detach "$PR_SHA"
else git -C "$REPO_DIR" worktree add -q --detach "$WORKTREE" "$PR_SHA"; fi
MERGE_BASE=$(git -C "$REPO_DIR" merge-base "origin/$BASE" "$PR_SHA")
IS_REREVIEW=$([ -f "$REVIEW_FILE" ] && echo yes || echo no)
cd "$WORKTREE"
```

If `IS_REREVIEW=yes`, read `$REVIEW_FILE` first — it holds the previous review — and follow the
re-review rules at the bottom.

## Step 1 — Load repo context before reading a single diff line

Do not skip this, and do not shortcut it for a small diff. Read in this order:

1. The workspace-level `CLAUDE.md` in the folder that holds your checkouts, when there is one —
   routing between repos and cross-cutting rules.
2. `$WORKTREE/CLAUDE.md` — the repo's own conventions. This is the source of truth for commands,
   patterns and gotchas.
3. `$WORKTREE/docs/code-factory/FACTORY.md`, when the repo has one — its `decision_paths`,
   `forbidden_paths` and `acceptance` say what the owners consider risky and how a change proves itself.
4. Every `README.md` / `*.md` that lives in a directory the diff touches. Find them:

```bash
gh pr diff "$NUMBER" --repo "$OWNER_REPO" --name-only \
  | sed 's|/[^/]*$||' | sort -u \
  | while read -r d; do ls "$WORKTREE/$d"/*.md 2>/dev/null; done | sort -u
```

Come out of this step able to state: what this subsystem is for, what the key patterns are, and
what the repo says is dangerous. If the diff touches an area no doc covers, say so in the review —
undocumented blast radius is itself a finding.

## Step 2 — Read the diff

```bash
gh pr diff "$NUMBER" --repo "$OWNER_REPO"                      # canonical GitHub diff
gh pr view "$NUMBER" --repo "$OWNER_REPO" --comments           # intent + prior discussion
git -C "$WORKTREE" diff "$MERGE_BASE".."$PR_SHA" -- <path>     # same content, git-level
```

Read changed functions in full in the worktree, not just the hunks — a diff hides the caller. For
anything that looks wrong, check whether it was already wrong before the PR
(`git -C "$WORKTREE" log -p --follow <file>`); pre-existing bugs are context, not findings against
this author.

## Step 3 — Risk and required verification

Classify every change. The table below is the general starting point; extend it from what the
repo's own docs and `FACTORY.md` say, and state each risk in terms of what breaks in production.

| Change shape | Risk | Verification required before merge |
|---|---|---|
| Deploy config, infrastructure-as-code, CI/CD workflows, container images | No unit test covers it; a bad change is an outage or a broken pipeline | **Apply to a non-production environment first** and run a real workload or pipeline. Say this explicitly in the review. |
| Database schema, migrations, backfills, any DDL/DML | Production data | **Never execute it.** A person runs it. Require a dry run and a rollback plan; check the migration matches the model/ORM change in the same PR. |
| Data models that must match a stored schema or generated files | Writes fail, or the generated artefact is stale | The regenerated artefact (schema, client, types) is in the same PR. Missing = blocking. |
| Calculations, query builders, serializers, anything producing numbers or data | Silent corruption — no error, wrong output | Tests that assert concrete values. A regenerated snapshot is not evidence; its diff must be read and justified. |
| Paired settings (a timeout and the deadline that wraps it, a limit in two services) | One side changes, the other silently breaks | Find the paired value. Both or neither. |
| Integrations with external APIs | Live behaviour can't be unit tested faithfully | Targeted tests + recommend a run against a sandbox or real account before merge. |
| State machines, queues, locks, retries, idempotency keys | Stuck or double-processed work under concurrency | Tests around each transition; check what happens on retry and on two workers at once. |
| Auth, permissions, tenancy / data scoping | Data exposed to the wrong user | Tests for the denied path, not only the allowed one. |
| Public API shapes, defaults, thresholds, user-visible behaviour | A behaviour change disguised as a fix | Is it intended and stated in the PR? If not, it is a decision for a person, not a review nit. |
| New dependency | Supply chain, licence, bundle size | Why it is needed, whether it is maintained, and that the lockfile change matches. |
| Secret scanning config, `.gitignore`, any key, token or credential file | Leaked secret | Blocking. Must not be committed; check `.gitignore` covers it. |
| Deleted/renamed public function, CLI flag, env var, route | Silent breakage in another caller or repo | Grep the other checkouts in your workspace for the old name. |

## Step 4 — Test-coverage assessment

For each risk, answer three questions and put the answer in the review:

1. **Is it already tested?** Look for tests in the diff, then for existing tests that cover the
   changed path. Name the test file and function.
2. **Can it be tested?** If yes and the PR doesn't, that is a request: name the test to add and
   what it should assert.
3. **Does it need a human end-to-end check?** Infra, external APIs, cross-repo contracts and
   anything touching production data usually do. Say which environment and what to observe.

You may run **targeted tests only** — the tests covering changed code, never the full suite. Use
the repo's own one-file test command (its `CLAUDE.md`, or `test_one` in `FACTORY.md`).

If a targeted run needs credentials, services or network it can't have, say the check was not run
rather than guessing. Report failures verbatim, and check whether they also fail on the base commit
before attributing them to the PR.

## Step 5 — Present for approval

Write the full review to `$REVIEW_FILE` (outside the worktree, so teardown can't lose it), and
summarise it in chat. Record `PR_SHA` at the top of the file — a re-review diffs from it.

Structure, in this order:

1. **What this PR changes** — grouped by concern, in plain terms, including the *intent* you
   inferred and whether the diff actually achieves it.
2. **Risks** — one entry each: what breaks, how likely, blast radius, and severity
   (blocking / should-fix / nit). Order most severe first. If there are none, say so plainly.
3. **Testing** — the three answers from Step 4 per risk, plus an explicit
   "before merge we should …" line (e.g. "run this on staging first").
4. **Draft review to post** — the exact summary comment body, plus each inline comment as
   `path:line — comment`.

Then stop and ask for one of: `approve` (post it), notes/extra checks (do them, re-present), or
`close` (post nothing). Do not post on an ambiguous reply.

## Step 6 — Post after approval

Post as a single review: summary body plus inline comments, event `COMMENT` — never `APPROVE` or
`REQUEST_CHANGES`, since the verdict belongs to the person who asked for the review.

```bash
python3 - <<'PY' > "$REVIEWS/payload.json"
import json
payload = {
  "commit_id": "<PR_SHA>",
  "body": "<summary markdown>",
  "event": "COMMENT",
  "comments": [
    {"path": "src/foo.py", "line": 42, "side": "RIGHT", "body": "..."}
  ],
}
print(json.dumps(payload))
PY
gh api "repos/$OWNER_REPO/pulls/$NUMBER/reviews" -X POST --input "$REVIEWS/payload.json"
```

`line` must be a line present in the diff on the `RIGHT` side (use `side: "LEFT"` for a deleted
line). GitHub rejects the **entire** review if one anchor is invalid — on a 422, move the offending
comments into the summary body and retry rather than dropping them. Report the posted review url.

## Step 7 — Wrap up

Ask: "Are we done with this PR?" Only on an explicit yes:

```bash
git -C "$REPO_DIR" worktree remove --force "$WORKTREE"
```

That keeps `$REVIEW_FILE`, so a later re-review starts from it even though the worktree is gone.
If the answer is no, leave everything in place.

## Re-reviews

When `IS_REREVIEW=yes`, the previous review is *input to verify*, not context to restate:

1. Read `$REVIEW_FILE` and the PR's review comments (`gh pr view --comments`).
2. Diff what changed since the last review:
   `git -C "$WORKTREE" diff <previous PR_SHA>..$PR_SHA` (the previous sha is at the top of the
   review file — record it there for exactly this reason).
3. Walk every prior finding and mark it **fixed** (say how you verified), **partially fixed**,
   **not addressed**, or **no longer applies**. Verify claims against the code; a reply saying it's
   fixed is not evidence.
4. Review the new changes as fresh work — fixes introduce their own risk.
5. The posted review leads with the status of the previous findings, then new findings.

## Guardrails

- **Never merge**, never `gh pr merge`, never enable auto-merge — regardless of how clean the PR
  is, and even if asked mid-review; that needs its own explicit instruction.
- Never push to the PR branch, never commit in the worktree. The worktree is detached on purpose;
  leave it read-only.
- Databases are read-only: no DDL/DML against any shared or production database. Read-only queries
  only, and only if the review genuinely needs them.
- Never post, comment, or reply on GitHub before approval in Step 5.
- Don't rewrite the author's code as the review; describe the change wanted.
