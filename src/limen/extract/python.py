"""Python extractor built on the standard-library ``ast`` module.

What is recorded, per file:

* ``import a.b`` and ``from a.b import c`` anywhere in the module (top level,
  inside functions, under ``if TYPE_CHECKING:``), each with the line of the
  statement;
* relative imports (``from ..x import y``), resolved against the importing
  file's package; ``__init__.py`` *is* its package;
* names imported from a package that are themselves submodules
  (``from . import mod``) -- an edge to the submodule, which is how a package
  initialiser re-exports a module;
* star imports (``from pkg import *``): an edge to ``pkg`` plus, when ``pkg``
  declares a literal ``__all__``, an edge to every submodule listed there;
* literal dynamic imports (``importlib.import_module("a.b")``) as edges with
  ``via: dynamic-import``; non-literal ones are reported as ``unresolved``.

Module names honour *source roots*: in a ``src/`` layout, ``src/pkg/mod.py``
declares ``pkg.mod`` (the name the code imports), not ``src.pkg.mod``.  By
default (``resolve.source_roots: auto``) every directory called ``src`` that is
not itself a package but contains one is a source root.

An absolute import whose leading package is a regular package of this root but
whose full module does not exist, and a relative import that does not resolve,
are reported as ``unresolved`` (reason ``unresolved-internal``) instead of
silently producing an edge no rule can see; the contract's
``unresolved_policy`` decides their severity.

Only a file the running interpreter cannot parse falls back to the v0.1.0
regular expressions (module ``_python_regex_fallback``); the fallback is
reported as ``unresolved`` with reason ``parse-fallback``, which the engine
turns into an ``extractor-fallback`` warning.  No file is ever skipped.

Complexity facts for ``metric-threshold`` are computed from the same tree:
the number of functions, and per function its length in lines and its
cyclomatic complexity (1 + if/elif + for/while + except + conditional
expression + each comprehension ``for``/``if`` + each extra operand of
``and``/``or`` + each ``case``; nested functions are measured separately).
"""
from __future__ import annotations

import ast
import json
import posixpath
from pathlib import Path
from typing import Callable, Optional

from ..facts.model import Dep, FileFacts, Unresolved
from ..spec.model import RootSpec
from .base import EXCLUDED_DIRS, ExtractorBase, count_lines

DEFAULT_PY_CONFIG = {
    "resolve": {"source_roots": "auto"},
}

_DYNAMIC_FUNCS = {"import_module", "__import__"}
_EXT_MODULE_SUFFIXES = (".pyx", ".pxd", ".pyi", ".so", ".pyd")


def _module_name_from_inner(inner: str) -> str:
    if inner.endswith(".py"):
        inner = inner[:-3]
    if inner == "__init__":
        return ""
    if inner.endswith("/__init__"):
        inner = inner[: -len("/__init__")]
    return inner.replace("/", ".")


def _literal_all(tree: ast.Module) -> Optional[list[str]]:
    """``__all__`` when it is a literal list/tuple of strings (possibly
    extended with ``+=`` literals); None when absent or computed."""
    names: Optional[list[str]] = None
    for node in tree.body:
        targets, value, aug = [], None, False
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        elif isinstance(node, ast.AugAssign) and isinstance(node.op, ast.Add):
            targets, value, aug = [node.target], node.value, True
        if not any(isinstance(t, ast.Name) and t.id == "__all__" for t in targets):
            continue
        if not isinstance(value, (ast.List, ast.Tuple)) or not all(
                isinstance(e, ast.Constant) and isinstance(e.value, str)
                for e in value.elts):
            return None  # computed __all__: do not guess
        vals = [e.value for e in value.elts]
        names = (names or []) + vals if aug else vals
    return names


def _parse(text: str):
    if text.startswith("\ufeff"):
        text = text[1:]
    return ast.parse(text)


class _Metrics(ast.NodeVisitor):
    """Function count, length and cyclomatic complexity (see module doc)."""

    def __init__(self):
        self.functions: list[dict] = []
        self._stack: list[str] = []

    def _function(self, node):
        qual = ".".join(self._stack + [node.name])
        self.functions.append({
            "name": qual, "line": node.lineno,
            "end_line": getattr(node, "end_lineno", node.lineno),
            "lines": getattr(node, "end_lineno", node.lineno) - node.lineno + 1,
            "cyclomatic": 1 + _decisions(node),
        })
        self._stack.append(node.name)
        self.generic_visit(node)
        self._stack.pop()

    visit_FunctionDef = _function
    visit_AsyncFunctionDef = _function

    def visit_ClassDef(self, node):
        self._stack.append(node.name)
        self.generic_visit(node)
        self._stack.pop()


def _decisions(func) -> int:
    count = 0
    todo = list(ast.iter_child_nodes(func))
    while todo:
        node = todo.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue  # measured on its own
        if isinstance(node, (ast.If, ast.For, ast.AsyncFor, ast.While,
                             ast.IfExp, ast.ExceptHandler)):
            count += 1
        elif isinstance(node, ast.BoolOp):
            count += len(node.values) - 1
        elif isinstance(node, ast.comprehension):
            count += 1 + len(node.ifs)
        elif type(node).__name__ == "match_case":
            count += 1
        todo.extend(ast.iter_child_nodes(node))
    return count


class PythonExtractor(ExtractorBase):
    name = "python-ast"
    languages = {"python"}
    default_config = DEFAULT_PY_CONFIG

    # ------------------------------------------------------------------ #
    def make_resolver(self, root: RootSpec, file_set: set[str],
                      repo_root: Optional[Path] = None,
                      read: Optional[Callable[[str], Optional[str]]] = None
                      ) -> Callable:
        prefix = root.prefix.rstrip("/")

        def inner_of(rel_path: str) -> str:
            if not prefix:
                return rel_path
            assert rel_path.startswith(prefix + "/") or rel_path == prefix
            return rel_path[len(prefix) + 1:]

        source_roots = self._source_roots(file_set, inner_of)

        def module_of(rel_path: str) -> str:
            # An empty prefix is a repository-level root (`path: .`): module
            # names stay fully qualified, which is the only way to express a
            # package whose own modules import it absolutely (`from pkg.sub
            # import X`) -- the dominant style in scientific Python.
            inner = inner_of(rel_path)
            for sr in source_roots:
                if inner.startswith(sr + "/"):
                    inner = inner[len(sr) + 1:]
                    break
            return _module_name_from_inner(inner)

        modules = {module_of(p) for p in file_set} - {""}
        ext_modules = self._extension_modules(repo_root, prefix, source_roots)

        exports: dict[str, list[str]] = {}
        if read is not None:
            for p in sorted(file_set):
                if not (p.endswith("/__init__.py") or p == "__init__.py"):
                    continue
                text = read(p)
                if not text or "__all__" not in text:
                    continue
                try:
                    names = _literal_all(_parse(text))
                except (SyntaxError, ValueError):
                    continue
                if names is not None:
                    exports[module_of(p)] = names

        # every proper dotted prefix of a module: namespace (sub)packages,
        # i.e. directories of modules without __init__.py
        prefixes = {".".join(m.split(".")[:i]) for m in modules
                    for i in range(1, m.count(".") + 1)}

        def known(mod: str) -> bool:
            return mod in modules or mod in ext_modules or mod in prefixes

        def resolve(dots: int, module: str, importer_rel: str):
            """(absolute_module, status) with status in
            internal | external | missing | beyond-root."""
            if dots == 0:
                if known(module):
                    return module, "internal"
                parts = module.split(".")
                # internal-looking: a proper prefix is a regular module or
                # package of this root (namespace packages without
                # __init__.py, e.g. `google`, never count -- they are shared
                # with third-party distributions)
                for i in range(len(parts) - 1, 0, -1):
                    if ".".join(parts[:i]) in modules:
                        return module, "missing"
                return module, "external"
            pkg_parts = [x for x in module_of(importer_rel).split(".") if x]
            is_pkg = importer_rel.endswith("__init__.py")
            # `__init__.py` IS the package: one level fewer to walk up.
            up = dots - 1 if is_pkg else dots
            if up > len(pkg_parts):
                return "." * dots + module, "beyond-root"
            base = pkg_parts[: len(pkg_parts) - up] if up else pkg_parts
            abs_mod = ".".join(base + ([module] if module else []))
            if not abs_mod:
                # the root directory's own package (`from . import X` at the
                # top of a root declared at a package directory): resolved,
                # but it declares no module name, so there is no edge to keep
                return "", "root-package"
            return abs_mod, ("internal" if known(abs_mod) else "missing")

        resolve.module_of = module_of            # type: ignore[attr-defined]
        resolve.modules = modules                # type: ignore[attr-defined]
        resolve.exports = exports                # type: ignore[attr-defined]
        resolve.fingerprint = {                  # type: ignore[attr-defined]
            "source_roots": source_roots,
            "exports": exports,
            "ext_modules": sorted(ext_modules),
            "files": sorted(file_set),
        }
        return resolve

    def _source_roots(self, file_set: set[str], inner_of) -> list[str]:
        cfg = (self.config.get("resolve") or {}).get("source_roots", "auto")
        if isinstance(cfg, list):
            return sorted({str(x).strip("/") for x in cfg if str(x).strip("/")},
                          key=lambda s: (-len(s), s))
        if cfg in (None, False, "none"):
            return []
        inners = {inner_of(p) for p in file_set}
        found = set()
        for inner in inners:
            parts = inner.split("/")
            for i, part in enumerate(parts[:-1]):
                if part != "src":
                    continue
                sr = "/".join(parts[: i + 1])
                if sr + "/__init__.py" in inners:
                    continue  # `src` is itself a package: not a source root
                rest = parts[i + 1:]
                if len(rest) >= 2 and "/".join(parts[: i + 2]) + "/__init__.py" in inners:
                    found.add(sr)
        return sorted(found, key=lambda s: (-len(s), s))

    def _extension_modules(self, repo_root, prefix, source_roots) -> set[str]:
        """Module names provided by compiled/stub files (.pyx, .so, .pyi...):
        importing them is not an unresolved internal import."""
        if repo_root is None:
            return set()
        base = Path(repo_root) / prefix if prefix else Path(repo_root)
        if not base.is_dir():
            return set()
        out: set[str] = set()
        for p in base.rglob("*"):
            if not p.is_file() or not p.name.endswith(_EXT_MODULE_SUFFIXES):
                continue
            rel = p.relative_to(base).as_posix()
            if any(part in EXCLUDED_DIRS for part in rel.split("/")):
                continue
            stem = rel.split(".", 1)[0] if p.suffix in (".so", ".pyd") else rel.rsplit(".", 1)[0]
            for sr in source_roots:
                if stem.startswith(sr + "/"):
                    stem = stem[len(sr) + 1:]
                    break
            name = _module_name_from_inner(stem + ".py")
            if name:
                out.add(name)
        return out

    # ------------------------------------------------------------------ #
    def extract_file(self, rel_path: str, text: str, resolver: Callable):
        module_name = resolver.module_of(rel_path)  # type: ignore[attr-defined]
        try:
            tree = _parse(text)
        except (SyntaxError, ValueError) as exc:
            return self._fallback(rel_path, text, resolver, module_name, exc)

        deps: list[Dep] = []
        unresolved: list[Unresolved] = []
        known = getattr(resolver, "modules", set())
        exports = getattr(resolver, "exports", {})
        lines = text.splitlines()

        def raw_line(n: int) -> str:
            return lines[n - 1].strip()[:160] if 0 < n <= len(lines) else ""

        def add(dots: int, module: str, line: int, via: str = "import"):
            target, status = resolver(dots, module, rel_path)
            if status in ("missing", "beyond-root"):
                unresolved.append(Unresolved(rel_path, line, raw_line(line),
                                             "unresolved-internal"))
            if status != "beyond-root" and target:
                deps.append(Dep(target=target, line=line, via=via))
            return target, status

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    add(0, alias.name, node.lineno)
            elif isinstance(node, ast.ImportFrom):
                target, status = add(node.level or 0, node.module or "",
                                     node.lineno)
                if status == "beyond-root":
                    continue
                for alias in node.names:
                    if alias.name == "*":
                        for name in exports.get(target, []):
                            sub = f"{target}.{name}" if target else name
                            if sub in known:
                                deps.append(Dep(sub, node.lineno, "import"))
                        continue
                    # `from pkg import mod`: an imported NAME can be a
                    # submodule -- the usual way an __init__ re-exports one.
                    sub = f"{target}.{alias.name}" if target else alias.name
                    if sub in known:
                        deps.append(Dep(sub, node.lineno, "import"))
            elif isinstance(node, ast.Call):
                fn = node.func
                fname = (fn.attr if isinstance(fn, ast.Attribute)
                         else fn.id if isinstance(fn, ast.Name) else None)
                if fname not in _DYNAMIC_FUNCS or not node.args:
                    continue
                arg = node.args[0]
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    if arg.value and not arg.value.startswith("."):
                        add(0, arg.value, node.lineno, via="dynamic-import")
                else:
                    unresolved.append(Unresolved(rel_path, node.lineno,
                                                 raw_line(node.lineno), "dynamic"))

        deps = _dedupe(deps)
        metrics_v = _Metrics()
        metrics_v.visit(tree)
        fl = sorted(metrics_v.functions, key=lambda f: (f["line"], f["name"]))
        ff = FileFacts(path=rel_path, kind="module",
                       declares=[module_name] if module_name else [],
                       lines=count_lines(text), deps=deps,
                       metrics={"functions": len(fl), "function_list": fl})
        return ff, _dedupe_unres(unresolved)

    def _fallback(self, rel_path, text, resolver, module_name, exc):
        from ._python_regex_fallback import regex_imports

        deps: list[Dep] = []
        unresolved = [Unresolved(
            rel_path, int(getattr(exc, "lineno", None) or 1),
            f"{type(exc).__name__}: {getattr(exc, 'msg', str(exc))}"[:160],
            "parse-fallback")]
        known = getattr(resolver, "modules", set())
        for dots, module, names, line in regex_imports(text):
            target, status = resolver(dots, module, rel_path)
            if status == "beyond-root" or not target:
                continue
            deps.append(Dep(target, line, "import"))
            for name in names:
                sub = f"{target}.{name}"
                if sub in known:
                    deps.append(Dep(sub, line, "import"))
        ff = FileFacts(path=rel_path, kind="module",
                       declares=[module_name] if module_name else [],
                       lines=count_lines(text), deps=_dedupe(deps), metrics=None)
        return ff, unresolved


def _dedupe(deps: list[Dep]) -> list[Dep]:
    seen, out = set(), []
    for d in sorted(deps, key=lambda d: (d.line, d.target, d.via)):
        key = (d.target, d.line, d.via)
        if key not in seen:
            seen.add(key)
            out.append(d)
    return out


def _dedupe_unres(items: list[Unresolved]) -> list[Unresolved]:
    seen, out = set(), []
    for u in sorted(items, key=lambda u: (u.line, u.raw, u.reason)):
        key = (u.line, u.raw, u.reason)
        if key not in seen:
            seen.add(key)
            out.append(u)
    return out


#: v0.1.0 names, kept so that third-party code importing them keeps working.
PythonRegexExtractor = PythonExtractor
