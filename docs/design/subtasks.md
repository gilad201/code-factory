# Subtasks: a main task and its children

Status: design, agreed 2026-12-16, not built yet. It replaces the `scope: task` proposal in #24.

## Why

A change often needs more than one pull request: the API and the web app that calls it, or two PRs in one
repo where the second builds on the first. A person doing this splits the work, does each part on its own
(plan, code, review, tests), and then checks the parts together.

Today a task has **units**, one per repo, written by plan with `depends_on`. Each unit has its own worktree,
develop, review, checks and PR. But units are second-class:

- no name, no row on the board, no plan of their own; you can't attach to, retry or tell one unit;
- one unit failing fails the whole task;
- one unit per repo (`UNIQUE (task_id, repo)`), so two PRs in a repo, one after the other, can't happen;
- nothing runs across the repos: an e2e suite over both, a notification with every PR link.

## The model

A **main task** may have **subtasks** (children). A subtask is a full task: its own name, pipeline, steps,
decisions, board row, `cfl attach`, retry, tell and skip. Each subtask makes exactly one PR.

```
main:   classify → plan ─────────────(waits for its children)────────────→ e2e → notify → ready → learn
                    ├─ fix-split/api:  plan → develop → review → checks → pr
                    └─ fix-split/web:  plan → develop → review → checks → pr     (after api)
```

- **A task alone** (one repo, one PR) works as today and has no children. Most tasks stay this way.
- **The main plan splits.** When it finds more than one PR's worth of work (two repos, or two PRs in one
  repo), it writes one subtask per PR: repo, brief (goal, files, acceptance), and order (`after`).
- **Each subtask plans its own slice**, always: the main plan's brief is its input, and its plan is the
  detail for its develop. The main plan is coarse on purpose.
- **The main's own steps** are the steps after the split in its pipeline (e2e, notify, ready, learn). They
  run once every child is ready: its PR is open and its checks pass. They get every child's worktree and PR.
- **Per-repo steps** (yours in `pipelines.yaml`) run in the children, as they run in units today.

## Decisions (the developer's)

1. **Main e2e fails:** a small model call reads the failure and the children's diffs, and sends it to the
   child (or children) whose code caused it, as that child's next develop round, with the failure in its
   brief. When it can't tell, the main task fails and waits for the developer (the failed-step flow:
   attach, retry, close).
2. **Two PRs in one repo:** the second subtask waits until the first PR is **merged**, then starts from the
   new base. No stacked branches.
3. **Subtask plans:** always.
4. **Approval:** the developer approves the main plan once; subtask plans run without a gate, unless the
   main plan marks a subtask as needing one (`gate: true`, for a risky slice), which then waits for approval
   like a plan does today.

## States

- A child runs its own states as any task does (`ready`, `running`, `waiting`, `failed`, `done`...).
- The main, after its plan, is `waiting` while its children work, with a reason ("2 subtasks: api at
  review, web waits for api").
- A child that fails doesn't fail its siblings or the main. The main stays waiting; the failed child shows
  as needing the developer. A sibling that waits for it (`after`) keeps waiting.
- Closing or stopping the main closes or stops its open children. A child closed on its own: the main's
  steps after the split skip it (its PR isn't there) and say so.
- The main is `done` when its own last step finishes, as now. Its children are done when their PR merges
  or their pipeline ends.

## Rework

- A child's own loops are today's: review changes, failed checks, `on_fail: develop`, conflicts.
- A main step that fails (e2e) is routed as in decision 1. Routing starts a develop round in the child;
  when the children are ready again, the main step runs again. `limits.cycles` counts main rounds too.
- A PR review answered on a child's PR reworks that child only.

## Where things show

- **Board:** the main is one row with its children under it (indented, each with its own line of steps);
  a failed child needs you on its own.
- **Names:** `<main>/<repo-short>` (`fix-split/api`), with `-2` for a second PR in one repo.
- **PR body:** each child's PR links its siblings and the main.
- **Costs:** a child's cost is its own; the main shows its own plus its children's.
- **`cfl tell`:** to a child, as to any task; to the main, to the main's own steps and passed down to each
  child's next run (as notes from the main).
- **MCP:** `task()` of a main lists its children; `decisions()` lists a child's decisions under its name.

## Data

- `tasks.parent_id text REFERENCES tasks (id)` (null for a main or a task alone), `tasks.after text[]`
  (sibling names it waits for), `tasks.gate boolean`.
- Units stay: a child has one unit, as a single-repo task does today, so its steps, worktree and PR code
  are unchanged.
- Migration: none needed for old tasks; they keep their units and run as they did. Only tasks planned
  after the change split into children.

## Build order

1. **Children and main steps:** `parent_id`, the main plan writing subtasks, child plans, the main waiting
   for its children and running its steps after them, the board's nesting. Failures in a main step go to
   the developer (routing comes in 3).
2. **Two PRs in one repo:** `after` with wait-for-merge, the second child's worktree from the new base.
3. **Routing main failures:** the model call that sends an e2e failure to the right child, else to you.

## Open questions

- How the main plan decides on two PRs in one repo (size? the developer asked? a migration before code?).
- Whether a child may be added by hand (`cfl add-sub MAIN "text" --repo`), and whether a task alone can be
  split after its plan.
- e2e's environment: the children's worktrees side by side in the main's folder, or paths in env vars.
