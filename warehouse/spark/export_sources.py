"""Copy the three source tables of metrics_daily, and dbt's result, from PostgreSQL to Parquet.

The Parquet files are the landing zone for the Spark job (locally, or uploaded to a Databricks volume).
dbt's metrics_daily is exported only as the expected answer for the comparison; Spark never reads it.

    docker compose run --rm --no-deps -v ./warehouse:/app/warehouse api \
        python warehouse/spark/export_sources.py warehouse/spark/data/landing
"""

import os
import sys
from pathlib import Path

import psycopg
import pyarrow as pa
import pyarrow.parquet as pq

MONEY = pa.decimal128(14, 2)
TOTAL = pa.decimal128(38, 2)
UTC = pa.timestamp("us", tz="UTC")

EXPORTS = {
    "transactions": (
        "select transaction_id, event_time, customer_id, account_id, merchant_id, amount, currency, "
        "transaction_type, channel, status, ingested_at from core.transactions",
        pa.schema([("transaction_id", pa.string()), ("event_time", UTC), ("customer_id", pa.string()),
                   ("account_id", pa.string()), ("merchant_id", pa.string()), ("amount", MONEY),
                   ("currency", pa.string()), ("transaction_type", pa.string()), ("channel", pa.string()),
                   ("status", pa.string()), ("ingested_at", UTC)]),
    ),
    "fraud_alerts": (
        "select alert_id, transaction_id, severity, created_at from core.fraud_alerts",
        pa.schema([("alert_id", pa.int64()), ("transaction_id", pa.string()), ("severity", pa.string()),
                   ("created_at", UTC)]),
    ),
    "fraud_labels": (
        "select transaction_id, is_fraud, scenario, dataset_id from eval.fraud_labels",
        pa.schema([("transaction_id", pa.string()), ("is_fraud", pa.bool_()), ("scenario", pa.string()),
                   ("dataset_id", pa.string())]),
    ),
    # dbt's answer, for the comparison only. Rates are numeric in PostgreSQL; float64 is enough for a 1e-12 check.
    "expected_metrics_daily": (
        "select date_key, txn_count, txn_value, labeled_txn_count, fraud_txn_count, fraud_value, flagged_txn_count, "
        "true_positives, false_positives, false_negatives, actual_negatives, fraud_rate::float8, flagged_rate::float8, "
        "precision::float8, recall::float8, false_positive_rate::float8 from marts.metrics_daily",
        pa.schema([("date_key", pa.int32()), ("txn_count", pa.int64()), ("txn_value", TOTAL),
                   ("labeled_txn_count", pa.int64()), ("fraud_txn_count", pa.int64()), ("fraud_value", TOTAL),
                   ("flagged_txn_count", pa.int64()), ("true_positives", pa.int64()), ("false_positives", pa.int64()),
                   ("false_negatives", pa.int64()), ("actual_negatives", pa.int64()), ("fraud_rate", pa.float64()),
                   ("flagged_rate", pa.float64()), ("precision", pa.float64()), ("recall", pa.float64()),
                   ("false_positive_rate", pa.float64())]),
    ),
}


def main(out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        for name, (sql, schema) in EXPORTS.items():
            rows = conn.execute(sql).fetchall()
            table = pa.Table.from_pylist([dict(zip(schema.names, r, strict=True)) for r in rows], schema=schema)
            pq.write_table(table, out / f"{name}.parquet")
            print(f"{name}: {table.num_rows} rows")


if __name__ == "__main__":
    main(Path(sys.argv[1] if len(sys.argv) > 1 else "warehouse/spark/data/landing"))
