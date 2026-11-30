"""The developer's overrides, on and off: their own FACTORY.md for a repo, local mode only.

Layout:
- `<overrides.dir>/<name>/` (default ~/.code-factory/overrides), or the folder `overrides.repos.<name>` in
  config.toml, which wins over the root; <name> is the repo's folder name;
- the folder is on while it has that name, and off as `<folder>.off` beside it (the old cfl-override
  script's suffix);
- it holds FACTORY.md (required, format docs/factory-md.md) and CLAUDE.md (optional);
- the cloud factory never reads it.

On and off only rename the folder, in place. Nothing is deleted or created, and config.toml is never written.
"""

from pathlib import Path

from cfl import factory_md

OFF = ".off"


class Refused(RuntimeError):
    """The override can't be turned on or off; the message says why."""


def name_of(text: str) -> str:
    """The repo folder name from `owner/x`, `x` or a checkout's path."""
    name = Path(text.rstrip("/")).expanduser().name
    if not name or name.startswith(".") or name.endswith(OFF):
        raise Refused(f"{text!r} isn't a repo name: expected owner/name, name, or a checkout's path")
    return name


def status() -> tuple[Path, list[dict]]:
    """(the overrides root, one row per override, sorted by name): name, source ('config' or 'dir'), path,
    on, guide (a CLAUDE.md beside it) and error (None, or why it isn't usable)."""
    root, repos = factory_md.override_settings()
    rows = [_row(name, "config", folder) for name, folder in repos.items()]
    if root.is_dir():
        for child in sorted(p for p in root.iterdir() if p.is_dir()):
            name = child.name.removesuffix(OFF)
            row = _row(name, "dir", child.with_name(name))
            if name in repos:
                row = {**row, "on": False, "error": f"not read: overrides.repos.{name} is set"}
            rows.append(row)
    return root, sorted(rows, key=lambda row: (row["name"], row["source"]))


def turn_on(name: str) -> str:
    folder = factory_md.override_folder(name)
    off = factory_md.off_path(folder)
    if (folder / "FACTORY.md").is_file():
        _parse(folder / "FACTORY.md")
        return f"already on ({folder})"
    if folder.exists():
        raise Refused(f"{folder} has no FACTORY.md: write {folder}/FACTORY.md (format: docs/factory-md.md)")
    if not (off / "FACTORY.md").is_file():
        raise Refused(
            f"no override for {name}: write {folder}/FACTORY.md (format: docs/factory-md.md),"
            " and optionally a CLAUDE.md beside it"
        )
    _parse(off / "FACTORY.md")
    off.rename(folder)
    return f"on ({folder}): it wins over the repo's docs/code-factory/ from the next step that reads it"


def turn_off(name: str) -> str:
    folder = factory_md.override_folder(name)
    off = factory_md.off_path(folder)
    if folder.exists() and off.exists():
        raise Refused(f"both {folder} and {off} exist: remove one")
    if folder.exists():
        folder.rename(off)
        return f"off (kept at {off})"
    if off.exists():
        return f"already off ({off})"
    raise Refused(f"no override for {name} at {folder}")


def _row(name: str, source: str, folder: Path) -> dict:
    """A folder as a row: where it is (on, else its .off form when that is what exists) and whether it works."""
    off = factory_md.off_path(folder)
    path = folder if folder.exists() or not off.exists() else off
    on = (folder / "FACTORY.md").is_file()
    error = None
    if on:
        try:
            factory_md.parse((folder / "FACTORY.md").read_text())
        except factory_md.Invalid as invalid:
            error = str(invalid)
    elif path.exists() and not (path / "FACTORY.md").is_file():
        error = "no FACTORY.md"
    elif not path.exists():
        error = "no folder"
    guide = (path / "CLAUDE.md").is_file()
    return {"name": name, "source": source, "path": path, "on": on, "guide": guide, "error": error}


def _parse(path: Path) -> None:
    try:
        factory_md.parse(path.read_text())
    except factory_md.Invalid as invalid:
        raise Refused(f"{path}: {invalid}") from None
