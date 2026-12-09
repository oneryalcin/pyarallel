"""Architectural & contract guardrails for ``pyarallel``.

Moves recurring review rules from prose (``AGENTS.md``, ``devx-principles.md``)
into deterministic static checks so violations fail CI with an actionable
message:

1. **Zero runtime dependencies:** ``pyarallel/`` may import only Python stdlib
   and its own submodules.
2. **Module dependency DAG:** ``core.py`` and ``aio.py`` remain isolated twin
   engines; ``_run.py`` stays runtime-agnostic and I/O-free; leaf modules stay
   leaves.
3. **Sync/async option parity:** every parameter added to a sync entrypoint or
   ``TypedDict`` option surface must exist on its async twin (and vice versa)
   unless explicitly listed as an intentional runtime difference.
4. **Public docstrings:** every object in ``pyarallel.__all__`` must have a
   non-empty docstring.
"""

from __future__ import annotations

import ast
import inspect
import sys
from pathlib import Path

import pytest

import pyarallel
from pyarallel import aio, core

PKG_DIR = Path(__file__).parent.parent / "pyarallel"

# Allowed internal (relative or pyarallel.*) imports per module.
# Adding a new internal edge is a deliberate architectural decision.
_ALLOWED_INTERNAL_IMPORTS: dict[str, set[str]] = {
    "__init__": {
        "aio",
        "checkpoint",
        "core",
        "decorators",
        "limiter",
        "policies",
        "result",
        "stop",
    },
    "_procexec": set(),
    "_run": {"result"},
    "aio": {"_run", "checkpoint", "limiter", "policies", "result", "stop"},
    "checkpoint": set(),
    "core": {
        "_procexec",
        "_run",
        "checkpoint",
        "limiter",
        "policies",
        "result",
        "stop",
    },
    "decorators": {"aio", "core", "limiter", "policies", "result"},
    "limiter": {"policies"},
    "policies": set(),
    "result": set(),
    "stop": set(),
}

# _run.py is documented as runtime-agnostic bookkeeping with no I/O.
_FORBIDDEN_RUN_STDLIB = {
    "asyncio",
    "concurrent",
    "http",
    "multiprocessing",
    "os",
    "pathlib",
    "socket",
    "sqlite3",
    "subprocess",
    "urllib",
}

_SYNC_ONLY_OPTIONS = {
    "executor",
    "max_tasks_per_worker",
    "sequential",
    "worker_init",
    "workers",
}
_ASYNC_ONLY_OPTIONS = {"concurrency", "task_timeout"}
_SYNC_ONLY_DECORATOR_OPTIONS = {"executor", "workers"}


def _module_imports(path: Path) -> tuple[set[str], set[str]]:
    """Return ``(internal_modules, external_top_level_modules)`` for *path*."""
    tree = ast.parse(path.read_text(), filename=str(path))
    internal: set[str] = set()
    external: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.level > 0:
                if node.module:
                    internal.add(node.module.split(".")[0])
                else:
                    for alias in node.names:
                        internal.add(alias.name.split(".")[0])
            elif node.module:
                top = node.module.split(".")[0]
                if top == "pyarallel":
                    parts = node.module.split(".")
                    if len(parts) > 1:
                        internal.add(parts[1])
                else:
                    external.add(top)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                if top == "pyarallel":
                    parts = alias.name.split(".")
                    if len(parts) > 1:
                        internal.add(parts[1])
                else:
                    external.add(top)
    return internal, external


def test_zero_runtime_dependencies() -> None:
    """pyarallel promises zero runtime dependencies: only stdlib imports."""
    stdlib = sys.stdlib_module_names | {"__future__"}
    violations: list[str] = []
    for path in sorted(PKG_DIR.glob("*.py")):
        _, external = _module_imports(path)
        non_stdlib = sorted(external - stdlib)
        if non_stdlib:
            violations.append(f"{path.name}: {non_stdlib}")
    assert not violations, (
        "Non-stdlib import(s) found in pyarallel/ (zero-dependency product promise): "
        + "; ".join(violations)
    )


def test_module_dependency_dag() -> None:
    """Enforce the documented module boundaries (e.g. core.py ⊥ aio.py)."""
    actual_modules = {p.stem for p in PKG_DIR.glob("*.py")}
    unknown = sorted(actual_modules - set(_ALLOWED_INTERNAL_IMPORTS))
    assert not unknown, (
        f"New module(s) {unknown} must declare their allowed internal imports in "
        "tests/test_architecture.py::_ALLOWED_INTERNAL_IMPORTS."
    )

    violations: list[str] = []
    for path in sorted(PKG_DIR.glob("*.py")):
        internal, _ = _module_imports(path)
        allowed = _ALLOWED_INTERNAL_IMPORTS[path.stem]
        forbidden = sorted(internal - allowed)
        if forbidden:
            violations.append(
                f"{path.name} imports {forbidden} (allowed: {sorted(allowed)})"
            )
    assert not violations, "Internal module boundary violation(s): " + "; ".join(
        violations
    )


def test_run_module_has_no_io_or_runtime_imports() -> None:
    """_run.py is shared runtime-agnostic bookkeeping with no I/O."""
    _, external = _module_imports(PKG_DIR / "_run.py")
    forbidden = sorted(external & _FORBIDDEN_RUN_STDLIB)
    assert not forbidden, (
        f"_run.py must stay runtime-agnostic and I/O-free; found imports: {forbidden}"
    )


@pytest.mark.parametrize(
    ("name", "sync_fn", "async_fn", "sync_only", "async_only"),
    [
        (
            "map",
            pyarallel.parallel_map,
            pyarallel.async_parallel_map,
            _SYNC_ONLY_OPTIONS,
            _ASYNC_ONLY_OPTIONS,
        ),
        (
            "starmap",
            pyarallel.parallel_starmap,
            pyarallel.async_parallel_starmap,
            _SYNC_ONLY_OPTIONS,
            _ASYNC_ONLY_OPTIONS,
        ),
        (
            "iter",
            pyarallel.parallel_iter,
            pyarallel.async_parallel_iter,
            _SYNC_ONLY_OPTIONS,
            _ASYNC_ONLY_OPTIONS,
        ),
        (
            "decorator",
            pyarallel.parallel,
            pyarallel.async_parallel,
            _SYNC_ONLY_DECORATOR_OPTIONS,
            _ASYNC_ONLY_OPTIONS,
        ),
    ],
)
def test_sync_async_parameter_parity(
    name: str,
    sync_fn: object,
    async_fn: object,
    sync_only: set[str],
    async_only: set[str],
) -> None:
    """New options must ship on both twin engines unless intentionally asymmetric."""
    sync_params = set(inspect.signature(sync_fn).parameters)  # type: ignore[arg-type]
    async_params = set(inspect.signature(async_fn).parameters)  # type: ignore[arg-type]
    assert sync_params - async_params == sync_only, (
        f"{name}: unexpected sync-only parameter drift"
    )
    assert async_params - sync_params == async_only, (
        f"{name}: unexpected async-only parameter drift"
    )


@pytest.mark.parametrize(
    ("name", "sync_td", "async_td"),
    [
        ("MapOptions", core.SyncMapOptions, aio.AsyncMapOptions),
        ("StarmapOptions", core.SyncStarmapOptions, aio.AsyncStarmapOptions),
        ("StreamOptions", core.SyncStreamOptions, aio.AsyncStreamOptions),
    ],
)
def test_sync_async_typeddict_option_parity(
    name: str, sync_td: type, async_td: type
) -> None:
    """Decorator per-call TypedDict option surfaces must stay in lockstep."""
    sync_keys = set(sync_td.__annotations__)
    async_keys = set(async_td.__annotations__)
    assert sync_keys - async_keys == _SYNC_ONLY_OPTIONS, (
        f"{name}: unexpected sync-only TypedDict option drift"
    )
    assert async_keys - sync_keys == _ASYNC_ONLY_OPTIONS, (
        f"{name}: unexpected async-only TypedDict option drift"
    )


def test_every_public_export_has_docstring() -> None:
    """Every object in pyarallel.__all__ must carry a non-empty docstring."""
    missing = [
        name
        for name in sorted(pyarallel.__all__)
        if not (inspect.getdoc(getattr(pyarallel, name)) or "").strip()
    ]
    assert not missing, f"Public export(s) missing docstrings: {missing}"
