"""The Claude skills ship in the package (skills.py), and `cfl skills` links them into your Claude's folder."""

from cfl import cli, doctor, instructions, skills


def test_each_skill_ships_in_the_package_and_review_reads_its_copy():
    for name in skills.NAMES:
        assert (skills.source(name) / "SKILL.md").is_file()
    assert instructions.pr_review_skill().startswith("---\nname: pr-review")


def test_cfl_skills_links_the_missing_ones_and_leaves_yours(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    mine = tmp_path / "skills" / "pr-review"
    mine.mkdir(parents=True)
    (tmp_path / "skills" / "onboard-repo").symlink_to(tmp_path / "gone")  # a link to nowhere
    assert not doctor._skills().ok
    assert cli.main(["skills"]) == 0
    out = capsys.readouterr().out
    assert skills.state("use-code-factory") == "linked" and skills.state("onboard-repo") == "linked"
    assert skills.state("pr-review") == "other" and "is yours, left as it is" in out
    check = doctor._skills()
    assert check.ok and "pr-review (yours)" in check.detail
    assert cli.main(["skills"]) == 0 and "already linked" in capsys.readouterr().out
