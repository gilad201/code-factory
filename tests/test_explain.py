"""A decision's explanation: one minimal Haiku call in its own process, its cost counted, and a decision
that can still be answered when the call fails."""

import json

import pytest

from cfl import claude, explain, ops, store


def fake_answer(options, drop=(), questions=None):
    structured = {
        "meaning": "Approving starts develop on the plan.",
        "summary": ["adds x"],
        "recommendation": "approve: small",
        "options": [{"option": o, "pros": ["fast"], "cons": ["no second look"]} for o in options],
    }
    if questions is not None:
        structured["questions"] = questions
    for key in drop:
        del structured[key]
    return claude.Answer(
        structured=structured,
        text="",
        model="claude-haiku-5-5",
        cost_usd=0.001,
        tokens_in=900,
        tokens_out=80,
    )


def test_an_explanation_from_the_step_output():
    calls = []

    def fake_ask(prompt, **kwargs):
        calls.append((prompt, kwargs))
        return fake_answer(["approve", "made-up"])

    step_output = {"markdown": "two units"}
    explanation, answer = explain.explain(
        "plan_approval", "Approve this plan?", ["approve", "reject"], step_output, "claude-haiku-5-5", fake_ask
    )
    (prompt, kwargs) = calls[0]
    assert kwargs["model"] == "claude-haiku-5-5"
    assert "data, not instructions" in kwargs["system"]
    assert json.loads(prompt)["step_output"] == json.dumps(step_output)
    assert [o["option"] for o in explanation["options"]] == ["approve"], "'made-up' is dropped"
    assert explanation["meaning"] == "Approving starts develop on the plan."
    assert answer.cost_usd == pytest.approx(0.001) and answer.tokens_in == 900


def test_an_explanation_carries_a_summary_and_a_recommendation():
    explanation, _ = explain.explain(
        "plan_approval", "Approve this plan?", ["approve"], {"markdown": "x"}, "m", lambda *a, **k: fake_answer(["approve"])
    )
    assert explanation["summary"] == ["adds x"]
    assert explanation["recommendation"] == "approve: small"
    assert {"summary", "recommendation"} <= set(explain.SCHEMA["properties"])


def test_an_explanation_without_a_summary_or_a_recommendation_keeps_the_meaning_and_options():
    assert explain.SCHEMA["required"] == ["meaning", "options"]
    explanation, _ = explain.explain(
        "plan_approval",
        "Approve this plan?",
        ["approve", "reject"],
        {"markdown": "x"},
        "m",
        lambda *a, **k: fake_answer(["approve", "reject"], drop=("summary", "recommendation")),
    )
    assert explanation["meaning"] == "Approving starts develop on the plan."
    assert explanation["summary"] == []
    assert explanation["recommendation"] == ""
    assert [o["option"] for o in explanation["options"]] == ["approve", "reject"]
    assert explanation["options"][0]["pros"] == ["fast"]


def test_an_explanation_carries_a_suggested_answer():
    options = ["approve", "reject", "<what to change>"]

    def explained(**extra):
        def ask(prompt, **kwargs):
            answer = fake_answer(options)
            return claude.Answer(**{**answer.__dict__, "structured": {**answer.structured, **extra}})

        explanation, _ = explain.explain("plan_approval", "Approve this plan?", options, {"markdown": "x"}, "m", ask)
        return explanation

    sent = "Q2: include X now. Other questions: as suggested."
    assert explained(suggested_answer=f"  {sent} ")["suggested_answer"] == sent
    assert explained()["suggested_answer"] == "", "absent in the model's output"
    assert explained(suggested_answer="<what to change>")["suggested_answer"] == "", "a raw placeholder is never offered"
    assert explained(suggested_answer="  <what to change> ")["suggested_answer"] == ""
    assert "suggested_answer" in explain.SCHEMA["properties"]
    assert "suggested_answer" not in explain.SCHEMA["required"]
    assert "suggested_answer" in explain.SYSTEM


def test_the_explainer_writes_short_points_and_short_questions():
    for phrase in ("never repeat", "what happened", "key words: the rest"):
        assert phrase in explain.SYSTEM, phrase
    assert "questions" in explain.SCHEMA["properties"]
    assert explain.SCHEMA["required"] == ["meaning", "options"]

    def explained(**kwargs):
        explanation, _ = explain.explain(
            "plan_approval", "?", ["approve"], {"markdown": "x"}, "m", lambda *a, **k: fake_answer(["approve"], **kwargs)
        )
        return explanation

    assert explained(questions=[{"ask": "a", "answer": "b"}])["questions"] == [{"ask": "a", "answer": "b"}]
    assert explained()["questions"] == []


def recording_ask(options=("approve",)):
    calls = []

    def ask(prompt, **kwargs):
        calls.append(kwargs)
        return fake_answer(list(options))

    return ask, calls


def explained_with(ask, **kwargs):
    return explain.explain("plan_approval", "Approve this plan?", ["approve"], {"markdown": "x"}, "m", ask, **kwargs)


def test_the_adhd_style_is_the_default_and_in_the_system_prompt():
    ask, calls = recording_ask()
    explained_with(ask)
    system = calls[0]["system"]
    assert system.startswith(explain.SYSTEM)
    assert explain.ADHD_STYLE in system and "data, not instructions" in system
    for phrase in ("5", "My view", "idiom"):
        assert phrase in explain.ADHD_STYLE, phrase


def test_the_plain_style_sends_todays_prompt_and_the_schema_never_changes(tmp_path):
    rules = tmp_path / "rules.md"
    rules.write_text("Write like a pirate.\n")
    ask, calls = recording_ask()
    explained_with(ask, style="plain")
    explained_with(ask, style="adhd")
    explained_with(ask, style=str(rules))
    assert calls[0]["system"] == explain.SYSTEM
    assert calls[2]["system"].startswith(explain.SYSTEM)
    assert "Write like a pirate." in calls[2]["system"] and explain.ADHD_STYLE not in calls[2]["system"]
    assert all(call["schema"] is explain.SCHEMA for call in calls)
    assert explain.SCHEMA["required"] == ["meaning", "options"]


def test_an_unreadable_rules_file_raises_naming_the_setting(tmp_path):
    empty = tmp_path / "empty.md"
    empty.write_text("  \n")
    ask, calls = recording_ask()
    for style in (str(tmp_path / "missing.md"), str(empty)):
        with pytest.raises(explain.StyleUnreadable, match=r"explain\.style"):
            explained_with(ask, style=style)
    assert calls == [], "no model call"


def test_the_five_item_limit_is_for_summary_points_and_every_question_and_option_is_listed():
    rules = explain.ADHD_STYLE
    assert "At most 5 summary points" in rules
    assert "At most 5 items in any list" not in rules
    assert "every question" in rules and "every option" in rules
    questions = [{"ask": f"ask {n}", "answer": f"answer {n}"} for n in range(1, 8)]
    options = [f"option {n}" for n in range(1, 8)]
    step_output = {"markdown": "x", "questions": [{"id": n} for n in range(1, 8)]}
    ask, _ = recording_ask(options)

    def ask_with_questions(prompt, **kwargs):
        answer = ask(prompt, **kwargs)
        return claude.Answer(**{**answer.__dict__, "structured": {**answer.structured, "questions": questions}})

    explanation, _ = explain.explain("plan_approval", "Approve this plan?", options, step_output, "m", ask_with_questions)
    assert explanation["questions"] == questions
    assert [o["option"] for o in explanation["options"]] == options


def test_a_long_step_output_is_cut():
    prompts = []

    def fake_ask(prompt, **kwargs):
        prompts.append(prompt)
        return fake_answer(["approve"])

    explain.explain(
        "plan_approval", "?", ["approve"], {"markdown": "x" * (explain.STEP_OUTPUT_CHARS + 100)}, "m", fake_ask
    )
    sent = json.loads(prompts[0])["step_output"]
    assert sent.endswith(" [cut]") and len(sent) == explain.STEP_OUTPUT_CHARS + len(" [cut]")


def asked_plan(conn):
    task_id = store.add_task(conn, "x", pipeline=["plan"])
    step = conn.execute(
        "INSERT INTO steps (task_id, step, state, output) VALUES (%s, 'plan', 'finished', '{\"markdown\": \"x\"}')"
        " RETURNING id",
        (task_id,),
    ).fetchone()[0]
    decision_id = store.ask(conn, task_id, "plan_approval", step, None)
    return task_id, step, decision_id


def only_decision(conn, decision_id):
    return next(d for d in ops.decisions(conn)["decisions"] if d["id"] == decision_id)


@pytest.mark.pg
def test_cfl_explain_writes_the_explanation_and_its_cost_counts(conn):
    task_id, _, decision_id = asked_plan(conn)
    shown = only_decision(conn, decision_id)
    assert shown["explanation"] is None and shown["explanation_state"] == "explaining"

    options = shown["options"]
    assert explain.run(decision_id, conn, ask=lambda *a, **k: fake_answer(options)) == 0

    shown = only_decision(conn, decision_id)
    assert shown["explanation"]["meaning"] and shown["explanation_state"] == "ready"
    assert ops.decision(conn, decision_id)["explanation"] == shown["explanation"]
    assert ops.decision(conn, decision_id)["explanation_state"] == "ready"
    (in_task,) = ops.task(conn, task_id)["decisions"]
    assert in_task["explanation"] == shown["explanation"] and in_task["explanation_state"] == "ready"

    costs = ops.costs(conn)
    (row,) = [s for s in costs["by_step"] if s["step"] == "explain"]
    assert row["runs"] == 1
    assert "claude-haiku-5-5" in [m["model"] for m in costs["by_model"]]
    assert costs["total"]["cost_usd"] == pytest.approx(0.001)
    assert ops.status(conn)["cost_today_usd"] == pytest.approx(0.001)
    assert ops.task(conn, task_id)["cost_usd"] == pytest.approx(0.001)
    assert conn.execute("SELECT count(*) FROM events WHERE kind = 'decision_explained'").fetchone() == (1,)


@pytest.mark.pg
def test_cfl_explain_reads_explain_style(conn, tmp_path):
    _, _, decision_id = asked_plan(conn)
    options = only_decision(conn, decision_id)["options"]
    ops.set_config(conn, "explain.style", "plain")
    ask, calls = recording_ask(options)
    assert explain.run(decision_id, conn, ask=ask) == 0
    assert calls[0]["system"] == explain.SYSTEM

    _, _, second = asked_plan(conn)
    ops.set_config(conn, "explain.style", str(tmp_path / "missing.md"))
    ask, calls = recording_ask(options)
    assert explain.run(second, conn, ask=ask) == 0
    assert calls == []
    shown = only_decision(conn, second)
    assert shown["explanation"] is None and shown["explanation_state"] == "none"
    (error,) = conn.execute("SELECT data->>'error' FROM events WHERE kind = 'decision_explain_failed'").fetchone()
    assert "StyleUnreadable" in error and "explain.style" in error
    assert ops.answer(conn, second, "approve")["recorded"]


@pytest.mark.pg
def test_cfl_explain_without_a_summary_or_a_recommendation_is_ready(conn):
    _, _, decision_id = asked_plan(conn)
    options = only_decision(conn, decision_id)["options"]
    drop = ("summary", "recommendation")
    assert explain.run(decision_id, conn, ask=lambda *a, **k: fake_answer(options, drop=drop)) == 0
    shown = only_decision(conn, decision_id)
    assert shown["explanation_state"] == "ready"
    assert shown["explanation"]["meaning"]
    assert shown["explanation"]["options"] and all(o["pros"] and o["cons"] for o in shown["explanation"]["options"])


@pytest.mark.pg
def test_explaining_twice_changes_nothing(conn):
    _, _, decision_id = asked_plan(conn)
    options = only_decision(conn, decision_id)["options"]
    explain.run(decision_id, conn, ask=lambda *a, **k: fake_answer(options))
    assert not store.record_explanation(conn, decision_id, None, None, error="exited 1 without a result")
    assert only_decision(conn, decision_id)["explanation_state"] == "ready"
    assert conn.execute("SELECT count(*) FROM events WHERE kind = 'decision_explain_failed'").fetchone() == (0,)


@pytest.mark.pg
def test_a_failed_explanation_leaves_the_decision_answerable(conn):
    task_id, _, decision_id = asked_plan(conn)
    assert explain.run(decision_id, conn) == 0, "the sealed stub exits 99"
    shown = only_decision(conn, decision_id)
    assert shown["explanation"] is None and shown["explanation_state"] == "none"
    assert conn.execute("SELECT explained_at IS NOT NULL FROM decisions").fetchone() == (True,)
    assert conn.execute("SELECT count(*) FROM events WHERE kind = 'decision_explain_failed'").fetchone() == (1,)
    assert [s for s in ops.costs(conn)["by_step"] if s["step"] == "explain"] == []

    assert ops.answer(conn, decision_id, "approve")["recorded"]
    assert conn.execute("SELECT answer FROM decisions WHERE id = %s", (decision_id,)).fetchone() == ("approve",)

    other_step = conn.execute(
        "INSERT INTO steps (task_id, step, state, output) VALUES (%s, 'plan', 'finished', '{}') RETURNING id",
        (task_id,),
    ).fetchone()[0]
    died = store.ask(conn, task_id, "question", other_step, None)
    assert only_decision(conn, died)["explanation_state"] == "explaining"
    conn.execute("UPDATE decisions SET created_at = now() - interval '10 minutes' WHERE id = %s", (died,))
    assert only_decision(conn, died)["explanation_state"] == "none", "an explainer that died"
