"""Reviewer 2 (SOFTX-D-26-01587), extraction and resolution points.

Python imports inside docstrings/strings, JS imports inside string/template
literals, '//' inside JS strings, unresolved internal edges, src/ layouts,
star imports, tsconfig paths, workspaces/exports, Java same-package and
inline fully qualified references, PHP use statements, cache invalidation.
See r2_helpers.py for which tests failed on 45efbae.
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


def test_r2_python_docstring_import_is_not_a_dependency(tmp_path):
    _, idx = facts(tmp_path, {
        "pkg/__init__.py": "",
        "pkg/secret.py": "",
        "pkg/mod.py": '''
            """Usage example:

            import pkg.secret
            from pkg.secret import token
            """
            SNIPPET = """
            import os.path
            """
            import json
            ''',
    }, PY_ROOT)
    assert deps_of(idx, "pkg/mod.py") == {"json"}

def test_r2_python_import_line_numbers_from_ast(tmp_path):
    _, idx = facts(tmp_path, {
        "pkg/__init__.py": "",
        "pkg/a.py": "",
        "pkg/b.py": "x = (1,\n     2)\nfrom pkg import (\n    a,\n)\nimport json, os.path as p\n",
    }, PY_ROOT)
    got = sorted((d.target, d.line) for d in idx.by_path["pkg/b.py"].deps)
    assert got == [("json", 6), ("os.path", 6), ("pkg", 3), ("pkg.a", 3)]

def test_r2_python_syntax_error_falls_back_with_warning(tmp_path):
    report = check(tmp_path, {
        "pkg/__init__.py": "",
        "pkg/py2.py": "import os\nprint 'legacy python 2'\n",
    }, {"version": 1, "roots": PY_ROOT, "rules": []})
    fb = [f for f in report.findings if f.rule_id == "extractor-fallback"]
    assert len(fb) == 1 and fb[0].file == "pkg/py2.py"
    assert fb[0].severity == "warning"

def test_r2_js_import_inside_string_literal_is_not_a_dependency(tmp_path):
    _, idx = facts(tmp_path, {
        "src/secret.js": "export const s = 1;\n",
        "src/main.js": (
            "const doc = \"import x from './secret'\";\n"
            "const tpl = `\n"
            "import y from './secret'\n"
            "require('./secret')\n"
            "`;\n"
            "import { a } from './util';\n"),
        "src/util.js": "export const a = 1;\n",
    }, JS_ROOT)
    assert deps_of(idx, "src/main.js") == {"src/util.js"}

def test_r2_js_double_slash_in_string_does_not_drop_import(tmp_path):
    _, idx = facts(tmp_path, {
        "src/a.js": "export const a = 1;\n",
        "src/b.js": "export const b = 1;\n",
        "src/main.js": (
            "const url = 'https://example.org'; import { a } from './a';\n"
            "const glob = 'src/*'; import { b } from './b'; const end = '*/';\n"),
    }, JS_ROOT)
    assert deps_of(idx, "src/main.js") == {"src/a.js", "src/b.js"}

def test_r2_python_unresolved_internal_import_is_reported(tmp_path):
    report = check(tmp_path, {
        "pkg/__init__.py": "",
        "pkg/core.py": "from pkg.missing import thing\nimport requests\n",
    }, {"version": 1, "roots": PY_ROOT, "rules": [],
        "unresolved_policy": {"default": "error"}})
    unres = [f for f in report.findings if f.kind == "unresolved"]
    assert [(f.file, f.line) for f in unres] == [("pkg/core.py", 1)]
    assert unres[0].severity == "error"

def test_r2_unresolved_policy_off_silences_internal_diagnostic(tmp_path):
    report = check(tmp_path, {
        "pkg/__init__.py": "",
        "pkg/core.py": "from pkg.missing import thing\n",
    }, {"version": 1, "roots": PY_ROOT, "rules": [],
        "unresolved_policy": {"default": "off"}})
    assert report.findings == []
    assert report.unresolved_count == 1   # still counted, never hidden

def test_r2_python_src_layout_resolves(tmp_path):
    raw = {"version": 1, "roots": PY_ROOT,
           "rules": [{"id": "core-no-api", "kind": "forbidden-target",
                      "severity": "error", "message": "m", "remedy": "r",
                      "scope": {"paths": ["src/pkg/core.py"]},
                      "forbid": ["pkg.api"]},
                     {"id": "layers", "kind": "reachability", "severity": "error",
                      "message": "m", "remedy": "r", "mode": "forbidden-path",
                      "forbid": {"from": "core", "to": "api"}}],
           "units": {"discovery": [{"pattern": "src/pkg/{unit}.py"}]}}
    report = check(tmp_path, {
        "src/pkg/__init__.py": "",
        "src/pkg/api.py": "",
        "src/pkg/core.py": "from pkg.api import handler\n",
    }, raw)
    ids = sorted(f.rule_id for f in report.findings)
    assert ids == ["core-no-api", "layers"]

def test_r2_python_star_import_follows_dunder_all(tmp_path):
    _, idx = facts(tmp_path, {
        "pkg/__init__.py": "__all__ = ['alpha', 'helper']\nfrom .alpha import helper\n",
        "pkg/alpha.py": "def helper(): pass\n",
        "pkg/beta.py": "",
        "app.py": "from pkg import *\n",
    }, PY_ROOT)
    assert deps_of(idx, "app.py") == {"pkg", "pkg.alpha"}

def test_r2_tsconfig_paths_and_baseurl(tmp_path):
    _, idx = facts(tmp_path, {
        "tsconfig.json": textwrap.dedent("""
            // tsconfig with comments and a trailing comma
            {
              "compilerOptions": {
                "baseUrl": ".",
                "paths": { "@app/*": ["src/app/*"], "~utils": ["src/lib/utils.ts"] },
              },
            }
            """),
        "src/app/core.ts": "export const c = 1;\n",
        "src/lib/utils.ts": "export const u = 1;\n",
        "src/lib/other.ts": "export const o = 1;\n",
        "src/main.ts": ("import { c } from '@app/core';\n"
                        "import { u } from '~utils';\n"
                        "import { o } from 'src/lib/other';\n"),
    }, JS_ROOT)
    assert deps_of(idx, "src/main.ts") == {
        "src/app/core.ts", "src/lib/utils.ts", "src/lib/other.ts"}

def test_r2_package_json_workspaces_and_exports(tmp_path):
    _, idx = facts(tmp_path, {
        "package.json": json.dumps({"name": "mono", "workspaces": ["packages/*"]}),
        "packages/ui/package.json": json.dumps({
            "name": "@acme/ui",
            "exports": {".": {"import": "./src/index.ts"},
                        "./button": "./src/button.ts"}}),
        "packages/ui/src/index.ts": "export const i = 1;\n",
        "packages/ui/src/button.ts": "export const b = 1;\n",
        "packages/app/src/main.ts": ("import { i } from '@acme/ui';\n"
                                     "import { b } from '@acme/ui/button';\n"
                                     "import React from 'react';\n"),
    }, JS_ROOT)
    assert deps_of(idx, "packages/app/src/main.ts") == {
        "packages/ui/src/index.ts", "packages/ui/src/button.ts", "react"}

def test_r2_js_unresolved_alias_is_reported_not_external(tmp_path):
    report = check(tmp_path, {
        "tsconfig.json": '{"compilerOptions": {"paths": {"@app/*": ["src/app/*"]}}}',
        "src/main.ts": "import { gone } from '@app/gone';\n",
    }, {"version": 1, "roots": JS_ROOT, "rules": []})
    unres = [f for f in report.findings if f.kind == "unresolved"]
    assert [(f.file, f.line) for f in unres] == [("src/main.ts", 1)]

def test_r2_java_same_package_reference_is_a_dependency(tmp_path):
    _, idx = facts(tmp_path, {
        "src/main/java/com/acme/billing/Invoice.java":
            "package com.acme.billing;\npublic class Invoice {\n"
            "  private Money total = new Money();\n}\n",
        "src/main/java/com/acme/billing/Money.java":
            "package com.acme.billing;\npublic class Money {}\n",
    }, JAVA_ROOT)
    deps = idx.by_path["src/main/java/com/acme/billing/Invoice.java"].deps
    assert [(d.target, d.line) for d in deps] == [("com.acme.billing.Money", 3)]

def test_r2_java_inline_fully_qualified_reference_is_a_dependency(tmp_path):
    _, idx = facts(tmp_path, {
        "src/main/java/com/acme/api/Api.java":
            "package com.acme.api;\npublic class Api {\n"
            "  void run() { com.acme.infra.Db db = com.acme.infra.Db.open(); }\n"
            "  String s = \"com.acme.infra.Secret\";\n}\n",
        "src/main/java/com/acme/infra/Db.java":
            "package com.acme.infra;\npublic class Db {}\n",
        "src/main/java/com/acme/infra/Secret.java":
            "package com.acme.infra;\npublic class Secret {}\n",
    }, JAVA_ROOT)
    deps = deps_of(idx, "src/main/java/com/acme/api/Api.java")
    assert deps == {"com.acme.infra.Db"}

def test_r2_java_import_inside_text_block_is_not_a_dependency(tmp_path):
    _, idx = facts(tmp_path, {
        "src/main/java/com/acme/Gen.java":
            'package com.acme;\npublic class Gen {\n  String t = """\n'
            'import com.acme.secret.Key;\n  """;\n}\n',
    }, JAVA_ROOT)
    assert deps_of(idx, "src/main/java/com/acme/Gen.java") == set()

def test_r2_php_multi_clause_use_and_trait_use(tmp_path):
    _, idx = facts(tmp_path, {
        "src/Svc.php": (
            "<?php\nnamespace App\\Svc;\n"
            "use App\\Models\\User, App\\Models\\Team as Squad;\n"
            "use function App\\Support\\helper;\n"
            "final class Svc {\n    use Loggable;\n"
            "    private string $u = 'http://x.test/'; // comment\n"
            "    private string $s = \"class Fake extends App\\\\Bad\";\n}\n"),
    }, PHP_ROOT)
    deps = {(d.target, d.via) for d in idx.by_path["src/Svc.php"].deps}
    assert deps == {("App\\Models\\User", "use"), ("App\\Models\\Team", "use"),
                    ("App\\Support\\helper", "use-function"),
                    ("App\\Svc\\Loggable", "use-trait")}

def test_r2_facts_cache_is_invalidated_by_extractor_version(tmp_path, monkeypatch):
    """ADOPTION.md listed a stale cache after an extractor change as a pitfall."""
    from limen.extract import base as ebase
    write_tree(tmp_path, {"pkg/__init__.py": "", "pkg/a.py": "import json\n"})
    spec = build_spec({"version": 1, "roots": PY_ROOT, "rules": []})
    gather_facts(spec, tmp_path)
    cache_file = tmp_path / ".limen" / "cache" / "lib.json"
    data = json.loads(cache_file.read_text())
    data["pkg/a.py"]["facts"]["deps"] = [{"target": "stale", "line": 1, "via": "import"}]
    cache_file.write_text(json.dumps(data))
    monkeypatch.setattr(ebase, "EXTRACTOR_ABI", "test-bump", raising=False)
    idx = gather_facts(spec, tmp_path)
    assert deps_of(idx, "pkg/a.py") == {"json"}

def test_r2_php_unresolved_internal_use_is_reported(tmp_path):
    report = check(tmp_path, {
        "src/Models/User.php": "<?php\nnamespace App\\Models;\nclass User {}\n",
        "src/Svc.php": ("<?php\nnamespace App;\nuse App\\Models\\User;\n"
                        "use App\\Models\\Ghost;\nuse App\\Models;\n"
                        "use Symfony\\Component\\HttpFoundation\\Request;\n"
                        "class Svc { function f() { return new \\App\\Models\\User(); } }\n"),
    }, {"version": 1, "roots": PHP_ROOT, "rules": []})
    unres = [(f.file, f.line, f.target) for f in report.findings if f.kind == "unresolved"]
    assert unres == [("src/Svc.php", 4, "use App\\Models\\Ghost")]

def test_r2_php_inline_fully_qualified_name_is_a_dependency(tmp_path):
    _, idx = facts(tmp_path, {
        "src/A.php": ("<?php\nnamespace App;\nclass A {\n"
                      "  public function f() { return \\App\\Infra\\Db::open(); }\n}\n"),
    }, PHP_ROOT)
    deps = {(d.target, d.line, d.via) for d in idx.by_path["src/A.php"].deps}
    assert deps == {("App\\Infra\\Db", 4, "qualified-reference")}

def test_r2_java_nested_class_import_resolves_and_missing_class_reported(tmp_path):
    report = check(tmp_path, {
        "src/main/java/com/acme/a/Outer.java":
            "package com.acme.a;\npublic class Outer { public static class Inner {} }\n",
        "src/main/java/com/acme/b/User.java":
            "package com.acme.b;\nimport com.acme.a.Outer.Inner;\n"
            "import com.acme.a.Missing;\nimport java.util.List;\npublic class User {}\n",
    }, {"version": 1, "roots": JAVA_ROOT, "rules": [
        {"id": "b-not-a", "kind": "reachability", "severity": "error", "message": "m",
         "remedy": "r", "mode": "forbidden-path", "forbid": {"from": "b", "to": "a"}}],
        "units": {"discovery": [{"pattern": "src/main/java/com/acme/{unit}/**"}]}})
    got = sorted((f.rule_id, f.line) for f in report.findings)
    assert got == [("b-not-a", 2), ("unresolved-dependency", 3)]

def test_r2_js_dynamic_import_with_template_expression_is_unresolved(tmp_path):
    report = check(tmp_path, {
        "src/a.js": "export const a = 1;\n",
        "src/main.js": ("const m = await import(`./locale/${lang}.js`);\n"
                        "const s = await import(`./a.js`);\n"),
    }, {"version": 1, "roots": JS_ROOT, "rules": []})
    unres = [(f.line, f.message[:40]) for f in report.findings if f.kind == "unresolved"]
    assert [u[0] for u in unres] == [1]
