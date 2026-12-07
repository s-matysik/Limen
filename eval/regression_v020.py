#!/usr/bin/env python3
"""Regression of limen v0.2.0 against v0.1.0 on the same trees and contracts.

Each (engine version, fixture) pair runs in its own subprocess that imports
limen from the given ``src`` directory, extracts facts **without the cache**
(nothing is written into the fixture trees), evaluates the contract with a
fixed date and dumps findings plus extraction statistics.  The comparison is
per fixture and per rule kind; finding identity is (rule_id, file, line,
target).  No language model is involved.

Usage:
    python eval/regression_v020.py --old-src <v0.1.0>/src --new-src src \
        --fixtures eval/regression_fixtures.json --out eval/results/regression_v020

A fixture is {"name", "study", "spec", "workspace"}; paths may use ${VAR}
environment variables (e.g. ${LIMEN_DATA}) so the list is portable.  Fixtures
whose tree is missing are recorded as "unavailable", never silently dropped.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

WORKER = r'''
import json, sys, time
from collections import Counter
from datetime import date
src, spec_path, workspace, today = sys.argv[1:5]
sys.path.insert(0, src)
import limen
from limen.cli import gather_facts
from limen.engine import run_check
from limen.spec.loader import load_spec, load_schema
from limen.spec.validate import validate_document
t0 = time.time()
spec = load_spec(spec_path)
schema_issues = [i.message for i in validate_document(spec.raw, load_schema("architecture-spec-1.json"))]
index = gather_facts(spec, workspace, use_cache=False)
t1 = time.time()
report = run_check(spec, index, repo_root=workspace, today=date.fromisoformat(today))
t2 = time.time()
unres = getattr(index, "unresolved_with_internal", None)
unres = unres() if unres else index.unresolved
out = {
  "version": limen.__version__,
  "schema_issues": schema_issues,
  "files": len(index.files),
  "deps": sum(len(f.deps) for f in index.files),
  "deps_by_via": dict(Counter(d.via for f in index.files for d in f.deps)),
  "unresolved_by_reason": dict(Counter(u.reason for u in unres)),
  "extract_seconds": round(t1 - t0, 2), "check_seconds": round(t2 - t1, 2),
  "findings": [f.to_json() for f in report.findings],
}
json.dump(out, sys.stdout)
'''


def expand(p: str) -> str:
    return os.path.expandvars(p)


def run(src: str, fx: dict, today: str) -> dict:
    proc = subprocess.run([sys.executable, "-c", WORKER, src, expand(fx["spec"]),
                           expand(fx["workspace"]), today],
                          capture_output=True, text=True)
    if proc.returncode != 0:
        return {"error": proc.stderr[-2000:]}
    return json.loads(proc.stdout)


def key(f: dict):
    return (f["rule_id"], f.get("file") or "", f.get("line") or 0, f.get("target") or "")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--old-src", required=True)
    ap.add_argument("--new-src", required=True)
    ap.add_argument("--fixtures", required=True)
    ap.add_argument("--today", default="2026-08-04")
    ap.add_argument("--out", required=True)
    ap.add_argument("--only", nargs="*")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    fixtures = json.loads(Path(args.fixtures).read_text(encoding="utf-8"))
    rows, summary = [], []
    for fx in fixtures:
        if args.only and fx["name"] not in args.only:
            continue
        ws, sp = Path(expand(fx["workspace"])), Path(expand(fx["spec"]))
        if not ws.is_dir() or not sp.is_file():
            summary.append({**fx, "status": "unavailable"})
            print(f"[skip] {fx['name']}: tree or spec not available", file=sys.stderr)
            continue
        t = time.time()
        old = run(args.old_src, fx, args.today)
        new = run(args.new_src, fx, args.today)
        print(f"[done] {fx['name']} ({time.time() - t:.1f}s)", file=sys.stderr)
        if "error" in old or "error" in new:
            summary.append({**fx, "status": "error",
                            "old_error": old.get("error"), "new_error": new.get("error")})
            continue
        (out / f"{fx['name']}.v010.json").write_text(json.dumps(old, indent=1, sort_keys=True))
        (out / f"{fx['name']}.v020.json").write_text(json.dumps(new, indent=1, sort_keys=True))
        ok, nk = {key(f): f for f in old["findings"]}, {key(f): f for f in new["findings"]}
        added, removed = sorted(set(nk) - set(ok)), sorted(set(ok) - set(nk))
        kinds = sorted({f["kind"] for f in old["findings"]} | {f["kind"] for f in new["findings"]})
        for kind in kinds:
            o = sum(1 for f in old["findings"] if f["kind"] == kind)
            n = sum(1 for f in new["findings"] if f["kind"] == kind)
            o_err = sum(1 for f in old["findings"] if f["kind"] == kind and f["severity"] == "error")
            n_err = sum(1 for f in new["findings"] if f["kind"] == kind and f["severity"] == "error")
            rows.append({"fixture": fx["name"], "study": fx["study"], "kind": kind,
                         "v010_findings": o, "v020_findings": n, "delta": n - o,
                         "v010_errors": o_err, "v020_errors": n_err,
                         "added": sum(1 for k in added if nk[k]["kind"] == kind),
                         "removed": sum(1 for k in removed if ok[k]["kind"] == kind)})
        rows.append({"fixture": fx["name"], "study": fx["study"], "kind": "ALL",
                     "v010_findings": len(old["findings"]), "v020_findings": len(new["findings"]),
                     "delta": len(new["findings"]) - len(old["findings"]),
                     "v010_errors": sum(1 for f in old["findings"] if f["severity"] == "error"),
                     "v020_errors": sum(1 for f in new["findings"] if f["severity"] == "error"),
                     "added": len(added), "removed": len(removed)})
        summary.append({
            **fx, "status": "ok",
            "files": [old["files"], new["files"]], "deps": [old["deps"], new["deps"]],
            "deps_by_via": [old["deps_by_via"], new["deps_by_via"]],
            "unresolved_by_reason": [old["unresolved_by_reason"], new["unresolved_by_reason"]],
            "seconds": [old["extract_seconds"] + old["check_seconds"],
                        new["extract_seconds"] + new["check_seconds"]],
            "v020_schema_issues": new["schema_issues"],
            "added_examples": [nk[k] for k in added[:25]],
            "removed_examples": [ok[k] for k in removed[:25]],
            "added_by_rule": dict(Counter(k[0] for k in added)),
            "removed_by_rule": dict(Counter(k[0] for k in removed)),
        })
    fields = ["fixture", "study", "kind", "v010_findings", "v020_findings", "delta",
              "v010_errors", "v020_errors", "added", "removed"]
    with open(out / "regression_deltas.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)
    (out / "summary.json").write_text(json.dumps(summary, indent=1, sort_keys=True, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
