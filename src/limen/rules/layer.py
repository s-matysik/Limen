"""K1 layer-dependency: the direction of dependencies between declared layers.

Two forms:

* ``forbid: {from_layer: A, to_layer: B}`` -- files in layer A must not depend
  on files in layer B;
* no ``forbid`` -- the rule enforces ``layers.allowed_direction``: a dependency
  from one declared layer to another is allowed only when the pair is listed
  there (``"ui -> domain"``); pairs are not transitive, list every permitted
  pair.  (v0.1.0 parsed ``allowed_direction`` and ignored it.)
"""
from __future__ import annotations

from ..spec.model import Rule
from .base import (ExemptionSet, Finding, RuleContext, Scope, expired_message,
                   make_finding)


def parse_direction(entries) -> set[tuple[str, str]]:
    out = set()
    for e in entries or []:
        a, sep, b = str(e).partition("->")
        if sep and a.strip() and b.strip():
            out.add((a.strip(), b.strip()))
    return out


def check(rule: Rule, ctx: RuleContext) -> list[Finding]:
    forbid = rule.params.get("forbid") or {}
    from_layer, to_layer = forbid.get("from_layer"), forbid.get("to_layer")
    allowed = None if forbid else parse_direction(ctx.spec.allowed_direction)
    scope = Scope(rule.scope)
    exempt = ExemptionSet.parse(rule.params.get("exempt"),
                                f"{rule.spec_path}.exempt", ctx.today)
    out: list[Finding] = []
    for f in ctx.index.files:
        if not scope.file_matches(f):
            continue
        if allowed is None and f.layer != from_layer:
            continue
        if allowed is not None and f.layer is None:
            continue
        for dep in sorted(f.deps, key=lambda d: (d.line, d.target)):
            t = ctx.index.resolve_target(dep.target)
            if t is None or t is f:
                continue
            if allowed is None:
                if t.layer != to_layer:
                    continue
            else:
                if t.layer is None or t.layer == f.layer or (f.layer, t.layer) in allowed:
                    continue
            if not scope.dep_matches(f, t):
                continue
            status, ex = exempt.check(target=dep.target, path=f.path)
            if status == "active":
                continue
            if status == "expired":
                out.append(make_finding(rule, file=f.path, line=dep.line,
                                        unit=f.unit, target=dep.target,
                                        severity="error",
                                        message=expired_message(rule, ex),
                                        exemptible=True,
                                        spec_path=ex.spec_path))
                continue
            message = None
            if allowed is not None:
                message = f"{rule.message} [{f.layer} -> {t.layer} is not an allowed direction]"
            out.append(make_finding(rule, file=f.path, line=dep.line,
                                    unit=f.unit, target=dep.target,
                                    message=message,
                                    exemptible=True,
                                    spec_path=f"{rule.spec_path}.exempt"))
    return out
