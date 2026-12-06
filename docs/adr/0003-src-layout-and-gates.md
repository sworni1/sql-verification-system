# ADR 0003: src layout, one pyproject, three mandatory gates

- Status: Accepted
- Date: 2026-10-29

## Context

The repository is both a runnable demo (`python run_demo.py`, no install) and an importable package
whose barrier contract is the actual deliverable. Without a layout decision, imports resolve from the
working directory: tests pass in one checkout and fail in another, and packaging mistakes stay
invisible until install. Likewise, if ruff, mypy and pytest run ad hoc, the contract degrades
quietly — a changed verdict field breaks a caller, not a test.

## Decision

**src layout.** The package lives in `src/vcsql/` and the wheel is built from that directory. Nothing
imports `vcsql` from the repository root; `run_demo.py` and `conftest.py` add `src` to `sys.path`
explicitly for the uninstalled path. A missing module fails immediately instead of resolving to a
local directory.

**Single `pyproject.toml`.** Hatchling backend, PEP 621 metadata, runtime dependencies (`sqlglot`,
`rich`), a `dev` extra (`pytest`, `pytest-cov`, `ruff`, `mypy`) and the console script
`vcsql = vcsql.cli:main`. No `setup.py`, no second dependency list to drift.

**Three gates, one command.** `make gates` = `ruff check src tests`, `mypy` (configured with
`files = ["src"]` and `disallow_untyped_defs`) and `pytest` with `--cov=vcsql --cov-fail-under=70`.
CI runs the same commands in two jobs (`lint-and-types`, `test`), so local green and CI green mean the
same thing. A pre-commit hook runs ruff on changed files and mypy over `src`.

**Contract tests are the specification.** Tests assert `Verdict` fields (`barrier`, `ok`, `action`,
`code`) and outcome statuses, not console text: formatting may change, the contract may not.

## Consequences

Positive:

- Packaging errors and cwd shadowing surface immediately, not at install time.
- One command gives local/CI parity; reviewers need no project knowledge to check a change.
- A regression in the stop policy or a barrier code fails a test, which is the point of encoding it.
- The 39-test suite runs offline: the model adapter is exercised against a stub HTTP response.

Negative:

- Importing `vcsql` outside `run_demo.py`/`pytest` requires an editable install.
- `mypy` coverage is limited where `sqlglot` typing is weak; the gate fails on real errors only.
- The 70 % coverage floor must be met deliberately when adding untested code, and it does not measure
  whether the asserted behaviour is the right one.
- Gates add seconds to every change; tool versions must stay pinned in the dev extra.

## Alternatives considered

**Flat layout.** Rejected: `import vcsql` picks up the working directory, so a broken package still
"works" locally and builds tend to ship the wrong files.

**No gates, tests only.** Rejected: the barrier contract is the product, and unused imports, dead
branches or widened types slip through tests while making the contract harder to trust.

**tox or nox.** Rejected: one Python version, one environment; a second abstraction layer buys
nothing. **Poetry or PDM.** Rejected: hatchling builds a src-layout wheel with one explicit target
and keeps the toolchain familiar to reviewers.
