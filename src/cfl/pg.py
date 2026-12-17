"""Where cfl's Postgres runs, and starting and stopping it (`cfl up`, `cfl down`).

Three providers, all serving the same DSN (paths.dsn: cfl:cfl@127.0.0.1:CFL_PG_PORT/cfl), so nothing else
knows which one runs:

- local: the machine's own Postgres binaries (`brew install postgresql@17`, `apt install postgresql`),
  run by `pg_ctl` in <cfl home>/pg, listening on 127.0.0.1 only. No Docker.
- docker: the container in compose.yaml, as before.
- external: CFL_DSN points somewhere else; cfl starts and stops nothing.

`state.postgres` (config.toml) picks one: local, docker, or auto (the default). Auto never moves an
install's state: the first `cfl up` writes its choice to <cfl home>/postgres and every later one reads it.
An install from before this file existed (it has a cfl home already) is docker, where its data is; a new
one is local when the binaries are found, else docker.
"""

import glob
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from cfl import config, paths

PROVIDERS = ("local", "docker", "external")
NEEDED = ("postgres", "pg_ctl", "initdb")
USER = PASSWORD = DATABASE = "cfl"  # the DSN's; the local server only listens on 127.0.0.1
# Where Postgres server binaries live when they aren't on PATH: Homebrew (Apple Silicon, Intel) and Debian.
# libpq's folder has pg_ctl and initdb but no server, so every candidate must hold all three.
SEARCH = (
    "/opt/homebrew/opt/postgresql@*/bin",
    "/opt/homebrew/opt/postgresql/bin",
    "/usr/local/opt/postgresql@*/bin",
    "/usr/local/opt/postgresql/bin",
    "/usr/lib/postgresql/*/bin",
    "/Applications/Postgres.app/Contents/Versions/latest/bin",
)

Run = Callable[..., subprocess.CompletedProcess]


def install_hint() -> str:
    """How to get Postgres server binaries on this machine."""
    return "brew install postgresql@17" if sys.platform == "darwin" else "apt install postgresql"


class Failed(RuntimeError):
    """Postgres didn't start or stop; the message says why and what to do."""


@dataclass(frozen=True)
class Choice:
    provider: str
    why: str
    bin_dir: Path | None = None


def data_root() -> Path:
    return paths.home() / "pg"


def marker() -> Path:
    return paths.home() / "postgres"


def find_binaries() -> Path | None:
    """The newest folder that holds postgres, pg_ctl and initdb: CFL_PG_BIN, then PATH, then SEARCH."""
    if explicit := os.environ.get("CFL_PG_BIN"):
        folder = Path(explicit).expanduser()
        return folder if _complete(folder) else None
    if (on_path := shutil.which("postgres")) and _complete(Path(on_path).parent):
        return Path(on_path).parent
    found = [Path(f) for pattern in SEARCH for f in glob.glob(pattern) if _complete(Path(f))]
    return max(found, key=_version, default=None)


def _complete(folder: Path) -> bool:
    return all(os.access(folder / name, os.X_OK) for name in NEEDED)


def _version(folder: Path) -> tuple[int, ...]:
    digits = "".join(c if c.isdigit() else " " for c in str(folder)).split()
    return tuple(int(d) for d in digits) or (0,)


def choose() -> Choice:
    """Which provider this install uses, and why (for `cfl doctor`). Writes nothing."""
    if os.environ.get("CFL_DSN"):
        return Choice("external", "CFL_DSN is set")
    setting = str(config.get("state.postgres"))
    if setting in ("local", "docker"):
        return Choice(setting, f"state.postgres = {setting!r}", find_binaries() if setting == "local" else None)
    if marker().is_file() and (chosen := marker().read_text().strip()) in ("local", "docker"):
        return Choice(chosen, f"chosen on the first cfl up ({marker()})", find_binaries() if chosen == "local" else None)
    if (paths.home() / "daemon.log").exists() and not data_root().exists():
        return Choice("docker", "an install from before local Postgres: its state is in Docker")
    if bin_dir := find_binaries():
        return Choice("local", f"Postgres binaries found in {bin_dir}", bin_dir)
    return Choice("docker", f"no Postgres binaries found ({install_hint()} to run it without Docker)")


def start(run: Run = subprocess.run) -> Choice:
    """Start the chosen provider's Postgres if it isn't running, and remember the choice. Raises Failed."""
    choice = choose()
    paths.home().mkdir(parents=True, exist_ok=True)
    if choice.provider == "docker":
        try:
            started = run(compose("up", "-d", "--wait"), check=False).returncode == 0
        except FileNotFoundError:
            raise Failed(
                f"cfl needs Postgres: no server binaries were found and Docker isn't installed. {install_hint()}"
                " (or install Docker), then cfl up again"
            ) from None
        if not started:
            raise Failed("Postgres in Docker didn't start (is Docker running? cfl doctor)")
    elif choice.provider == "local":
        _start_local(choice.bin_dir, run)
    if choice.provider != "external" and not marker().exists():
        marker().write_text(choice.provider + "\n")
    return choice


def stop(run: Run = subprocess.run) -> int:
    """Stop the chosen provider's Postgres; the data stays. The exit code of the stop."""
    choice = choose()
    if choice.provider == "docker":
        try:
            return run(compose("down"), check=False).returncode
        except FileNotFoundError:
            return 0  # no Docker: nothing of it to stop
    if choice.provider == "local" and choice.bin_dir and _running(choice.bin_dir, run):
        return run([str(choice.bin_dir / "pg_ctl"), "-D", str(data_root() / "data"), "-m", "fast", "-w", "stop"],
                   capture_output=True, text=True, check=False).returncode
    return 0


def compose(*args: str) -> list[str]:
    return ["docker", "compose", "-f", str(paths.COMPOSE), *args]


def _running(bin_dir: Path, run: Run) -> bool:
    status = run([str(bin_dir / "pg_ctl"), "-D", str(data_root() / "data"), "status"], capture_output=True, text=True, check=False)
    return status.returncode == 0


def _start_local(bin_dir: Path | None, run: Run) -> None:
    if bin_dir is None:
        raise Failed("state.postgres is local but no Postgres binaries were found: brew install postgresql@17 "
                     "(or apt install postgresql), or set CFL_PG_BIN to their folder")
    root, data = data_root(), data_root() / "data"
    if not (data / "PG_VERSION").exists():
        _init(bin_dir, data, run)
    if _running(bin_dir, run):
        return
    port = os.environ.get("CFL_PG_PORT", "7601")
    options = f"-p {port} -c listen_addresses=127.0.0.1 -c unix_socket_directories='{root}'"
    done = run(
        [str(bin_dir / "pg_ctl"), "-D", str(data), "-l", str(root / "postgres.log"), "-w", "-t", "60", "-o", options, "start"],
        capture_output=True, text=True, check=False,
    )
    if done.returncode != 0:
        raise Failed(
            f"Postgres didn't start: {(done.stderr or done.stdout).strip()[-300:]} (log: {root / 'postgres.log'}; "
            f"a data folder made by another major version needs that version's binaries: CFL_PG_BIN)"
        )
    _create_database(port)


def _init(bin_dir: Path, data: Path, run: Run) -> None:
    data.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=data.parent, delete=False) as pwfile:
        pwfile.write(PASSWORD + "\n")
    try:
        done = run(
            [str(bin_dir / "initdb"), "-D", str(data), "-U", USER, f"--pwfile={pwfile.name}", "-E", "UTF8",
             "--locale=C", "--auth-local=scram-sha-256", "--auth-host=scram-sha-256"],
            capture_output=True, text=True, check=False,
        )
    finally:
        Path(pwfile.name).unlink(missing_ok=True)
    if done.returncode != 0:
        shutil.rmtree(data, ignore_errors=True)  # a half-made folder would stop every later start
        raise Failed(f"initdb failed: {(done.stderr or done.stdout).strip()[-300:]}")


def _create_database(port: str) -> None:
    import psycopg

    with psycopg.connect(f"postgresql://{USER}:{PASSWORD}@127.0.0.1:{port}/postgres", autocommit=True) as conn:
        if conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (DATABASE,)).fetchone() is None:
            conn.execute(f'CREATE DATABASE "{DATABASE}"')
