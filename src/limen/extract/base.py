"""Extractor plugin contract and the shared orchestration.

An extractor never sees the rules: it receives a root description plus the file
list and returns an ``arch-facts/1`` document. The contract test in the suite
asserts that the same plugin on the same input twice yields identical JSON.

Extraction is two-phase.  All files of a root are read first, so a resolver can
see facts that live in *other* files (a package's ``__all__``, a
``tsconfig.json``, the classes of a Java package).  Whatever the resolver reads
from other files is folded into its ``fingerprint``, which is part of every
cache key: a per-file cache entry is reused only when the file, the extractor
configuration, the extractor ABI *and* those cross-file inputs are unchanged.
"""
from __future__ import annotations

from pathlib import Path
from typing import Callable, Iterable, Optional, Protocol

from ..facts.cache import FactsCache
from ..facts.model import Dep, FactsDocument, FileFacts, Unresolved
from ..spec.model import RootSpec
from ..util import posix


#: Bumped whenever extractor output can change for unchanged input.  It is part
#: of every cache key, so a cache written by an older extractor is never
#: reused (v0.1.0 keyed on file content only; see ADOPTION.md, "pitfalls").
EXTRACTOR_ABI = "0.2.0"


class ExtractorFailure(Exception):
    """Fatal extractor error (CLI exit code 4)."""


class Extractor(Protocol):
    name: str
    languages: set[str]

    def extract(self, root: RootSpec, files: Iterable[Path]) -> FactsDocument: ...


EXCLUDED_DIRS = {".git", ".limen", "node_modules", "vendor", "__pycache__",
                 ".venv", "venv", "dist", "build", ".idea", ".vscode"}

SOURCE_EXTENSIONS = {
    "php": (".php",),
    "js": (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts"),
    "python": (".py",),
    "java": (".java",),
}


def discover_files(repo_root: Path, root: RootSpec) -> list[str]:
    """Repo-relative source paths under the root, lexicographically sorted —
    the report must not depend on filesystem enumeration order."""
    base = Path(repo_root) / root.prefix
    if not base.is_dir():
        raise ExtractorFailure(f"root {root.name!r}: directory not found: {base}")
    exts = SOURCE_EXTENSIONS.get(root.language, ())
    out: list[str] = []
    for p in sorted(base.rglob("*")):
        if not p.is_file() or p.suffix not in exts:
            continue
        if any(part in EXCLUDED_DIRS for part in p.parts):
            continue
        out.append(posix(str(p.relative_to(repo_root))))
    return sorted(out)


class ExtractorBase:
    """Common per-file orchestration with a content-hash cache.

    Subclasses implement ``extract_file(rel_path, text, resolver)`` returning
    ``(FileFacts, list[Unresolved])`` and provide ``default_config``;
    ``make_resolver`` may read other files of the root through ``read``.
    """

    name = "base"
    languages: set[str] = set()
    default_config: dict = {}

    def __init__(self, config: Optional[dict] = None):
        self.config = _deep_merge(self.default_config, config or {})

    # -- plugin contract ---------------------------------------------------- #
    def extract(self, root: RootSpec, files: Iterable[Path],
                repo_root: Optional[Path] = None,
                cache: Optional[FactsCache] = None) -> FactsDocument:
        import json as _json
        from . import base as _self_module   # late lookup: tests patch the ABI

        repo_root = Path(repo_root or ".")
        rel_files = sorted(posix(str(Path(f))) for f in files)
        file_set = set(rel_files)
        blobs: dict[str, bytes] = {}
        for rel in rel_files:
            try:
                blobs[rel] = (repo_root / rel).read_bytes()
            except OSError as exc:
                raise ExtractorFailure(f"cannot read {rel}: {exc}") from exc

        def read(rel: str) -> Optional[str]:
            data = blobs.get(rel)
            if data is None:
                try:
                    data = (repo_root / rel).read_bytes()
                except OSError:
                    return None
            return data.decode("utf-8", errors="replace")

        resolver = self.make_resolver(root, file_set, repo_root=repo_root,
                                      read=read)
        abi = getattr(_self_module, "EXTRACTOR_ABI", EXTRACTOR_ABI)
        doc = FactsDocument(
            generated_by=f"limen-extract-{self.name}/{abi}",
            root=root.name, language=root.language, root_path=root.prefix,
        )
        # hashed once: the resolver fingerprint can be large (file list,
        # tsconfig texts), and it is appended to every file's cache key
        fingerprint = FactsCache.content_hash(_json.dumps(
            {"config": self.config, "extractor": self.name, "abi": abi,
             "resolver": getattr(resolver, "fingerprint", None)},
            sort_keys=True, default=str).encode()).encode()
        for rel in rel_files:
            data = blobs[rel]
            digest = FactsCache.content_hash(data + b"\x00" + fingerprint)
            cached = cache.get(rel, digest) if cache else None
            if cached is not None:
                facts_json, unresolved_json = cached
                ff = FileFacts(
                    path=rel, kind=facts_json["kind"],
                    declares=list(facts_json["declares"]),
                    lines=facts_json["lines"],
                    deps=[Dep(d["target"], d["line"], d["via"])
                          for d in facts_json["deps"]],
                    metrics=facts_json.get("metrics"),
                )
                unres = [Unresolved(u["path"], u["line"], u["raw"], u["reason"])
                         for u in unresolved_json]
            else:
                text = data.decode("utf-8", errors="replace")
                ff, unres = self.extract_file(rel, text, resolver)
                if cache:
                    cache.put(rel, digest, ff.to_json(), [u.to_json() for u in unres])
            doc.files.append(ff)
            doc.unresolved.extend(unres)
        return doc.sort()

    # -- hooks --------------------------------------------------------------- #
    def make_resolver(self, root: RootSpec, file_set: set[str],
                      repo_root: Optional[Path] = None,
                      read: Optional[Callable[[str], Optional[str]]] = None
                      ) -> Callable:
        return lambda spec_path: None

    def extract_file(self, rel_path: str, text: str, resolver: Callable):
        raise NotImplementedError


#: Backwards-compatible name (v0.1.0): the extractors are no longer regex-only.
RegexExtractorBase = ExtractorBase


def count_lines(text: str) -> int:
    return text.count("\n") + (0 if text.endswith("\n") or not text else 1)


def _deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


REGISTRY: dict[str, Callable[..., ExtractorBase]] = {}

#: Accepted values of ``extractors.<language>.engine``.  ``regex`` is the
#: v0.1.0 spelling and selects the built-in extractor; v0.1.0 also advertised
#: ``treesitter``, which was never implemented and has been removed.
ENGINES = ("default", "regex")


def get_extractor(language: str, config: Optional[dict] = None) -> ExtractorBase:
    """Built-in registry plus ``limen.extractors`` entry points."""
    if not REGISTRY:
        from .java import JavaExtractor
        from .js import JsExtractor
        from .php import PhpExtractor
        from .python import PythonExtractor
        for cls in (PhpExtractor, JsExtractor, PythonExtractor, JavaExtractor):
            for lang in cls.languages:
                REGISTRY[lang] = cls
        try:
            from importlib.metadata import entry_points
            for ep in entry_points(group="limen.extractors"):
                cls = ep.load()
                for lang in getattr(cls, "languages", set()):
                    REGISTRY.setdefault(lang, cls)
        except Exception:
            pass
    engine = (config or {}).get("engine", "default")
    if engine not in ENGINES:
        raise ExtractorFailure(
            f"extractor engine {engine!r} is not available for {language!r}; "
            f"supported: {', '.join(ENGINES)}")
    try:
        cls = REGISTRY[language]
    except KeyError as exc:
        raise ExtractorFailure(f"no extractor registered for language {language!r}") from exc
    return cls(config)
