"""Structural grammar tests; no authorization or source execution implied."""
from dataclasses import FrozenInstanceError, replace
import pytest

from app.engine.federation.plan import InvalidFederationPlan, parse_plan


def example():
    return {
        "version": 1,
        "left": {"database_id": "00000000-0000-4000-8000-000000000001", "table": "orders"},
        "right": {"database_id": "00000000-0000-4000-8000-000000000002", "table": "customers"},
        "join": {"left_column": "customer_id", "right_column": "id", "key_type": "int64"},
        "output": [{"side": "left", "column": "amount", "alias": "amount"},
                   {"side": "right", "column": "name", "alias": "name"}],
        "limits": {"input_rows_per_source": 999, "input_bytes_total": 2_000_000,
                   "output_rows": 1000, "output_bytes": 2_000_000, "timeout_seconds": 30},
    }


def test_round_trip_immutable_and_digest():
    raw = example()
    plan = parse_plan(raw)
    assert plan.to_wire() == raw
    assert len(plan.structural_digest()) == 64
    assert parse_plan(dict(reversed(list(raw.items())))).structural_digest() == plan.structural_digest()
    raw["left"]["table"] = "changed"
    assert plan.left.table == "orders"
    assert parse_plan(raw).structural_digest() != plan.structural_digest()
    with pytest.raises(FrozenInstanceError):
        plan.left.table = "changed"
    with pytest.raises(InvalidFederationPlan):
        replace(plan, version=2).structural_digest()


def test_hash_binds_source_order_and_output_order():
    raw = example()
    first = parse_plan(raw).structural_digest()
    raw["left"], raw["right"] = raw["right"], raw["left"]
    assert parse_plan(raw).structural_digest() != first
    raw = example()
    raw["output"].reverse()
    assert parse_plan(raw).structural_digest() != first


@pytest.mark.parametrize("edit", [
    lambda p: p.update(version=True),
    lambda p: p.update(version=2),
    lambda p: p.update(org_id="injected"),
    lambda p: p.update(sql="SELECT *"),
    lambda p: p.pop("limits"),
    lambda p: p["left"].update(uri="secret"),
    lambda p: p["left"].update(database_id=p["right"]["database_id"]),
    lambda p: p["left"].update(database_id="00000000-0000-0000-0000-000000000000"),
    lambda p: p["left"].update(database_id="00000000-0000-4000-8000-00000000000A"),
    lambda p: p["left"].update(table="public.orders"),
    lambda p: p["left"].update(table="orders; DROP TABLE"),
    lambda p: p["left"].update(table="x"*64),
    lambda p: p["left"].update(table="ordérs"),
    lambda p: p["join"].update(key_type="float"),
    lambda p: p["join"].update(key_type=[]),
    lambda p: p["join"].update(left_column="*"),
    lambda p: p["join"].update(operator="OR"),
    lambda p: p.update(output=[]),
    lambda p: p.update(output=p["output"]*9),
    lambda p: p["output"][1].update(alias="AMOUNT"),
    lambda p: p["output"][1].update(side="other"),
    lambda p: p["output"][1].update(expression="sum(name)"),
    lambda p: p["limits"].update(output_rows=0),
    lambda p: p["limits"].update(output_rows=1001),
    lambda p: p["limits"].update(output_bytes=2_000_001),
    lambda p: p["limits"].update(input_bytes_total=2_000_001),
    lambda p: p["limits"].update(input_rows_per_source=1000),
    lambda p: p["limits"].update(timeout_seconds=31),
    lambda p: p["limits"].update(timeout_seconds=1.0),
    lambda p: p["limits"].update(timeout_seconds=True),
    lambda p: p["limits"].update(timeout_seconds=float("nan")),
])
def test_reject_invalid_plan(edit):
    raw = example()
    edit(raw)
    with pytest.raises(InvalidFederationPlan, match=r"^Invalid federation plan\.$"):
        parse_plan(raw)


@pytest.mark.parametrize("value", [None, [], True, "not JSON", 1])
def test_non_object(value):
    with pytest.raises(InvalidFederationPlan):
        parse_plan(value)
