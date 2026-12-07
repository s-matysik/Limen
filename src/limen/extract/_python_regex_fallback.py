"""Regex import scanner used ONLY for files that ``ast`` cannot parse.

This is the v0.1.0 extractor logic, kept as a degraded mode for Python 2
sources or syntax newer than the running interpreter.  It strips ``#``
comments but cannot tell code from string literals, so its use is always
reported (``parse-fallback`` -> ``extractor-fallback`` warning).
"""
from __future__ import annotations

import re

_COMMENT_RX = re.compile(r"#[^\n]*")
# Indentation is spaces and tabs only: `\s` would match newlines under
# MULTILINE and shift the reported line number.
_IMPORT_RX = re.compile(r"^[ \t]*import\s+([\w\., ]+)", re.MULTILINE)
_FROM_RX = re.compile(r"^[ \t]*from\s+(\.*)([\w\.]*)\s+import\b", re.MULTILINE)


def _blank(m: re.Match) -> str:
    return "".join(ch if ch == "\n" else " " for ch in m.group(0))


def _imported_names(text: str, pos: int) -> list[str]:
    """Names after `import` in a from-import starting at `pos`: handles a
    parenthesised list across lines and backslash continuations."""
    rest = text[pos:]
    s = rest.lstrip(" \t")
    if s.startswith("("):
        body = s[1:s.find(")")] if ")" in s else s[1:]
    else:
        body = ""
        for ln in rest.split("\n"):
            body += ln
            if not ln.rstrip().endswith("\\"):
                break
            body = body.rstrip()[:-1] + " "
    out = []
    for part in body.replace("\n", " ").split(","):
        nm = part.strip().split(" as ")[0].strip()
        if nm and nm != "*" and nm.isidentifier():
            out.append(nm)
    return out


def regex_imports(text: str) -> list[tuple[int, str, list[str], int]]:
    """(dots, module, imported_names, line) for every import statement."""
    stripped = _COMMENT_RX.sub(_blank, text)
    out: list[tuple[int, str, list[str], int]] = []
    for m in _IMPORT_RX.finditer(stripped):
        line = stripped.count("\n", 0, m.start()) + 1
        for part in m.group(1).split(","):
            mod = part.strip().split(" as ")[0].strip()
            if mod:
                out.append((0, mod, [], line))
    for m in _FROM_RX.finditer(stripped):
        line = stripped.count("\n", 0, m.start()) + 1
        out.append((len(m.group(1)), m.group(2),
                    _imported_names(stripped, m.end()), line))
    return out
