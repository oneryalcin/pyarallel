"""Architectural & contract guardrails for ``pyarallel``.

Moves recurring review rules from prose (``AGENTS.md``, ``devx-principles.md``)
into deterministic static checks so violations fail CI with an actionable
message:

1. **Zero runtime dependencies:** ``pyarallel/`` (including any future
   subpackages) may import only Python stdlib and its own submodules.
2. **Module dependency DAG:** ``core.py`` and ``aio.py`` remain isolated twin
   engines; ``_run.py`` stays runtime-agnostic and I/O-free (explicit stdlib
   allowlist); leaf modules stay leaves; the internal import graph is acyclic.
3. **Sync/async & entrypoint/TypedDict parity:** every option added to a sync
   entrypoint must exist on its async twin AND on its corresponding
   ``TypedDict`` option surface (and vice versa), with matching defaults and
   parameter kinds unless explicitly listed as an intentional difference.
4. **Public docstrings:** every object in ``pyarallel.__all__`` must define
   its own non-empty docstring (not inherited from ``Exception``/``Enum`` and
   not a synthesized ``@dataclass`` signature docstring).
"""

from __future__ import annotations

import ast
import dataclasses
import enum
import inspect
import re
import sys
from pathlib import Path

import pytest

import pyarallel
from pyarallel import aio, core

PKG_DIR = Path(__file__).parent.parent / "pyarallel"

# Allowed internal imports per module (dotted path relative to pyarallel/).
# Adding a new internal edge is a deliberate architectural decision.
_ALLOWED_INTERNAL_IMPORTS: dict[str, set[str]] = {
    "__init__": {
        "aio",
        "breaker",
        "checkpoint",
        "clock",
        "context",
        "core",
        "decorators",
        "limiter",
        "policies",
        "result",
        "stop",
    },
    "_async_drivers": {
        "_async_exec",
        "_run",
        "breaker",
        "checkpoint",
        "clock",
        "context",
        "limiter",
        "policies",
        "result",
        "stop",
    },
    "_async_exec": {
        "_run",
        "breaker",
        "clock",
        "context",
        "limiter",
        "policies",
        "result",
        "stop",
    },
    "_procexec": set(),
    "_run": {"result"},
    "_sync_collected": {
        "_run",
        "_sync_exec",
        "breaker",
        "checkpoint",
        "clock",
        "context",
        "limiter",
        "policies",
        "result",
        "stop",
    },
    "_sync_exec": {
        "_procexec",
        "_run",
        "breaker",
        "clock",
        "context",
        "limiter",
        "policies",
        "result",
        "stop",
    },
    "_sync_stream": {
        "_run",
        "_sync_exec",
        "clock",
        "context",
        "limiter",
        "policies",
        "result",
        "stop",
    },
    "aio": {
        "_async_drivers",
        "_async_exec",
        "_run",
        "breaker",
        "checkpoint",
        "clock",
        "limiter",
        "policies",
        "result",
        "stop",
    },
    "breaker": {"clock"},
    "checkpoint": set(),
    "clock": set(),
    "context": {"limiter", "stop"},
    "core": {
        "_procexec",
        "_run",
        "_sync_collected",
        "_sync_exec",
        "_sync_stream",
        "breaker",
        "checkpoint",
        "clock",
        "limiter",
        "policies",
        "result",
        "stop",
    },
    "decorators": {
        "_run",
        "aio",
        "breaker",
        "clock",
        "core",
        "limiter",
        "policies",
        "result",
    },
    "limiter": {"clock", "policies"},
    "policies": {"clock"},
    "result": set(),
    "stop": set(),
    "testing": set(),
}

# _run.py is shared runtime-agnostic bookkeeping with no I/O; enforce an
# explicit allowlist rather than a leaky denylist.
_ALLOWED_RUN_STDLIB = {
    "__future__",
    "collections",
    "dataclasses",
    "heapq",
    "math",
    "threading",
    "typing",
}

_SYNC_ONLY_OPTIONS = {
    "executor",
    "max_tasks_per_worker",
    "sequential",
    "worker_init",
    "workers",
}
# interrupt="stop" installs a sync SIGINT handler; async uses event-loop cancellation.
_SYNC_ONLY_COLLECTED_OPTIONS = _SYNC_ONLY_OPTIONS | {"interrupt"}
_ASYNC_ONLY_OPTIONS = {"concurrency", "task_timeout"}
_SYNC_ONLY_DECORATOR_OPTIONS = {"executor", "interrupt", "workers"}


def _iter_package_modules() -> list[tuple[str, Path]]:
    """Yield ``(dotted_module_name, path)`` for every ``.py`` in ``pyarallel/``."""
    modules: list[tuple[str, Path]] = []
    for path in sorted(PKG_DIR.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        rel = path.relative_to(PKG_DIR).with_suffix("")
        dotted = ".".join(rel.parts)
        modules.append((dotted, path))
    return modules


def _parse_imports(source: str, filename: str = "<probe>") -> tuple[set[str], set[str]]:
    """Return ``(internal_modules, external_top_level_modules)`` for *source*."""
    tree = ast.parse(source, filename=filename)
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
                parts = node.module.split(".")
                if parts[0] == "pyarallel":
                    if len(parts) > 1:
                        internal.add(parts[1])
                    else:
                        # `from pyarallel import core` imports internal submodule
                        # or package-root symbol (which pulls in __init__).
                        for alias in node.names:
                            name = alias.name.split(".")[0]
                            internal.add(
                                name
                                if name in _ALLOWED_INTERNAL_IMPORTS
                                else "__init__"
                            )
                else:
                    external.add(parts[0])
        elif isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                if parts[0] == "pyarallel":
                    internal.add(parts[1] if len(parts) > 1 else "__init__")
                else:
                    external.add(parts[0])
    return internal, external


def _module_imports(path: Path) -> tuple[set[str], set[str]]:
    return _parse_imports(path.read_text(), filename=str(path))


def _has_own_docstring(obj: object) -> bool:
    """Return True iff *obj* defines its own non-empty docstring.

    Unlike ``inspect.getdoc()``, this does not inherit docstrings from base
    classes (``Exception``, ``Enum``) and rejects ``@dataclass`` auto-generated
    signature docstrings like ``Foo(x: int)``.
    """
    raw = (
        getattr(obj, "__dict__", {}).get("__doc__")
        if inspect.isclass(obj)
        else (getattr(obj, "__doc__", None))
    )
    if not isinstance(raw, str) or not raw.strip():
        return False
    return not (
        inspect.isclass(obj)
        and dataclasses.is_dataclass(obj)
        and raw.startswith(f"{obj.__name__}(")
    )


def test_zero_runtime_dependencies() -> None:
    """pyarallel promises zero runtime dependencies: only stdlib imports."""
    stdlib = sys.stdlib_module_names | {"__future__"}
    violations: list[str] = []
    for dotted, path in _iter_package_modules():
        _, external = _module_imports(path)
        non_stdlib = sorted(external - stdlib)
        if non_stdlib:
            violations.append(f"{dotted}: {non_stdlib}")
    assert not violations, (
        "Non-stdlib import(s) found in pyarallel/ (zero-dependency product promise): "
        + "; ".join(violations)
    )


def test_module_dependency_dag() -> None:
    """Enforce documented module boundaries (e.g. core ⊥ aio) and acyclicity."""
    modules = _iter_package_modules()
    actual_modules = {dotted for dotted, _ in modules}
    unknown = sorted(actual_modules - set(_ALLOWED_INTERNAL_IMPORTS))
    assert not unknown, (
        f"New module(s) {unknown} must declare their allowed internal imports in "
        "tests/test_architecture.py::_ALLOWED_INTERNAL_IMPORTS."
    )

    graph: dict[str, set[str]] = {}
    violations: list[str] = []
    for dotted, path in modules:
        internal, _ = _module_imports(path)
        graph[dotted] = internal
        allowed = _ALLOWED_INTERNAL_IMPORTS[dotted]
        forbidden = sorted(internal - allowed)
        if forbidden:
            violations.append(
                f"{dotted} imports {forbidden} (allowed: {sorted(allowed)})"
            )
    assert not violations, "Internal module boundary violation(s): " + "; ".join(
        violations
    )

    # Verify the internal import graph is strictly acyclic.
    visiting: set[str] = set()
    visited: set[str] = set()

    def _dfs(node: str) -> None:
        if node in visited:
            return
        assert node not in visiting, f"Cycle detected in internal imports at {node!r}"
        visiting.add(node)
        for nxt in sorted(graph.get(node, ())):
            _dfs(nxt)
        visiting.remove(node)
        visited.add(node)

    for dotted in sorted(graph):
        _dfs(dotted)


def test_run_module_has_no_io_or_runtime_imports() -> None:
    """_run.py is shared runtime-agnostic bookkeeping with no I/O."""
    _, external = _module_imports(PKG_DIR / "_run.py")
    unexpected = sorted(external - _ALLOWED_RUN_STDLIB)
    assert not unexpected, (
        f"_run.py must stay runtime-agnostic and I/O-free; unexpected imports: "
        f"{unexpected} (allowed: {sorted(_ALLOWED_RUN_STDLIB)})"
    )


@pytest.mark.parametrize(
    ("name", "sync_fn", "async_fn", "sync_only", "async_only"),
    [
        (
            "map",
            pyarallel.parallel_map,
            pyarallel.async_parallel_map,
            _SYNC_ONLY_COLLECTED_OPTIONS,
            _ASYNC_ONLY_OPTIONS,
        ),
        (
            "starmap",
            pyarallel.parallel_starmap,
            pyarallel.async_parallel_starmap,
            _SYNC_ONLY_COLLECTED_OPTIONS,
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
    """New options must ship on both twin engines with matching kind & default."""
    sync_sig = inspect.signature(sync_fn)  # type: ignore[arg-type]
    async_sig = inspect.signature(async_fn)  # type: ignore[arg-type]
    sync_params = set(sync_sig.parameters)
    async_params = set(async_sig.parameters)
    assert sync_params - async_params == sync_only, (
        f"{name}: unexpected sync-only parameter drift"
    )
    assert async_params - sync_params == async_only, (
        f"{name}: unexpected async-only parameter drift"
    )
    for param in sorted(sync_params & async_params):
        sp = sync_sig.parameters[param]
        ap = async_sig.parameters[param]
        assert sp.kind == ap.kind, (
            f"{name}.{param}: kind mismatch (sync={sp.kind}, async={ap.kind})"
        )
        # Skip sentinel object identity (decorators use private _UNSET sentinels).
        if (
            type(sp.default) is object
            and type(ap.default) is object
            and sp.default is not inspect.Parameter.empty
            and ap.default is not inspect.Parameter.empty
        ):
            continue
        assert sp.default == ap.default, (
            f"{name}.{param}: default mismatch "
            f"(sync={sp.default!r}, async={ap.default!r})"
        )


def _typeddict_keys(td: type) -> set[str]:
    return set(getattr(td, "__optional_keys__", ())) | set(
        getattr(td, "__required_keys__", ())
    )


@pytest.mark.parametrize(
    ("name", "sync_td", "async_td", "sync_only"),
    [
        (
            "MapOptions",
            core.SyncMapOptions,
            aio.AsyncMapOptions,
            _SYNC_ONLY_COLLECTED_OPTIONS,
        ),
        (
            "StarmapOptions",
            core.SyncStarmapOptions,
            aio.AsyncStarmapOptions,
            _SYNC_ONLY_COLLECTED_OPTIONS,
        ),
        (
            "StreamOptions",
            core.SyncStreamOptions,
            aio.AsyncStreamOptions,
            _SYNC_ONLY_OPTIONS,
        ),
    ],
)
def test_sync_async_typeddict_option_parity(
    name: str, sync_td: type, async_td: type, sync_only: set[str]
) -> None:
    """Decorator per-call TypedDict option surfaces must stay in lockstep."""
    sync_keys = _typeddict_keys(sync_td)
    async_keys = _typeddict_keys(async_td)
    assert sync_keys - async_keys == sync_only, (
        f"{name}: unexpected sync-only TypedDict option drift"
    )
    assert async_keys - sync_keys == _ASYNC_ONLY_OPTIONS, (
        f"{name}: unexpected async-only TypedDict option drift"
    )


@pytest.mark.parametrize(
    ("name", "fn", "td"),
    [
        ("parallel_map", pyarallel.parallel_map, core.SyncMapOptions),
        ("parallel_starmap", pyarallel.parallel_starmap, core.SyncStarmapOptions),
        ("parallel_iter", pyarallel.parallel_iter, core.SyncStreamOptions),
        ("async_parallel_map", pyarallel.async_parallel_map, aio.AsyncMapOptions),
        (
            "async_parallel_starmap",
            pyarallel.async_parallel_starmap,
            aio.AsyncStarmapOptions,
        ),
        ("async_parallel_iter", pyarallel.async_parallel_iter, aio.AsyncStreamOptions),
    ],
)
def test_entrypoint_matches_typeddict_options(name: str, fn: object, td: type) -> None:
    """Every keyword-only option on an entrypoint must exist on its TypedDict."""
    sig = inspect.signature(fn)  # type: ignore[arg-type]
    kw_only = {
        p_name
        for p_name, p in sig.parameters.items()
        if p.kind is inspect.Parameter.KEYWORD_ONLY
    }
    td_keys = _typeddict_keys(td)
    assert kw_only == td_keys, (
        f"{name} keyword-only params ({sorted(kw_only)}) != "
        f"{td.__name__} keys ({sorted(td_keys)})"
    )


def test_every_public_export_has_docstring() -> None:
    """Every object in pyarallel.__all__ must define its own non-empty docstring."""
    missing = [
        name
        for name in sorted(pyarallel.__all__)
        if not _has_own_docstring(getattr(pyarallel, name))
    ]
    assert not missing, f"Public export(s) missing own docstrings: {missing}"


# Per-function/method LOC ratchet: EVERY function and method in pyarallel/
# must stay <= 200 LOC (zero grandfathered exceptions).
_DEFAULT_MAX_FUNC_LOC = 200
_LEGACY_FUNC_LOC_CEILINGS: dict[tuple[str, str], int] = {}


def test_primary_entrypoints_document_all_kwargs() -> None:
    """``parallel_map`` and ``async_parallel_map`` docstrings must document
    every keyword-only parameter so ``help()`` and IDE hover stay accurate."""
    for fn in (core.parallel_map, aio.async_parallel_map):
        doc = inspect.getdoc(fn) or ""
        sig = inspect.signature(fn)
        missing = [
            name
            for name, param in sig.parameters.items()
            if param.kind is inspect.Parameter.KEYWORD_ONLY
            and re.search(rf"(?m)^\s*{re.escape(name)}:", doc) is None
        ]
        assert not missing, (
            f"{fn.__name__} docstring Args: missing keyword parameter(s): {missing}"
        )


def _check_function_sizes(
    mod_name: str,
    source: str,
    ceilings: dict[tuple[str, str], int],
    *,
    filename: str = "<probe>",
) -> tuple[list[str], set[tuple[str, str]]]:
    tree = ast.parse(source, filename=filename)
    violations: list[str] = []
    seen_legacy: set[tuple[str, str]] = set()

    def _visit(nodes: list[ast.stmt], prefix: str = "") -> None:
        for node in nodes:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                assert node.end_lineno is not None
                qual = f"{prefix}{node.name}"
                loc = node.end_lineno - node.lineno + 1
                key = (mod_name, qual)
                if key in ceilings:
                    seen_legacy.add(key)
                limit = ceilings.get(key, _DEFAULT_MAX_FUNC_LOC)
                if loc > limit:
                    violations.append(f"{mod_name}.{qual}: {loc} LOC (limit {limit})")
            elif isinstance(node, ast.ClassDef):
                _visit(node.body, prefix=f"{prefix}{node.name}.")

    _visit(tree.body)
    return violations, seen_legacy


def test_function_size_ratchet() -> None:
    """Prevent silent function- and method-size bloat across pyarallel/."""
    violations: list[str] = []
    seen_legacy: set[tuple[str, str]] = set()
    for mod_name, path in _iter_package_modules():
        v, s = _check_function_sizes(
            mod_name, path.read_text(), _LEGACY_FUNC_LOC_CEILINGS, filename=str(path)
        )
        violations.extend(v)
        seen_legacy.update(s)
    stale = sorted(set(_LEGACY_FUNC_LOC_CEILINGS) - seen_legacy)
    assert not stale, f"Stale _LEGACY_FUNC_LOC_CEILINGS entries: {stale}"
    assert not violations, (
        "Function(s) exceeded LOC ratchet — extract helpers instead of stacking:\n"
        + "\n".join(f"  - {v}" for v in violations)
    )


def test_function_size_ratchet_catches_oversized_function_and_method() -> None:
    """Meta-test: prove the ratchet flags both top-level functions and class methods."""
    big_fn = "def huge():\n" + "    x = 1\n" * 205
    big_method = "class C:\n    def huge(self):\n" + "        x = 1\n" * 205
    v_fn, _ = _check_function_sizes("m", big_fn, {})
    v_method, _ = _check_function_sizes("m", big_method, {})
    assert any("m.huge" in v for v in v_fn)
    assert any("m.C.huge" in v for v in v_method)


# --- Meta-tests: prove the guardrails catch the violations they claim -------


def test_parse_imports_catches_package_root_bypass() -> None:
    """Regression for A1: `from pyarallel import core` and `import pyarallel`."""
    internal, _ = _parse_imports("from pyarallel import core\n")
    assert "core" in internal
    internal2, _ = _parse_imports("import pyarallel\n")
    assert "__init__" in internal2
    internal3, _ = _parse_imports("from pyarallel import parallel_map\n")
    assert "__init__" in internal3


def test_has_own_docstring_rejects_inherited_and_dataclass_synthetic() -> None:
    """Regression for A3: inherited Exception/Enum and synthetic dataclass docs."""

    class UndocError(Exception):
        pass

    class UndocEnum(enum.Enum):
        A = 1

    @dataclasses.dataclass
    class UndocData:
        x: int

    @dataclasses.dataclass
    class DocData:
        """Real docstring."""

        x: int

    assert not _has_own_docstring(UndocError)
    assert not _has_own_docstring(UndocEnum)
    assert not _has_own_docstring(UndocData)
    assert _has_own_docstring(DocData)
