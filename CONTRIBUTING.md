# Contributing to Briefcase AI SDK

Thank you for your interest in contributing to Briefcase AI SDK.

## Getting Started

1. Fork and clone the repository:

```bash
git clone https://github.com/briefcasebrain/briefcase-ai-sdk.git
cd briefcase-ai-sdk
```

2. Install Python development dependencies:

```bash
pip install briefcase-ai[dev]
```

3. For Rust development, ensure you have Rust 1.89+ installed:

```bash
curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh
```

## Project Structure

The repository is a monorepo:

- **Python SDK** (`briefcase/`): Python package published as `briefcase-ai` on PyPI, backed by the Rust core through the `briefcase._native` extension. Requires Python >=3.9.
- **Rust core** (`crates/briefcase-core/`): Core library published as `briefcase-core` on crates.io.
- **Python bindings** (`bindings/python/`): PyO3/maturin bridge between Rust and Python.

## Development Workflow

### Python

Build the native extension:

```bash
pip install maturin
maturin develop
```

Run the full test suite. The facade tests under `tests/` mock the native module,
so the native binding tests run separately against the built extension:

```bash
maturin develop                      # build the native extension first
pytest tests/ -v -rs --tb=short      # Python facade and skip reasons
pytest bindings/python/tests/ -v     # native binding tests (real extension)
python scripts/check_imports.py      # smoke-test that every submodule imports
python scripts/version_sync.py check # version strings agree across targets
```

The two pytest runs must stay in separate processes: `tests/conftest.py`
installs a mock `briefcase._native` for the whole interpreter, so sharing one
with the binding tests makes them assert against mocks. A bare `pytest` runs
only `tests/` (`testpaths` in `pyproject.toml`).

#### Check skipped Python tests

The [CI workflow](.github/workflows/ci.yml) lists the provider versions and
optional dependencies for Python 3.11. Run the missing-gRPC test before
installing the engine extra. To exercise every budget store, install the
`budgets-redis`, `budgets-postgres` and `budgets-mysql` extras and start Docker.
The helper uses temporary servers on loopback and removes them on exit.

```bash
bash scripts/test_python_stores.sh tests/budgets --junitxml=stores.xml
python scripts/check_pytest_coverage.py stores.xml
```

Before changing tests, collect the baseline with the optional dependencies
installed. Use the same Python version and dependencies for the comparison.

```bash
python -m pytest --collect-only --color=no -q tests/ > baseline.txt
```

Save each run with a separate `--junitxml` path. The [CI workflow](.github/workflows/ci.yml)
runs the missing-gRPC diagnostic before installing gRPC and the framework
tests with `BRIEFCASE_REAL_FRAMEWORKS=1` in their own environment. Run the
XDG test on Linux. Use a disposable repository for the [live engine tests](tests/cli/test_ocijj_live.py)
because they submit jobs.

```bash
python scripts/check_pytest_coverage.py --expected baseline.txt \
  facade.xml minimal.xml frameworks.xml engine.xml linux.xml
```

The checker matches class names and parameterized test names. A baseline
case missing from every report fails the check. A skip requires a matching
pass in another report. A failure remains a failure even if a rerun passes.
CI permits only the named external engine tests to skip for missing configuration.
Omit `--ci-facade` locally to require every case.

#### Lint and type checking

```bash
flake8 briefcase/ scripts/ tests/ bindings/python/tests/ examples/
```

CI enforces this and the tree is clean, so any new finding is yours. Settings
live in `.flake8`; the `per-file-ignores` there cover the semantic-convention
modules, which exist to be star-imported.

```bash
mypy briefcase/
```

Also enforced, and clean. Settings are in `pyproject.toml`; the overrides there
cover modules with no type information (the compiled `briefcase._native`, the
optional dependencies behind extras, and the enterprise-only lakeFS module).
This is not strict mode: the gate is "no new type errors", not "everything is
annotated".

The codebase is **not** black-formatted, and running `black` would rewrite most
of it, including merging wrapped strings onto worse lines. Do not run it.

### Rust

```bash
cargo fmt --all --check
cargo test -p briefcase-core --locked --all-features
cargo clippy -p briefcase-core --locked --all-features -- -D warnings
cargo test -p briefcase-python --locked          # bindings crate unit tests
cargo clippy -p briefcase-python --locked -- -D warnings
cargo run --manifest-path examples/rust/Cargo.toml   # standalone example crate
```

`--all-features` is not optional: `sanitize` is not a default feature, so a
narrower run silently compiles out every PII-redaction test.

## Pull Request Guidelines

1. Create a feature branch from `main`.
2. Write tests for new functionality.
3. Ensure all existing tests pass before submitting.
4. Keep PRs focused on a single change.
5. Update documentation if your change affects public APIs.
6. Follow existing code style and conventions.

## Changelog

Do not edit `CHANGELOG.md` in a feature PR; parallel PRs would conflict on the
`## [Unreleased]` section. Add a fragment instead: one Markdown file per change
in `changelog.d/` (for example `changelog.d/my-feature.md`), using Keep a
Changelog headings and `- ` bullets:

```markdown
### Added
- `briefcase-ai thing --flag`: what it does, in one or two sentences.

### Changed
- **Breaking:** what changed and how to migrate.
```

Headings are `Added`, `Changed`, `Deprecated`, `Removed`, `Fixed` and
`Security`; a `### Breaking` heading is also accepted and becomes a
`**Breaking:**` entry under Changed. Anything else is rejected. See
`changelog.d/README.md`.

At release time, fold the fragments and cut the release:

```bash
python scripts/changelog_fold.py --dry-run               # preview; resolve any reported near-duplicates
python scripts/changelog_fold.py --release X.Y.Z         # fold, rename Unreleased to X.Y.Z, add a fresh Unreleased
python scripts/version_sync.py set --version X.Y.Z       # bump every version string
python scripts/version_sync.py check
python scripts/changelog_fold.py --check                 # exits 1 while any fragment is left
```

`changelog_fold.py` never merges near-duplicates for you: it lists them on
stderr, and you reconcile them in `CHANGELOG.md` by hand. `--date YYYY-MM-DD`
overrides the release date (default: today).

## Commit Messages

Use clear, descriptive commit messages. Prefix with the area of change when helpful:

```
Fix versioned_context branch resolution for non-main branches
Add vector-store regression tests for replay engine
Update routing heuristics for async exporters
```

## Reporting Issues

Open issues on [GitHub](https://github.com/briefcasebrain/briefcase-ai-sdk/issues) with:

- A clear description of the problem
- Steps to reproduce
- Expected vs actual behavior
- Python/Rust version and OS

## License

By contributing, you agree that your contributions will be licensed under the [Apache-2.0 License](LICENSE).
