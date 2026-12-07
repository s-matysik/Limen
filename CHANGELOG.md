# Changelog

All notable changes to limen. Versions follow [Semantic Versioning](https://semver.org/);
before 1.0 a minor version may change extraction results.

## [0.2.0] — 2026-12-07

This release answers the technical review of v0.1.0 (commit 45efbae, SoftwareX
SOFTX-D-26-01587, Reviewer 2). Each point has a regression test in
`tests/test_r2_extract.py` or `tests/test_r2_spec.py`; all of them except two guards fail on
v0.1.0.

### Extraction (breaking: facts change for the same tree)

- **Python is parsed with the standard-library `ast`**, not regular expressions. Imports in
  docstrings and string literals are no longer dependencies. Recorded: `import`/`from … import`
  anywhere in a module, relative imports, submodules imported by name, star imports through a
  literal `__all__`, literal `importlib.import_module` (`via: dynamic-import`).
- **`src/` layouts**: `src/pkg/mod.py` declares `pkg.mod`. Auto-detected; override with
  `extractors.python.resolve.source_roots`.
- **Regex fallback only on `SyntaxError`**, reported as an `extractor-fallback` warning (also
  under `unresolved_policy: off`). Run limen with an interpreter at least as new as the code's
  syntax: on Home Assistant (Python 3.14 syntax), 1,481 files fall back under Python 3.11,
  340 under 3.13 and none under 3.14.
- **JavaScript/TypeScript, PHP and Java use tokenizers** that separate comments from
  string/template/regex literals and text blocks. `'https://…'` no longer starts a comment that
  drops the import after it, and an import written inside a literal is not a dependency.
- **JS/TS resolution**: `tsconfig.json`/`jsconfig.json` `paths` and `baseUrl` (comments, trailing
  commas and relative `extends` supported), `package.json` `workspaces` and `exports` (subpaths,
  `*` patterns, conditions), `pnpm-workspace.yaml`, and the TypeScript ESM convention (`./x.js`
  written for `x.ts`). New source extensions: `.mjs`, `.cjs`, `.mts`, `.cts`.
- **Java**: same-package references (`via: same-package`), inline fully qualified references
  (`via: qualified-reference`), wildcard imports of packages in the tree, nested-class imports
  resolved to the outer class's file.
- **PHP**: several clauses per `use`, group use with `function`/`const`, `use function` /
  `use const` (`via: use-function`/`use-const`), trait `use` in class bodies (`via: use-trait`),
  inline `\Fully\Qualified` names, several namespaces per file, PHP name resolution for
  `extends`/`implements` (including a leading `\`). `#[...]` attributes are not comments.
- **Unresolved internal imports are diagnostics, never silent.** An import whose package,
  namespace or alias belongs to the contract but resolves to no file is an
  `unresolved-dependency` finding (`unresolved-internal` / `unresolved-path`), governed by
  `unresolved_policy`. Edges to existing non-source files (assets, JSON) and to paths outside the
  repository are external, not diagnostics.
- **Facts cache** keys now include the extractor, its ABI version, its configuration and the
  cross-file inputs it reads, so caches written by older extractors are never reused.

### Specification and rules

- **Per-kind JSON schema**: unknown keys are rejected at rule level and inside `scope`,
  exemption entries, `assert`, `forbid`, `ignore_edges` and extractor `patterns`/`unresolved`
  entries. (v0.1.0 accepted any rule-level key despite documentation saying otherwise.) The
  stdlib validator supports `$ref`, `allOf`, `if`/`then`/`else`, `const`, and error paths are the
  same with or without `jsonschema` installed.
- **`metric-threshold`**: `functions`, `function_lines` and `cyclomatic` for Python, alongside
  `lines` (all languages). Unknown metrics are schema errors; a metric that no language in the
  rule's scope provides is spec error S9.
- **`layer-dependency` without `forbid` enforces `layers.allowed_direction`**, which v0.1.0
  parsed and ignored (spec error S10 when it is empty).
- **`forbidden-target` `via:`** restricts a rule to some dependency kinds, e.g. `via: [import]`
  for import-only checkers.

### Removed

- The tree-sitter "extractor" (a stub that raised `NotImplementedError`), the
  `limen extract --compare` option that existed only for it, and the unused `treesitter` and
  `rich` extras. `engine: treesitter` is a schema error; `engine: regex` is still accepted as the
  v0.1.0 spelling of the built-in extractor.
- Entry points are renamed to the language names (`php`, `js`, `python`, `java`). The v0.1.0 class
  names (`PythonRegexExtractor`, …) remain importable as aliases.

### Regression against v0.1.0

Results are in `eval/results/regression_v020/` and reproducible with `eval/regression_v020.py`.
The same trees and contracts were run with both versions, and no language model was involved.

| Fixture | Findings v0.1.0 → v0.2.0 | Dependency edges | Unresolved diagnostics |
| --- | --- | --- | --- |
| Study 1, LitRev frozen workspace | 11 → 3 (3 `public-api-only` errors unchanged; 8 asset-import warnings gone) | 2,274 → 2,312 | 8 → 0 |
| Study 1b, Kafka seeded (30 injections) | 30 → 30 | 10,345 → 13,191 | 10 → 10 |
| Study 1b, Kafka clients | 0 → 0 | 10,315 → 13,161 | 10 → 10 |
| Study 1b, Home Assistant (Python 3.14) | 7,734 → 7,734 (18 errors unchanged) | 86,903 → 86,898 | 7 → 7 |
| Study 1b, VS Code `src/vs` | 0 → 0 | 3,102 → 93,270 | 90,391 → 51 |
| examples/ (3) and limen's own contract | 0 → 0 | unchanged | 0 → 0 |

The 60 per-repository trees of the Study 1b corpus were not available locally and were not
re-run.

## [0.1.0] — 2026-08-04

First public release.
