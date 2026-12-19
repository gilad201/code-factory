"""The setup walkthrough and the README: what a new user follows must match what is built."""

import argparse
import re
from pathlib import Path

import pytest

from cfl import cli, config, store
from cfl.pipeline import DEFAULT_PIPELINES

ROOT = Path(__file__).resolve().parents[1]
GUIDE = ROOT / "docs/SETUP.md"
README = ROOT / "README.md"
SKILLS = ("use-code-factory", "onboard-repo", "pr-review")


def commands(text: str) -> list[str]:
    """Every line inside a fenced block, without its trailing comment."""
    lines = []
    for block in re.findall(r"```\w*\n(.*?)```", text, re.DOTALL):
        lines += [re.sub(r"\s+#.*$", "", line).strip() for line in block.splitlines()]
    return [line for line in lines if line]


def mermaid(text: str) -> str:
    found = re.search(r"```mermaid\n(.*?)```", text, re.DOTALL)
    assert found, "the guide draws the developer flow in a ```mermaid block"
    return found.group(1)


class Parsed(Exception):
    pass


@pytest.fixture
def accepts(monkeypatch):
    """accepts(argv): does the CLI parse it? Nothing runs: parsing stops with Parsed."""
    parse = argparse.ArgumentParser.parse_args

    def parse_only(self, args=None, namespace=None):
        parse(self, args, namespace)  # exits on a command or flag the CLI doesn't have
        raise Parsed

    monkeypatch.setattr(argparse.ArgumentParser, "parse_args", parse_only)

    def check(argv: list[str]) -> bool:
        try:
            cli.main(argv)
        except Parsed:
            return True
        except SystemExit:
            return False
        return False

    return check


def argv(command: str) -> list[str]:
    """A documented command as argv: placeholders filled, quotes dropped."""
    command = command.replace("<id>", "t-1").replace("<why>", "done")
    return [part.strip("'\"") for part in re.findall(r"'[^']*'|\"[^\"]*\"|\S+", command)][1:]


@pytest.mark.parametrize("doc", [GUIDE, README], ids=["SETUP.md", "README.md"])
def test_every_cfl_command_in_the_docs_is_one_the_cli_accepts(accepts, doc):
    cfl = [c for c in commands(doc.read_text()) if c.startswith("cfl ")]
    assert cfl
    for command in cfl:
        assert accepts(argv(command)), command


def test_the_guide_walks_install_onboard_up_connect_doctor_learn_in_order():
    steps = commands(GUIDE.read_text())
    wanted = ["uv tool install", "cfl onboard", "cfl up", "claude mcp add", "cfl doctor", "cfl learn knowledge"]
    at = [next(i for i, c in enumerate(steps) if c.startswith(w)) for w in wanted]
    assert at == sorted(at), "install, onboard, up, MCP, doctor, then learn"
    assert "cfl onboard --scaffold --yes" in steps


def test_every_skill_the_docs_name_ships_in_the_package():
    guide, readme = GUIDE.read_text(), README.read_text()
    assert "cfl skills" in guide and "cfl skills" in readme, "how to install them"
    for skill in SKILLS:
        path = ROOT / "src/cfl/skills" / skill / "SKILL.md"
        assert path.is_file(), skill
        assert path.read_text().startswith(f"---\nname: {skill}\ndescription: "), skill
        assert (ROOT / ".claude/skills" / skill / "SKILL.md").resolve() == path.resolve(), "the repo's link to it"
        assert f"`{skill}`" in readme, skill


def test_no_machine_or_person_specific_path_is_left_in_the_shipped_files():
    """The repo is generic: a project's names and paths belong in its own config.toml, not here."""
    banned = re.compile(r"/(?:Users|home)/[a-z]{2,}/|~/Desktop|@[a-z0-9-]+\.(?:ai|com|io)\b", re.IGNORECASE)
    shipped = [README, *ROOT.glob("docs/**/*.md"), *ROOT.glob(".claude/skills/**/*.md"), *ROOT.glob("src/cfl/**/*")]
    for path in shipped:
        if path.is_file() and path.suffix in (".md", ".py", ".sql", ".yaml", ".toml"):
            assert not banned.search(path.read_text()), path


def test_the_flow_draws_every_decision_and_every_step():
    flow = mermaid(GUIDE.read_text())
    for kind in store.QUESTIONS:
        assert kind in flow, kind
    for step in {s for pipeline in DEFAULT_PIPELINES.values() for s in pipeline}:
        assert step in flow, step


def test_the_guide_explains_every_decision():
    text = GUIDE.read_text()
    for kind in store.QUESTIONS:
        assert f"**`{kind}`:**" in text, kind


def test_linear_is_optional_and_off_by_default():
    assert config.DEFAULTS["linear"]["sync"] is False
    assert "Linear (optional)" in GUIDE.read_text()


def test_the_readme_leads_to_the_guide_and_lists_every_mcp_tool():
    import asyncio

    from cfl import mcp_server

    readme = README.read_text()
    assert "docs/SETUP.md" in readme
    for tool in asyncio.run(mcp_server.build().list_tools()):
        assert f"`{tool.name}`" in readme, tool.name
