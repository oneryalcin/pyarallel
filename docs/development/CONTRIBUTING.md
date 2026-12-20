# Contributing to Pyarallel

We love your input! We want to make contributing to Pyarallel as easy and transparent as possible, whether it's:

- Reporting a bug
- Discussing the current state of the code
- Submitting a fix
- Proposing new features
- Becoming a maintainer

## Development Process

We use GitHub to host code, to track issues and feature requests, as well as accept pull requests.

1. Fork the repo and create your branch from `main`.
2. If you've added code that should be tested, add tests.
3. If you've changed APIs, update the documentation.
4. Ensure the test suite passes.
5. Make sure your code lints.
6. Issue that pull request!

## Report Bugs Using GitHub's [Issue Tracker](https://github.com/oneryalcin/pyarallel/issues)  

We use GitHub issues to track public bugs. Report a bug by [opening a new issue](https://github.com/oneryalcin/pyarallel/issues/new); it's that easy!

## Write Bug Reports With Detail, Background, and Sample Code

**Great Bug Reports** tend to have:

- A quick summary and/or background
- Steps to reproduce
  - Be specific!
  - Give sample code if you can.
- What you expected would happen
- What actually happens
- Notes (possibly including why you think this might be happening, or stuff you tried that didn't work)

## Use a Consistent Coding Style

* Use `uv run ruff format .` for formatting
* Use `uv run ruff check .` for linting and import ordering
* Keep line length to 88 characters
* Use type hints for function arguments and return values
* Write docstrings for all public functions and classes

## Running Tests

```bash
uv run python -m pytest tests/ -q
```

### Optional PostgreSQL tests

Run `uv sync --extra postgres` and set `PYARALLEL_TEST_POSTGRES_DSN` to a
dedicated disposable PostgreSQL database where the test role can create
schemas. Run `uv run --extra postgres pytest tests/test_postgres_backend.py`.
Each integration test creates its own schema and drops it on teardown.
Without the variable, only the offline cases run in this file.

## License

By contributing, you agree to license your contributions under the project’s
[MIT + NO CLAUDE (MITNC-1.0)](https://github.com/oneryalcin/pyarallel/blob/main/LICENSE.md) license.
