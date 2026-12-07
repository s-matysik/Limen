"""PHP extractor.

The tokenizer (:func:`lexer.scan_php`) removes comments, the contents of
single/double-quoted strings, heredoc/nowdoc bodies and inline HTML before
anything is matched, so ``'http://x'`` no longer starts a comment and
``"class A extends B"`` inside a string is not a dependency.  ``#[...]`` is a
PHP 8 attribute, not a comment.

``use`` statements are parsed as statements, not single-line patterns:

* ``use A\\B;``, ``use A\\B as C;`` and several clauses in one statement
  (``use A\\B, C\\D as E;``) -- via ``use``;
* group use, including mixed kinds (``use A\\{B, function c, const D};``);
* ``use function`` / ``use const`` -- via ``use-function`` / ``use-const``
  (they import functions and constants, which no file "declares", so the
  engine never reports them as unresolved);
* ``use Trait;`` inside a class body -- a trait use, qualified through the
  file's aliases and namespace, via ``use-trait``;
* closures' ``use ($x)`` are not imports.

``extends`` / ``implements`` names are resolved with PHP's own rules: a
leading ``\\`` is fully qualified; otherwise the first segment goes through
the file's ``use`` aliases, else the current namespace is prepended.  Fully
qualified names used inline (``new \\App\\Models\\User``,
``\\App\\X::class``) are recorded via ``qualified-reference``.  Several
namespaces in one file are honoured.  Dynamic class construction is reported
as ``unresolved`` (``dynamic``).
"""
from __future__ import annotations

import re
from typing import Callable

from ..facts.model import Dep, FileFacts, Unresolved
from .base import ExtractorBase, count_lines
from .lexer import scan_php
from .regex_engine import find_unresolved, line_of, run_patterns

DEFAULT_PHP_CONFIG = {
    "unresolved": [
        {"regex": r"\bnew\s+\$\w+", "reason": "dynamic"},
        {"regex": r"['\"](?:[A-Za-z_][A-Za-z0-9_]*\\\\)+['\"]?\s*\.\s*\$", "reason": "dynamic"},
        {"regex": r"\bclass_exists\s*\(\s*\$", "reason": "dynamic"},
    ],
}

_NAME = r"\\?[A-Za-z_][A-Za-z0-9_]*(?:\\[A-Za-z_][A-Za-z0-9_]*)*"
_EVENTS = re.compile(
    r"[{};]|(?<![\w$>:\\])(class|interface|trait|enum|namespace|use|function|fn)\b")
_NS_RX = re.compile(r"\bnamespace\s+(" + _NAME + r")?\s*([;{])")
_SYMBOL_RX = re.compile(
    r"(?<![\w$>:\\])(?:(?:final|abstract|readonly)\s+)*"
    r"(class|interface|trait|enum)\s+([A-Za-z_]\w*)")
_EXTENDS_RX = re.compile(r"\bextends\s+(" + _NAME + r"(?:\s*,\s*" + _NAME + r")*)")
_IMPLEMENTS_RX = re.compile(r"\bimplements\s+(" + _NAME + r"(?:\s*,\s*" + _NAME + r")*)")
_FQN_RX = re.compile(r"(?<![\w\\$])\\([A-Za-z_]\w*(?:\\[A-Za-z_]\w*)+)")


class PhpExtractor(ExtractorBase):
    name = "php-lexer"
    languages = {"php"}
    default_config = DEFAULT_PHP_CONFIG

    def extract_file(self, rel_path: str, text: str, resolver: Callable):
        scan = scan_php(text)
        code = scan.code

        # --- namespaces (possibly several) and class-body regions --------- #
        ns_at: list[tuple[int, str]] = [(0, "")]
        for m in _NS_RX.finditer(code):
            ns_at.append((m.start(), (m.group(1) or "").lstrip("\\")))

        def namespace_at(pos: int) -> str:
            cur = ""
            for start, ns in ns_at:
                if start <= pos:
                    cur = ns
                else:
                    break
            return cur

        stack: list[str] = []
        pending = None
        use_sites: list[tuple[int, bool]] = []   # (offset, inside class body)
        for m in _EVENTS.finditer(code):
            tok = m.group(0)
            if tok == "{":
                stack.append(pending or "block")
                pending = None
            elif tok == "}":
                if stack:
                    stack.pop()
                pending = None
            elif tok == ";":
                pending = None
            elif tok in ("class", "interface", "trait", "enum"):
                pending = "class"
            elif tok == "namespace":
                pending = "namespace"
            elif tok in ("function", "fn"):
                pending = "function"
            elif tok == "use":
                use_sites.append((m.start(), bool(stack) and stack[-1] == "class"))

        deps: list[Dep] = []
        skip: list[tuple[int, int]] = []
        aliases_by_ns: dict[str, dict[str, str]] = {}

        def add(target: str, pos: int, via: str):
            target = target.strip().lstrip("\\")
            if target:
                deps.append(Dep(target=target, line=line_of(code, pos), via=via))

        # --- import `use` statements --------------------------------------- #
        trait_sites = []
        for pos, in_class in use_sites:
            end = code.find(";", pos)
            brace = code.find("{", pos)
            if in_class:
                stop = min(x for x in (end, brace, len(code)) if x >= 0)
                trait_sites.append((pos, code[pos + 3: stop]))
                continue
            after = code[pos + 3: pos + 64].lstrip()
            if after.startswith("("):
                continue  # closure `use ($x)`
            if end < 0:
                continue
            stmt = code[pos + 3: end]
            skip.append((pos, end))
            ns = namespace_at(pos)
            amap = aliases_by_ns.setdefault(ns, {})
            for target, alias, via in _parse_use(stmt):
                amap[alias] = target
                add(target, pos, via)

        def qualify(name: str, pos: int) -> str:
            name = name.strip()
            if name.startswith("\\"):
                return name[1:]
            ns = namespace_at(pos)
            amap = aliases_by_ns.get(ns, {})
            first, _, rest = name.partition("\\")
            if first in amap:
                return amap[first] + ("\\" + rest if rest else "")
            if name.lower().startswith("namespace\\"):
                name = name[len("namespace\\"):]
            return f"{ns}\\{name}" if ns else name

        for pos, body in trait_sites:
            for raw in body.split(","):
                raw = raw.strip()
                if re.fullmatch(_NAME, raw):
                    add(qualify(raw, pos), pos, "use-trait")
            skip.append((pos, pos + 3 + len(body)))

        # --- declarations ---------------------------------------------------- #
        declares: list[str] = []
        kind = "file"
        for m in _SYMBOL_RX.finditer(code):
            if code[max(0, m.start() - 4): m.start()].rstrip().endswith("new"):
                continue  # anonymous class: `new class ... {}`
            kind = m.group(1)
            ns = namespace_at(m.start())
            declares.append(f"{ns}\\{m.group(2)}" if ns else m.group(2))

        # --- extends / implements ------------------------------------------- #
        for rx, via in ((_EXTENDS_RX, "extends"), (_IMPLEMENTS_RX, "implements")):
            for m in rx.finditer(code):
                skip.append(m.span())
                for raw in m.group(1).split(","):
                    add(qualify(raw, m.start(1)), m.start(1), via)

        # --- inline fully qualified names ------------------------------------ #
        def skipped(p: int) -> bool:
            return any(a <= p < b for a, b in skip)

        for m in _FQN_RX.finditer(code):
            if skipped(m.start()):
                continue
            add(m.group(1), m.start(), "qualified-reference")

        # --- user-configured extra patterns (on code only) ------------------- #
        for match in run_patterns(code, self.config.get("patterns", [])):
            deps.append(Dep(match.target, match.line, match.via))

        unresolved = [Unresolved(rel_path, line, raw, reason)
                      for line, raw, reason in
                      find_unresolved(scan.code_with_strings,
                                      self.config.get("unresolved", []))]

        seen, uniq = set(), []
        for d in deps:
            key = (d.target, d.line, d.via)
            if key not in seen:
                seen.add(key)
                uniq.append(d)
        ff = FileFacts(path=rel_path, kind=kind, declares=declares,
                       lines=count_lines(text), deps=uniq)
        return ff, unresolved


def _parse_use(stmt: str):
    """(target, alias, via) for every clause of a top-level use statement."""
    stmt = " ".join(stmt.split())
    via = "use"
    low = stmt.lower()
    if low.startswith("function "):
        via, stmt = "use-function", stmt[9:]
    elif low.startswith("const "):
        via, stmt = "use-const", stmt[6:]
    out = []
    if "{" in stmt:
        prefix, _, rest = stmt.partition("{")
        prefix = prefix.strip().rstrip("\\").lstrip("\\")
        body = rest.rsplit("}", 1)[0]
        for clause in body.split(","):
            clause = clause.strip()
            if not clause:
                continue
            cvia = via
            cl = clause.lower()
            if cl.startswith("function "):
                cvia, clause = "use-function", clause[9:].strip()
            elif cl.startswith("const "):
                cvia, clause = "use-const", clause[6:].strip()
            name, alias = _split_alias(clause)
            if name:
                out.append((f"{prefix}\\{name}", alias, cvia))
        return out
    for clause in stmt.split(","):
        name, alias = _split_alias(clause.strip())
        if name:
            out.append((name.lstrip("\\"), alias, via))
    return out


def _split_alias(clause: str):
    m = re.fullmatch(r"(" + _NAME + r")(?:\s+as\s+([A-Za-z_]\w*))?", clause.strip(),
                     re.IGNORECASE)
    if not m:
        return None, None
    name = m.group(1).lstrip("\\")
    return name, m.group(2) or name.rsplit("\\", 1)[-1]


#: v0.1.0 name, kept so that third-party code importing it keeps working.
PhpRegexExtractor = PhpExtractor
