"""K10 metric-threshold: a numeric size/complexity threshold, warning by default.

Metrics (``metric:``):

``lines``           physical lines of a file -- every language;
``functions``       number of function/method definitions in a file -- Python;
``function_lines``  length of each function in lines, ``def`` to its last
                    line (one finding per function over the limit) -- Python;
``cyclomatic``      cyclomatic complexity of each function, computed from the
                    ``ast`` (see ``limen.extract.python``) -- Python.

Function-level metrics are reported at the ``def`` line with the qualified
function name as target.  Files of other languages carry no function facts and
are skipped by the function metrics; ``limen spec validate`` rejects a rule
whose scope contains no root of a language that provides the metric.
"""
from __future__ import annotations

from ..spec.model import Rule
from .base import Finding, RuleContext, Scope, make_finding

#: metric -> languages whose extractor provides it
METRIC_LANGUAGES = {
    "lines": {"python", "js", "php", "java"},
    "functions": {"python"},
    "function_lines": {"python"},
    "cyclomatic": {"python"},
}

_LABEL = {"function_lines": "lines", "cyclomatic": "cyclomatic complexity"}


def check(rule: Rule, ctx: RuleContext) -> list[Finding]:
    metric = rule.params.get("metric", "lines")
    maximum = rule.params.get("max")
    scope = Scope(rule.scope)
    out: list[Finding] = []
    if maximum is None or metric not in METRIC_LANGUAGES:
        return out  # rejected earlier by the schema
    maximum = int(maximum)
    for f in ctx.index.files:
        if not scope.file_matches(f):
            continue
        if metric == "lines":
            if f.lines > maximum:
                out.append(make_finding(
                    rule, file=f.path, unit=f.unit,
                    message=f"{rule.message} [{f.lines} lines > {maximum}]"))
            continue
        if not f.metrics:
            continue
        if metric == "functions":
            n = int(f.metrics.get("functions", 0))
            if n > maximum:
                out.append(make_finding(
                    rule, file=f.path, unit=f.unit,
                    message=f"{rule.message} [{n} functions > {maximum}]"))
            continue
        key = "lines" if metric == "function_lines" else "cyclomatic"
        for fn in f.metrics.get("function_list", []):
            value = int(fn.get(key, 0))
            if value > maximum:
                out.append(make_finding(
                    rule, file=f.path, line=fn.get("line"), unit=f.unit,
                    target=fn.get("name"),
                    message=(f"{rule.message} [{fn.get('name')}: "
                             f"{_LABEL[metric]} {value} > {maximum}]")))
    return out
