"""JavaScript/TypeScript extractor.

Imports are read from the token stream produced by :func:`lexer.scan_js`, not
from the raw text: a string literal is an import specifier only when it
follows ``from``, a bare ``import``, ``import(`` or ``require(``.  An import
written inside a string or template literal, or a ``//`` inside a URL, can no
longer create or remove a dependency.

Specifiers are resolved, deterministically, to repo-relative files:

1. explicit ``extractors.js.resolve.alias`` entries;
2. ``compilerOptions.paths`` and ``baseUrl`` of the nearest ``tsconfig.json``
   / ``jsconfig.json`` (comments and trailing commas allowed; relative
   ``extends`` followed);
3. packages of the repository's own workspaces (``package.json``
   ``workspaces``, ``pnpm-workspace.yaml``), through their ``exports`` map
   (subpaths, ``*`` patterns, conditions), else ``source``/``module``/
   ``main``/``types``, else ``index``; a build-output target that is not in the
   tree (``dist/``, ``build/``, ``lib/``) is retried under ``src/``;
4. relative (``./``, ``../``) and root-absolute (``/``) specifiers;
5. the default alias ``@/`` -> ``src/`` (v0.1.0 behaviour) when no tsconfig
   path matched.

Probing tries the exact path, the configured extensions, index files, and the
TypeScript ESM convention (``./x.js`` written for ``./x.ts``).  A specifier
that matched an alias, a ``paths`` pattern, a workspace package or a relative
path but resolves to no file is reported as ``unresolved`` (reason
``unresolved-path``); only bare third-party package names stay external
dependency targets.
"""
from __future__ import annotations

import json
import os
import posixpath
import re
from pathlib import Path
from typing import Callable, Optional

from ..facts.cache import FactsCache as _Cache
from ..facts.model import Dep, FileFacts, Unresolved
from ..spec.model import RootSpec
from .base import EXCLUDED_DIRS, ExtractorBase, count_lines
from .lexer import scan_js
from .regex_engine import find_unresolved

DEFAULT_JS_CONFIG = {
    "resolve": {
        "alias": {"@/": "src/"},
        # v0.1.0 order first, so existing trees resolve exactly as before
        "extensions": [".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts"],
        "index_files": ["index.js", "index.jsx", "index.ts", "index.tsx",
                        "index.mjs", "index.cjs"],
        "tsconfig": "auto",
        "workspaces": True,
    },
}

_TS_ESM_SWAP = {".js": (".ts", ".tsx"), ".jsx": (".tsx",), ".mjs": (".mts",),
                ".cjs": (".cts",)}
_CONDITIONS = ("source", "import", "module", "default", "require", "node",
               "browser", "types")
_BUILD_DIRS = ("dist/", "build/", "lib/", "out/", "esm/", "cjs/")


# --------------------------------------------------------------------------- #
# JSON with comments (tsconfig) -- comments are removed with the tokenizer, so
# "//" inside a string such as a URL survives.
# --------------------------------------------------------------------------- #

def load_jsonc(text: str):
    scan = scan_js(text)
    out = list(scan.code_with_strings)
    stripped = "".join(out)
    stripped = re.sub(r",(\s*[}\]])", r"\1", stripped)
    return json.loads(stripped)


class JsExtractor(ExtractorBase):
    name = "js-lexer"
    languages = {"js"}
    default_config = DEFAULT_JS_CONFIG

    def __init__(self, config: Optional[dict] = None):
        super().__init__(config)
        self.user_aliases = dict(((config or {}).get("resolve") or {}).get("alias") or {})

    # ------------------------------------------------------------------ #
    def make_resolver(self, root: RootSpec, file_set: set[str],
                      repo_root: Optional[Path] = None,
                      read: Optional[Callable[[str], Optional[str]]] = None
                      ) -> Callable:
        cfg = self.config.get("resolve", {})
        exts = list(cfg.get("extensions", []))
        indexes = list(cfg.get("index_files", []))
        prefix = root.prefix
        repo_prefix = f"{root.repo}/" if root.repo else ""
        user_aliases = sorted(self.user_aliases.items(), key=lambda kv: (-len(kv[0]), kv[0]))
        default_aliases = sorted(((k, v) for k, v in (cfg.get("alias") or {}).items()
                                  if k not in self.user_aliases),
                                 key=lambda kv: (-len(kv[0]), kv[0]))
        read = read or (lambda rel: None)
        disk = self._disk_files(repo_root)
        fingerprint: dict = {"files": sorted(file_set),
                             "disk": _Cache.content_hash("\n".join(sorted(disk)).encode())}

        def probe(candidate: str) -> Optional[str]:
            candidate = posixpath.normpath(candidate)
            if candidate.startswith("./"):
                candidate = candidate[2:]
            if candidate in file_set:
                return candidate
            for ext in exts:
                if candidate + ext in file_set:
                    return candidate + ext
            stem, ext = posixpath.splitext(candidate)
            for alt in _TS_ESM_SWAP.get(ext, ()):
                if stem + alt in file_set:
                    return stem + alt
            for idx in indexes:
                hit = posixpath.join(candidate, idx)
                if hit in file_set:
                    return hit
            return None

        # ---- tsconfig / jsconfig -------------------------------------- #
        configs = self._tsconfigs(cfg.get("tsconfig", "auto"), repo_root, prefix,
                                  read, fingerprint)

        def nearest_config(importer: str):
            d = posixpath.dirname(importer)
            while True:
                if d in configs:
                    return configs[d]
                if not d:
                    return None
                d = posixpath.dirname(d)

        # ---- workspaces ------------------------------------------------ #
        packages = (self._workspace_packages(repo_root, prefix, read, fingerprint)
                    if cfg.get("workspaces", True) else {})
        pkg_names = sorted(packages, key=lambda s: (-len(s), s))

        def resolve_workspace(spec: str):
            for name in pkg_names:
                if spec == name or spec.startswith(name + "/"):
                    pkg = packages[name]
                    sub = "." + spec[len(name):]
                    for cand in _package_targets(pkg, sub):
                        hit = probe(posixpath.join(pkg["dir"], cand))
                        if hit:
                            return ("file", hit)
                    return miss(spec, posixpath.join(pkg["dir"], sub))
            return None

        def on_disk(candidate: str) -> Optional[str]:
            """An existing file that is not a source of this root (an asset,
            a JSON file, a file under a directory no root scans)."""
            candidate = posixpath.normpath(candidate)
            for c in [candidate] + [candidate + e for e in exts] + \
                     [posixpath.join(candidate, i) for i in indexes]:
                if c in disk:
                    return c
            return None

        def miss(spec: str, attempted: str):
            """Classify a specifier that matched no source file.  Outside the
            repository (an absolute or `../`-escaping path, e.g. a container
            mount in a tsconfig) or an existing non-source file -> an edge that
            leaves the contract, like a package; otherwise a genuine miss."""
            norm = posixpath.normpath(attempted)
            if norm.startswith("/") or norm == ".." or norm.startswith("../"):
                return ("external", spec)
            hit = on_disk(norm)
            if hit:
                return ("external", hit)
            return ("missing", norm)

        def resolve(spec: str, importer_rel: str):
            """('file', repo_rel_path) | ('external', spec) | ('missing', attempted)."""
            for alias, replacement in user_aliases:
                if spec.startswith(alias):
                    attempted = repo_prefix + replacement + spec[len(alias):]
                    hit = probe(attempted)
                    return ("file", hit) if hit else miss(spec, attempted)
            if spec.startswith("./") or spec.startswith("../") or spec in (".", ".."):
                base = posixpath.dirname(importer_rel)
                attempted = posixpath.normpath(posixpath.join(base, spec))
                hit = probe(attempted)
                return ("file", hit) if hit else miss(spec, attempted)
            if spec.startswith("/"):
                attempted = prefix + spec
                hit = probe(attempted)
                return ("file", hit) if hit else miss(spec, attempted)
            conf = nearest_config(importer_rel)
            if conf is not None:
                matched = _match_paths(conf.get("paths") or {}, spec)
                if matched is not None:
                    attempts = [posixpath.join(conf["paths_base"], s) for s in matched]
                    for a in attempts:
                        hit = probe(a)
                        if hit:
                            return ("file", hit)
                    return miss(spec, attempts[0]) if attempts else ("missing", spec)
                if conf.get("base_url") is not None:
                    hit = probe(posixpath.join(conf["base_url"], spec))
                    if hit:
                        return ("file", hit)
            ws = resolve_workspace(spec)
            if ws is not None:
                return ws
            for alias, replacement in default_aliases:
                if spec.startswith(alias):
                    attempted = repo_prefix + replacement + spec[len(alias):]
                    hit = probe(attempted)
                    return ("file", hit) if hit else miss(spec, attempted)
            return ("external", spec)

        resolve.fingerprint = fingerprint  # type: ignore[attr-defined]
        return resolve

    # ------------------------------------------------------------------ #
    @staticmethod
    def _disk_files(repo_root: Optional[Path]) -> set[str]:
        if repo_root is None:
            return set()
        out = set()
        root = Path(repo_root)
        seen_real: set[str] = set()
        # follow symlinked directories, as discover_files does, without cycles
        for dirpath, dirnames, filenames in os.walk(root, followlinks=True):
            real = os.path.realpath(dirpath)
            if real in seen_real:
                dirnames[:] = []
                continue
            seen_real.add(real)
            dirnames[:] = sorted(d for d in dirnames if d not in EXCLUDED_DIRS)
            rel = Path(dirpath).relative_to(root).as_posix()
            for fn in filenames:
                out.add(fn if rel == "." else f"{rel}/{fn}")
        return out

    @staticmethod
    def _walk(repo_root: Optional[Path], prefix: str, names: tuple[str, ...]) -> list[str]:
        if repo_root is None:
            return []
        base = Path(repo_root) / prefix if prefix else Path(repo_root)
        out = []
        # ancestors of the root (a monorepo's tsconfig often sits above it)
        parts = [p for p in prefix.split("/") if p]
        for i in range(len(parts)):
            d = "/".join(parts[:i])
            for nm in names:
                rel = posixpath.join(d, nm) if d else nm
                if (Path(repo_root) / rel).is_file():
                    out.append(rel)
        if base.is_dir():
            for nm in names:
                for p in base.rglob(nm):
                    rel = p.relative_to(repo_root).as_posix()
                    if any(part in EXCLUDED_DIRS for part in rel.split("/")):
                        continue
                    out.append(rel)
        return sorted(set(out))

    def _tsconfigs(self, setting, repo_root, prefix, read, fingerprint) -> dict:
        if setting in (False, None, "none"):
            return {}
        if isinstance(setting, str) and setting != "auto":
            rels = [setting]
        elif isinstance(setting, list):
            rels = [str(x) for x in setting]
        else:
            rels = self._walk(repo_root, prefix, ("tsconfig.json", "jsconfig.json"))
        configs: dict[str, dict] = {}
        texts = {}
        for rel in rels:
            d = posixpath.dirname(rel)
            if d in configs and posixpath.basename(rel) == "jsconfig.json":
                continue  # tsconfig.json wins in the same directory
            conf = _load_tsconfig(rel, read, texts, depth=0)
            if conf is not None:
                configs[d] = conf
        fingerprint["tsconfig"] = texts
        return configs

    def _workspace_packages(self, repo_root, prefix, read, fingerprint) -> dict:
        if repo_root is None:
            return {}
        texts: dict[str, str] = {}
        globs: list[tuple[str, str]] = []   # (base dir, glob)
        candidates = [""] + ([prefix] if prefix else [])
        for base in candidates:
            pj = posixpath.join(base, "package.json") if base else "package.json"
            text = read(pj)
            if text:
                texts[pj] = text
                try:
                    data = json.loads(text)
                except ValueError:
                    data = {}
                ws = data.get("workspaces") if isinstance(data, dict) else None
                if isinstance(ws, dict):
                    ws = ws.get("packages")
                for g in ws or []:
                    globs.append((base, str(g)))
            pn = posixpath.join(base, "pnpm-workspace.yaml") if base else "pnpm-workspace.yaml"
            text = read(pn)
            if text:
                texts[pn] = text
                try:
                    import yaml
                    data = yaml.safe_load(text) or {}
                except Exception:
                    data = {}
                for g in (data.get("packages") or []) if isinstance(data, dict) else []:
                    if not str(g).startswith("!"):
                        globs.append((base, str(g)))
        packages: dict[str, dict] = {}
        root_path = Path(repo_root)
        for base, g in globs:
            g = g.rstrip("/")
            pattern = posixpath.join(base, g) if base else g
            for d in sorted(root_path.glob(pattern)):
                if not d.is_dir():
                    continue
                rel_dir = d.relative_to(root_path).as_posix()
                if any(part in EXCLUDED_DIRS for part in rel_dir.split("/")):
                    continue
                pj = posixpath.join(rel_dir, "package.json")
                text = read(pj)
                if not text:
                    continue
                texts[pj] = text
                try:
                    data = json.loads(text)
                except ValueError:
                    continue
                name = data.get("name") if isinstance(data, dict) else None
                if isinstance(name, str) and name:
                    packages.setdefault(name, {"dir": rel_dir, "json": data})
        fingerprint["workspaces"] = texts
        return packages

    # ------------------------------------------------------------------ #
    def extract_file(self, rel_path: str, text: str, resolver: Callable):
        scan = scan_js(text)
        code = scan.code
        deps: list[Dep] = []
        unresolved: list[Unresolved] = []
        seen: set[tuple[str, int, str]] = set()

        for s in scan.strings:
            if not s.static:
                continue
            via = _import_context(code, s.start)
            if via is None:
                continue
            kind, value = resolver(s.value, rel_path)
            if kind == "missing":
                unresolved.append(Unresolved(rel_path, s.line, s.value,
                                             "unresolved-path"))
                continue
            key = (value, s.line, via)
            if key in seen:
                continue
            seen.add(key)
            deps.append(Dep(target=value, line=s.line, via=via))

        for m in re.finditer(r"(?<![\w$.])(import|require)\s*\(\s*", code):
            nxt = m.end()
            ch = code[nxt] if nxt < len(code) else ""
            if ch in "'\"":
                continue
            lit = scan.string_at(nxt) if ch == "`" else None
            if lit is not None and lit.static:
                continue
            line = code.count("\n", 0, m.start()) + 1
            unresolved.append(Unresolved(rel_path, line,
                                         _line_text(text, m.start()), "dynamic"))

        for line, raw, reason in find_unresolved(code, self.config.get("unresolved", [])):
            unresolved.append(Unresolved(rel_path, line, raw, reason))

        ff = FileFacts(path=rel_path, kind="module", declares=[rel_path],
                       lines=count_lines(text), deps=deps)
        return ff, unresolved


def _line_text(text: str, pos: int) -> str:
    start = text.rfind("\n", 0, pos) + 1
    end = text.find("\n", pos)
    return text[start: end if end >= 0 else len(text)].strip()[:160]


_PREV_WORD = re.compile(r"([A-Za-z_$][\w$]*)\s*$")


def _import_context(code: str, quote_at: int) -> Optional[str]:
    """'import' | 'require' when the literal at ``quote_at`` is a module
    specifier, else None."""
    # bounded look-back: slicing the whole prefix for every literal made
    # extraction quadratic in file size (1000 s on VS Code's src/vs)
    before = code[max(0, quote_at - 256):quote_at].rstrip()
    m = _PREV_WORD.search(before)
    if m:
        word = m.group(1)
        head = before[: m.start()].rstrip()
        if head.endswith(".") or head.endswith("?."):
            return None
        if word == "from":
            return "import"
        if word == "import":
            return "import"
        return None
    if before.endswith("("):
        m = _PREV_WORD.search(before[:-1].rstrip())
        if m and m.group(1) in ("import", "require"):
            head = before[: m.start()].rstrip()
            if head.endswith("."):
                return None
            return "import" if m.group(1) == "import" else "require"
    return None


def _load_tsconfig(rel: str, read, texts: dict, depth: int) -> Optional[dict]:
    if depth > 8:
        return None
    text = read(rel)
    if text is None:
        return None
    texts[rel] = text
    try:
        data = load_jsonc(text)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    d = posixpath.dirname(rel)
    merged: dict = {}
    ext = data.get("extends")
    for parent in ([ext] if isinstance(ext, str) else ext or []):
        if not isinstance(parent, str) or not parent.startswith("."):
            continue   # a package-provided base (e.g. @tsconfig/node20)
        prel = posixpath.normpath(posixpath.join(d, parent))
        if not prel.endswith(".json"):
            prel += ".json"
        base = _load_tsconfig(prel, read, texts, depth + 1)
        if base:
            merged.update(base)
    opts = data.get("compilerOptions") or {}
    if "baseUrl" in opts:
        bu = posixpath.normpath(posixpath.join(d, str(opts["baseUrl"])))
        merged["base_url"] = "" if bu == "." else bu
    if isinstance(opts.get("paths"), dict):
        merged["paths"] = opts["paths"]
        merged["paths_dir"] = d
    # TypeScript: `paths` are relative to the effective baseUrl when one is
    # set anywhere in the extends chain, else to the file that declares them.
    if "paths" in merged:
        merged["paths_base"] = (merged["base_url"] if merged.get("base_url") is not None
                                else merged["paths_dir"])
    return merged


def _match_paths(paths: dict, spec: str) -> Optional[list[str]]:
    """Substitutions of the best-matching ``paths`` pattern (TypeScript picks
    the longest prefix before ``*``), or None when nothing matches."""
    best, best_len, star = None, -1, ""
    for pattern, subs in paths.items():
        if not isinstance(subs, list):
            continue
        if "*" not in pattern:
            if pattern == spec and len(pattern) > best_len:
                best, best_len, star = subs, len(pattern), ""
            continue
        pre, post = pattern.split("*", 1)
        if spec.startswith(pre) and spec.endswith(post) and len(spec) >= len(pre) + len(post):
            if len(pre) > best_len:
                best, best_len = subs, len(pre)
                star = spec[len(pre): len(spec) - len(post)]
    if best is None:
        return None
    return [str(s).replace("*", star) for s in best]


def _condition_target(value) -> Optional[str]:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        for v in value:
            t = _condition_target(v)
            if t:
                return t
        return None
    if isinstance(value, dict):
        for cond in _CONDITIONS:
            if cond in value:
                t = _condition_target(value[cond])
                if t:
                    return t
        for v in value.values():
            t = _condition_target(v)
            if t:
                return t
    return None


def _package_targets(pkg: dict, sub: str) -> list[str]:
    """Candidate paths, relative to the package directory, for ``sub``
    ('.' or './x') of a workspace package."""
    data = pkg["json"]
    out: list[str] = []
    exports = data.get("exports")
    if exports is not None:
        if isinstance(exports, (str, list)) or (
                isinstance(exports, dict) and not any(k.startswith(".") for k in exports)):
            exports = {".": exports}
        if isinstance(exports, dict):
            if sub in exports:
                t = _condition_target(exports[sub])
                if t:
                    out.append(t)
            else:
                for key in sorted(exports, key=lambda k: -len(k)):
                    if "*" not in key:
                        continue
                    pre, post = key.split("*", 1)
                    if sub.startswith(pre) and sub.endswith(post):
                        t = _condition_target(exports[key])
                        if t:
                            out.append(t.replace("*", sub[len(pre): len(sub) - len(post)]))
                        break
    if sub == ".":
        for fld in ("source", "module", "main", "types", "typings"):
            if isinstance(data.get(fld), str):
                out.append(data[fld])
        out.append("index")
        out.append("src/index")
    else:
        out.append(sub)
        out.append("src/" + sub[2:])
    # a build-output target that is not in the tree: try the source tree
    extra = []
    for t in out:
        tt = t[2:] if t.startswith("./") else t
        for bd in _BUILD_DIRS:
            if tt.startswith(bd):
                rest = posixpath.splitext(tt[len(bd):])[0]
                if rest.endswith(".d"):
                    rest = rest[:-2]
                extra.append("src/" + rest)
    seen, final = set(), []
    for t in out + extra:
        if t not in seen:
            seen.add(t)
            final.append(t)
    return final


#: v0.1.0 name, kept so that third-party code importing it keeps working.
JsRegexExtractor = JsExtractor
