import os
import subprocess

import psycopg
import pytest

from cfl import db, paths

# One schema per test process: two factory tasks in this repo run the suite at once (concurrency.per_repo
# above 1), and each test drops and recreates its schema, so a shared name lets one run wipe the other.
SCHEMA = f"cfl_test_{os.getpid()}"
OWNER = "acme"  # the GitHub owner of every test repo


@pytest.fixture(autouse=True)
def sealed(tmp_path_factory, monkeypatch):
    """No test reaches a real model, a real checkout, a real desktop notification or the real
    ~/.code-factory, child processes included."""
    sealed_dir = tmp_path_factory.mktemp("sealed")
    stub = sealed_dir / "claude"
    stub.write_text("#!/bin/sh\necho 'tests never call a model' >&2\nexit 99\n")
    stub.chmod(0o755)
    monkeypatch.setenv("CFL_CLAUDE", str(stub))
    monkeypatch.setenv("CFL_CODEX", str(stub))
    monkeypatch.setenv("CFL_PG_BIN", str(sealed_dir / "no-postgres"))  # never the machine's binaries
    monkeypatch.delenv("CFL_DSN", raising=False)
    osascript = sealed_dir / "osascript"
    osascript.write_text("#!/bin/sh\necho 'tests never notify' >&2\nexit 99\n")
    osascript.chmod(0o755)
    monkeypatch.setenv("CFL_OSASCRIPT", str(osascript))
    monkeypatch.setenv("CFL_NOTIFY_SEND", str(osascript))  # the same stub on Linux
    monkeypatch.setenv("CFL_REPOS_ROOT", str(sealed_dir / "repos"))
    monkeypatch.setenv("CFL_HOME", str(sealed_dir / "home"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(sealed_dir / "claude-config"))  # not the developer's memory


@pytest.fixture
def pg_dsn():
    base = os.environ.get("CFL_TEST_DSN") or paths.dsn()
    sep = "&" if "?" in base else "?"
    return f"{base}{sep}options=-csearch_path%3D{SCHEMA}"


@pytest.fixture
def conn(pg_dsn):
    try:
        connection = db.connect(pg_dsn)
    except psycopg.OperationalError:
        pytest.skip("no Postgres: run `cfl up` or set CFL_TEST_DSN")
    connection.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE; CREATE SCHEMA {SCHEMA}")
    db.apply_schema(connection)
    yield connection
    connection.execute(f"DROP SCHEMA {SCHEMA} CASCADE")
    connection.close()


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout


def make_repo(base, name, files):
    origin = base / "origins" / OWNER / f"{name}.git"  # the checkout is OWNER/name (paths.owner_name)
    origin.parent.mkdir(parents=True, exist_ok=True)
    git(base, "init", "-q", "--bare", "-b", "main", str(origin))
    seed = base / "seed" / name
    seed.mkdir(parents=True)
    git(seed, "init", "-q", "-b", "main")
    git(seed, "config", "user.email", "t@t")
    git(seed, "config", "user.name", "t")
    for rel, text in files.items():
        (seed / rel).parent.mkdir(parents=True, exist_ok=True)
        (seed / rel).write_text(text)
    git(seed, "add", ".")
    git(seed, "commit", "-qm", "init")
    git(seed, "remote", "add", "origin", str(origin))
    git(seed, "push", "-q", "origin", "main")
    checkout = base / "repos" / name
    subprocess.run(["git", "clone", "-q", str(origin), str(checkout)], check=True)
    git(checkout, "checkout", "-q", "-b", "someone-elses-branch")  # the developer's checkout is elsewhere
    return checkout
