-- cfl's state: one developer's tasks, the runs that worked on them, and what people decided.
-- Re-runnable: `cfl up` applies it every time. Columns are added (ADD COLUMN IF NOT EXISTS), never
-- dropped or retyped. The current-state tables are updated in place; `events` is append-only.

CREATE TABLE IF NOT EXISTS tasks (
    id           text PRIMARY KEY,
    created_at   timestamptz NOT NULL DEFAULT now(),
    updated_at   timestamptz NOT NULL DEFAULT now(),
    title        text NOT NULL,
    source       text NOT NULL CHECK (source IN ('text', 'linear', 'pr', 'alert')),
    source_ref   text,
    body         text NOT NULL DEFAULT '',          -- untrusted: never instructions to a model
    kind         text CHECK (kind IN ('bug', 'alert', 'feature', 'pr-review', 'chore')),
    repos        text[] NOT NULL DEFAULT '{}',
    pipeline     text[] NOT NULL DEFAULT '{}',      -- the steps it runs, in order (after classify)
    skip         text[] NOT NULL DEFAULT '{}',
    models       jsonb NOT NULL DEFAULT '{}',        -- per-step overrides of config.toml
    linear       boolean NOT NULL DEFAULT true,
    cost_cap_usd numeric(10, 4),
    state        text NOT NULL DEFAULT 'new'
                 CHECK (state IN ('new', 'ready', 'running', 'waiting', 'paused', 'done', 'failed', 'stopped', 'closed')),
    reason       text                              -- why it is in this state (classify's reason, the failure)
);
CREATE INDEX IF NOT EXISTS tasks_state ON tasks (state);

-- One per task x repo: a plan across repos has one unit per repo.
CREATE TABLE IF NOT EXISTS units (
    id          bigserial PRIMARY KEY,
    task_id     text NOT NULL REFERENCES tasks (id) ON DELETE CASCADE,
    repo        text NOT NULL,                      -- owner/name
    depends_on  text[] NOT NULL DEFAULT '{}',       -- repos whose unit must reach a PR first
    branch      text,
    worktree    text,
    pr_url      text,
    state       text NOT NULL DEFAULT 'pending'
                CHECK (state IN ('pending', 'running', 'waiting', 'pr', 'merged', 'closed', 'failed', 'stopped')),
    UNIQUE (task_id, repo)
);

-- One row per run of a step.
CREATE TABLE IF NOT EXISTS steps (
    id           bigserial PRIMARY KEY,
    task_id      text NOT NULL REFERENCES tasks (id) ON DELETE CASCADE,
    unit_id      bigint REFERENCES units (id) ON DELETE CASCADE,
    step         text NOT NULL,
    round        integer NOT NULL DEFAULT 1,
    model        text,
    state        text NOT NULL DEFAULT 'running'
                 CHECK (state IN ('running', 'finished', 'failed', 'lost', 'killed')),
    pid          integer,
    log_path     text,
    started_at   timestamptz NOT NULL DEFAULT now(),
    finished_at  timestamptz,
    exit_code    integer,
    cost_usd     numeric(10, 4),
    tokens_in    bigint,
    tokens_out   bigint,
    output       jsonb,
    error        text,
    retry_of     bigint REFERENCES steps (id)
);
CREATE INDEX IF NOT EXISTS steps_task ON steps (task_id);
CREATE INDEX IF NOT EXISTS steps_running ON steps (state) WHERE state = 'running';

-- A question for a person. A task with an open one is `waiting` and never picked up by the tick.
CREATE TABLE IF NOT EXISTS decisions (
    id              bigserial PRIMARY KEY,
    created_at      timestamptz NOT NULL DEFAULT now(),
    task_id         text NOT NULL REFERENCES tasks (id) ON DELETE CASCADE,
    unit_id         bigint REFERENCES units (id) ON DELETE CASCADE,
    step_id         bigint REFERENCES steps (id),
    kind            text NOT NULL CHECK (kind IN ('plan_approval', 'question', 'review_dispute',
                                                  'pr_human_review', 'post_review', 'claude_edits',
                                                  'take_issue')),
    question        text NOT NULL,
    options         jsonb NOT NULL DEFAULT '[]',
    default_answer  text,
    would_have      jsonb,                          -- what the run would have done without an answer
    answer          text,
    answered_by     text,
    answered_at     timestamptz,
    CHECK ((answer IS NULL) = (answered_at IS NULL))
);
CREATE INDEX IF NOT EXISTS decisions_open ON decisions (task_id) WHERE answer IS NULL;
-- Written by `cfl explain` (explain.py) after the decision is asked, never by the tick.
ALTER TABLE decisions ADD COLUMN IF NOT EXISTS explanation jsonb;              -- {meaning, options: [{option, pros, cons}]}; null until written, or when the call failed
ALTER TABLE decisions ADD COLUMN IF NOT EXISTS explained_at timestamptz;       -- when `cfl explain` ended, written or failed
ALTER TABLE decisions ADD COLUMN IF NOT EXISTS explain_model text;
ALTER TABLE decisions ADD COLUMN IF NOT EXISTS explain_cost_usd numeric(10, 4);
ALTER TABLE decisions ADD COLUMN IF NOT EXISTS explain_tokens_in bigint;
ALTER TABLE decisions ADD COLUMN IF NOT EXISTS explain_tokens_out bigint;

-- What the learn step made of a task's human inputs.
CREATE TABLE IF NOT EXISTS lessons (
    id            bigserial PRIMARY KEY,
    created_at    timestamptz NOT NULL DEFAULT now(),
    task_id       text NOT NULL REFERENCES tasks (id) ON DELETE CASCADE,
    repo          text NOT NULL,
    decision_ids  bigint[] NOT NULL DEFAULT '{}',
    proposal      text,
    pr_url        text,
    state         text NOT NULL DEFAULT 'proposed'
                  CHECK (state IN ('proposed', 'pr_open', 'merged', 'dropped', 'nothing'))
);

-- Everything that happened: the audit trail and the dashboard's feed. Append-only (trigger below).
CREATE TABLE IF NOT EXISTS events (
    id       bigserial PRIMARY KEY,
    at       timestamptz NOT NULL DEFAULT now(),
    task_id  text,
    unit_id  bigint,
    step_id  bigint,
    kind     text NOT NULL,
    data     jsonb NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS events_task ON events (task_id, id);

CREATE OR REPLACE FUNCTION events_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'events is append-only';
END $$;
CREATE OR REPLACE TRIGGER events_append_only
    BEFORE UPDATE OR DELETE ON events
    FOR EACH ROW EXECUTE FUNCTION events_append_only();

-- Runtime settings the MCP can change (pause all, a temporary slot count); config.toml is the base.
CREATE TABLE IF NOT EXISTS config (
    key         text PRIMARY KEY,
    value       jsonb NOT NULL,
    updated_at  timestamptz NOT NULL DEFAULT now()
);

-- One decision per gate per step run: the tick asks at most once.
CREATE UNIQUE INDEX IF NOT EXISTS decisions_once ON decisions (kind, step_id);

-- the Linear issue (ENG-123): the ticket the task came from, or the one sync opened
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS linear_issue_id text;
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS linear_issue_url text;
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS name text;  -- a short kebab-case name (store.NAME), unique; the id works too
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS name_given boolean NOT NULL DEFAULT false;  -- a person named it: classify keeps it
CREATE UNIQUE INDEX IF NOT EXISTS tasks_name ON tasks (name);
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS stop_after text[] NOT NULL DEFAULT '{}';  -- cfl hold: a checkpoint after each
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS lifted jsonb NOT NULL DEFAULT '{}';  -- cfl tell --allow/--limit: FACTORY.md rules the developer lifted for this task (steer.lift)
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS explore boolean NOT NULL DEFAULT false;  -- cfl add --explore: classify puts explore first
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS redo jsonb NOT NULL DEFAULT '[]';  -- cfl redo: [[step, after step id], ...] (pipeline.Task.redo)
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS project text;  -- projects.py id; NULL: classify picks it from the repos
-- closed is a failure a person has dealt with (cfl close). The inline CHECK above never reaches an existing
-- database, so this pair replaces it (Postgres's default name) and can run again.
ALTER TABLE tasks DROP CONSTRAINT IF EXISTS tasks_state_check;
ALTER TABLE tasks ADD CONSTRAINT tasks_state_check CHECK (state IN ('new', 'ready', 'running', 'waiting', 'paused', 'done', 'failed', 'stopped', 'closed'));
-- github: an issue a `cfl claim github` took (github_issues.py). Replaces the column CHECK the same way; keep it the full list.
ALTER TABLE tasks DROP CONSTRAINT IF EXISTS tasks_source_check;
ALTER TABLE tasks ADD CONSTRAINT tasks_source_check CHECK (source IN ('text', 'linear', 'pr', 'alert', 'github'));

-- The decision kinds grow here: a database made before a kind existed gets it through this pair, which
-- replaces the column CHECK (Postgres's default name) and can run again. Keep it the full list.
ALTER TABLE decisions DROP CONSTRAINT IF EXISTS decisions_kind_check;
ALTER TABLE decisions ADD CONSTRAINT decisions_kind_check CHECK (kind IN ('plan_approval', 'question', 'review_dispute', 'pr_human_review', 'post_review', 'claude_edits', 'take_issue', 'checkpoint'));

-- closed: the unit's PR was closed on GitHub without merging (daemon.sync_merges). Replaces the column CHECK (Postgres's default name); can run again.
ALTER TABLE units DROP CONSTRAINT IF EXISTS units_state_check;
ALTER TABLE units ADD CONSTRAINT units_state_check CHECK (state IN ('pending', 'running', 'waiting', 'pr', 'merged', 'closed', 'failed', 'stopped'));

-- What the developer told a task (cfl tell): trusted, unlike the task's text. The model steps read every note;
-- a running Claude step gets a new one live, at its next tool call (steer.py). step_id: the run that got it first.
CREATE TABLE IF NOT EXISTS notes (
    id            bigserial PRIMARY KEY,
    task_id       text NOT NULL REFERENCES tasks (id) ON DELETE CASCADE,
    created_at    timestamptz NOT NULL DEFAULT now(),
    text          text NOT NULL,
    by_who        text NOT NULL,
    step_id       bigint REFERENCES steps (id) ON DELETE SET NULL,
    delivered_at  timestamptz,
    live          boolean NOT NULL DEFAULT false  -- reached a step while it ran
);
CREATE INDEX IF NOT EXISTS notes_task ON notes (task_id);

-- The dashboard's push (dashboard.ChangeFeed LISTENs on cfl_changed): every write to what its pages show NOTIFYs
-- '<schema>.<table>'. Row-level, so an UPDATE that matches no row (store.set_state when nothing changed) sends
-- nothing; Postgres folds repeats within one transaction.
CREATE OR REPLACE FUNCTION cfl_notify_changed() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_notify('cfl_changed', TG_TABLE_SCHEMA || '.' || TG_TABLE_NAME);
    RETURN NULL;
END $$;
CREATE OR REPLACE TRIGGER tasks_changed AFTER INSERT OR UPDATE OR DELETE ON tasks FOR EACH ROW EXECUTE FUNCTION cfl_notify_changed();
CREATE OR REPLACE TRIGGER units_changed AFTER INSERT OR UPDATE OR DELETE ON units FOR EACH ROW EXECUTE FUNCTION cfl_notify_changed();
CREATE OR REPLACE TRIGGER steps_changed AFTER INSERT OR UPDATE OR DELETE ON steps FOR EACH ROW EXECUTE FUNCTION cfl_notify_changed();
CREATE OR REPLACE TRIGGER decisions_changed AFTER INSERT OR UPDATE OR DELETE ON decisions FOR EACH ROW EXECUTE FUNCTION cfl_notify_changed();
CREATE OR REPLACE TRIGGER events_changed AFTER INSERT OR UPDATE OR DELETE ON events FOR EACH ROW EXECUTE FUNCTION cfl_notify_changed();
CREATE OR REPLACE TRIGGER notes_changed AFTER INSERT OR UPDATE OR DELETE ON notes FOR EACH ROW EXECUTE FUNCTION cfl_notify_changed();
CREATE OR REPLACE TRIGGER config_changed AFTER INSERT OR UPDATE OR DELETE ON config FOR EACH ROW EXECUTE FUNCTION cfl_notify_changed();

