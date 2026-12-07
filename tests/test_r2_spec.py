"""Reviewer 2 (SOFTX-D-26-01587), stubs, metrics and schema points.

tree-sitter stub and unused rich extra removed, metric-threshold beyond
`lines`, per-kind schema validation that rejects unknown keys (rule level
and inside entries), layers.allowed_direction enforced, forbidden-target
`via` filter.  See r2_helpers.py for which tests failed on 45efbae.
"""
from __future__ import annotations

from r2_helpers import *  # noqa: F401,F403
from r2_helpers import (JAVA_ROOT, JS_ROOT, PHP_ROOT, PY_ROOT, REPO, check,  # noqa: F401
                        deps_of, facts, schema_issues, write_tree)

import json
import textwrap
import importlib

import pytest
import yaml


def test_r2_no_treesitter_stub_and_engine_rejected():
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("limen.extract.treesitter")
    issues = schema_issues({"version": 1, "roots": PY_ROOT, "rules": [],
                            "extractors": {"python": {"engine": "treesitter"}}})
    assert issues, "engine: treesitter must be rejected by the schema"

def test_r2_pyproject_declares_only_used_extras():
    text = (REPO / "pyproject.toml").read_text(encoding="utf-8")
    assert "rich" not in text and "tree-sitter" not in text
    for py in (REPO / "src" / "limen").rglob("*.py"):
        src = py.read_text(encoding="utf-8")
        assert "import rich" not in src and "tree_sitter" not in src, py

COMPLEX = '''
def simple():
    return 1

def branchy(x, y):
    if x and y:
        return 1
    elif x:
        for i in range(3):
            if i:
                pass
    while y:
        y -= 1
    return [i for i in range(x) if i]
'''

@pytest.mark.parametrize("metric,maximum,expected", [
    ("functions", 1, [("pkg/m.py", None)]),
    ("cyclomatic", 4, [("pkg/m.py", 4)]),
    ("function_lines", 5, [("pkg/m.py", 4)]),
])
def test_r2_metric_threshold_beyond_lines(tmp_path, metric, maximum, expected):
    report = check(tmp_path, {"pkg/__init__.py": "", "pkg/m.py": COMPLEX}, {
        "version": 1, "roots": PY_ROOT,
        "rules": [{"id": "m", "kind": "metric-threshold", "severity": "warning",
                   "message": "too big", "metric": metric, "max": maximum}]})
    got = [(f.file, f.line) for f in report.findings if f.rule_id == "m"]
    assert got == expected

def test_r2_metric_unknown_is_a_schema_error():
    issues = schema_issues({"version": 1, "roots": PY_ROOT, "rules": [
        {"id": "m", "kind": "metric-threshold", "severity": "warning",
         "message": "m", "metric": "maintainability", "max": 3}]})
    assert issues

BASE_RULE = {"id": "r", "kind": "forbidden-target", "severity": "warning",
             "message": "m", "forbid": ["x"]}

def test_r2_schema_rejects_unknown_rule_level_key():
    issues = schema_issues({"version": 1, "roots": PY_ROOT,
                            "rules": [{**BASE_RULE, "forbidd": ["y"]}]})
    assert any("forbidd" in m for m in issues)

@pytest.mark.parametrize("mutation,needle", [
    ({"exempt": [{"target": "x", "reasn": "typo"}]}, "reasn"),
    ({"scope": {"path": ["a/**"]}}, "path"),
])
def test_r2_schema_rejects_unknown_keys_inside_entries(mutation, needle):
    issues = schema_issues({"version": 1, "roots": PY_ROOT,
                            "rules": [{**BASE_RULE, **mutation}]})
    assert any(needle in m for m in issues), issues

def test_r2_schema_rejects_unknown_keys_in_extractor_pattern_entries():
    issues = schema_issues({
        "version": 1, "roots": PHP_ROOT, "rules": [],
        "extractors": {"php": {"patterns": [
            {"via": "use", "regex": "x", "grp": 1}]}}})
    assert any("grp" in m for m in issues), issues

def test_r2_schema_error_paths_do_not_depend_on_jsonschema():
    issues = schema_issues({"version": 1,
                            "roots": {"a": {"path": 5, "language": "php"}},
                            "rules": []})
    assert any(m.startswith("$.roots.a.path") for m in issues), issues

def test_r2_all_shipped_specs_still_validate():
    for p in sorted(REPO.glob("**/architecture*.yaml")):
        if ".git" in p.parts or "bridges" in p.parts:
            continue
        raw = yaml.safe_load(p.read_text(encoding="utf-8"))
        assert schema_issues(raw) == [], p

def test_r2_layer_allowed_direction_is_enforced(tmp_path):
    """Table 1: layer-dependency = 'allowed direction of dependencies between
    declared layers'. v0.1.0 parsed layers.allowed_direction and ignored it."""
    report = check(tmp_path, {
        "pkg/__init__.py": "",
        "pkg/ui/__init__.py": "", "pkg/ui/view.py": "import pkg.domain.model\n",
        "pkg/domain/__init__.py": "",
        "pkg/domain/model.py": "import pkg.ui.view\n",
    }, {"version": 1, "roots": PY_ROOT,
        "layers": {"discovery": [{"pattern": "pkg/{layer}/**"}],
                   "declared": ["ui", "domain"],
                   "allowed_direction": ["ui -> domain"]},
        "rules": [{"id": "dir", "kind": "layer-dependency", "severity": "error",
                   "message": "m", "remedy": "r"}]})
    got = [(f.file, f.target) for f in report.findings if f.rule_id == "dir"]
    assert got == [("pkg/domain/model.py", "pkg.ui.view")]

def test_forbidden_target_via_filter_keeps_import_only_semantics(tmp_path):
    files = {
        "src/main/java/com/acme/a/A.java":
            "package com.acme.a;\npublic class A { com.acme.b.B b; }\n",
        "src/main/java/com/acme/b/B.java": "package com.acme.b;\npublic class B {}\n",
    }
    rule = {"id": "no-b", "kind": "forbidden-target", "severity": "error",
            "message": "m", "remedy": "r", "forbid": ["com.acme.b.*"]}
    both = check(tmp_path, files, {"version": 1, "roots": JAVA_ROOT, "rules": [rule]})
    only = check(tmp_path, files, {"version": 1, "roots": JAVA_ROOT,
                                   "rules": [{**rule, "via": ["import"]}]})
    assert [f.rule_id for f in both.findings] == ["no-b"]
    assert only.findings == []
