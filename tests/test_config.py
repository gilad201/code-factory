"""config: defaults, then config.toml, then runtime; a typo or a wrong type is refused, never dropped."""

import tomllib

import pytest

from cfl import config, ops, paths, store
from cfl.pipeline import Decide, Decision, Run, Settings, Snapshot, Start, Task, Unit, next_step


def write(text):
    config.file_path().parent.mkdir(parents=True, exist_ok=True)
    config.file_path().write_text(text)


def test_defaults_when_there_is_no_file():
    assert config.get("models.develop") == "sonnet" and config.get("gates.plan_approval") is True
    assert config.get("concurrency.total") == 3 and config.get("limits.run_cost_usd.plan") is None


def test_the_file_overrides_the_defaults_and_repos_root_follows_it(monkeypatch, tmp_path):
    monkeypatch.delenv("CFL_REPOS_ROOT")
    write(f'[models]\ndevelop = "opus"\n[repos]\nroot = "{tmp_path}"\n[limits.run_cost_usd]\nplan = 4.5\n')
    assert config.get("models.develop") == "opus" and config.get("models.plan") == "opus"
    assert paths.repos_root() == tmp_path and config.get("limits.run_cost_usd.plan") == pytest.approx(4.5)


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ('[models]\ndevelpo = "opus"\n', "unknown setting 'models.develpo'"),
        ('[gates]\nplan_approval = "no"\n', "expected bool"),
        ('[effort]\nplan = "extreme"\n', "not one of"),
        ("[concurrency]\ntotal = 0\n", "above 0"),
        ('notify = "pager"\n', "not one of"),
        ("[models\n", "config.toml"),
    ],
)
def test_a_bad_file_is_refused_with_the_key_and_why(text, why):
    write(text)
    with pytest.raises(config.Invalid, match=why):
        config.load_file()


def test_explain_style_is_adhd_plain_or_a_rules_file():
    assert config.get("explain.style") == "adhd"
    write('[explain]\nstyle = "plain"\n')
    assert config.get("explain.style") == "plain"
    write('[explain]\nstyle = "~/rules.md"\n')
    assert config.get("explain.style") == "~/rules.md", "the file need not exist"
    for bad in ('"relative/rules.md"', '"fancy"', "3"):
        write(f"[explain]\nstyle = {bad}\n")
        with pytest.raises(config.Invalid, match=r"explain\.style"):
            config.load_file()
    lines = config.template().splitlines()
    assert "# [explain]" in lines and '# style = "adhd"' in lines


def test_notify_is_a_section_with_an_on_off_flag_and_a_slack_channel():
    assert config.get("notify.enabled") is True
    assert config.get("notify.via") == "desktop"
    assert config.get("notify.slack_channel") == ""
    write('[notify]\nenabled = false\nvia = "slack"\nslack_channel = "#cf-decisions"\n')
    assert config.get("notify.enabled") is False
    assert config.get("notify.via") == "slack"
    assert config.get("notify.slack_channel") == "#cf-decisions"


def test_an_old_notify_string_still_loads():
    write('notify = "none"\n')
    assert config.get("notify.enabled") is False
    write('notify = "slack"\n')
    assert config.get("notify.enabled") is True
    assert config.get("notify.via") == "slack"


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ('[notify]\nvia = "pager"\n', "not one of"),
        ('[notify]\nvia = "none"\n', "not one of"),
        ('[notify]\nslack_channel = "general chat"\n', "notify.slack_channel"),
        ('[notify]\nenabled = "yes"\n', "expected bool"),
    ],
)
def test_a_bad_notify_setting_is_refused(text, why):
    write(text)
    with pytest.raises(config.Invalid, match=why):
        config.load_file()


@pytest.mark.pg
def test_notify_is_set_by_its_keys_not_as_a_whole(conn):
    with pytest.raises(ops.Refused, match="a section now"):
        ops.set_config(conn, "notify", "none")
    assert ops.set_config(conn, "notify.enabled", False)["value"] is False
    assert ops.set_config(conn, "notify.slack_channel", "C0123456789")["value"] == "C0123456789"
    assert ops.set_config(conn, "notify.slack_channel", "#cf-decisions")["value"] == "#cf-decisions"
    assert ops.set_config(conn, "notify.slack_channel", "")["value"] == ""


def test_the_template_is_valid_toml_and_every_line_uncommented_loads():
    text = config.template()
    tomllib.loads(text)
    uncommented = "\n".join(
        line[2:] if line.startswith("# ") and "=" in line or line.startswith("# [") else ""
        for line in text.splitlines()
    )
    uncommented = uncommented.replace("   e.g. plan = 5.0", "")
    write(uncommented)
    assert config.load_file()["models.classify"] == "haiku"
    assert config.load_file()["notify.via"] == "desktop"


def test_inputs_have_their_defaults_and_nothing_is_on():
    assert config.get("inputs.timer_minutes") == 15
    assert config.get("inputs.max_per_sync") == 5
    assert config.get("inputs.linear.states") == ["triage", "backlog", "unstarted", "started"]
    assert config.get("inputs.linear.team") == ""
    assert config.get("models.inputs") == "haiku"


def test_labels_are_comma_separated_cf_labels():
    assert config.labels(" cf-dana, cf-backend ,cf-dana") == ["cf-backend", "cf-dana"]
    assert config.labels("") == []
    with pytest.raises(config.Invalid, match="labels"):
        config.labels("cf-dana,bug")


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("inputs.timer_minutes", 0),
        ("inputs.timer_minutes", 1441),
        ("inputs.timer_minutes", True),
        ("inputs.max_per_sync", 0),
        ("inputs.linear.states", ["done"]),
        ("inputs.linear.states", []),
    ],
)
def test_a_bad_inputs_setting_is_refused(key, value):
    with pytest.raises(config.Invalid, match=key) as refused:
        config.check(key, value)
    assert "unknown setting" not in str(refused.value)


def test_the_template_lists_the_inputs_settings():
    text = config.template()
    lines = text.splitlines()
    for wanted in ("# [inputs]", "# timer_minutes = 15", "# [inputs.linear]", '# team = ""'):
        assert wanted in lines, wanted
    assert lines.index("# [inputs]") < lines.index("# timer_minutes = 15") < lines.index("# [inputs.linear]")
    assert '# team = ""' in lines[lines.index("# [inputs.linear]") :], "linear.team has the same line earlier"
    assert "# [limits.run_cost_usd]   e.g. plan = 5.0" in lines
    write("\n".join(line[2:] if line.startswith("# ") and ("=" in line or line.startswith("# [")) else "" for line in lines)
          .replace("   e.g. plan = 5.0", ""))
    assert config.load_file()["inputs.linear.states"] == config.DEFAULTS["inputs"]["linear"]["states"]


def test_overrides_settings_are_checked_and_file_only():
    assert config.get("overrides.dir") == ""
    write('[overrides]\ndir = "~/x"\n[overrides.repos]\ncore = "/abs/core"\n')
    assert config.load_file() == {"overrides.dir": "~/x", "overrides.repos.core": "/abs/core"}
    for text, key in (
        ('[overrides]\ndir = "relative/x"\n', "overrides.dir"),
        ('[overrides.repos]\ncore = ""\n', "overrides.repos.core"),
        ("[overrides.repos]\ncore = 3\n", "overrides.repos.core"),
        ('[overrides.repos]\n"core.off" = "/x"\n', "overrides.repos.core.off"),
        ('[overrides.repos]\n".core" = "/x"\n', "overrides.repos..core"),
    ):
        write(text)
        with pytest.raises(config.Invalid, match=key):
            config.load_file()
    with pytest.raises(config.Invalid, match=r"config\.toml only"):
        config.set_runtime(None, "overrides.dir", "/x")
    with pytest.raises(config.Invalid, match=r"config\.toml only"):
        config.set_runtime(None, "overrides.repos.core", "/x")

    lines = config.template().splitlines()
    for wanted in (
        "# [overrides]",
        '# dir = ""',
        '# [overrides.repos]   # e.g. api = "~/cf-overrides/api"',
        "# [limits.run_cost_usd]   e.g. plan = 5.0",
    ):
        assert wanted in lines, wanted


SNAP_RUNS =(Run(1, "classify", "finished"), Run(2, "plan", "finished"))


def test_plan_approval_off_goes_straight_to_develop():
    snap = Snapshot(Task("t", "running", ("plan", "develop")), (Unit(1, "a/b"),), SNAP_RUNS)
    assert next_step(snap) == [Decide("plan_approval", 2)]
    off = Snapshot(
        snap.task, snap.units, snap.runs, settings=Settings(gates_off=frozenset({"plan_approval"}))
    )
    assert next_step(off) == [Start("develop", 1)]


def test_post_review_off_posts_without_asking_and_cycles_sets_the_rounds():
    runs = (Run(1, "classify", "finished"), Run(2, "review", "finished", 1, output={"verdict": "changes"}))
    snap = Snapshot(Task("t", "running", ("review", "post")), (Unit(1, "a/b"),), runs)
    assert next_step(snap) == [Decide("post_review", 2, 1)]
    off = Snapshot(snap.task, snap.units, runs, settings=Settings(gates_off=frozenset({"post_review"})))
    assert next_step(off) == [Start("post")]
    loop = (
        Run(1, "classify", "finished"),
        Run(2, "develop", "finished", 1),
        Run(3, "review", "finished", 1, output={"verdict": "changes"}),
    )
    one = Snapshot(
        Task("t", "running", ("develop", "review")), (Unit(1, "a/b"),), loop, settings=Settings(cycles=1)
    )
    assert next_step(one) == [Decide("review_dispute", 3, 1)], "one round, then a person"
    assert isinstance(Decision(9, "review_dispute", 3, 1), Decision)


@pytest.mark.pg
def test_runtime_wins_over_the_file_until_unset_and_a_task_can_pick_its_model(conn):
    write('[models]\ndevelop = "opus"\n')
    assert ops.set_config(conn, "models.develop", "haiku")["from"] == "runtime"
    assert config.get("models.develop", conn) == "haiku"
    ops.set_config(conn, "models.develop", unset=True)
    assert config.get("models.develop", conn) == "opus"
    with pytest.raises(ops.Refused, match="unknown setting"):
        ops.set_config(conn, "model.develop", "x")
    task_id = store.add_task(conn, "x", models='{"develop": "sonnet"}')
    assert config.model_for(conn, task_id, "develop") == "sonnet"
    assert config.model_for(conn, task_id, "plan") == "opus"


@pytest.mark.pg
def test_the_snapshot_carries_the_settings(conn):
    ops.set_config(conn, "gates.plan_approval", False)
    ops.set_config(conn, "limits.cycles", 3)
    task_id = store.add_task(conn, "x")
    assert store.snapshot(conn, task_id).settings == Settings(3, frozenset({"plan_approval"}), linear_sync=False)
