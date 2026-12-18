"""Benchmarks, measured by benchx.

`spin bench` drives `benchx <https://benchx.dev>`_ (the ``bx`` command), which
times benchmarks with `pyperf` and compares revisions with a paired statistic.
Benchmarks written for `asv` are read as they are, so a project keeps the suite
it already has.

There are two paths:

one revision
    build the checkout, then ``bx bench`` the suite against that build.

``--compare``
    check each revision out into its own git worktree, build it there, measure
    both into one run key, and let ``bx compare --run-key`` read them back.

The second path is the one benchx asks for when the subject is a Python
project.  The interpreter that runs a benchmark is the one first on ``PATH``
(``benchx/adapters/asv.py``), and a ``bx compare`` process has a single
environment, so two builds cannot be measured within it -- it would measure one
build twice and say so.  Each side is therefore measured in its own
environment, and the comparison reads the results back out of the store
(``benchx/session.py``).

Configure in ``pyproject.toml``::

    [tool.spin.bench]
    suite = "benchmarks"       # benchmark directory, inside the checkout
    adapter = "asv"            # asv, pyperf, or google-benchmark
    rounds = 6                 # paired rounds per side, for --compare
    results_dir = "build-bench"  # where results and the store go
"""

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import click

from . import meson
from .util import get_config, run

__all__ = ["bench"]

ADAPTERS = ("asv", "pyperf", "google-benchmark")


def _bx() -> str:
    """The `bx` executable, or a message saying how to get one."""
    bx = shutil.which("bx")
    if bx is None:
        raise click.ClickException(
            "`bx` was not found: benchmarking needs benchx.\n"
            "Install it with `pip install benchx`, or "
            "`pip install 'benchx[parquet]'` for the Parquet store."
        )
    return bx


def _config(name, default):
    return get_config().get(f"tool.spin.bench.{name}", default)


def _git(*args, where=None):
    """Run git, returning the completed process; never exits the program."""
    cmd = ["git"]
    if where is not None:
        cmd += ["-C", str(where)]
    return run([*cmd, *args], output=False, echo=False, sys_exit=False)


def _commit_to_sha(commit, where=None) -> str:
    """The commit `commit` names, as a full SHA.

    ``^{commit}`` peels an annotated tag, whose own id is the tag object's, and
    ``--verify`` refuses an argument that merely looks like one (a path in the
    working tree, which `git rev-parse` would otherwise echo back unresolved).
    """
    p = _git("rev-parse", "--verify", f"{commit}^{{commit}}", where=where)
    if p.returncode != 0:
        raise click.ClickException(f"Could not find SHA matching commit `{commit}`")
    return p.stdout.decode("ascii").strip()


def _dirty_working_dir(where=None) -> bool:
    """Whether tracked files differ from HEAD.

    `git status` compares the contents of a file whose timestamp changed, so it
    does not report it as modified the way `git diff-files` would.  Untracked
    files are left out: they are not what a comparison would miss.
    """
    p = _git("status", "--porcelain", "--untracked-files=no", where=where)
    if p.returncode != 0:
        raise click.ClickException(
            "Could not check for uncommitted changes; is this a git checkout?"
        )
    return bool(p.stdout.strip())


def _run_in(directory, cmd, what=None):
    """Run `cmd` in `directory` without changing this process's directory.

    `spin.util.run` changes directory and does not change back, which would
    leave the rest of the command looking at the wrong tree.
    """
    click.secho(f"$ (cd {directory} && {' '.join(cmd)})", bold=True, fg="bright_blue")
    p = subprocess.run(cmd, cwd=str(directory))
    if p.returncode != 0:
        raise click.ClickException(
            f"{what or ' '.join(cmd[:2])} failed in {directory} "
            f"(exit status {p.returncode})"
        )
    return p


def _prefix(where=None):
    """Where the project sits inside its repository, "" when it is the root.

    A project need not be the whole repository -- spin's own `example_pkg` is a
    directory of the spin repository -- and a worktree is of the repository, so
    the project is that same directory of the worktree.
    """
    p = _git("rev-parse", "--show-prefix", where=where)
    if p.returncode != 0:
        raise click.ClickException(
            "Could not find the project within its repository; is this a git checkout?"
        )
    return p.stdout.decode("utf-8").strip()


def _worktree(sha, root, source=None):
    """A checkout of `sha` under `root`, reused when it is already there.

    A worktree, so the checkout in hand is left alone: `--compare` must not
    move the branch the caller is working on.  The repository's root is
    returned, not the project's: see `_prefix`.
    """
    tree = Path(root).resolve() / sha[:12]
    if (tree / ".git").exists():
        click.secho(f"Reusing worktree {tree}", fg="bright_green")
    else:
        tree.parent.mkdir(parents=True, exist_ok=True)
        p = _git("worktree", "add", "--detach", str(tree), sha, where=source)
        if p.returncode != 0:
            raise click.ClickException(
                f"Could not add a worktree for {sha[:12]} at {tree}:\n"
                f"{p.stdout.decode('utf-8', errors='replace').strip()}"
            )
    # A submodule the build needs (a vendored meson, say) is not checked out with
    # the worktree.
    if (tree / ".gitmodules").is_file():
        _run_in(
            tree,
            ["git", "submodule", "update", "--init", "--recursive"],
            what="git submodule update",
        )
    return tree


def _build(directory, build_dir):
    """Build the project in `directory` with this same spin."""
    _run_in(
        directory,
        [sys.executable, "-m", "spin", "build", "-C", build_dir],
        what="spin build",
    )


def _site_packages(build_dir):
    """The site-packages of a build, which the benchmarks must import from."""
    try:
        return meson._get_site_packages(str(build_dir))
    except FileNotFoundError as e:
        raise click.ClickException(
            f"Could not find the built project under `{build_dir}-install`: {e}"
        ) from None


def _bx_env(site_packages):
    """This environment, with `site_packages` first on PYTHONPATH.

    benchx runs each benchmark in the `python` first on PATH, from a scratch
    directory outside the tree, so what that interpreter imports is what
    PYTHONPATH puts first.
    """
    env = dict(os.environ)
    if site_packages:
        existing = env.get("PYTHONPATH")
        env["PYTHONPATH"] = (
            f"{site_packages}{os.pathsep}{existing}" if existing else str(site_packages)
        )
    return env


def _run_key(what=None):
    """A name for this run, unique enough that two runs do not land on one key.

    The store refuses a second payload under a key it already holds, and the
    results of a run go in a directory of their own, so each run needs its own.
    """
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    return f"spin-bench-{what}-{stamp}" if what else f"spin-bench-{stamp}"


def _counterbalanced(round_, sides):
    """The sides in the order they run in `round_`, counted from 0.

    The baseline runs first in even rounds and second in odd ones, so a drift
    that favours whichever side runs first pushes half the rounds each way: it
    widens the noise instead of biasing the effect.  This is what benchx's own
    session loop does, and `--compare` is that loop.
    """
    return list(sides) if round_ % 2 == 0 else list(sides)[::-1]


def _measure(
    tree,
    *,
    suite,
    adapter,
    env,
    out,
    run_key,
    filters,
    precision,
    project,
    verbose,
    round_=None,
    rounds=None,
    slot=None,
):
    """One `bx bench` run.

    In a comparison this is one round of one side: the calls of a session share
    `--run-key`, and `--round`/`--slot` say which round each is and where it
    falls in the alternation, which is how `bx compare --run-key` pairs the
    sides afterwards.  Without them the store refuses the second call's results
    as an `idempotency-conflict`: two payloads under one key.
    """
    cmd = [_bx(), "bench", str(suite), "--adapter", adapter]
    if project:
        cmd += ["--project", project]
    if run_key:
        cmd += ["--run-key", run_key]
    if slot is not None:
        cmd += ["--slot", str(slot)]
    if round_ is not None:
        cmd += ["--round", f"{round_}/{rounds}" if rounds else str(round_)]
    if filters:
        cmd += ["--filter", "|".join(filters)]
    for flag, value in precision.items():
        if value is not None:
            cmd += [f"--{flag}", str(value)]
    cmd += ["--out", str(Path(out).resolve())]
    if verbose:
        cmd += ["-v"]
    click.secho(f"$ (cd {tree} && {' '.join(cmd)})", bold=True, fg="bright_blue")
    p = subprocess.run(cmd, cwd=str(tree), env=env)
    if p.returncode != 0:
        raise click.ClickException(f"`bx bench` failed (exit status {p.returncode})")


@click.command()
@click.option(
    "-t",
    "--filter",
    "filters",
    multiple=True,
    metavar="REGEX",
    help="Select benchmarks whose name this matches; repeat to select several.",
)
@click.option(
    "--compare",
    is_flag=True,
    default=False,
    help="Compare two revisions instead of measuring the checkout.",
)
@click.option(
    "--rounds",
    metavar="N",
    type=int,
    default=None,
    help="Paired rounds per side, with --compare (default: tool.spin.bench.rounds, else 6).",
)
@click.option(
    "--adapter",
    type=click.Choice(ADAPTERS),
    default=None,
    help="The benchmark language to read (default: tool.spin.bench.adapter, else asv).",
)
@click.option(
    "--suite",
    metavar="PATH",
    default=None,
    help="The benchmark directory inside the checkout (default: tool.spin.bench.suite).",
)
@click.option(
    "--processes",
    metavar="N",
    type=int,
    default=None,
    help="Benchmark processes per case.",
)
@click.option(
    "--values", metavar="N", type=int, default=None, help="Measured values per process."
)
@click.option(
    "--min-time",
    metavar="S",
    type=float,
    default=None,
    help="Least time one measured value takes.",
)
@click.option(
    "--quick",
    is_flag=True,
    default=False,
    help="One process and one value per case: a smoke test, not a measurement.",
)
@click.option(
    "--all",
    "show_all",
    is_flag=True,
    default=False,
    help="With --compare, show every benchmark, not only the changed ones.",
)
@click.option(
    "--worktree-dir",
    metavar="DIR",
    default=None,
    help="Where --compare puts each revision's worktree and build "
    "(default: alongside the checkout, in `<build-dir>-bench/worktrees`).",
)
@click.option(
    "--run-key",
    metavar="KEY",
    default=None,
    help="Name this run in the store (default: one made from the revisions and the time).",
)
@click.option(
    "-v", "--verbose", is_flag=True, default=False, help="Ask bx to say more."
)
@meson.build_option
@meson.build_dir_option
@click.argument("commits", nargs=-1, metavar="[BASELINE [CONTENDER]]")
@click.pass_context
def bench(
    ctx,
    *,
    filters,
    compare,
    rounds,
    adapter,
    suite,
    processes,
    values,
    min_time,
    quick,
    show_all,
    worktree_dir,
    run_key,
    verbose,
    build,
    build_dir,
    commits,
):
    """🏋 Run benchmarks with benchx.

    \b
    Measure the checkout:

    \b
      spin bench
      spin bench -t bench_linalg
      spin bench -t Random -t Shuffle

    \b
    Compare two revisions.  `main` against `HEAD` by default; each side is
    checked out into its own worktree and built there, so the checkout in hand
    is left alone:

    \b
      spin bench --compare
      spin bench --compare main
      spin bench --compare v2.4.0 v2.4.3
      spin bench --compare -t bench_linalg

    Needs benchx: `pip install benchx`.
    """
    adapter = adapter or _config("adapter", "asv")
    suite = suite or _config("suite", "benchmarks")
    rounds = rounds if rounds is not None else int(_config("rounds", 6))
    results_dir = Path(_config("results_dir", f"{build_dir}-bench")).resolve()
    project = get_config().get("tool.spin.package", None) or get_config().get(
        "project.name", None
    )
    precision = {"processes": processes, "values": values, "min-time": min_time}
    if quick:
        precision["processes"] = precision["processes"] or 1
        precision["values"] = precision["values"] or 1

    if commits and not compare:
        raise click.ClickException(
            "revisions are compared with --compare; "
            f"did you mean `spin bench --compare {' '.join(commits)}`?"
        )

    results_dir.mkdir(parents=True, exist_ok=True)
    # The store belongs with the results, not in the checkout being measured.
    os.environ.setdefault("BENCHX_HOME", str(results_dir))

    if not compare:
        if build:
            click.secho(
                "Invoking `build` prior to running benchmarks:",
                bold=True,
                fg="bright_green",
            )
            ctx.invoke(
                meson._get_configured_command("build") or meson.build,
                build_dir=build_dir,
            )
        run_key = run_key or _run_key()
        _measure(
            Path.cwd(),
            suite=suite,
            adapter=adapter,
            env=_bx_env(_site_packages(build_dir)),
            out=results_dir / run_key,
            run_key=run_key,
            filters=filters,
            precision=precision,
            project=project,
            verbose=verbose,
        )
        return

    # --- comparison -------------------------------------------------------
    if len(commits) > 2:
        raise click.ClickException("Need a maximum of two revisions to compare")
    names = {0: ("main", "HEAD"), 1: (commits[0] if commits else "", "HEAD")}.get(
        len(commits), tuple(commits)
    )
    baseline_sha, contender_sha = (_commit_to_sha(name) for name in names)

    if baseline_sha == contender_sha:
        raise click.ClickException(
            f"{names[0]} and {names[1]} are the same commit "
            f"({baseline_sha[:12]}): there is nothing to compare"
        )
    # Uncommitted changes differ from what is measured only when the contender is
    # the commit checked out, however it was named.
    if contender_sha == _commit_to_sha("HEAD") and _dirty_working_dir():
        click.secho(
            "WARNING: you have uncommitted changes --- these will NOT be benchmarked!",
            fg="red",
        )

    run_key = run_key or _run_key(f"{baseline_sha[:10]}-{contender_sha[:10]}")
    worktrees = (
        Path(worktree_dir).resolve() if worktree_dir else results_dir / "worktrees"
    )
    source = Path.cwd()
    prefix = _prefix()

    click.secho(
        f"Comparing {names[0]} ({baseline_sha[:12]}) with "
        f"{names[1]} ({contender_sha[:12]}), {rounds} round(s) each",
        bold=True,
        fg="bright_green",
    )
    # Both sides are prepared before anything is measured, so a build that fails
    # does so before the measurements start rather than halfway through them.
    sides = []
    for side, name, sha in (
        ("baseline", names[0], baseline_sha),
        ("contender", names[1], contender_sha),
    ):
        click.secho(
            f"\n--- {side}: {name} ({sha[:12]}) ---", bold=True, fg="bright_green"
        )
        # The worktree is of the repository; the project is `prefix` within it.
        tree = _worktree(sha, worktrees, source=source) / prefix
        if build:
            _build(tree, build_dir)
        sides.append(
            {
                "side": side,
                "name": name,
                "sha": sha,
                "tree": tree,
                "env": _bx_env(_site_packages(tree / build_dir)),
            }
        )

    slot = 0
    for round_ in range(rounds):
        for side in _counterbalanced(round_, sides):
            click.secho(
                f"\n--- round {round_ + 1}/{rounds}, {side['side']}: "
                f"{side['name']} ({side['sha'][:12]}) ---",
                bold=True,
                fg="bright_green",
            )
            _measure(
                side["tree"],
                suite=suite,
                adapter=adapter,
                env=side["env"],
                out=results_dir / run_key / f"slot-{slot:04d}",
                run_key=run_key,
                filters=filters,
                precision=precision,
                project=project,
                verbose=verbose,
                round_=round_,
                rounds=rounds,
                slot=slot,
            )
            slot += 1

    click.secho("\n--- comparison ---", bold=True, fg="bright_green")
    cmd = [
        _bx(),
        "compare",
        "--run-key",
        run_key,
        "--profile",
        "revisions",
        "--baseline",
        baseline_sha,
        "--tables",
    ]
    if show_all:
        cmd += ["--all"]
    if verbose:
        cmd += ["-v"]
    run(cmd, sys_exit=False)
