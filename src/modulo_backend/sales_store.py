from __future__ import annotations

import json
import os
import tempfile
import threading
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional


PROJECT_ROOT = Path(__file__).resolve().parents[2]
RETENTION_DAYS = 60


class SalesMetricsStore:
    """Persiste vendas confirmadas e agrega o histórico local de 60 dias."""

    def __init__(self, data_path: Optional[Path] = None, seed_path: Optional[Path] = None) -> None:
        self.data_path = Path(data_path) if data_path else PROJECT_ROOT / "data" / "vendas_metricas.json"
        self._lock = threading.RLock()
        self.data_path.parent.mkdir(parents=True, exist_ok=True)
        if not self.data_path.exists():
            seed_file = Path(seed_path) if seed_path else None
            if seed_file and seed_file.resolve() != self.data_path.resolve() and seed_file.exists():
                self._write_data(self._read_json(seed_file))
            else:
                self._write_data(
                    {
                        "schema_version": 1,
                        "retention_days": RETENTION_DAYS,
                        "daily_sales": [],
                        "orders": [],
                    }
                )
        self._read_data()

    @staticmethod
    def _read_json(path: Path) -> Dict[str, Any]:
        try:
            with path.open("r", encoding="utf-8") as data_file:
                data = json.load(data_file)
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"Não foi possível ler o histórico de vendas em {path}: {exc}") from exc
        if (
            not isinstance(data, dict)
            or data.get("schema_version") != 1
            or not isinstance(data.get("daily_sales"), list)
            or not isinstance(data.get("orders"), list)
        ):
            raise ValueError(f"Formato inválido para o histórico de vendas em {path}.")
        return data

    def _read_data(self) -> Dict[str, Any]:
        return self._read_json(self.data_path)

    def _write_data(self, data: Dict[str, Any]) -> None:
        temporary_path: Optional[str] = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.data_path.parent,
                prefix=f".{self.data_path.name}.",
                suffix=".tmp",
                delete=False,
            ) as data_file:
                temporary_path = data_file.name
                json.dump(data, data_file, ensure_ascii=False, indent=2)
                data_file.write("\n")
            os.replace(temporary_path, self.data_path)
        except OSError as exc:
            raise RuntimeError(f"Não foi possível salvar o histórico de vendas em {self.data_path}: {exc}") from exc

    @staticmethod
    def _window_start(today: date) -> date:
        return today - timedelta(days=RETENTION_DAYS - 1)

    def record_order(
        self,
        *,
        order_id: str,
        origin: str,
        items: List[Dict[str, Any]],
        total: float,
        created_at: Optional[datetime] = None,
    ) -> bool:
        if not order_id.strip():
            raise ValueError("O pedido precisa de um identificador para ser persistido.")
        timestamp = created_at or datetime.now(timezone.utc)
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=timezone.utc)
        timestamp = timestamp.astimezone(timezone.utc)
        today = datetime.now(timezone.utc).date()
        cutoff = self._window_start(today)
        order = {
            "order_id": order_id,
            "created_at": timestamp.isoformat(),
            "date": timestamp.date().isoformat(),
            "origin": origin,
            "items": items,
            "total": round(float(total), 2),
            "demo": False,
        }

        with self._lock:
            data = self._read_data()
            orders = data["orders"]
            if any(existing.get("order_id") == order_id for existing in orders):
                return False
            data["daily_sales"] = [
                row for row in data["daily_sales"]
                if isinstance(row, dict) and str(row.get("date", "")) >= cutoff.isoformat()
            ]
            data["orders"] = [
                existing for existing in orders
                if isinstance(existing, dict) and str(existing.get("date", "")) >= cutoff.isoformat()
            ]
            if order["date"] >= cutoff.isoformat():
                data["orders"].append(order)
            self._write_data(data)
        return True

    def snapshot(self, today: Optional[date] = None) -> Dict[str, Any]:
        reference_date = today or datetime.now(timezone.utc).date()
        cutoff = self._window_start(reference_date)
        with self._lock:
            data = self._read_data()

        daily: Dict[str, Dict[str, Any]] = {}
        hourly_orders: Dict[str, int] = defaultdict(int)
        hourly_revenue: Dict[str, float] = defaultdict(float)
        demonstration = False

        for row in data["daily_sales"]:
            if not isinstance(row, dict):
                continue
            date_key = str(row.get("date", ""))
            if not cutoff.isoformat() <= date_key <= reference_date.isoformat():
                continue
            order_count = int(row.get("order_count", 0))
            revenue = round(float(row.get("revenue", 0)), 2)
            day = daily.setdefault(date_key, {"date": date_key, "order_count": 0, "revenue": 0.0})
            day["order_count"] += order_count
            day["revenue"] += revenue
            demonstration = demonstration or row.get("demo") is True
            for hour, count in row.get("orders_by_hour", {}).items():
                hourly_orders[hour] += int(count)
                if order_count:
                    hourly_revenue[hour] += revenue * int(count) / order_count

        for order in data["orders"]:
            if not isinstance(order, dict):
                continue
            date_key = str(order.get("date", ""))
            if not cutoff.isoformat() <= date_key <= reference_date.isoformat():
                continue
            timestamp = datetime.fromisoformat(str(order["created_at"]).replace("Z", "+00:00"))
            hour = timestamp.strftime("%H:00")
            total = round(float(order.get("total", 0)), 2)
            day = daily.setdefault(date_key, {"date": date_key, "order_count": 0, "revenue": 0.0})
            day["order_count"] += 1
            day["revenue"] += total
            hourly_orders[hour] += 1
            hourly_revenue[hour] += total

        daily_rows = [
            {
                "date": row["date"],
                "order_count": row["order_count"],
                "revenue": round(row["revenue"], 2),
            }
            for row in sorted(daily.values(), key=lambda row: row["date"])
        ]
        hourly_rows = [
            {
                "hour": hour,
                "order_count": hourly_orders[hour],
                "revenue": round(hourly_revenue[hour], 2),
            }
            for hour in sorted(hourly_orders)
        ]
        total_orders = sum(row["order_count"] for row in daily_rows)
        total_revenue = round(sum(row["revenue"] for row in daily_rows), 2)
        peak_hour = max(hourly_rows, key=lambda row: row["order_count"]) if hourly_rows else None
        peak_day = max(daily_rows, key=lambda row: row["order_count"]) if daily_rows else None
        return {
            "source": "arquivo-local",
            "demonstration": demonstration,
            "summary": {
                "total_orders": total_orders,
                "total_revenue": total_revenue,
                "average_ticket": round(total_revenue / total_orders, 2) if total_orders else 0.0,
                "days_in_period": RETENTION_DAYS,
                "period_start": cutoff.isoformat(),
                "period_end": reference_date.isoformat(),
            },
            "hourly": hourly_rows,
            "daily": daily_rows,
            "insights": {
                "peak_hour": peak_hour,
                "peak_day": peak_day,
                "average_daily_orders": round(total_orders / RETENTION_DAYS, 1),
            },
        }
