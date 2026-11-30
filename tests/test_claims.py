"""claims: which files a task's approved plan holds, and whether two tasks in one repo overlap. Pure."""

from cfl import claims


def unit(repo, *paths):
    return {"repo": repo, "files": [{"path": p, "change": "x"} for p in paths]}


def test_files_in_different_places_do_not_overlap():
    assert claims.overlap(["src/a.py"], ["src/b.py", "docs/x.md"]) == []
    assert claims.blockers("t-1", ["src/a.py"], {"t-2": ["src/b.py"]}) == []


def test_the_same_file_or_a_folder_and_a_file_in_it_overlap():
    assert claims.overlap(["src/a.py", "b.py"], ["src/a.py"]) == ["src/a.py"]
    assert claims.overlap(["src/a.py"], ["src/"]) == ["src/a.py"]
    assert claims.overlap(["src"], ["src/a.py"]) == ["src"]
    assert claims.overlap(["src/*.py"], ["src/a.py"]) == ["src/*.py"]
    assert claims.overlap(["src/a.py"], ["src/*.py"]) == ["src/a.py"]
    assert claims.overlap(["srcs/a.py"], ["src"]) == [], "a folder prefix ends at a slash"
    assert claims.blockers("t-1", ["a.py"], {"t-1": ["a.py"], "t-2": ["a.py", "z.py"], "t-3": ["q.py"]}) == [
        ("t-2", ["a.py"])
    ]


def test_no_claims_means_the_whole_repo():
    assert claims.overlap(None, ["a.py"]) == ["the whole repo"]
    assert claims.overlap(["a.py"], None) == ["the whole repo"]
    assert claims.blockers("t-1", ["a.py"], {"t-2": None}) == [("t-2", ["the whole repo"])]
    assert claims.blockers("t-1", None, {"t-2": ["a.py"]}) == [("t-2", ["the whole repo"])]


def test_shared_docs_and_factory_md_shared_paths_are_not_claimed():
    units = [
        unit(
            "acme/api",
            "b.py",
            "./a.py",
            "README.md",
            "docs/TODO.md",
            "gen/x.py",
            "docs/CHANGELOG.md",
            "a.py",
        ),
        unit("acme/web", "README.md"),
    ]
    got = claims.for_units(units, {"acme/api": ["gen/**", "docs/CHANGELOG.md"]})
    assert got == {"acme/api": ["a.py", "b.py"], "acme/web": []}


def test_a_path_written_with_the_repo_folder_is_normalized():
    assert claims.normalize("./a.py") == "a.py" and claims.normalize("/a.py") == "a.py"
    assert claims.normalize("api/a.py", "api", lambda p: False) == "a.py"
    assert claims.normalize("api/a.py", "api", lambda p: True) == "api/a.py", "a real api/ folder inside"
    assert claims.normalize("api/a.py") == "api/a.py", "no folder given: nothing to strip"
    assert claims.normalize("api/a.py", "api") == "a.py", "no way to look: the folder is the plan's cwd"
    assert claims.normalize("src/a.py", "api", lambda p: False) == "src/a.py"


def test_the_reason_names_the_holder_and_its_files():
    assert (
        claims.reason("acme/x", [("t-abc", ["a.py", "b.py"])])
        == "waits in acme/x for t-abc (holds a.py, b.py)"
    )
    many = [f"f{i}.py" for i in range(7)]
    assert claims.reason("acme/x", [("t-abc", many), ("t-def", ["z.py"])]) == (
        "waits in acme/x for t-abc (holds f0.py, f1.py, f2.py, f3.py, f4.py, +2 more), t-def (holds z.py)"
    )
