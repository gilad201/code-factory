# Security policy

code-factory runs AI coding agents on your machine, under your own `claude` and `gh` logins, against
your repositories. Security reports are taken seriously.

## Reporting a vulnerability

Please **don't open a public issue**. Report it privately through
[GitHub's private vulnerability reporting](https://github.com/gilad201/code-factory/security/advisories/new).

Include what you found, how to reproduce it, and what an attacker could do with it. You should get a
reply within 7 days. Once a fix is released, we'll credit you unless you prefer otherwise.

## Supported versions

Only the latest release gets security fixes while the project is at 0.x.

## What counts

Especially welcome:

- Task, ticket, Slack or PR text that ends up executed as a command, AppleScript, or as instructions
  to a model (prompt injection that escapes the factory's limits).
- A step that writes outside its worktree, touches a repo that isn't in `repos.allow`, or edits a
  FACTORY.md forbidden path.
- A way to merge, push to a protected branch, or skip a human gate (plan approval, review dispute).
- Secrets leaking into logs, events, the dashboard, PR bodies or Linear/Slack messages.
- The dashboard (127.0.0.1:7600) or Postgres (127.0.0.1:7601) reachable from another machine, or the
  dashboard open to cross-site requests.

## The trust model, in short

- Agents run as your user, in a git worktree per task. A worktree is **not a sandbox**: an agent with
  shell tools can do what you can. Restrict tools and paths in each repo's FACTORY.md, and only
  onboard repos you trust.
- Postgres and the dashboard listen on 127.0.0.1 only. The Postgres password (`cfl`, in `compose.yaml`
  and the local server's `~/.code-factory/pg/`) is a local default. Don't expose that port.
