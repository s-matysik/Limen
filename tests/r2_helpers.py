"""Shared helpers for the Reviewer-2 regression tests (test_r2_*.py).

Tests for the technical points raised by SoftwareX Reviewer 2
(SOFTX-D-26-01587, review of v0.1.0 at commit 45efbae).

All tests here pass from v0.2.0 on.  On 45efbae every test failed except two
guards that already passed there and must keep passing:
``test_r2_python_import_line_numbers_from_ast`` (line numbers stay exact
after the switch to ``ast``) and ``test_r2_all_shipped_specs_still_validate``
(the stricter schema must not reject any shipped contract).  They drive the
public pipeline only (spec -> extraction -> engine), so they keep testing the
behaviour, not an internal function that a later refactor may rename.
"""
from __future__ import annotations

import importlib
import json
import textwrap
from pathlib import Path

import pytest
import yaml

from limen.cli import gather_facts
from limen.engine import run_check
from limen.spec.loader import build_spec, load_schema
from limen.spec.validate import validate_document, validate_integrity

from conftest import TODAY

REPO = Path(__file__).resolve().parents[1]


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #

def write_tree(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(text).lstrip("\n"), encoding="utf-8")


def facts(tmp_path: Path, files: dict[str, str], roots: dict, **extra):
    write_tree(tmp_path, files)
    raw = {"version": 1, "roots": roots, "rules": [], **extra}
    spec = build_spec(raw)
    return spec, gather_facts(spec, tmp_path, use_cache=False)


def deps_of(index, path: str) -> set[str]:
    return {d.target for d in index.by_path[path].deps}


def check(tmp_path: Path, files: dict[str, str], raw: dict):
    write_tree(tmp_path, files)
    spec = build_spec(raw)
    index = gather_facts(spec, tmp_path, use_cache=False)
    return run_check(spec, index, repo_root=tmp_path, today=TODAY)


def schema_issues(raw: dict) -> list[str]:
    return [i.message for i in
            validate_document(raw, load_schema("architecture-spec-1.json"))]


PY_ROOT = {"lib": {"path": ".", "language": "python"}}
JS_ROOT = {"web": {"path": ".", "language": "js"}}
JAVA_ROOT = {"app": {"path": "src/main/java", "language": "java"}}
PHP_ROOT = {"app": {"path": "src", "language": "php"}}


