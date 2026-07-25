"""Verification: every number the layer produces is checked against
independently hand-written SQL, and the fan-out bug is reproduced to prove the
guard is actually catching something real.

    python3 seed.py && python3 test_minisem.py     (or: pytest -q)
"""

import os

from minisem import Filter, Layer, Model, Query, SemanticError, connect

HERE = os.path.dirname(os.path.abspath(__file__))
T1 = {"tenant_id": 1}


def build():
    model = Model.load(os.path.join(HERE, "model.yml"))
    conn = connect(os.path.join(HERE, "retail.db"))
    return Layer(model, conn), conn


LAYER, CONN = build()


def raw(sql, *params):
    return CONN.execute(sql, params).fetchall()


def scalar(sql, *params):
    return raw(sql, *params)[0][0]


# -- basic aggregation matches hand-written SQL ---------------------------

def test_revenue_matches_handwritten_sql():
    got = LAYER.query(Query(metrics=["revenue"]), T1)["rows"][0]["revenue"]
    expected = scalar("select sum(amount) from orders where tenant_id = 1")
    assert round(got, 2) == round(expected, 2), (got, expected)


def test_filtered_metric_does_not_leak_into_siblings():
    """completed_revenue must filter itself without shrinking order_count."""
    row = LAYER.query(Query(metrics=["completed_revenue", "revenue", "order_count"]), T1)["rows"][0]
    assert round(row["completed_revenue"], 2) == round(
        scalar("select sum(amount) from orders where tenant_id=1 and status='completed'"), 2)
    assert round(row["revenue"], 2) == round(
        scalar("select sum(amount) from orders where tenant_id=1"), 2)
    assert row["order_count"] == scalar("select count(*) from orders where tenant_id=1")
    assert row["completed_revenue"] < row["revenue"]


def test_ratio_metric_is_computed_not_averaged():
    rows = LAYER.query(Query(metrics=["aov"], group_by=["customers.region"]), T1)["rows"]
    for r in rows:
        expected = scalar(
            "select sum(o.amount)*1.0/count(distinct o.id) from orders o "
            "join customers c on c.id=o.customer_id "
            "where o.tenant_id=1 and c.region=?", r["region"])
        assert round(r["aov"], 6) == round(expected, 6), r


def test_join_path_inferred_for_two_hop_dimension():
    """products is two hops from orders (orders -> line_items -> products)."""
    rows = LAYER.query(Query(metrics=["product_revenue"],
                             group_by=["products.category"]), T1)["rows"]
    for r in rows:
        expected = scalar(
            "select sum(li.quantity*li.unit_price) from orders o "
            "join line_items li on li.order_id=o.id "
            "join products p on p.id=li.product_id "
            "where o.tenant_id=1 and p.category=?", r["category"])
        assert round(r["product_revenue"], 2) == round(expected, 2), r


# -- the fan-out guard ----------------------------------------------------

def test_naive_join_really_does_double_count():
    """Reproduce the bug the guard exists to prevent. If this assertion ever
    fails, the fixture stopped being able to demonstrate fan-out."""
    truth = scalar("select sum(amount) from orders where tenant_id=1")
    naive = scalar("select sum(o.amount) from orders o "
                   "join line_items li on li.order_id=o.id "
                   "where o.tenant_id=1")
    assert naive > truth * 2, (naive, truth)


def test_additive_measure_across_fanout_is_refused():
    try:
        LAYER.query(Query(metrics=["revenue"], group_by=["products.category"]), T1)
    except SemanticError as exc:
        assert "double-count" in str(exc)
        assert "product_revenue" in str(exc)   # the hint names a safe metric
    else:
        raise AssertionError("expected SemanticError")


def test_distinct_count_across_fanout_is_allowed_and_correct():
    result = LAYER.query(Query(metrics=["order_count"],
                              group_by=["products.category"]), T1)
    assert any("distinct count" in n for n in result["notes"])
    for r in result["rows"]:
        expected = scalar(
            "select count(distinct o.id) from orders o "
            "join line_items li on li.order_id=o.id "
            "join products p on p.id=li.product_id "
            "where o.tenant_id=1 and p.category=?", r["category"])
        assert r["order_count"] == expected, r


def test_cross_grain_ratio_is_correct_per_group():
    rows = LAYER.query(Query(metrics=["units_per_order"],
                             group_by=["customers.region"]), T1)["rows"]
    for r in rows:
        units = scalar(
            "select sum(li.quantity) from orders o "
            "join customers c on c.id=o.customer_id "
            "join line_items li on li.order_id=o.id "
            "where o.tenant_id=1 and c.region=?", r["region"])
        orders = scalar(
            "select count(distinct o.id) from orders o "
            "join customers c on c.id=o.customer_id "
            "where o.tenant_id=1 and c.region=?", r["region"])
        assert round(r["units_per_order"], 6) == round(units / orders, 6), r


def test_product_revenue_reconciles_to_order_revenue():
    """The seed makes orders.amount the true line total, so the two grains must
    agree in aggregate even though they cannot be summed together."""
    by_cat = LAYER.query(Query(metrics=["product_revenue"],
                               group_by=["products.category"]), T1)["rows"]
    total = LAYER.query(Query(metrics=["revenue"]), T1)["rows"][0]["revenue"]
    assert round(sum(r["product_revenue"] for r in by_cat), 2) == round(total, 2)


# -- security and hygiene -------------------------------------------------

def test_tenants_are_isolated_and_partition_the_data():
    t1 = LAYER.query(Query(metrics=["revenue", "order_count"]), {"tenant_id": 1})["rows"][0]
    t2 = LAYER.query(Query(metrics=["revenue", "order_count"]), {"tenant_id": 2})["rows"][0]
    allt = LAYER.query(Query(metrics=["revenue", "order_count"]), {})["rows"][0]
    assert round(t1["revenue"] + t2["revenue"], 2) == round(allt["revenue"], 2)
    assert t1["order_count"] + t2["order_count"] == allt["order_count"]


def test_tenant_predicate_is_applied_to_every_scoped_entity():
    compiled = LAYER.compiler.compile(
        Query(metrics=["revenue"], group_by=["customers.region"]), T1)
    assert compiled.sql.count("tenant_id = ?") == 2      # orders and customers
    assert compiled.params.count(1) == 2


def test_filter_values_are_bound_not_interpolated():
    compiled = LAYER.compiler.compile(
        Query(metrics=["revenue"],
              filters=[Filter("orders.status", "=", "o'brien'; drop table orders--")]), T1)
    assert "drop table" not in compiled.sql
    assert "o'brien'; drop table orders--" in compiled.params
    LAYER.query(Query(metrics=["revenue"],
                      filters=[Filter("orders.status", "=", "x'; drop table orders--")]), T1)
    assert scalar("select count(*) from orders") == 240   # still there


def test_bad_references_are_rejected_at_compile_time():
    cases = [
        Query(metrics=["profit_margin"]),                        # no such metric
        Query(metrics=["revenue"], group_by=["orders.colour"]),  # no such dimension
        Query(metrics=["revenue"], group_by=["orders.ordered_at.decade"]),  # bad grain
        Query(metrics=["revenue"], group_by=["customers.region.month"]),    # not a time dim
        Query(metrics=["revenue"], filters=[Filter("orders.status", "~=", "x")]),  # bad op
    ]
    for q in cases:
        try:
            LAYER.compiler.compile(q, T1)
        except SemanticError:
            continue
        raise AssertionError(f"expected SemanticError for {q}")


def test_metadata_is_complete_enough_to_drive_an_agent():
    meta = LAYER.metadata()
    names = {m["name"] for m in meta["metrics"]}
    assert {"revenue", "aov", "product_revenue", "units_per_order"} <= names
    assert all(m["description"] for m in meta["metrics"])
    refs = {d["ref"] for d in meta["dimensions"]}
    assert {"orders.ordered_at", "customers.region", "products.category"} <= refs
    time_dim = next(d for d in meta["dimensions"] if d["ref"] == "orders.ordered_at")
    assert "month" in time_dim["granularities"]


def test_limit_is_always_present():
    compiled = LAYER.compiler.compile(Query(metrics=["revenue"], limit=10), T1)
    assert compiled.sql.rstrip().endswith("limit 10")


if __name__ == "__main__":
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_")]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"  pass  {name}")
        except Exception as exc:
            failed += 1
            print(f"  FAIL  {name}: {type(exc).__name__}: {exc}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    raise SystemExit(1 if failed else 0)
