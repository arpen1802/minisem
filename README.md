# minisem

A working semantic layer in ~450 lines of Python. Business definitions go in
`model.yml`; consumers send `{metrics, group_by, filters}` and get correct SQL
plus results. No dependencies beyond PyYAML.

```bash
pip install pyyaml
python3 seed.py          # builds retail.db (deterministic, 240 orders, 2 tenants)
python3 test_minisem.py  # 15 checks against independently hand-written SQL
python3 demo.py          # 8 annotated cases, each printing the compiled SQL
python3 api.py           # http://localhost:8765 — API + a dashboard built from /metadata
```

## Files

| File | What it is |
|---|---|
| `model.yml` | The semantic model: entities, relationships, dimensions, measures, metrics. The only file a business user should ever need to touch. |
| `minisem.py` | Model loader, entity graph, compiler, executor. The compiler is the interesting part. |
| `seed.py` | Builds a toy warehouse shaped to expose fan-out and multi-tenancy. |
| `demo.py` | Eight narrated cases from trivial to refused-on-purpose. |
| `test_minisem.py` | Verification. Every number is cross-checked against hand-written SQL. |
| `api.py` | REST edge + a zero-config dashboard, stdlib only. |

## What it actually implements

- **Join path inference** — BFS over the entity graph. Ask for `revenue` by
  `products.category` and the compiler works out `orders → line_items → products`.
- **Fan-out prevention** — the reason this file exists. See below.
- **Multi-grain queries** — metrics at different grains are aggregated in
  separate CTEs and stitched on the group-by keys, never joined before
  aggregation.
- **Ratio metrics** — numerator and denominator resolved independently, so
  `units_per_order` works across two grains.
- **Filtered metrics** — compiled to conditional aggregates, so
  `completed_revenue` and `order_count` can appear in the same row without one
  filtering the other.
- **Time granularity** — `orders.ordered_at.month` is a dimension reference,
  not a SQL function the client writes.
- **Row-level security** — the tenant predicate is injected into every scoped
  entity from the session context. There is no tenant field in the request, so
  a client cannot widen its own scope.
- **Introspection** — `/metadata` returns the full metric and dimension
  vocabulary with descriptions. This is what you'd register as an MCP tool.
- **Pluggable dialect** — `SQLiteDialect` and `PostgresDialect` show the seam.

## The fan-out problem, concretely

`orders.amount` is the order total. Join `line_items` and each order row is
duplicated once per line:

```sql
select sum(amount) from orders where tenant_id = 1;                    --  50,867  ✓
select sum(o.amount) from orders o join line_items li
  on li.order_id = o.id where o.tenant_id = 1;                         -- 152,227  ✗
```

That 3× inflation is what you get from grouping order revenue by product
category with a hand-written join. It doesn't error. It doesn't look wrong. It
just reports a revenue figure 199% too high.

minisem refuses:

```
SemanticError: cannot group revenue by products.category: reaching products
from orders fans out rows, so the sum would double-count.
Use one of these instead: units_sold, product_revenue.
```

The rule is four lines in `Compiler._check_fanout`: if the join path from a
metric's grain to a grouping dimension traverses a `one_to_many` edge, additive
aggregates over that grain are invalid. Distinct counts survive — `order_count`
by category is well-defined, it just means "orders containing that category",
and the layer says so in `notes`.

This is the case worth internalising. Text-to-SQL against raw tables gets it
wrong routinely, and the failure is silent.

## What's deliberately missing

Pre-aggregation and caching (the bulk of production effort), HLL sketches for
rollable distinct counts, cumulative and window metrics with a date spine,
query cost limits, ambiguous-join-path disambiguation, and column-level
security. Each is a natural next exercise.

## Ideas to extend it

1. **Cache layer** — key on `(tenant, metrics, group_by, filters, limit)`,
   invalidate on a `max(ordered_at)` freshness check. Then add a rollup table
   at month grain and teach the compiler to rewrite queries onto it when the
   requested granularity is coarser.
2. **Cumulative metric** — add `kind: cumulative, window: 30 days` and generate
   a date spine plus a self-join. This is where naive `GROUP BY` breaks down.
3. **MCP server** — wrap `/metadata` and `/query` as two tools. The agent gets
   a governed metric list instead of table access, and `SemanticError` messages
   become useful feedback it can act on.
4. **Align with OSI** — the Open Semantic Interchange v1.0 spec (January 2026)
   is a vendor-neutral YAML format for exactly this. Write a converter from
   `model.yml` to OSI and you get portability to Cube, dbt, and Snowflake.
