"""minisem — a semantic layer in one file.

Request in  ->  {metrics, group_by, filters, limit}
SQL out     ->  correct SQL for the underlying warehouse, with join paths
                inferred, fan-out prevented, and tenant isolation enforced.

The public surface is deliberately small:

    model = Model.load("model.yml")
    layer = Layer(model, connect("retail.db"))
    layer.query(Query(metrics=["aov"], group_by=["customers.region"]),
                context={"tenant_id": 1})

Nothing here is production-grade (no cache, no cost limits, one dialect and a
half), but every concept a real semantic layer needs is present and working.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections import deque
from dataclasses import dataclass, field
from typing import Any

import yaml


class SemanticError(Exception):
    """Raised when a request is expressible but not *meaningful*.

    This is the class of error that separates a semantic layer from a query
    builder. A query builder would happily emit the wrong number.
    """


# --------------------------------------------------------------------------
# dialects
# --------------------------------------------------------------------------

class SQLiteDialect:
    name = "sqlite"

    def date_trunc(self, grain: str, expr: str) -> str:
        return {
            "day": f"date({expr})",
            "week": f"date({expr}, 'weekday 0', '-6 days')",
            "month": f"strftime('%Y-%m-01', {expr})",
            "year": f"strftime('%Y-01-01', {expr})",
        }[grain]

    def null_safe_eq(self, a: str, b: str) -> str:
        return f"{a} IS {b}"


class PostgresDialect:
    """Not exercised by the demo — here to show the seam is real."""
    name = "postgres"

    def date_trunc(self, grain: str, expr: str) -> str:
        return f"date_trunc('{grain}', {expr})::date"

    def null_safe_eq(self, a: str, b: str) -> str:
        return f"{a} IS NOT DISTINCT FROM {b}"


ADDITIVE_AGGS = {"sum", "avg", "min", "max"}
REVERSE = {"many_to_one": "one_to_many",
           "one_to_many": "many_to_one",
           "one_to_one": "one_to_one"}


# --------------------------------------------------------------------------
# model
# --------------------------------------------------------------------------

@dataclass
class DimRef:
    entity: str
    name: str
    granularity: str | None = None

    @property
    def alias(self) -> str:
        return f"{self.name}_{self.granularity}" if self.granularity else self.name


class Model:
    def __init__(self, spec: dict, dialect=None):
        self.spec = spec
        self.dialect = dialect or SQLiteDialect()
        self.entities: dict = spec["entities"]
        self.metrics: dict = spec["metrics"]
        self.base: str = spec["base_entity"]
        self.graph = self._build_graph()

    @classmethod
    def load(cls, path: str, dialect=None) -> "Model":
        with open(path) as fh:
            return cls(yaml.safe_load(fh), dialect=dialect)

    # -- entity graph ------------------------------------------------------

    def _build_graph(self) -> dict:
        """Relationships are declared once, in one direction, and made
        traversable in both. `orders -> line_items (one_to_many)` implies
        `line_items -> orders (many_to_one)`."""
        g: dict[str, dict] = {name: {} for name in self.entities}
        for name, ent in self.entities.items():
            for target, join in (ent.get("joins") or {}).items():
                if target not in self.entities:
                    raise SemanticError(f"{name} joins unknown entity {target!r}")
                g[name][target] = {"on": join["sql_on"], "type": join["type"]}
                g[target][name] = {"on": join["sql_on"], "type": REVERSE[join["type"]]}
        return g

    def path(self, src: str, dst: str) -> list[tuple[str, str, dict]]:
        """Shortest join path as a list of (from, to, edge). BFS, so ambiguous
        multi-path schemas resolve to the shortest — a real layer would make you
        name the path explicitly instead."""
        if src == dst:
            return []
        seen = {src}
        queue = deque([(src, [])])
        while queue:
            node, trail = queue.popleft()
            for nxt, edge in self.graph[node].items():
                if nxt in seen:
                    continue
                step = trail + [(node, nxt, edge)]
                if nxt == dst:
                    return step
                seen.add(nxt)
                queue.append((nxt, step))
        raise SemanticError(f"no join path from {src!r} to {dst!r}")

    def fans_out(self, grain: str, other: str) -> bool:
        """Does joining `other` duplicate rows of `grain`?

        True whenever the path traverses a one_to_many edge. This single check
        is what stops `sum(orders.amount)` from being double-counted when a
        query reaches through line_items.
        """
        return any(e["type"] == "one_to_many" for _, _, e in self.path(grain, other))

    # -- resolution --------------------------------------------------------

    def resolve_dim(self, ref: str) -> DimRef:
        parts = ref.split(".")
        if len(parts) not in (2, 3):
            raise SemanticError(f"bad dimension reference {ref!r}; "
                                "use entity.dimension[.granularity]")
        entity, name = parts[0], parts[1]
        gran = parts[2] if len(parts) == 3 else None
        spec = (self.entities.get(entity, {}).get("dimensions") or {}).get(name)
        if spec is None:
            raise SemanticError(f"unknown dimension {entity}.{name}")
        if spec["type"] == "time":
            gran = gran or "day"
            if gran not in spec.get("granularities", []):
                raise SemanticError(
                    f"{entity}.{name} has no granularity {gran!r}; "
                    f"available: {spec.get('granularities')}")
        elif gran:
            raise SemanticError(f"{entity}.{name} is not a time dimension")
        return DimRef(entity, name, gran)

    def dim_sql(self, ref: DimRef) -> str:
        spec = self.entities[ref.entity]["dimensions"][ref.name]
        if spec["type"] == "time":
            return self.dialect.date_trunc(ref.granularity, spec["sql"])
        return spec["sql"]

    def leaf_metrics(self, name: str) -> list[str]:
        """Ratio metrics expand into their components; simple metrics are leaves."""
        spec = self.metrics.get(name)
        if spec is None:
            raise SemanticError(f"unknown metric {name!r}")
        if "ratio" in spec:
            return (self.leaf_metrics(spec["ratio"]["numerator"])
                    + self.leaf_metrics(spec["ratio"]["denominator"]))
        return [name]

    def metric_grain(self, name: str) -> str:
        return self.metrics[name]["measure"].split(".")[0]

    def measure_spec(self, name: str) -> dict:
        entity, measure = self.metrics[name]["measure"].split(".")
        spec = (self.entities[entity].get("measures") or {}).get(measure)
        if spec is None:
            raise SemanticError(f"metric {name!r} points at unknown measure "
                                f"{entity}.{measure}")
        return spec

    # -- introspection (this is what you hand an LLM or an MCP tool) --------

    def metadata(self) -> dict:
        dims = []
        for ename, ent in self.entities.items():
            for dname, d in (ent.get("dimensions") or {}).items():
                dims.append({
                    "ref": f"{ename}.{dname}",
                    "type": d["type"],
                    "granularities": d.get("granularities"),
                    "description": d.get("description"),
                })
        metrics = []
        for mname, m in self.metrics.items():
            metrics.append({
                "name": mname,
                "description": (m.get("description") or "").strip(),
                "kind": "ratio" if "ratio" in m else "simple",
                "format": m.get("format"),
                "grain": None if "ratio" in m else self.metric_grain(mname),
            })
        return {"model": self.spec["name"], "metrics": metrics, "dimensions": dims}


# --------------------------------------------------------------------------
# query
# --------------------------------------------------------------------------

@dataclass
class Filter:
    dimension: str
    op: str
    value: Any

    OPS = {"=", "!=", ">", ">=", "<", "<=", "in", "like"}


@dataclass
class Query:
    metrics: list[str]
    group_by: list[str] = field(default_factory=list)
    filters: list[Filter] = field(default_factory=list)
    order_by: list[str] = field(default_factory=list)
    limit: int = 500

    @classmethod
    def from_dict(cls, d: dict) -> "Query":
        return cls(
            metrics=d["metrics"],
            group_by=d.get("group_by", []),
            filters=[Filter(**f) for f in d.get("filters", [])],
            order_by=d.get("order_by", []),
            limit=int(d.get("limit", 500)),
        )


@dataclass
class Compiled:
    sql: str
    params: list
    columns: list[str]
    notes: list[str]


# --------------------------------------------------------------------------
# compiler
# --------------------------------------------------------------------------

class Compiler:
    def __init__(self, model: Model):
        self.m = model

    def compile(self, q: Query, context: dict | None = None) -> Compiled:
        context = context or {}
        notes: list[str] = []

        for name in q.metrics:
            if name not in self.m.metrics:
                raise SemanticError(f"unknown metric {name!r}")

        leaves: list[str] = []
        for name in q.metrics:
            for leaf in self.m.leaf_metrics(name):
                if leaf not in leaves:
                    leaves.append(leaf)

        group_dims = [self.m.resolve_dim(r) for r in q.group_by]
        filter_dims = [self.m.resolve_dim(f.dimension) for f in q.filters]

        # entities the *grouping and filtering* forces into every subquery
        shared_entities = {d.entity for d in group_dims} | {d.entity for d in filter_dims}

        # group leaf metrics by the grain they live at
        grains: dict[str, list[str]] = {}
        for leaf in leaves:
            grains.setdefault(self.m.metric_grain(leaf), []).append(leaf)

        self._check_fanout(grains, group_dims, notes)

        subqueries = []
        params: list = []
        for grain, metric_names in grains.items():
            sql, sub_params = self._grain_subquery(
                grain, metric_names, group_dims, q.filters, shared_entities, context)
            subqueries.append((f"g_{grain}", sql, metric_names))
            params += sub_params

        if len(subqueries) > 1:
            notes.append(
                f"{len(subqueries)} grains ({', '.join(grains)}) aggregated "
                "independently, then stitched on the group-by keys — never joined "
                "before aggregation.")

        sql = self._assemble(subqueries, group_dims, q, leaves)
        columns = [d.alias for d in group_dims] + list(q.metrics)
        return Compiled(sql=sql, params=params, columns=columns, notes=notes)

    # -- correctness gate --------------------------------------------------

    def _check_fanout(self, grains, group_dims, notes):
        for grain, metric_names in grains.items():
            for dim in group_dims:
                if dim.entity == grain or not self.m.fans_out(grain, dim.entity):
                    continue
                # Grouping by this dimension splits rows of `grain`. Additive
                # aggregates over `grain` become meaningless; distinct counts
                # survive.
                bad = [n for n in metric_names
                       if self.m.measure_spec(n)["agg"] in ADDITIVE_AGGS]
                if bad:
                    safe = self._safe_alternatives(dim.entity)
                    raise SemanticError(
                        f"cannot group {', '.join(bad)} by {dim.entity}.{dim.name}: "
                        f"reaching {dim.entity} from {grain} fans out rows, so the "
                        f"sum would double-count. "
                        + (f"Use one of these instead: {', '.join(safe)}."
                           if safe else "No metric in this model is safe here."))
                notes.append(
                    f"{', '.join(metric_names)} is a distinct count, so grouping by "
                    f"{dim.entity}.{dim.name} is safe despite the fan-out — it reads "
                    f"as '{grain} containing that value'.")

    def _safe_alternatives(self, dim_entity: str) -> list[str]:
        out = []
        for name, spec in self.m.metrics.items():
            if "ratio" in spec:
                continue
            grain = self.m.metric_grain(name)
            try:
                if not self.m.fans_out(grain, dim_entity):
                    out.append(name)
            except SemanticError:
                pass
        return out

    # -- per-grain aggregation --------------------------------------------

    def _grain_subquery(self, grain, metric_names, group_dims, filters,
                        shared_entities, context):
        base = self.m.base
        needed = {base, grain} | shared_entities
        joins = self._join_clauses(base, needed)

        select, group = [], []
        for d in group_dims:
            select.append(f"{self.m.dim_sql(d)} as {d.alias}")
            group.append(self.m.dim_sql(d))

        for name in metric_names:
            select.append(f"{self._agg_expr(name)} as {name}")

        where, params = self._where(filters, needed, context)

        lines = [f"select {', '.join(select)}",
                 f"from {self.m.entities[base]['table']} {self.m.entities[base]['alias']}"]
        lines += joins
        if where:
            lines.append("where " + " and ".join(where))
        if group:
            lines.append("group by " + ", ".join(group))
        return "\n".join("  " + ln for ln in lines), params

    def _agg_expr(self, metric_name: str) -> str:
        spec = self.m.measure_spec(metric_name)
        agg, expr = spec["agg"], spec["sql"]
        mfilter = self.m.metrics[metric_name].get("filter")
        if mfilter:
            # A filtered metric becomes a conditional aggregate rather than a
            # second scan — same pass, no extra join.
            expr = f"case when {mfilter} then {expr} end"
        if agg == "count_distinct":
            return f"count(distinct {expr})"
        return f"{agg}({expr})"

    def _join_clauses(self, base: str, needed: set[str]) -> list[str]:
        """Union the shortest paths from base to every needed entity, emitted in
        dependency order so each ON clause only references tables already in
        scope."""
        emitted, clauses = {base}, []
        for target in sorted(needed - {base}):
            for src, dst, edge in self.m.path(base, target):
                if dst in emitted:
                    continue
                ent = self.m.entities[dst]
                clauses.append(f"left join {ent['table']} {ent['alias']} on {edge['on']}")
                emitted.add(dst)
        return clauses

    def _where(self, filters, needed, context):
        where, params = [], []

        # Row-level security. Applied to every in-scope entity that declares a
        # tenant column, sourced from the session context — not from the request.
        tenant = context.get("tenant_id")
        for name in sorted(needed):
            col = self.m.entities[name].get("tenant_column")
            if col and tenant is not None:
                where.append(f"{self.m.entities[name]['alias']}.{col} = ?")
                params.append(tenant)

        for f in filters:
            if f.op not in Filter.OPS:
                raise SemanticError(f"unsupported operator {f.op!r}")
            sql = self.m.dim_sql(self.m.resolve_dim(f.dimension))
            if f.op == "in":
                if not isinstance(f.value, (list, tuple)) or not f.value:
                    raise SemanticError("`in` needs a non-empty list")
                where.append(f"{sql} in ({', '.join('?' * len(f.value))})")
                params += list(f.value)
            else:
                where.append(f"{sql} {f.op} ?")
                params.append(f.value)
        return where, params

    # -- stitching ---------------------------------------------------------

    def _assemble(self, subqueries, group_dims, q, leaves):
        dialect = self.m.dialect
        keys = [d.alias for d in group_dims]

        stitched = len(subqueries) > 1
        key_exprs = [f"k.{k}" if stitched else k for k in keys]

        outer = list(key_exprs)
        for name in q.metrics:
            spec = self.m.metrics[name]
            if "ratio" in spec:
                num = self._qualify(spec["ratio"]["numerator"], subqueries)
                den = self._qualify(spec["ratio"]["denominator"], subqueries)
                outer.append(f"{num} / nullif({den} * 1.0, 0) as {name}")
            else:
                expr = self._qualify(name, subqueries)
                outer.append(expr if expr == name else f"{expr} as {name}")

        ctes = [f"{alias} as (\n{sql}\n)" for alias, sql, _ in subqueries]

        if not stitched:
            alias = subqueries[0][0]
            body = f"select {', '.join(outer)}\nfrom {alias}"
        elif keys:
            union = "\n    union\n".join(
                f"    select {', '.join(keys)} from {alias}" for alias, _, _ in subqueries)
            ctes.append("keys as (\n" + union + "\n)")
            body = f"select {', '.join(outer)}\nfrom keys k"
            for alias, _, _ in subqueries:
                on = " and ".join(dialect.null_safe_eq(f"k.{k}", f"{alias}.{k}") for k in keys)
                body += f"\nleft join {alias} on {on}"
        else:
            first = subqueries[0][0]
            body = f"select {', '.join(outer)}\nfrom {first}"
            for alias, _, _ in subqueries[1:]:
                body += f"\ncross join {alias}"

        sql = "with " + ",\n".join(ctes) + "\n" + body
        order = q.order_by or key_exprs[:1]
        if order:
            sql += "\norder by " + ", ".join(order)
        sql += f"\nlimit {int(q.limit)}"
        return sql

    def _qualify(self, leaf: str, subqueries) -> str:
        if len(subqueries) == 1:
            return leaf
        for alias, _, names in subqueries:
            if leaf in names:
                return f"{alias}.{leaf}"
        raise SemanticError(f"internal: {leaf} not assigned to a grain")


# --------------------------------------------------------------------------
# execution
# --------------------------------------------------------------------------

class Layer:
    def __init__(self, model: Model, conn: sqlite3.Connection):
        self.model = model
        self.compiler = Compiler(model)
        self.conn = conn
        self._lock = threading.Lock()

    def query(self, q: Query, context: dict | None = None) -> dict:
        compiled = self.compiler.compile(q, context)
        with self._lock:
            rows = self.conn.execute(compiled.sql, compiled.params).fetchall()
        return {"rows": [dict(zip(compiled.columns, r)) for r in rows],
                "sql": compiled.sql,
                "params": compiled.params,
                "notes": compiled.notes}

    def metadata(self) -> dict:
        return self.model.metadata()


def connect(path: str) -> sqlite3.Connection:
    # check_same_thread=False so the HTTP server can share one read-only
    # connection; Layer serialises access with a lock.
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.execute("pragma foreign_keys = on")
    return conn


if __name__ == "__main__":
    print(json.dumps(Model.load("model.yml").metadata(), indent=2))
