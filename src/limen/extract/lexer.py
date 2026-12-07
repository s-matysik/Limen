"""Small, tokenizer-aware scanners for the C-family languages.

v0.1.0 removed comments with regular expressions (``//[^\\n]*``,
``/\\*.*?\\*/``) that did not know about string literals, so a URL in a string
(``'https://x'``) or a glob (``'src/*'``) swallowed the code after it, and an
``import`` written inside a string or template literal was taken for a real
one.  The scanners below walk the text once, character by character, and tell
comments, string/template/regex literals and code apart.

Each scanner returns a :class:`Scan`:

``code``
    the text with comments **and** the contents of every literal replaced by
    spaces (quotes are kept, newlines are kept, so offsets and line numbers are
    unchanged).  Dependency patterns run on this text and therefore can never
    match inside a comment or a literal.
``strings``
    the literals, with their offset, line and decoded value -- the JS
    extractor reads import specifiers from here.
``code_with_strings``
    comments removed, literals intact (PHP dynamic-construction detectors look
    *into* strings such as ``'App\\\\Foo\\\\' . $x``).

The scanners are deliberately forgiving: a quote that is not closed before the
end of its line is treated as a stray character (JSX text such as
``<p>Don't</p>``), so one oddity never blanks the rest of a file.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

__all__ = ["Scan", "StringLit", "scan_js", "scan_php", "scan_java", "line_of"]


@dataclass(frozen=True)
class StringLit:
    start: int      # offset of the opening quote
    end: int        # offset just past the closing quote
    value: str
    quote: str      # ' " ` or a heredoc marker
    line: int
    static: bool = True   # False for a template literal with ${...}


@dataclass
class Scan:
    code: str
    code_with_strings: str
    strings: list[StringLit] = field(default_factory=list)

    def string_at(self, offset: int):
        for s in self.strings:
            if s.start == offset:
                return s
        return None


def line_of(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


class _Lines:
    """O(log n) offset -> line lookup (``text.count`` from 0 on every literal
    made scanning quadratic)."""

    def __init__(self, text: str):
        import bisect
        self._bisect = bisect.bisect_right
        self._nl = [i for i, ch in enumerate(text) if ch == "\n"] if "\n" in text else []

    def __call__(self, _text: str, pos: int) -> int:
        return self._bisect(self._nl, pos - 1) + 1


def _blank(buf: list[str], start: int, end: int) -> None:
    for k in range(start, end):
        if buf[k] != "\n":
            buf[k] = " "


_SIMPLE_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "0": "\0",
                   "'": "'", '"': '"', "\\": "\\", "`": "`"}


def _unescape(raw: str) -> str:
    out, i = [], 0
    while i < len(raw):
        c = raw[i]
        if c == "\\" and i + 1 < len(raw):
            out.append(_SIMPLE_ESCAPES.get(raw[i + 1], raw[i + 1]))
            i += 2
        else:
            out.append(c)
            i += 1
    return "".join(out)


def _quoted(text: str, i: int, q: str, multiline: bool = False):
    """End offset (past the closing quote) of a literal opened at ``i``, or
    None when it is not closed on this line (``multiline`` lifts that)."""
    n = len(text)
    j = i + 1
    while j < n:
        c = text[j]
        if c == "\\":
            j += 2
            continue
        if c == q:
            return j + 1
        if c == "\n" and not multiline:
            return None
        j += 1
    return None


# --------------------------------------------------------------------------- #
# JavaScript / TypeScript
# --------------------------------------------------------------------------- #

_JS_REGEX_PRECEDERS = set("(,=:[!&|?{};+-*%<>~^")
_JS_REGEX_KEYWORDS = {"return", "typeof", "case", "do", "else", "in",
                      "instanceof", "new", "void", "delete", "throw", "yield",
                      "await", "of"}
_JS_INTEREST = re.compile(r"[/'\"`{}]")
_JS_INTEREST_PLAIN = re.compile(r"[/'\"`]")


def _prev_token(buf: list[str], i: int) -> str:
    """Last significant token before offset i in the (blanked) buffer."""
    j = i - 1
    while j >= 0 and buf[j].isspace():
        j -= 1
    if j < 0:
        return ""
    ch = buf[j]
    if ch.isalnum() or ch in "_$":
        k = j
        while k >= 0 and (buf[k].isalnum() or buf[k] in "_$"):
            k -= 1
        word = "".join(buf[k + 1: j + 1])
        return word if not word[0].isdigit() else "num"
    if ch in "'\"`":
        return "str"
    return ch


def scan_js(text: str) -> Scan:
    line_of = _Lines(text)  # noqa: F811
    n = len(text)
    code = list(text)
    with_strings = list(text)
    strings: list[StringLit] = []
    tmpl: list[int] = []      # open-brace counters of the ${ ... } being scanned
    i = 0

    def template_part(j: int):
        """Scan template text from j; (next_offset, finished)."""
        while j < n:
            k = text.find("`", j)
            d = text.find("${", j)
            b = text.find("\\", j)
            cands = [x for x in (k, d, b) if x >= 0]
            if not cands:
                return n, True
            x = min(cands)
            if x == b:
                j = b + 2
                continue
            if x == k:
                return k + 1, True
            return d + 2, False
        return n, True

    while i < n:
        m = (_JS_INTEREST if tmpl else _JS_INTEREST_PLAIN).search(text, i)
        if not m:
            break
        i = m.start()
        c = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if c == "/" and nxt == "/":
            j = text.find("\n", i)
            j = n if j < 0 else j
            _blank(code, i, j)
            _blank(with_strings, i, j)
            i = j
            continue
        if c == "/" and nxt == "*":
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
            _blank(code, i, j)
            _blank(with_strings, i, j)
            i = j
            continue
        if c in "'\"":
            j = _quoted(text, i, c)
            if j is None:            # stray quote (JSX text): skip it
                i += 1
                continue
            strings.append(StringLit(i, j, _unescape(text[i + 1: j - 1]), c,
                                     line_of(text, i)))
            _blank(code, i + 1, j - 1)
            i = j
            continue
        if c == "`":
            j, finished = template_part(i + 1)
            if finished:
                strings.append(StringLit(i, j, _unescape(text[i + 1: j - 1]),
                                         "`", line_of(text, i)))
                _blank(code, i + 1, j - 1)
            else:
                strings.append(StringLit(i, j, "", "`", line_of(text, i),
                                         static=False))
                _blank(code, i + 1, j - 2)
                tmpl.append(0)
            i = j
            continue
        if c == "{":
            if tmpl:
                tmpl[-1] += 1
            i += 1
            continue
        if c == "}":
            if tmpl and tmpl[-1] == 0:
                tmpl.pop()
                j, finished = template_part(i + 1)
                _blank(code, i + 1, j - (1 if finished else 2))
                if not finished:
                    tmpl.append(0)
                i = j
                continue
            if tmpl:
                tmpl[-1] -= 1
            i += 1
            continue
        # c == "/" : regex literal or division
        prev = _prev_token(code, i)
        if prev == "" or prev in _JS_REGEX_PRECEDERS or prev in _JS_REGEX_KEYWORDS:
            j = _js_regex_end(text, i)
            if j is not None:
                _blank(code, i + 1, j)
                i = j + 1
                continue
        i += 1
    return Scan("".join(code), "".join(with_strings), strings)


def _js_regex_end(text: str, i: int):
    """Offset of the closing '/' of a regex literal at i (flags not included),
    or None when the line ends first (then it was a division)."""
    n = len(text)
    j = i + 1
    in_class = False
    while j < n:
        c = text[j]
        if c == "\n":
            return None
        if c == "\\":
            j += 2
            continue
        if c == "[":
            in_class = True
        elif c == "]":
            in_class = False
        elif c == "/" and not in_class:
            return j
        j += 1
    return None


# --------------------------------------------------------------------------- #
# Java
# --------------------------------------------------------------------------- #

_JAVA_INTEREST = re.compile(r"[/\"']")


def scan_java(text: str) -> Scan:
    line_of = _Lines(text)  # noqa: F811
    n = len(text)
    code = list(text)
    with_strings = list(text)
    strings: list[StringLit] = []
    i = 0
    while i < n:
        m = _JAVA_INTEREST.search(text, i)
        if not m:
            break
        i = m.start()
        c = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if c == "/" and nxt == "/":
            j = text.find("\n", i)
            j = n if j < 0 else j
            _blank(code, i, j)
            _blank(with_strings, i, j)
            i = j
            continue
        if c == "/" and nxt == "*":
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
            _blank(code, i, j)
            _blank(with_strings, i, j)
            i = j
            continue
        if c == "/":
            i += 1
            continue
        if text.startswith('"""', i):             # text block (Java 15+)
            j = text.find('"""', i + 3)
            while j > 0 and text[j - 1] == "\\":
                j = text.find('"""', j + 1)
            j = n if j < 0 else j + 3
            strings.append(StringLit(i, j, text[i + 3: max(i + 3, j - 3)], '"""',
                                     line_of(text, i)))
            _blank(code, i + 3, max(i + 3, j - 3))
            i = j
            continue
        j = _quoted(text, i, c)
        if j is None:
            i += 1
            continue
        strings.append(StringLit(i, j, _unescape(text[i + 1: j - 1]), c,
                                 line_of(text, i)))
        _blank(code, i + 1, j - 1)
        i = j
    return Scan("".join(code), "".join(with_strings), strings)


# --------------------------------------------------------------------------- #
# PHP
# --------------------------------------------------------------------------- #

_PHP_OPEN = re.compile(r"<\?(?:php\b|=)?", re.IGNORECASE)
_HEREDOC = re.compile(r"<<<[ \t]*(['\"]?)([A-Za-z_]\w*)\1[ \t]*\r?\n")
_PHP_INTEREST = re.compile(r"[?/#'\"<]")


def scan_php(text: str) -> Scan:
    """Inline HTML outside ``<?php ... ?>`` is blanked as well: it is not code.
    ``#[...]`` is a PHP 8 attribute, not a comment."""
    line_of = _Lines(text)  # noqa: F811
    n = len(text)
    code = list(text)
    with_strings = list(text)
    strings: list[StringLit] = []
    i = 0
    in_php = False
    while i < n:
        if not in_php:
            m = _PHP_OPEN.search(text, i)
            j = m.start() if m else n
            _blank(code, i, j)
            _blank(with_strings, i, j)
            if not m:
                break
            _blank(code, m.start(), m.end())
            in_php = True
            i = m.end()
            continue
        m = _PHP_INTEREST.search(text, i)
        if not m:
            break
        i = m.start()
        c = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if c == "?":
            if nxt == ">":
                in_php = False
                i += 2
            else:
                i += 1
            continue
        if (c == "/" and nxt == "/") or (c == "#" and nxt != "["):
            j = i
            while j < n and text[j] != "\n" and not text.startswith("?>", j):
                j += 1
            _blank(code, i, j)
            _blank(with_strings, i, j)
            i = j
            continue
        if c == "/" and nxt == "*":
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
            _blank(code, i, j)
            _blank(with_strings, i, j)
            i = j
            continue
        if c == "<":
            hm = _HEREDOC.match(text, i) if text.startswith("<<<", i) else None
            if hm:
                ident = hm.group(2)
                end_rx = re.compile(r"^[ \t]*" + re.escape(ident) + r"\b", re.MULTILINE)
                e = end_rx.search(text, hm.end())
                body_end = e.start() if e else n
                j = e.end() if e else n
                strings.append(StringLit(i, j, text[hm.end(): body_end], "<<<",
                                         line_of(text, i)))
                _blank(code, hm.end(), body_end)
                i = j
                continue
            i += 1
            continue
        if c in "'\"":
            j = _quoted(text, i, c, multiline=True)
            if j is None:
                j = n
            strings.append(StringLit(i, j, text[i + 1: max(i + 1, j - 1)], c,
                                     line_of(text, i)))
            _blank(code, i + 1, max(i + 1, j - 1))
            i = j
            continue
        i += 1
    return Scan("".join(code), "".join(with_strings), strings)
