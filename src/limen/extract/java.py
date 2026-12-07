"""Java extractor.

Comments, string/char literals and text blocks are removed by the tokenizer
(:func:`lexer.scan_java`) before anything is matched, so an ``import`` inside a
text block or a class name inside a string is not a dependency.

Declares: ``package a.b;`` + every ``class|interface|enum|record C`` -> FQCN
``a.b.C``.  Dependencies:

* ``import a.b.C;`` and ``import static a.b.C.m;`` (-> ``a.b.C``), via
  ``import``;
* **same-package references**: a simple name used in code that names a class
  declared by another file of the same package (Java needs no import for
  those), via ``same-package``;
* **inline fully qualified references** (``com.acme.infra.Db.open()``), via
  ``qualified-reference``, when the package is declared in this root or
  starts with a common top-level domain (``java``, ``javax``, ``jakarta``,
  ``org``, ``com``, ``net``, ``io``, ...);
* for a wildcard import of a package declared in this root
  (``import com.acme.billing.*;``), every class of that package used in code,
  via ``import``.

A wildcard import of a package that is *not* in the root (``java.util.*``)
cannot be resolved to concrete types and is reported as ``unresolved``
(``wildcard-import``), as is ``Class.forName`` (``dynamic``).  An import whose
package is declared inside the contract but whose class no file declares is
reported by the engine as ``unresolved-internal``.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Callable, Optional

from ..facts.model import Dep, FileFacts, Unresolved
from ..spec.model import RootSpec
from .base import ExtractorBase, count_lines
from .lexer import scan_java
from .regex_engine import find_unresolved, line_of, run_patterns

DEFAULT_JAVA_CONFIG = {
    "unresolved": [
        {"regex": r"\bClass\.forName\s*\(", "reason": "dynamic"},
    ],
}

_PACKAGE_RX = re.compile(r"^\s*package\s+([\w.]+)\s*;", re.MULTILINE)
_SYMBOL_RX = re.compile(r"^\s*(?:@\w+(?:\([^)]*\))?\s+)*"
                        r"(?:public\s+|protected\s+|private\s+|final\s+|abstract\s+"
                        r"|sealed\s+|non-sealed\s+|static\s+|strictfp\s+)*"
                        r"(class|interface|enum|record|@interface)\s+(\w+)",
                        re.MULTILINE)
_IMPORT_RX = re.compile(r"^\s*import\s+(static\s+)?([A-Za-z_][\w.]*?)(\.\*)?\s*;",
                        re.MULTILINE)
_UPPER_IDENT = re.compile(r"(?<![\w.$@])([A-Z][A-Za-z0-9_$]*)\b")
_QUALIFIED = re.compile(r"(?<![\w.$])((?:[a-z_][\w$]*\.)+)([A-Z][\w$]*)")
_TLDS = {"java", "javax", "jakarta", "org", "com", "net", "io", "edu", "gov",
         "android", "androidx", "kotlin", "scala", "sun", "jdk", "lombok",
         "de", "fr", "uk", "nl", "ch", "eu", "dev", "app", "ai", "me", "co"}
_NOT_PACKAGES = {"this", "super"}


def _declared(code: str):
    m = _PACKAGE_RX.search(code)
    package = m.group(1) if m else ""
    syms = [(sm.group(1), sm.group(2)) for sm in _SYMBOL_RX.finditer(code)]
    return package, syms


class JavaExtractor(ExtractorBase):
    name = "java-lexer"
    languages = {"java"}
    default_config = DEFAULT_JAVA_CONFIG

    def make_resolver(self, root: RootSpec, file_set: set[str],
                      repo_root: Optional[Path] = None,
                      read: Optional[Callable[[str], Optional[str]]] = None
                      ) -> Callable:
        """Pre-pass: the classes of every package of this root."""
        by_package: dict[str, set[str]] = {}
        if read is not None:
            for rel in sorted(file_set):
                text = read(rel)
                if not text:
                    continue
                package, syms = _declared(scan_java(text).code)
                for _kind, name in syms:
                    by_package.setdefault(package, set()).add(name)

        def resolve(_spec):
            return None

        resolve.by_package = by_package  # type: ignore[attr-defined]
        resolve.fingerprint = {          # type: ignore[attr-defined]
            p: sorted(v) for p, v in sorted(by_package.items())}
        return resolve

    def extract_file(self, rel_path: str, text: str, resolver: Callable):
        scan = scan_java(text)
        code = scan.code
        by_package: dict[str, set[str]] = getattr(resolver, "by_package", {}) or {}

        package, syms = _declared(code)
        declares = sorted({f"{package}.{name}" if package else name
                           for _k, name in syms})
        kind = syms[-1][0] if syms else "file"
        if kind == "@interface":
            kind = "interface"
        own = {name for _k, name in syms}

        deps: list[Dep] = []
        unresolved: list[Unresolved] = []
        seen: set[tuple[str, int, str]] = set()

        def add(target: str, line: int, via: str):
            key = (target, line, via)
            if key not in seen:
                seen.add(key)
                deps.append(Dep(target=target, line=line, via=via))

        # spans that are statements, not code references
        skip: list[tuple[int, int]] = []
        m = _PACKAGE_RX.search(code)
        if m:
            skip.append(m.span())
        imported_simple: set[str] = set()
        wildcard_internal: list[str] = []
        for im in _IMPORT_RX.finditer(code):
            skip.append(im.span())
            line = line_of(code, im.start(2))
            name, star, static = im.group(2), im.group(3), im.group(1)
            if star:
                if not static and name in by_package:
                    wildcard_internal.append(name)
                else:
                    unresolved.append(Unresolved(rel_path, line,
                                                 _line_text(code, im.start()),
                                                 "wildcard-import"))
                continue
            if static:
                name = name.rsplit(".", 1)[0]   # import static a.b.C.m -> a.b.C
            add(name, line, "import")
            imported_simple.add(name.rsplit(".", 1)[-1])

        def skipped(pos: int) -> bool:
            return any(a <= pos < b for a, b in skip)

        # inline fully qualified references
        for qm in _QUALIFIED.finditer(code):
            if skipped(qm.start()):
                continue
            pkg = qm.group(1)[:-1]
            first = pkg.split(".", 1)[0]
            if first in _NOT_PACKAGES or "." not in pkg and pkg not in by_package:
                continue
            if pkg in by_package or first in _TLDS:
                add(f"{pkg}.{qm.group(2)}", line_of(code, qm.start()),
                    "qualified-reference")
                skip.append(qm.span())

        # same-package and internal-wildcard references by simple name
        same = (by_package.get(package, set()) - own) - imported_simple
        wild = {}
        for pkg in wildcard_internal:
            for nm in by_package.get(pkg, ()):
                if nm not in imported_simple and nm not in own:
                    wild.setdefault(nm, pkg)
        if same or wild:
            first_use: dict[str, int] = {}
            for um in _UPPER_IDENT.finditer(code):
                nm = um.group(1)
                if nm in first_use or skipped(um.start()):
                    continue
                if nm in same or nm in wild:
                    first_use[nm] = line_of(code, um.start())
            for nm, line in sorted(first_use.items(), key=lambda kv: (kv[1], kv[0])):
                if nm in same:
                    add(f"{package}.{nm}" if package else nm, line, "same-package")
                else:
                    add(f"{wild[nm]}.{nm}", line, "import")

        # user-configured extra patterns run on code only
        for match in run_patterns(code, self.config.get("patterns", [])):
            add(match.target, match.line, match.via)

        for line, raw, reason in find_unresolved(code, self.config.get("unresolved", [])):
            unresolved.append(Unresolved(rel_path, line, raw, reason))

        ff = FileFacts(path=rel_path, kind=kind, declares=declares,
                       lines=count_lines(text), deps=deps)
        return ff, unresolved


def _line_text(text: str, pos: int) -> str:
    start = text.rfind("\n", 0, pos) + 1
    end = text.find("\n", pos)
    return text[start: end if end >= 0 else len(text)].strip()[:160]


#: v0.1.0 name, kept so that third-party code importing it keeps working.
JavaRegexExtractor = JavaExtractor
