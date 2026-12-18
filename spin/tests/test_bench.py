import json
import os
import shutil
import subprocess
import sys

import click
import pytest
from click.testing import CliRunner

from spin.cmds import bench, meson
from spin.containers import DotDict
from spin.tests.testutil import spin

# A fake `bx` that records the argv, the cwd and the PYTHONPATH it was given.
FAKE_BX = """#!{python}
import json, os, sys
record = os.environ["FAKE_BX_RECORD"]
calls = json.load(open(record)) if os.path.getsize(record) else []
calls.append({{
    "argv": sys.argv[1:],
    "cwd": os.getcwd(),
    "pythonpath": os.environ.get("PYTHONPATH"),
}})
json.dump(calls, open(record, "w"))
"""


def git(*args, where="."):
    return subprocess.run(
        ["git", "-C", str(where), *args], capture_output=True, text=True, check=False
    )


@pytest.fixture
def repo(tmp_path):
    """A git repository with two commits, an annotated tag and a lightweight one."""
    path = tmp_path / "repo"
    path.mkdir()
    git("init", "-q", ".", where=path)
    git("config", "user.email", "spin@example.com", where=path)
    git("config", "user.name", "spin", where=path)
    (path / "f.txt").write_text("a\n")
    git("add", ".", where=path)
    git("commit", "-qm", "one", where=path)
    (path / "f.txt").write_text("a\nb\n")
    git("commit", "-qam", "two", where=path)
    git("tag", "-am", "annotated", "atag", where=path)
    git("tag", "lwtag", where=path)
    return path


@pytest.fixture
def fake_bx(tmp_path, monkeypatch):
    """Put a recording `bx` first on PATH; return the list of calls made."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    record = tmp_path / "calls.json"
    record.write_text("")
    script = bindir / "bx"
    script.write_text(FAKE_BX.format(python=sys.executable))
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_BX_RECORD", str(record))

    def calls():
        return json.loads(record.read_text() or "[]")

    return calls


# --- git helpers -------------------------------------------------------------


def test_commit_to_sha_resolves_names(repo):
    head = git("rev-parse", "HEAD", where=repo).stdout.strip()
    for name in ("HEAD", "main", head):
        assert bench._commit_to_sha(name, where=repo) == head


def test_commit_to_sha_peels_annotated_tag(repo):
    """An annotated tag's own id is the tag object's, not the commit's."""
    head = git("rev-parse", "HEAD", where=repo).stdout.strip()
    assert git("rev-parse", "atag", where=repo).stdout.strip() != head  # the tag object
    assert bench._commit_to_sha("atag", where=repo) == head
    assert bench._commit_to_sha("lwtag", where=repo) == head


@pytest.mark.parametrize("name", ["f.txt", "no-such-ref", "HEAD~99", ""])
def test_commit_to_sha_rejects_non_commits(repo, name):
    """`git rev-parse` without --verify echoes a path back; that is not a commit."""
    with pytest.raises(click.ClickException, match="Could not find SHA"):
        bench._commit_to_sha(name, where=repo)


def test_dirty_working_dir(repo):
    assert bench._dirty_working_dir(where=repo) is False

    (repo / "f.txt").write_text("a\nb\nc\n")
    assert bench._dirty_working_dir(where=repo) is True

    git("add", "f.txt", where=repo)
    assert bench._dirty_working_dir(where=repo) is True, "staged changes count"

    git("reset", "-q", "--hard", where=repo)
    assert bench._dirty_working_dir(where=repo) is False

    (repo / "untracked.txt").write_text("x\n")
    assert bench._dirty_working_dir(where=repo) is False, "untracked files do not"


def test_dirty_working_dir_outside_a_repo(tmp_path):
    with pytest.raises(click.ClickException, match="git checkout"):
        bench._dirty_working_dir(where=tmp_path)


# --- environment and discovery -----------------------------------------------


def test_bx_missing(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name, **kw: None)
    with pytest.raises(click.ClickException, match="pip install benchx"):
        bench._bx()


def test_bx_env_puts_the_build_first(monkeypatch):
    monkeypatch.setenv("PYTHONPATH", "/existing")
    env = bench._bx_env("/build/site-packages")
    assert env["PYTHONPATH"] == f"/build/site-packages{os.pathsep}/existing"


def test_bx_env_without_an_existing_pythonpath(monkeypatch):
    monkeypatch.delenv("PYTHONPATH", raising=False)
    assert bench._bx_env("/build/site-packages")["PYTHONPATH"] == "/build/site-packages"


def test_bx_env_leaves_an_editable_install_alone(monkeypatch):
    """`_get_site_packages` returns "" for an editable install of the same source."""
    monkeypatch.delenv("PYTHONPATH", raising=False)
    assert "PYTHONPATH" not in bench._bx_env("")


# --- the command --------------------------------------------------------------


@pytest.fixture
def measurable(tmp_path, monkeypatch):
    """Config and a site-packages, so `bench` can run without a real build."""
    monkeypatch.setattr(bench, "get_config", lambda: DotDict({}))
    # Per build directory, so a comparison's two sides have different ones.
    monkeypatch.setattr(
        meson, "_get_site_packages", lambda build_dir: f"{build_dir}/site-packages"
    )
    monkeypatch.chdir(tmp_path)
    return tmp_path


def invoke(*args):
    result = CliRunner().invoke(bench.bench, list(args), catch_exceptions=False)
    return result


def test_bench_builds_the_bx_command(measurable, fake_bx):
    result = invoke("--no-build", "-t", "bench_core", "-t", "Random")
    assert result.exit_code == 0, result.output
    assert len(fake_bx()) == 1
    argv = fake_bx()[0]["argv"]
    assert argv[:2] == ["bench", "benchmarks"]
    assert "--adapter" in argv and argv[argv.index("--adapter") + 1] == "asv"
    # Several -t selectors become one regex, as a benchmark name matches any of them.
    assert argv[argv.index("--filter") + 1] == "bench_core|Random"
    assert fake_bx()[0]["pythonpath"].startswith("build/site-packages")


def test_quick_asks_for_one_process_and_one_value(measurable, fake_bx):
    invoke("--no-build", "--quick")
    argv = fake_bx()[0]["argv"]
    assert argv[argv.index("--processes") + 1] == "1"
    assert argv[argv.index("--values") + 1] == "1"


def test_explicit_precision_wins_over_quick(measurable, fake_bx):
    invoke("--no-build", "--quick", "--processes", "8")
    argv = fake_bx()[0]["argv"]
    assert argv[argv.index("--processes") + 1] == "8"


def test_adapter_and_suite_come_from_the_config(measurable, fake_bx, monkeypatch):
    monkeypatch.setattr(
        bench,
        "get_config",
        lambda: DotDict(
            {
                "tool": {
                    "spin": {"bench": {"adapter": "pyperf", "suite": "bench/suite.py"}}
                }
            }
        ),
    )
    invoke("--no-build")
    argv = fake_bx()[0]["argv"]
    assert argv[1] == "bench/suite.py"
    assert argv[argv.index("--adapter") + 1] == "pyperf"


def test_flags_win_over_the_config(measurable, fake_bx, monkeypatch):
    monkeypatch.setattr(
        bench,
        "get_config",
        lambda: DotDict({"tool": {"spin": {"bench": {"adapter": "pyperf"}}}}),
    )
    invoke("--no-build", "--adapter", "asv")
    assert fake_bx()[0]["argv"][fake_bx()[0]["argv"].index("--adapter") + 1] == "asv"


def test_revisions_without_compare_are_refused(measurable, fake_bx):
    result = CliRunner().invoke(bench.bench, ["--no-build", "main", "HEAD"])
    assert result.exit_code != 0
    assert "--compare main HEAD" in result.output
    assert len(fake_bx()) == 0, "nothing ran"


def test_more_than_two_revisions_are_refused(measurable, fake_bx):
    result = CliRunner().invoke(bench.bench, ["--compare", "a", "b", "c"])
    assert result.exit_code != 0
    assert "maximum of two revisions" in result.output


def test_comparing_a_commit_with_itself_is_refused(measurable, fake_bx, monkeypatch):
    monkeypatch.setattr(bench, "_commit_to_sha", lambda c, where=None: "a" * 40)
    result = CliRunner().invoke(bench.bench, ["--compare", "main", "HEAD"])
    assert result.exit_code != 0
    assert "nothing to compare" in result.output


def test_counterbalanced_alternates_which_side_runs_first():
    assert bench._counterbalanced(0, ["base", "contender"]) == ["base", "contender"]
    assert bench._counterbalanced(1, ["base", "contender"]) == ["contender", "base"]
    assert bench._counterbalanced(2, ["base", "contender"]) == ["base", "contender"]


@pytest.fixture
def comparable(measurable, monkeypatch):
    """A comparison whose worktrees and builds are already done."""
    shas = {"main": "a" * 40, "HEAD": "b" * 40}
    trees = {"a" * 40: measurable / "base", "b" * 40: measurable / "contender"}
    for tree in trees.values():
        tree.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(bench, "_commit_to_sha", lambda c, where=None: shas[c])
    monkeypatch.setattr(bench, "_dirty_working_dir", lambda where=None: False)
    monkeypatch.setattr(bench, "_prefix", lambda where=None: "")
    monkeypatch.setattr(bench, "_worktree", lambda sha, root, source=None: trees[sha])
    monkeypatch.setattr(bench, "_build", lambda directory, build_dir: None)
    return trees


def test_compare_measures_every_round_then_compares(comparable, fake_bx):
    """One `bx bench` per round per side, into one run key, then `bx compare`."""
    result = invoke("--compare", "--rounds", "3")
    assert result.exit_code == 0, result.output

    calls = fake_bx()
    runs, comparison = calls[:-1], calls[-1]
    assert len(runs) == 6, "three rounds of two sides"
    assert all(run["argv"][0] == "bench" for run in runs)

    def value(argv, flag):
        return argv[argv.index(flag) + 1]

    keys = {value(run["argv"], "--run-key") for run in runs}
    assert len(keys) == 1, "the calls of a session share one run key"
    key = keys.pop()

    # Slots number the calls in order; rounds pair the sides.
    assert [value(run["argv"], "--slot") for run in runs] == [str(i) for i in range(6)]
    assert [value(run["argv"], "--round") for run in runs] == [
        "0/3",
        "0/3",
        "1/3",
        "1/3",
        "2/3",
        "2/3",
    ]
    # The baseline leads the even rounds and follows in the odd ones.
    assert [run["cwd"] for run in runs] == [
        str(comparable["a" * 40]),
        str(comparable["b" * 40]),
        str(comparable["b" * 40]),
        str(comparable["a" * 40]),
        str(comparable["a" * 40]),
        str(comparable["b" * 40]),
    ]
    # Each call writes its results where no other call's can overwrite them.
    assert len({value(run["argv"], "--out") for run in runs}) == 6

    assert comparison["argv"][0] == "compare"
    assert value(comparison["argv"], "--run-key") == key
    assert value(comparison["argv"], "--baseline") == "a" * 40
    assert value(comparison["argv"], "--profile") == "revisions"


def test_compare_measures_each_side_from_its_own_build(comparable, fake_bx):
    """Each side's benchmarks import that side's build, not one shared one."""
    invoke("--compare", "--rounds", "1")
    runs = fake_bx()[:-1]
    assert len(runs) == 2
    paths = [run["pythonpath"].split(os.pathsep)[0] for run in runs]
    assert paths == [
        f"{comparable['a' * 40] / 'build'}/site-packages",
        f"{comparable['b' * 40] / 'build'}/site-packages",
    ]


def test_compare_warns_about_uncommitted_changes(comparable, fake_bx, monkeypatch):
    """The contender is the commit checked out, so a dirty tree is not what runs."""
    monkeypatch.setattr(bench, "_dirty_working_dir", lambda where=None: True)

    result = invoke("--compare", "--rounds", "1")
    assert result.exit_code == 0, result.output
    assert "uncommitted changes" in result.output


def test_compare_is_quiet_when_the_tree_is_clean(comparable, fake_bx):
    result = invoke("--compare", "--rounds", "1")
    assert result.exit_code == 0, result.output
    assert "uncommitted changes" not in result.output


def test_worktree_is_reused(repo, tmp_path):
    """A second --compare on the same revision does not check it out again."""
    sha = git("rev-parse", "HEAD", where=repo).stdout.strip()
    trees = tmp_path / "worktrees"
    first = bench._worktree(sha, trees, source=repo)
    assert first.is_dir() and (first / "f.txt").is_file()
    assert bench._worktree(sha, trees, source=repo) == first
    git("worktree", "remove", "--force", str(first), where=repo)


def test_worktree_reports_a_bad_revision(repo, tmp_path):
    with pytest.raises(click.ClickException, match="Could not add a worktree"):
        bench._worktree("c" * 40, tmp_path / "worktrees", source=repo)


# --- a project inside a larger repository -------------------------------------


def test_prefix_is_empty_at_the_repository_root(repo, monkeypatch):
    monkeypatch.chdir(repo)
    assert bench._prefix() == ""


def test_prefix_names_a_project_in_a_subdirectory(repo, monkeypatch):
    """spin's own `example_pkg` is a directory of the spin repository."""
    (repo / "pkg").mkdir()
    (repo / "pkg" / "pyproject.toml").write_text("")
    git("add", "-A", where=repo)
    git("commit", "-qm", "a project in a subdirectory", where=repo)
    monkeypatch.chdir(repo / "pkg")
    assert bench._prefix() == "pkg/"


def test_prefix_outside_a_repository(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(click.ClickException, match="git checkout"):
        bench._prefix()


def test_compare_measures_the_project_not_the_repository_root(
    measurable, fake_bx, monkeypatch
):
    """A worktree is of the repository, so the project is `prefix` within it."""
    roots = {"a" * 40: measurable / "wt-base", "b" * 40: measurable / "wt-head"}
    for root in roots.values():
        (root / "pkg").mkdir(parents=True)
    shas = {"main": "a" * 40, "HEAD": "b" * 40}
    monkeypatch.setattr(bench, "_commit_to_sha", lambda c, where=None: shas[c])
    monkeypatch.setattr(bench, "_dirty_working_dir", lambda where=None: False)
    monkeypatch.setattr(bench, "_prefix", lambda where=None: "pkg/")
    monkeypatch.setattr(bench, "_worktree", lambda sha, root, source=None: roots[sha])
    monkeypatch.setattr(bench, "_build", lambda directory, build_dir: None)

    invoke("--compare", "--rounds", "1")
    assert [call["cwd"] for call in fake_bx()[:-1]] == [
        str(roots["a" * 40] / "pkg"),
        str(roots["b" * 40] / "pkg"),
    ]


# --- end to end, against spin's own example package ----------------------------

requires_bx = pytest.mark.skipif(
    shutil.which("bx") is None, reason="Skipped; benchx (`bx`) is not installed"
)


@requires_bx
def test_bench_example_pkg(example_pkg):
    """Does `spin bench` build the package and measure it?"""
    p = spin("bench", "--quick")
    assert b"bench_core.Core.time_echo" in p.stdout
    # A parametrized benchmark is one case per combination, as asv names them.
    assert b"bench_core.Repeated.time_echo_n [n=10]" in p.stdout


@requires_bx
def test_bench_example_pkg_filter(example_pkg):
    p = spin("bench", "--quick", "-t", "Core.time_echo$")
    assert b"bench_core.Core.time_echo" in p.stdout
    assert b"Repeated.time_echo_n" not in p.stdout
