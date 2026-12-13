#!/usr/bin/env python3
"""Run every linter and write the failures to a single parseable artifact.

The contract this implements (see CLAUDE.md, "Failure artifacts"): an agent fixing
lint reads `logs/lint-errors.log`, never the terminal. So this script keeps the
terminal to a status line plus the artifact path, and puts everything actionable in
the file — on failure *and* on success, where it writes an empty artifact so a stale
run can't mislead the next agent.

Auto-fix runs before the reporting pass, so only genuinely unfixable errors are
reported and the agent never burns a cycle on something `ruff --fix` already solved.

Usage:
    python scripts/lint-all.py            # whole repo
    python scripts/lint-all.py --changed  # working-tree diff vs HEAD, plus untracked
    python scripts/lint-all.py --paths FILE [FILE ...]  # an explicit branch diff

A narrowed run (`--changed`, `--paths`) also runs the commit stage's `detect-secrets`
hook over every file it names, Python or not, unless `--no-secrets` is given.
"""

from __future__ import annotations

import argparse
import importlib.util
import re
import subprocess
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
ARTIFACT = REPO_ROOT / "logs" / "lint-errors.log"

# ruff runs over the whole repo; mypy does not. `scripts/hooks/` and
# `sync-devkit.py` are the *vendored* harness — byte-identical upstream code that
# `sync-devkit.py --check` forbids this repo from editing, so reporting type errors
# in it would hand the agent findings it is not allowed to fix. Narrowing the scope
# here is belt to `[tool.mypy] exclude`'s braces in pyproject.toml: the config covers
# directory recursion, this covers an explicit `mypy .`.
MYPY_SCOPE = ["sports_betting/", "tests/"]

# Every Python path in `sync-devkit.py`'s MANIFEST, kept out of the passes that
# *rewrite* files. Reporting on upstream code is merely unhelpful; reformatting it is
# a change `sync-devkit.py --check` fails the build for, and the agent cannot fix
# that by editing source either. The trigger is real: the harness is lint-clean only
# because `scripts/**` ignores E501, and `ruff format` does not read per-file-ignores
# — so it reflowed a long line in `harness_config.py` and the next step saw drift.
# Broader than MYPY_SCOPE's inverse: `task_branch.py` is vendored too.
NO_FIX_SCOPE = ["scripts/hooks", "scripts/sync-devkit.py", "scripts/task_branch.py"]

# dotenv-linter v4 takes a subcommand; a bare file list is rejected as an
# unrecognised one, which reaches the artifact as a usage error no source edit can
# fix. `--plain` keeps ANSI colour codes out of a file something else has to parse,
# and `--skip-updates` stops the linter making a network call on every run.
#
# UnorderedKey is ignored deliberately, and narrowly — it is the one check here with
# no correctness content. It wants every key alphabetised within its blank-line
# group, which in `.env.example` means DATABASE_URL resequenced after the POSTGRES_*
# components it is built from, ARCHIVE_ROOT after the S3 overrides that only apply
# when it is *not* used, and the host ports shuffled out of service order. That
# grouping is the file's entire documentation value. Per the lint policy in
# `.claude/rules/engineering.md`: a rule that fires on what a formatter would decide
# is misconfigured, so turn it off rather than train everyone to read past it.
# The `actionlint` hook `.pre-commit-config.yaml` pins, over the files that follow.
ACTIONLINT_CMD = [sys.executable, "-m", "pre_commit", "run", "actionlint", "--files"]
DOTENV_CMD = [
    "dotenv-linter",
    "check",
    "--plain",
    "--skip-updates",
    "--ignore-checks",
    "UnorderedKey",
]


def changed_paths() -> list[str]:
    """Every tracked-but-modified plus untracked path, relative to the repo root."""
    tracked = _git("diff", "--name-only", "HEAD")
    untracked = _git("ls-files", "--others", "--exclude-standard")
    return sorted({n for n in (tracked + untracked) if (REPO_ROOT / n).exists()})


def changed_python_files(limit_to: list[str] | None = None) -> list[str]:
    """Existing .py files from the working-tree diff or an explicit path list."""
    candidates = changed_paths() if limit_to is None else limit_to
    return [n for n in candidates if n.endswith(".py") and (REPO_ROOT / n).is_file()]


def workflow_files(limit_to: list[str] | None = None) -> list[str]:
    """`.github/workflows/*.yml`, optionally narrowed to a changed-file list.

    Explicit paths rather than a bare `actionlint`, which discovers workflows itself:
    discovery only finds them when the cwd is the repo root, and reports success
    having checked nothing anywhere else. Returning [] when there are none is what
    keeps the pass from turning "no workflows" into a usage error in the artifact.
    """
    found = sorted(
        p.relative_to(REPO_ROOT).as_posix()
        for p in (REPO_ROOT / ".github" / "workflows").glob("*.yml")
    )
    return found if limit_to is None else [p for p in found if p in set(limit_to)]


def env_files(limit_to: list[str] | None = None) -> list[str]:
    """Root-level `.env*` files, optionally narrowed to a changed-file list.

    `.env` itself is gitignored and machine-local, so in practice this is
    `.env.example` — the file every new clone copies, and therefore the one whose
    typos cost the most. Read from the filesystem rather than hardcoded, so the pass
    is simply inert in a project that has neither.
    """
    found = sorted(p.name for p in REPO_ROOT.glob(".env*") if p.is_file())
    return found if limit_to is None else [p for p in found if p in set(limit_to)]


# The commit-stage hook a narrowed run also runs, through pre-commit so its `exclude` and
# the `# pragma: allowlist secret` convention are the commit's own. Without it every check
# a session runs before `/ship` passed a hard-coded key that the commit then refused, a
# whole dispatch later. `pre-commit run --all-files` does not stand in for this: it reads
# only what git tracks, and the file that refuses is usually new. Not named `SECRETS_*`:
# the scanner reads any assignment to a name holding that word as a keyword secret.
SCAN_HOOK_ID = "detect-secrets"
PRECOMMIT_CONFIG = ".pre-commit-config.yaml"


def secrets_targets(selected: list[str], skip: bool) -> list[str]:
    """The files the secrets pass scans: every selected one, of any type, or none.

    None when `skip` (`--no-secrets`) or when this repo's pre-commit config does not
    declare the hook: a repo without it has no secrets pass to mirror, and pre-commit
    would fail the run naming a missing hook id. Narrowed runs only: a whole-repo run is
    CI's, where pre-commit runs every hook.
    """
    config = REPO_ROOT / PRECOMMIT_CONFIG
    if skip or not selected or not config.is_file():
        return []
    declared = re.search(rf"id:\s*{SCAN_HOOK_ID}\s*$", config.read_text(encoding="utf-8"), re.M)
    return selected if declared else []


def secrets_section(paths: list[str]) -> str:
    """The detect-secrets section for `paths`, run as the commit hook would run it."""
    if not paths:
        return ""
    cmd = [sys.executable, "-m", "pre_commit", "run", SCAN_HOOK_ID, "--files", *paths]
    hint = "remove the secret, or mark a false positive `# pragma: allowlist secret`"
    return run_tool(SCAN_HOOK_ID, cmd, hint)


def _git(*args: str) -> list[str]:
    result = subprocess.run(["git", "-C", str(REPO_ROOT), *args], capture_output=True, text=True)
    return result.stdout.splitlines() if result.returncode == 0 else []


def _missing_module(cmd: list[str]) -> bool:
    """True when `cmd` is a `-m` invocation of a module this interpreter lacks.

    The linters run as `[sys.executable, "-m", tool, ...]`, so the executable always
    exists and `subprocess.run` never raises FileNotFoundError — the interpreter
    itself exits 1 with "No module named mypy" on stderr. Without this probe that
    text lands in the artifact as an unfixable finding, which is the exact outcome
    run_tool's contract exists to prevent. Probing beats matching the message: the
    subprocess runs under sys.executable, so find_spec here answers for the very
    interpreter that would run it.
    """
    if len(cmd) < 3 or cmd[0] != sys.executable or cmd[1] != "-m":
        return False
    try:
        return importlib.util.find_spec(cmd[2]) is None
    except (ImportError, ValueError):
        return True


# Seconds to wait before each retry of a pre-commit run that could not fetch a hook repo.
# `pre-commit run <hook>` initialises *every* repo in the config, so one GitHub 403 or
# DNS blip on any of them (Nightly run 49154646921: devkit, a public repo, answered 403)
# failed `actionlint` with an artifact no source edit could fix (issue #159).
FETCH_RETRY_DELAYS = (15, 60)

# pre-commit's own crash while cloning or fetching a hook repo: never a hook's finding.
_FETCH_FAILURE = re.compile(
    r"An unexpected error has occurred: CalledProcessError: command: "
    r"\('[^']*git(?:\.exe)?', '(?:fetch|clone)'"
)


def hook_repo_fetch_failed(output: str) -> bool:
    """True when pre-commit failed fetching a hook repo, before any hook ran."""
    return bool(_FETCH_FAILURE.search(output))


def run_tool(name: str, cmd: list[str], fix_hint: str) -> str:
    """Run one linter; return its artifact section, or "" when it passed or was absent.

    A missing tool is NOT a failure. Writing "command not found" into the artifact
    would hand the agent something it cannot fix in the source tree, so it degrades
    to a terminal note instead. A pre-commit run that could not fetch a hook repo is
    retried after each of FETCH_RETRY_DELAYS, and reported only if it never gets past it.
    """
    if _missing_module(cmd):
        print(f"  {name}: not installed — skipped")
        return ""
    try:
        result = subprocess.run(cmd, cwd=REPO_ROOT, capture_output=True, text=True)
        for delay in FETCH_RETRY_DELAYS:
            if result.returncode == 0 or not hook_repo_fetch_failed(result.stdout + result.stderr):
                break
            print(f"  {name}: could not fetch a hook repo; retrying in {delay}s")
            time.sleep(delay)
            result = subprocess.run(cmd, cwd=REPO_ROOT, capture_output=True, text=True)
    except FileNotFoundError:
        print(f"  {name}: not installed — skipped")
        return ""
    if result.returncode == 0:
        print(f"  {name}: ok")
        return ""
    body = (result.stdout + result.stderr).strip()
    print(f"  {name}: FAILED")
    return f"# {name}\n# fix: {fix_hint}\n{body}\n\n"


def python_sections(scope: list[str], targets: list[str]) -> str:
    """Auto-fix `scope`, then report what ruff and mypy still find there.

    Both ruff passes mutate the same files, so they must stay sequential relative to
    each other, and both skip the vendored harness — see NO_FIX_SCOPE.
    """
    no_fix = [arg for path in NO_FIX_SCOPE for arg in ("--exclude", path)]
    subprocess.run(
        [sys.executable, "-m", "ruff", "check", *scope, "--fix", "--unsafe-fixes", *no_fix],
        cwd=REPO_ROOT,
        capture_output=True,
    )
    subprocess.run(
        [sys.executable, "-m", "ruff", "format", *scope, *no_fix],
        cwd=REPO_ROOT,
        capture_output=True,
    )
    sections = run_tool(
        "ruff",
        [sys.executable, "-m", "ruff", "check", *scope, "--output-format=full"],
        "ruff check . --fix --unsafe-fixes",
    )
    typed = mypy_targets(targets)
    if targets and not typed:
        return sections
    return sections + run_tool(
        "mypy",
        [sys.executable, "-m", "mypy", *(typed or MYPY_SCOPE), "--show-error-codes"],
        f"mypy {' '.join(MYPY_SCOPE)} --show-error-codes",
    )


def mypy_targets(targets: list[str]) -> list[str]:
    """The narrowed files that sit inside MYPY_SCOPE.

    `[tool.mypy] exclude` only governs directory recursion: a file named on the command
    line is checked whatever it says. So a `--changed` run over a devkit adoption handed
    mypy the vendored `scripts/hooks/tests/*.py`, whose `from conftest import ...` then
    resolved to `tests/conftest.py` and failed on names it was never meant to find.
    """
    return [t for t in targets if t.replace("\\", "/").startswith(tuple(MYPY_SCOPE))]


def rerun_in_tree_venv(module: str, argv: list[str] | None) -> int | None:
    """This run's exit code under the tree's `.venv`, or None to carry on here.

    Without it, the system interpreter lints *clean*: every linter is `-m` under an
    interpreter that lacks it, so `_missing_module` skips them all and the run still
    prints "lint-all: clean". The vendored `scripts/hooks/toolchain.py` runs this script
    again inside the tree's `.venv`; where this interpreter already has `module`, or
    the vendored copy predates that, nothing changes.
    """
    hooks = REPO_ROOT / "scripts" / "hooks"
    if not (hooks / "toolchain.py").is_file():
        return None
    sys.path.insert(0, str(hooks))
    try:
        # By name rather than an import statement: `scripts/hooks` is vendored and kept
        # off mypy's path, so a static import is one it cannot resolve.
        toolchain = importlib.import_module("toolchain")
        rerun = toolchain.rerun_in_venv
    except (ImportError, AttributeError):
        return None
    return rerun(
        REPO_ROOT, module, Path(__file__).resolve(), sys.argv[1:] if argv is None else argv
    )


def selection(args: argparse.Namespace) -> list[str] | None:
    """The files a narrowed run lints -- `--paths`, else the working-tree diff for
    `--changed` -- or None for the whole repo."""
    if args.paths is not None:
        return list(args.paths)
    return changed_paths() if args.changed else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    scope_group = parser.add_mutually_exclusive_group()
    scope_group.add_argument(
        "--changed", action="store_true", help="lint only the working-tree diff"
    )
    scope_group.add_argument(
        "--paths",
        nargs="+",
        metavar="FILE",
        help="lint these explicit paths (used for a committed branch diff)",
    )
    # The Stop hook (`scripts/hooks/stop.py`) passes `--no-secrets` unconditionally,
    # because a per-turn run must not spend seconds on the secrets pass. stop.py is
    # vendored byte-identical and cannot introspect this file, so parsing the flag is part
    # of the contract between the two. Omitting it is not a silent no-op: argparse rejects
    # the unknown flag and exits 2, which the Stop hook reports as a lint failure on
    # *every* stop, with a usage message instead of a finding and nothing in the source
    # tree that can fix it.
    parser.add_argument(
        "--no-secrets",
        action="store_true",
        help="skip the detect-secrets pass a --changed or --paths run makes",
    )
    args = parser.parse_args(argv)
    # After parsing, so `/ship`'s `--help` probe answers without installing anything.
    rerun = rerun_in_tree_venv("ruff", argv)
    if rerun is not None:
        return rerun

    selected = selection(args)
    targets = changed_python_files(selected) if selected is not None else []
    workflows = workflow_files(selected)
    envs = env_files(selected)
    narrowed = selected is not None
    secrets = secrets_targets(selected or [], args.no_secrets)
    if narrowed and not any((targets, workflows, envs, secrets)):
        print("lint-all: no changed files this run lints; nothing to do.")
        _write_artifact("")
        return 0
    scope = targets or ["."]

    print(f"lint-all: {'selected files' if narrowed else 'whole repo'}")

    sections = ""
    # A narrowed run with only a workflow or `.env` edit leaves `targets` empty,
    # and `scope` then falls back to `["."]` — which would silently widen a scoped
    # check into a whole-repo pass. Gate the Python passes on having Python to lint.
    if targets or not narrowed:
        sections += python_sections(scope, targets)

    # actionlint through its pinned pre-commit hook, which builds the binary itself: a
    # bare `actionlint` was on PATH only where someone had installed it, and a tree
    # without one printed "actionlint: not installed — skipped" over a changed workflow
    # (a109e2da). pre-commit is a dev dependency, so every provisioned `.venv` has it.
    # dotenv-linter is a real executable `.claude/hooks/session-start.sh` installs, so
    # run_tool's FileNotFoundError branch degrades a missing one to a terminal note.
    if workflows:
        sections += run_tool(
            "actionlint",
            ACTIONLINT_CMD + workflows,
            " ".join(ACTIONLINT_CMD + workflows),
        )
    if envs:
        sections += run_tool("dotenv-linter", [*DOTENV_CMD, *envs], " ".join([*DOTENV_CMD, *envs]))
    sections += secrets_section(secrets)

    _write_artifact(sections)
    if sections:
        print(f"\nlint-all: FAILED — details in {ARTIFACT.relative_to(REPO_ROOT)}")
        return 1
    print(f"\nlint-all: clean (artifact cleared: {ARTIFACT.relative_to(REPO_ROOT)})")
    return 0


def _write_artifact(sections: str) -> None:
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    header = "# source: scripts/lint-all.py\n" if sections else ""
    ARTIFACT.write_text(header + sections, encoding="utf-8")


if __name__ == "__main__":
    sys.exit(main())
