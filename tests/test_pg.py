"""Where cfl's Postgres runs: the choice (and that it never moves an install's state), finding the
binaries, starting and stopping each provider; and a real local server when the machine has one."""

import os
import shutil
import socket
import subprocess
from pathlib import Path

import psycopg
import pytest

from cfl import config, doctor, paths, pg


def binaries(folder: Path, names=pg.NEEDED) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    for name in names:
        (folder / name).write_text("#!/bin/sh\nexit 0\n")
        (folder / name).chmod(0o755)
    return folder


def settings(text: str) -> None:
    config.file_path().parent.mkdir(parents=True, exist_ok=True)
    config.file_path().write_text(text)


class FakeRun:
    def __init__(self, code=0):
        self.calls, self.code = [], code

    def __call__(self, argv, **kw):
        self.calls.append(argv)
        return subprocess.CompletedProcess(argv, self.code, "", "no")


def test_find_binaries_needs_the_server_too_not_only_libpqs_pg_ctl(tmp_path, monkeypatch):
    monkeypatch.setenv("CFL_PG_BIN", str(binaries(tmp_path / "libpq", ("pg_ctl", "initdb"))))
    assert pg.find_binaries() is None
    monkeypatch.setenv("CFL_PG_BIN", str(binaries(tmp_path / "full")))
    assert pg.find_binaries() == tmp_path / "full"


def test_the_newest_found_version_wins(tmp_path, monkeypatch):
    monkeypatch.delenv("CFL_PG_BIN")
    monkeypatch.setenv("PATH", "/nonexistent")
    for version in ("16", "17"):
        binaries(tmp_path / f"postgresql@{version}" / "bin")
    monkeypatch.setattr(pg, "SEARCH", (str(tmp_path / "postgresql@*" / "bin"),))
    assert pg.find_binaries() == tmp_path / "postgresql@17" / "bin"


def test_cfl_dsn_means_external(monkeypatch):
    monkeypatch.setenv("CFL_DSN", "postgresql://x@db/x")
    assert pg.choose().provider == "external"


def test_a_new_install_uses_local_binaries_when_found_else_docker(tmp_path, monkeypatch):
    assert pg.choose().provider == "docker", "the sealed CFL_PG_BIN has none"
    monkeypatch.setenv("CFL_PG_BIN", str(binaries(tmp_path / "bin")))
    choice = pg.choose()
    assert (choice.provider, choice.bin_dir) == ("local", tmp_path / "bin")


def test_an_install_from_before_stays_on_docker_where_its_state_is(tmp_path, monkeypatch):
    monkeypatch.setenv("CFL_PG_BIN", str(binaries(tmp_path / "bin")))
    paths.home().mkdir(parents=True)
    (paths.home() / "daemon.log").write_text("")
    choice = pg.choose()
    assert choice.provider == "docker" and "before" in choice.why


def test_the_first_choice_is_kept(tmp_path, monkeypatch):
    run = FakeRun()
    assert pg.start(run).provider == "docker"
    assert pg.marker().read_text() == "docker\n"
    monkeypatch.setenv("CFL_PG_BIN", str(binaries(tmp_path / "bin")))
    assert pg.choose().provider == "docker", "binaries installed later don't move the state"


def test_the_setting_wins_over_the_marker(tmp_path, monkeypatch):
    monkeypatch.setenv("CFL_PG_BIN", str(binaries(tmp_path / "bin")))
    paths.home().mkdir(parents=True)
    pg.marker().write_text("docker\n")
    settings('[state]\npostgres = "local"\n')
    assert pg.choose().provider == "local"


def test_state_postgres_is_checked_and_file_only():
    with pytest.raises(config.Invalid, match=r"state\.postgres"):
        config.check("state.postgres", "sqlite")
    with pytest.raises(config.Invalid, match=r"config\.toml only"):
        config.set_runtime(None, "state.postgres", "local")


def test_docker_start_and_stop_run_compose_and_a_failure_says_so():
    run = FakeRun()
    pg.start(run)
    pg.stop(run)
    assert [argv[-1] for argv in run.calls] == ["--wait", "down"]
    with pytest.raises(pg.Failed, match="Docker"):
        pg.start(FakeRun(code=1))


def test_local_without_binaries_says_how_to_get_them():
    settings('[state]\npostgres = "local"\n')
    with pytest.raises(pg.Failed, match="brew install postgresql@17"):
        pg.start(FakeRun())


def test_doctor_asks_for_docker_only_when_the_state_is_in_docker(tmp_path, monkeypatch):
    names = {c.name for c in doctor.machine(lambda cmd: subprocess.CompletedProcess(cmd, 0, "v1", ""), tmp_path, repos={})}
    assert {"postgres", "docker"} <= names
    monkeypatch.setenv("CFL_PG_BIN", str(binaries(tmp_path / "bin")))
    checks = {c.name: c for c in doctor.machine(lambda cmd: subprocess.CompletedProcess(cmd, 0, "v1", ""), tmp_path, repos={})}
    assert "docker" not in checks and checks["postgres"].ok and str(tmp_path / "bin") in checks["postgres"].detail


def _real_binaries() -> Path | None:
    """The machine's own, outside the seal (also at collection, before the fixture runs)."""
    saved = os.environ.pop("CFL_PG_BIN", None)
    try:
        return pg.find_binaries()
    finally:
        if saved is not None:
            os.environ["CFL_PG_BIN"] = saved


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.mark.skipif(_real_binaries() is None, reason="no Postgres server binaries on this machine")
def test_a_real_local_server_starts_serves_the_dsn_keeps_its_data_and_stops(monkeypatch):
    home = Path(f"/tmp/cfl-pg-{os.getpid()}")  # short: a Unix socket path must fit in ~100 bytes
    monkeypatch.setenv("CFL_HOME", str(home))
    monkeypatch.setenv("CFL_PG_BIN", str(_real_binaries()))
    monkeypatch.setenv("CFL_PG_PORT", str(_free_port()))
    try:
        assert pg.start().provider == "local"
        with psycopg.connect(paths.dsn(), autocommit=True) as conn:
            conn.execute("CREATE TABLE kept (x int)")
            conn.execute("INSERT INTO kept VALUES (7)")
        assert pg.stop() == 0
        pg.start()  # again: the data folder is reused, not made anew
        with psycopg.connect(paths.dsn()) as conn:
            assert conn.execute("SELECT x FROM kept").fetchone() == (7,)
        assert pg.marker().read_text() == "local\n"
    finally:
        pg.stop()
        shutil.rmtree(home, ignore_errors=True)


def test_no_binaries_and_no_docker_says_what_to_install_instead_of_a_traceback(tmp_path, monkeypatch):
    monkeypatch.setenv("CFL_HOME", str(tmp_path))
    monkeypatch.delenv("CFL_DSN", raising=False)
    monkeypatch.setattr(pg, "find_binaries", lambda: None)

    def no_docker(argv, **kw):
        raise FileNotFoundError(2, "No such file or directory", "docker")

    with pytest.raises(pg.Failed, match=r"no server binaries were found and Docker isn't installed\. (brew|apt) install"):
        pg.start(run=no_docker)
    assert pg.stop(run=no_docker) == 0
