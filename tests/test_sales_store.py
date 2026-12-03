import json
from datetime import datetime, timedelta, timezone

from src.modulo_backend.sales_store import SalesMetricsStore


def test_snapshot_aggregates_local_history_and_confirmed_orders(tmp_path):
    today = datetime.now(timezone.utc).date()
    history = {
        "schema_version": 1,
        "retention_days": 60,
        "daily_sales": [
            {
                "date": (today - timedelta(days=1)).isoformat(),
                "order_count": 4,
                "revenue": 120.0,
                "orders_by_hour": {"11:00": 2, "12:00": 2},
                "demo": True,
            }
        ],
        "orders": [],
    }
    data_path = tmp_path / "vendas.json"
    data_path.write_text(json.dumps(history), encoding="utf-8")
    store = SalesMetricsStore(data_path)

    created_at = datetime.combine(today, datetime.min.time(), tzinfo=timezone.utc).replace(hour=12)
    assert store.record_order(
        order_id="pedido-1",
        origin="mesa-1",
        items=[{"produto_id": 1, "nome": "X-Salada", "quantidade": 1}],
        total=35.5,
        created_at=created_at,
    )
    assert not store.record_order(
        order_id="pedido-1",
        origin="mesa-1",
        items=[],
        total=35.5,
        created_at=created_at,
    )

    snapshot = store.snapshot(today)
    assert snapshot["source"] == "arquivo-local"
    assert snapshot["demonstration"] is True
    assert snapshot["summary"]["total_orders"] == 5
    assert snapshot["summary"]["total_revenue"] == 155.5
    assert snapshot["summary"]["average_ticket"] == 31.1
    assert snapshot["insights"]["peak_hour"]["hour"] == "12:00"
    assert snapshot["daily"][-1]["date"] == today.isoformat()

    persisted = json.loads(data_path.read_text(encoding="utf-8"))
    assert len(persisted["orders"]) == 1
    assert persisted["orders"][0]["origin"] == "mesa-1"


def test_record_order_removes_sales_older_than_60_days(tmp_path):
    today = datetime.now(timezone.utc).date()
    old_date = (today - timedelta(days=60)).isoformat()
    recent_date = (today - timedelta(days=59)).isoformat()
    data_path = tmp_path / "vendas.json"
    data_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "retention_days": 60,
                "daily_sales": [
                    {"date": old_date, "order_count": 2, "revenue": 50, "orders_by_hour": {}},
                    {"date": recent_date, "order_count": 3, "revenue": 75, "orders_by_hour": {}},
                ],
                "orders": [],
            }
        ),
        encoding="utf-8",
    )
    store = SalesMetricsStore(data_path)

    store.record_order(order_id="novo-pedido", origin="balcao", items=[], total=20)

    persisted = json.loads(data_path.read_text(encoding="utf-8"))
    assert [row["date"] for row in persisted["daily_sales"]] == [recent_date]
    assert len(persisted["orders"]) == 1


def test_persistent_store_is_seeded_once_and_survives_reopen(tmp_path):
    seed_path = tmp_path / "seed.json"
    seed_data = {
        "schema_version": 1,
        "retention_days": 60,
        "daily_sales": [
            {
                "date": datetime.now(timezone.utc).date().isoformat(),
                "order_count": 7,
                "revenue": 140.0,
                "orders_by_hour": {"12:00": 7},
                "demo": True,
            }
        ],
        "orders": [],
    }
    seed_path.write_text(json.dumps(seed_data), encoding="utf-8")
    persistent_path = tmp_path / "volume" / "vendas.json"

    store = SalesMetricsStore(persistent_path, seed_path=seed_path)
    assert store.snapshot()["summary"]["total_orders"] == 7
    store.record_order(order_id="volume-order", origin="table-1", items=[], total=25.0)

    reopened_store = SalesMetricsStore(persistent_path, seed_path=seed_path)
    snapshot = reopened_store.snapshot()
    assert snapshot["summary"]["total_orders"] == 8
    assert len(json.loads(persistent_path.read_text(encoding="utf-8"))["orders"]) == 1
