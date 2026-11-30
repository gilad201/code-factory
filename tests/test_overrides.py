"""overrides: a developer's own FACTORY.md for a repo, turned on and off by renaming its folder in place."""

from pathlib import Path

import pytest
from test_factory_md import GOOD, override, write_config

from cfl import factory_md, overrides, paths


def root() -> Path:
    return paths.home() / "overrides"


def test_off_renames_and_on_brings_it_back(tmp_path):
    override(root() / "core")
    assert overrides.turn_off("core").startswith("off")
    assert (root() / "core.off/FACTORY.md").is_file() and not (root() / "core").exists()
    assert factory_md.load(tmp_path / "core") is None
    assert overrides.turn_on("core").startswith("on")
    assert factory_md.load(tmp_path / "core") is not None
    assert overrides.turn_on("core").startswith("already on")
    overrides.turn_off("core")
    assert overrides.turn_off("core").startswith("already off")


def test_a_configured_folder_is_turned_off_and_on_in_place(tmp_path):
    write_config(f'[overrides.repos]\ncore = "{tmp_path}/mine/core-cf"\n')
    override(tmp_path / "mine/core-cf")
    overrides.turn_off("core")
    assert (tmp_path / "mine/core-cf.off/FACTORY.md").is_file() and not (tmp_path / "mine/core-cf").exists()
    overrides.turn_on("core")
    assert (tmp_path / "mine/core-cf/FACTORY.md").is_file()
    assert not root().exists(), "nothing is created under the overrides root"


def test_on_refuses_an_invalid_factory_md_and_leaves_it_off():
    override(root() / "core.off", GOOD.replace("version: 1", "version: 2"))
    with pytest.raises(overrides.Refused, match="expected 1"):
        overrides.turn_on("core")
    assert (root() / "core.off").is_dir() and not (root() / "core").exists()


def test_on_without_an_override_says_what_to_write():
    with pytest.raises(overrides.Refused, match=r"write .*overrides/core/FACTORY\.md"):
        overrides.turn_on("core")
    (root() / "core").mkdir(parents=True)
    with pytest.raises(overrides.Refused, match=r"core/FACTORY\.md"):
        overrides.turn_on("core")


def test_status_gives_the_resolved_root_and_each_path(tmp_path):
    assert overrides.status() == (root(), [])
    override(root() / "on-repo")
    (root() / "on-repo/CLAUDE.md").write_text("guide")
    override(root() / "off-repo.off")
    override(root() / "bad", GOOD.replace("version: 1", "version: 2"))
    override(root() / "core")
    write_config(
        f'[overrides.repos]\ncore = "{tmp_path}/mine/core-cf"\nlost = "{tmp_path}/mine/lost"\n'
    )
    override(tmp_path / "mine/core-cf")
    found, rows = overrides.status()
    assert found == root()
    by = {(row["name"], row["source"]): row for row in rows}
    assert [row["name"] for row in rows] == sorted(row["name"] for row in rows)
    on = by["on-repo", "dir"]
    assert on["on"] and on["guide"] and on["error"] is None and on["path"] == root() / "on-repo"
    off = by["off-repo", "dir"]
    assert not off["on"] and off["path"] == root() / "off-repo.off"
    assert "expected 1" in by["bad", "dir"]["error"]
    configured = by["core", "config"]
    assert configured["on"] and configured["path"] == tmp_path / "mine/core-cf"
    shadowed = by["core", "dir"]
    assert not shadowed["on"] and shadowed["error"] == "not read: overrides.repos.core is set"
    assert by["lost", "config"]["error"] == "no folder" and not by["lost", "config"]["on"]

    write_config(f'[overrides]\ndir = "{tmp_path}/elsewhere"\n')
    assert overrides.status() == (tmp_path / "elsewhere", [])


def test_name_of_takes_owner_name_name_or_a_path():
    assert overrides.name_of("acme/core") == "core"
    assert overrides.name_of("core") == "core"
    assert overrides.name_of("/x/y/core/") == "core"
    for bad in ("core.off", ""):
        with pytest.raises(overrides.Refused):
            overrides.name_of(bad)
