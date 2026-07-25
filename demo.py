"""Walk through what the layer does, one case at a time.

    python3 seed.py && python3 demo.py
"""

import os
import textwrap

from minisem import Filter, Layer, Model, Query, SemanticError, connect

HERE = os.path.dirname(os.path.abspath(__file__))


def show(layer, title, q, context, why=""):
    print("\n" + "=" * 78)
    print(title)
    if why:
        print(textwrap.fill(why, 78, initial_indent="  ", subsequent_indent="  "))
    print("=" * 78)
    print("request:", {"metrics": q.metrics, "group_by": q.group_by,
                       "filters": [f.__dict__ for f in q.filters]})
    try:
        result = layer.query(q, context)
    except SemanticError as exc:
        print("\nREFUSED — SemanticError:")
        print(textwrap.fill(str(exc), 74, initial_indent="  ", subsequent_indent="  "))
        return
    print("\ncompiled sql:")
    print(textwrap.indent(result["sql"], "  "))
    print("\nparams:", result["params"])
    for note in result["notes"]:
        print("\nnote:", textwrap.fill(note, 72, subsequent_indent="      "))
    print("\nrows:")
    for row in result["rows"][:8]:
        print("  " + ", ".join(
            f"{k}={v:,.2f}" if isinstance(v, float) else f"{k}={v}"
            for k, v in row.items()))
    if len(result["rows"]) > 8:
        print(f"  ... {len(result['rows']) - 8} more")


def main() -> None:
    model = Model.load(os.path.join(HERE, "model.yml"))
    layer = Layer(model, connect(os.path.join(HERE, "retail.db")))
    t1 = {"tenant_id": 1}

    show(layer, "1. Simplest possible query",
         Query(metrics=["revenue"]), t1,
         "No group by, one metric. Note the tenant filter appears without the "
         "client asking for it.")

    show(layer, "2. A join the client never wrote",
         Query(metrics=["revenue", "order_count", "aov"],
               group_by=["customers.region"]), t1,
         "The request names a dimension on a different entity. The compiler "
         "found orders -> customers itself, and aov is assembled from two "
         "measures in one pass.")

    show(layer, "3. Time granularity is a property of the dimension",
         Query(metrics=["completed_revenue", "order_count"],
               group_by=["orders.ordered_at.month"]), t1,
         "completed_revenue carries its own filter, compiled to a conditional "
         "aggregate rather than a WHERE clause — so order_count still counts "
         "every order.")

    show(layer, "4. Two grains in one request",
         Query(metrics=["units_per_order", "units_sold", "order_count"],
               group_by=["customers.region"]), t1,
         "units_sold lives at line_items grain, order_count at orders grain. "
         "Each is aggregated in its own CTE and stitched on region. Joining "
         "first would have multiplied the order count by the line count.")

    show(layer, "5. The query a semantic layer should refuse",
         Query(metrics=["revenue"], group_by=["products.category"]), t1,
         "Reaching products requires line_items, which fans out orders. "
         "sum(orders.amount) by category is not a real number. This is the "
         "query text-to-SQL answers confidently and wrongly.")

    show(layer, "6. The same slice, expressed correctly",
         Query(metrics=["product_revenue", "units_sold", "order_count"],
               group_by=["products.category"],
               order_by=["product_revenue desc"]), t1,
         "product_revenue is defined at line_items grain, so it survives the "
         "fan-out. order_count is a distinct count, which also survives — it "
         "now reads as 'orders containing this category'.")

    show(layer, "7. Filters and multi-value predicates",
         Query(metrics=["revenue", "aov"],
               group_by=["customers.plan"],
               filters=[Filter("orders.status", "in", ["completed", "pending"]),
                        Filter("orders.ordered_at.month", ">=", "2026-04-01")]), t1,
         "Filters resolve through the same dimension vocabulary as group_by, "
         "and values are bound as parameters, never interpolated.")

    print("\n" + "=" * 78)
    print("8. Tenant isolation")
    print("=" * 78)
    for tenant in (1, 2, None):
        q = Query(metrics=["revenue", "order_count"])
        rows = layer.query(q, {"tenant_id": tenant} if tenant else {})["rows"]
        label = f"tenant {tenant}" if tenant else "no context (admin)"
        print(f"  {label:<20} {rows[0]}")
    print("\n  The same request object returns different data. The client could "
          "not\n  have widened its own scope — there is no tenant field in the "
          "request.")


if __name__ == "__main__":
    main()
