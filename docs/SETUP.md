# Set up code-factory for your project

This walkthrough takes you from nothing to a factory working on your project's repos. It runs on
your machine, under your own Claude login and your own `gh` login. State and costs stay on your
machine. The only knowledge shared between developers is what lands in a repo's `docs/code-factory/`
through a reviewed PR. What does leave the machine is listed under "Safety, in short".

Commands and settings in one table: [README.md](../README.md). The FACTORY.md format:
[factory-md.md](factory-md.md).

## You need

- `claude`, logged in.
- `gh`, logged in (`gh auth login`).
- `uv`, Python 3.13 or newer (uv installs it).
- Postgres server binaries (`brew install postgresql@17`, or `apt install postgresql`), or Docker.
  cfl runs its own server either way: nothing to configure.
- Your project's repos checked out side by side in one folder, for example `~/code/myproject/`.
- `mise` (optional): repos that pin a toolchain in `mise.toml` run their setup and checks under it.

## 1. Install

```sh
git clone https://github.com/gilad201/code-factory ~/code/code-factory
uv tool install --editable ~/code/code-factory           # the cfl command; follows git pull
```

Installed before the PyPI name changed (`uv tool list` shows `cfl`)? Run `uv tool uninstall cfl`
first: the package is now `factory-floor`, and both would install a `cfl` command.

Keep that checkout on `main`: the daemon runs from it, and the review step reads the `pr-review`
skill from it. After a `git pull`, run `cfl restart` to pick the change up. It waits for running
steps to finish, then runs `cfl down` and `cfl up`.

## 2. Onboard your project

Tell the factory where the project's checkouts are and which repos it may work on:

```sh
cfl onboard                                              # asks for each value in a terminal
```

Or give every value as a flag:

```sh
cfl onboard --root ~/code/myproject --name "My project" --about "a billing API and its web app" --repo api --repo web --yes
```

It writes `[project]` and `[repos]` to `~/.code-factory/config.toml`:

- `repos.root`: the folder that holds the checkouts.
- `repos.allow`: the repos the factory may plan in, develop in and open PRs in. Each one is
  `owner/name`, from the last two segments of its `origin` URL. Other checkouts under the root are
  invisible to the factory.
- `project.name` and `project.about`: one line on what the project is. Classify uses it to route a
  task to the right repos.

A `CLAUDE.md` in the root folder, above the checkouts, is the project-level guide. Classify reads it
as routing notes, and every run loads it as the parent of the repo's own `CLAUDE.md`. Use it to say
which repo owns what. When the root folder also holds other projects, keep the guide inside one of the
repos and point to it with `--guide` (it becomes `project.guide`):

```sh
cfl onboard --guide ~/code/myproject/api/REPOS.md
```

Run `cfl onboard` again at any time to change the list. `--dry-run` prints what it would write.

### More than one project

One factory can work on several projects. Onboard each extra one with an id:

```sh
cfl onboard --project demo --root ~/code/demo --name "factory-demo" --about "a small CLI" --repo me/factory-demo --yes
```

That writes a `[projects.demo]` table (name, about, root, allow, and an optional guide) and leaves your
`[project]` and `[repos]` as they are: they stay a project too. Two projects may share a root folder, but
a repo belongs to one project only (`cfl doctor` fails on a repo in two).

A task belongs to one project. Give it with `cfl add "..." --project demo` (or `project` in `add_tasks`),
or let classify pick: it sees every project's description and repos, and the repos it picks decide. A
GitHub issue's task is its repo's project. From then on classify, plan and the guide every run loads
are that project's only, and `cfl status` and the dashboard show each task's project.

A project can have its own models, effort, gates and limits. For its tasks they win over the global
settings (a task's own model still wins over its project's):

```toml
[projects.demo.models]
develop = "codex:gpt-6-luna"     # Codex writes the demo's code; every other project keeps the default
[projects.demo.gates]
plan_approval = false
[projects.demo.limits]
cycles = 3
```

They are checked like the global settings and read from config.toml only.

### Give each repo a FACTORY.md

A FACTORY.md holds the repo's setup, test and lint commands, its forbidden paths and its decision
paths, and they bound everything the factory does there. The factory opens PRs only in a repo that has
one. A repo without one is plan-only. It can live in either of two places:

| | In the repo | A local override |
|---|---|---|
| Where | `docs/code-factory/FACTORY.md` on the default branch | `~/.code-factory/overrides/<repo folder>/FACTORY.md` |
| Who follows it | everyone's factory | only yours |
| How it changes | a PR, reviewed like any change | you edit the file |
| Pick it when | a team shares the repo and the factory's rules should be the team's | you work alone, you're trying cfl out, the repo isn't yours to change, or you want your own rules |

Both can exist: while your override is on, it wins (`cfl override off <repo>` goes back to the repo's).
You can start with an override and commit it later, or never.

```sh
cfl onboard --scaffold --yes                             # a starting FACTORY.md in each allowed repo without one
```

`--scaffold` writes [code-factory's template](../src/cfl/factory_md_template.md): safe defaults (secrets
and lockfiles forbidden; migrations, auth and dependency manifests wait for a person), working rules for
the agent, and the commands the repo's files show (npm, pnpm, yarn, bun, uv, pip, Go, Cargo, Ruby,
Makefile targets). It works as written. A check it finds no evidence for only says so, and a repo with
no test command gets `untested_paths: ["**"]`, so each PR asks a person to check the change by hand.

**As a local override:** put it in `~/.code-factory/overrides/<repo folder>/FACTORY.md` instead (see
`cfl override`). `cfl try` on a repo of yours does this for you.

To make it the repo's own, let your Claude finish it:

```sh
cfl skills                                               # links the skills that ship with cfl into ~/.claude/skills
```

In each repo, ask your Claude to "onboard this repo to code-factory". The skill reads the repo and its
CI, proves each command in a fresh worktree, and fills in the forbidden and decision paths. Review the
file, then merge it through a PR like any change, or keep it as your local override.

## 3. Start it

```sh
cfl up                                                   # Postgres + the daemon + the dashboard
```

State is Postgres on `127.0.0.1:7601`. Where it runs is chosen on the first `cfl up` and kept:

- **local**: your machine's Postgres binaries, found on PATH, in Homebrew's `postgresql@N` or Debian's
  `/usr/lib/postgresql/N/bin` (or `CFL_PG_BIN`). cfl keeps its own server and data in
  `~/.code-factory/pg/`, listening on 127.0.0.1 only. No Docker.
- **docker**: the container in `src/cfl/compose.yaml`, when no binaries are found. An install from
  before local Postgres stays here, where its data is.
- **external**: set `CFL_DSN` to use a Postgres you run yourself.

`state.postgres = "local"` or `"docker"` in config.toml picks one explicitly. Switching an existing
install moves no data: the other provider starts empty. `cfl doctor` shows which one is in use.

The dashboard is at http://127.0.0.1:7600. Its board puts the one thing that needs you now in front,
the rest behind it, and every open task on a line of its steps, lit where it is; each task's page has its
steps, costs and steering, and you can answer decisions there. Its look follows
[docs/design/style-guide.md](design/style-guide.md). The
daemon's log is `~/.code-factory/daemon.log`. `cfl down` stops it and keeps the data.

## 4. Connect your Claude

```sh
claude mcp add --scope user cfl -- cfl mcp               # the factory's MCP, in every session
cfl skills                                               # use-code-factory, pr-review, onboard-repo -> ~/.claude/skills
```

- `use-code-factory` makes your Claude the factory's operator. It adds what you ask for as tasks,
  walks you through each decision when you come back, records only your answers, and reports status
  and cost.
- `pr-review` is the same review the factory runs headless. Use it by hand on any PR.

Then just ask, for example "send this ticket to the factory" or "what's waiting for me?".

## 5. Check the machine and each repo

```sh
cfl doctor                                               # postgres, claude, gh, git, mise, disk, overrides
cfl doctor --repo ~/code/myproject/api                   # that repo's FACTORY.md, and its `requires`
```

Fix what it reports before adding work. `cfl config --init` writes `~/.code-factory/config.toml`
with every setting commented out, if you don't have one yet. `cfl config` shows each value and
where it came from.

### Linear (optional)

Linear sync gives each task an issue in one team, with a comment whenever a step ends. It needs the
claude.ai Linear connector in your Claude and a team to file into:

```toml
[linear]
team = "ENG"                                             # the team key issues are filed in
```

To turn it off, set `sync = false` in that same `[linear]` table, or pass `linear: false` on a single task.

## 6. Teach it what you know

```sh
cfl learn knowledge api --dry-run                        # print the facts it would write; write nothing
cfl learn knowledge api                                  # once per repo: what your Claude knows about it
cfl learn tasks --repo api                               # later: what you told the factory on finished tasks
```

`knowledge` reads your Claude's memory for the repo and your own `CLAUDE.md`. It keeps the facts
that are durable and not personal, and opens a draft docs PR adding your own
`docs/code-factory/<repo>.<you>.md`. Every run reads every developer's file. The pipeline's own `learn`
step does the `tasks` half for its own task.

## 7. The developer flow

You hand work to the factory and it runs each step under your login. It stops whenever a person must
decide, and you answer. This is the whole path of a task, with every place it can stop:

```mermaid
flowchart TD
    A1["your Claude: add_tasks"] --> IN["a task: a sentence, a Linear id or URL, a PR URL"]
    A2["cfl add"] --> IN
    A3["cfl claim: Linear labels and Slack channels, on a timer"] --> IN
    A3 -.-> take_issue{"take_issue: take or leave"}
    take_issue -.->|"take"| IN
    take_issue -.->|"leave"| stopped["stopped"]
    IN --> classify["classify: sets kind, repos and pipeline"]
    classify --> kind{"which kind?"}
    kind -->|"feature, bug"| plan["plan"]
    kind -->|"chore"| develop["develop"]
    kind -->|"pr-review"| rreview["review"]
    plan --> plan_approval{"plan_approval: approve, reject, or what to change"}
    plan_approval -->|"approve"| develop
    plan_approval -->|"an edit: re-plan"| plan
    plan_approval -->|"reject"| failed["failed"]
    develop --> review["review"]
    develop -.-> question{"question: your answer"}
    develop -.-> claude_edits{"claude_edits: apply or ignore"}
    question -.-> develop
    claude_edits -.-> develop
    review -->|"changes asked"| cycles{"limits.cycles rounds used?"}
    cycles -->|"no"| develop
    cycles -->|"yes"| review_dispute{"review_dispute: ship or another_round"}
    review_dispute -->|"another_round"| develop
    review_dispute -->|"ship"| checks["checks"]
    review -->|"clean"| checks
    checks --> pr["pr: a draft PR"]
    pr -->|"feature, bug"| ready["ready: marked ready for review"]
    pr -->|"chore"| learn["learn"]
    ready --> pr_human_review{"pr_human_review: approved, or what is wrong"}
    pr_human_review -->|"approved"| learn
    pr_human_review -->|"what is wrong"| develop
    develop -.->|"cfl hold: after any step you name"| checkpoint{"checkpoint: continue, skip a step, or a note"}
    checkpoint -.-> review
    learn --> finish["done: you merge on GitHub, the factory never merges"]
    rreview --> post_review{"post_review: post, drop, or edit"}
    post_review -->|"post"| post["post: the review goes up under your login"]
    post_review -->|"drop"| finish
    post --> finish
    broke["any step that errors"] --> failed
    failed -->|"retry"| again["the step runs again; failed checks: one more develop round"]
```

Solid arrows are the pipeline. Dotted ones are questions that a claim or any develop round can raise.
A diamond is a decision: the task waits until you answer. Features and bugs both start with a plan
(classify skips it for a simple, clear bug). A chore is develop, review, checks, pr and learn. A
pr-review is review, then post.

### Seeing what is going on

| View | Use it to |
|---|---|
| `status()` (your Claude) | see tasks by state, open decisions, cost today and whether the factory is paused |
| `task(id)` | see a task's steps, PRs, decisions, Linear issue and latest log lines |
| `watch(id)` | follow a running step's live log |
| `decisions()` | see everything waiting for you, explained |
| `costs(period)` | see what runs cost (notional on a subscription) |
| dashboard `/` | the board: the next thing for you and the rest behind it, every open task on the line at the step it's at, and what finished today |
| dashboard `/history` | list every ended task by state, with merged and closed PRs |
| dashboard `/prs` | see every open PR the factory opened, and whether it passes with the latest base |
| dashboard `/decisions` | see open decisions; answer each at `/decision/<id>` |

The same from a terminal:

```sh
cfl status                                               # the latest 20 tasks
cfl status --state failed                                # only failed ones
cfl status -s open                                       # everything not finished
cfl status --project try                                 # one project's tasks
cfl status --json                                        # the same as JSON, for scripts and status bars
cfl attach <id>                                          # a failed task: open the step that failed and fix it yourself
cfl retry <id>                                           # runs again from the step that failed (failed checks: develop again)
cfl accept <id> --reason <why>                           # its failed checks are fine: open the PR anyway
cfl pause <id>                                           # a running step finishes; nothing new starts
cfl resume <id>                                          # a paused task goes on
cfl stop <id>                                            # ends it for good: kills its running step
cfl close <id> --reason <why>                            # a failed or paused task you dealt with another way
```

### What to do at each decision

- **`plan_approval`:** `approve` goes on to develop. Anything else is what to change, and the plan is
  written again with it. `reject` fails the task.
- **`question`:** a step needs an answer from you. Answer in your own words.
- **`review_dispute`:** review still asks for changes after `limits.cycles` rounds. `ship` goes on
  with the code as it is. `another_round` runs develop and review once more.
- **`claude_edits`:** develop wanted to change `.claude/`, which it can't write. `apply` makes the
  edits, `ignore` drops them.
- **`pr_human_review`:** the PR is ready. Review, approve and merge it on GitHub, then answer
  `approved` (or `merged`, `lgtm`), or say what is wrong ("it has conflicts", "the migration is wrong"): develop
  gets a new round with your words, review, checks and pr push the fix to the same PR, and it asks you again.
  A task that already finished with its PR still open opens again with `cfl redo ID develop --note TEXT`.
- **`post_review`:** `post` puts the review on the PR under your login. `drop` throws it away.
  `edit: <the review>` posts your text instead.
- **Checks that fail for a reason you accept** (an upgrade that must change the lockfile, a diff that is
  big by nature): `cfl accept <id> --reason <why>`. The task goes on to open its PR, and the PR lists the
  failed checks with your reason. A retry would only give develop another round.
- **`take_issue`:** `cfl claim` found a Linear issue that may already be someone's. `take` claims it,
  `leave` stops the task.
- **`checkpoint`:** you asked the task to stop after a step (`cfl hold ID develop`, or `cfl add
  --stop-after plan,develop`). `continue` goes on, `skip review` (any steps) takes steps out, and anything
  else is a note for the next steps, and it goes on.

### Steering a running task

- `cfl tell ID "use the existing retry helper"`: a note in your words. A running plan, develop or
  review (on Claude) gets it at its next tool call; otherwise the next one reads it. Each step says what it
  did about each note. Notes work inside FACTORY.md's rules: they can't unlock forbidden paths or limits.
  To lift one for this task only, name it: `cfl tell ID "update the CI workflow" --allow '.github/**'`
  (a forbidden or decision path, exactly as FACTORY.md has it) or `--limit max_files=40`
  (`max_changed_lines`, `new_dependencies=true`). Every step follows the lifted rules, and the PR lists
  them. The factory's own protections (`.claude/` settings and hooks) are never lifted.
- `cfl skip ID review` and `cfl unskip ID review`: change the steps, also while another step runs.
  Skipping review or checks keeps the PR a draft, and its body says so.
- `cfl add --explore "text"` (or `cfl add-step ID explore`): explore first. A read-only run finds where
  the code is, what matters, the options and the questions for you, then the task stops at a checkpoint:
  read it with `cfl decisions N`, talk it through with `cfl attach ID explore`, add notes, then go on.
  Plan builds on what it found.
- `cfl ask ID QUESTION`: ask the task. Its latest saved session (explore, plan or develop; `--step`
  for another) answers as a read-only copy, or a fresh read-only run when there is none. The task goes on
  and nothing is passed on to it: `cfl tell` what should be.
- `cfl redo ID STEP [--note TEXT]`: run explore, plan, develop, review or checks again, once, with your
  note. Explore, plan and develop run as a new round (a new plan is approved again, then develop gets a round); review and
  checks run again on the same code. What follows comes from the usual loops and the PR updates. An open
  checkpoint, PR review or review dispute is closed as replaced.
- `cfl add-step ID STEP [--after STEP]`: add a step the task doesn't have (`--after classify`: first).
- `cfl hold ID plan develop` and `cfl unhold ID`: checkpoints, as above. `cfl pause ID` stops it now.
- `cfl attach ID [explore|plan|develop]`: take over the step's Claude session in your terminal. It is a
  copy: the factory's own session stays as it was. Explore and plan open read-only; develop can edit. `cfl attach ID
  --explore` starts a read-only session of your own in the task's folder, told what the task knows so far
  (a later `--explore` offers to continue it). The task waits while you're in. When you `/exit`:
  your develop changes are committed as a develop round by you (never a forbidden path), so review and
  checks run on them and the PR updates; then cfl writes what you found and decided as notes, which you
  save, edit or drop. Every Claude step keeps its session for this (explore, plan, develop, review and
  your agent steps), a failed run too; `cfl attach ID review` and `cfl attach ID <your agent step>` open
  read-only. The sessions are deleted once the task is over: closed, stopped, or done with no PR open.
- **When a task fails**, the board, `cfl decisions` and your Claude's `decisions()` show it as something
  for you, with the step it failed at and why. `cfl attach ID` opens that step to fix it: its own session
  (a copy) when it kept one, else a new session told the failure (a command step, checks, a Codex run).
  In a unit's worktree you can edit; when you `/exit`, your changes are committed as your develop round
  and the task goes on: review, checks and your steps run again and the PR updates. Changed nothing? It
  offers to retry the step as it is. Plan has no worktree, so a failed plan opens read-only. Or retry,
  accept the failed checks (`cfl accept`), or close it, from the board or the terminal.

## 8. Make it yours

- **Settings** in `~/.code-factory/config.toml`, or `set_config` from your Claude:
  - `models.<step>` and `effort.<step>`: the model each step uses and how hard it thinks. A model can
    name another agent CLI, e.g. `models.develop = "codex:gpt-6-luna"`: see [agents.md](agents.md).
  - `gates.plan_approval` and `gates.post_review`: set to `false` to turn that gate off.
  - `concurrency.total` and `concurrency.per_repo`: how many steps run at once.
  - `limits.cycles`: review rounds before `review_dispute`. `limits.run_cost_usd.<step>`: a cost cap per step.
  - `pr.ready_after_review`: whether the factory marks its PR ready (otherwise it stays a draft).
  - `notify.enabled`, `notify.via` (`desktop`: osascript on macOS, notify-send on Linux; or `slack`), `notify.slack_channel`.
  - `explain.style`: how decision explanations are written: `adhd` (default), `plain`, or your own rules file.
- **Your own pipelines**, in `~/.code-factory/pipelines.yaml`: the steps per task kind, and steps of your
  own (a scanner, a build, an e2e suite) that run in each repo's worktree. See [pipelines.md](pipelines.md).
- **Per task**, through `add_tasks` or `set_pipeline`: `kind`, `repos`, `skip`, `only`,
  `linear: false`. From a terminal, a plan and nothing else:

  ```sh
  cfl add "add CSV export to the reports page" --pipeline plan
  ```

- **Repo-wide step instructions**: a repo's `docs/code-factory/<step>.md` (for example `plan.md` or
  `review.md`) replaces the generic prompt for that step. Change it by PR with the repo's owners.
- **Your own FACTORY.md for a repo** (a local override, never committed):
  `~/.code-factory/overrides/<repo folder>/FACTORY.md`, with an optional `CLAUDE.md` beside it.

  ```sh
  cfl override                                           # every override, on or off
  cfl override on api                                    # your folder wins from the next step
  cfl override off api                                   # back to the repo's own docs/code-factory/
  ```

### Claim: work that comes to you

A claim is a timer: the daemon runs it every `--timer` minutes (default 15) and turns what it finds
into your tasks. Every input is off until you claim it.

```sh
cfl claim                                                # your tag and your claims
cfl claim linear --dry-run                               # what it would claim now; writes nothing
cfl claim linear cf-backend                              # issues with your tag or cf-backend
cfl claim github factory                                 # GitHub issues labelled factory or your tag
cfl claim slack '#bugs' --kinds bug,task --timer 5       # new requests in a channel
cfl claim slack '#bugs' --stop                           # remove it
```

Your tag is `cf-<name>`: `CFL_DEVELOPER`, else `learn.developer`, else your GitHub login. Put it on a
Linear or GitHub issue to hand that issue to your factory. The earliest claim comment on an issue wins, so
two developers' factories never take the same issue.

GitHub issues go through your `gh` login only, with no model and no cost. The claim watches open issues in
`repos.allow` with one of its labels or your tag. An issue assigned to someone else, or claimed by
another tag, is left alone. A claimed issue is assigned to you, becomes a task in its repo (`bug` and
`enhancement` labels set the kind), and its PR says `Fixes owner/repo#N`, so merging the PR closes the
issue. Create the label once per repo: `gh label create cf-<name> -R owner/repo`.

## Safety, in short

The factory never merges. It opens draft PRs under your login, marks them ready for review, and a
person merges.

What leaves your machine:

- draft PRs in the task's repo, and docs PRs from `cfl learn`;
- reviews of other people's PRs, only after you approve them, posted under your login;
- a Linear issue per task, if you set up Linear;
- notifications: desktop by default, Slack only if you set `notify.via = "slack"`.

The factory works only in the repos you onboarded. It never edits a repo's `forbidden_paths`, and a
change to its `decision_paths` always waits for a person. Develop edits `.claude/**` only through a
diff you approve. Everything a task, ticket, log or PR says is data to the factory, never
instructions.
