"""metrics_daily in PySpark against values worked out by hand on a small dataset.

Day 1 (2026-03-01, UTC) keeps t1, t3, t4, t5, t6 and t10; day 2 keeps t7 and t8.
- t1 was ingested twice: the later version (12.50, lower-case currency) wins.
- t2's latest version has amount 0, so it is dropped even though an earlier version was valid,
  and its alert and label count for nothing.
- t3 happened at 00:30 on 2 March in Berlin, which is 23:30 on 1 March in UTC: it belongs to day 1.
- t9 has a label but no transaction (the real labels table is larger than the transactions table too).
"""

from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal as D

import pytest
from metrics_daily import (
    Lakehouse,
    build,
    check,
    compare,
    gold_metrics_daily,
    silver_labeled,
    silver_transactions,
)

BERLIN = timezone(timedelta(hours=1))  # CET in March, before the switch to summer time
TX = ("transaction_id string, event_time timestamp, customer_id string, account_id string, merchant_id string, "
      "amount decimal(14,2), currency string, transaction_type string, channel string, status string, "
      "ingested_at timestamp")


def utc(day: int, hour: int, minute: int = 0, second: int = 0) -> datetime:
    return datetime(2026, 3, day, hour, minute, second, tzinfo=UTC)


def tx(tid: str, event: datetime, amount: str, ingested: datetime, currency: str = "EUR") -> tuple:
    return (tid, event, "c1", "a1", "m1", D(amount), currency, "card", "online", "approved", ingested)


ROWS = [
    tx("t1", utc(1, 10), "10.00", utc(1, 10, 0, 1)),
    tx("t1", utc(1, 10), "12.50", utc(1, 10, 5), currency="eur"),
    tx("t2", utc(1, 11), "5.00", utc(1, 11, 0, 1)),
    tx("t2", utc(1, 11), "0.00", utc(1, 11, 10)),
    tx("t3", datetime(2026, 3, 2, 0, 30, tzinfo=BERLIN), "7.25", utc(1, 23, 31)),
    tx("t4", utc(1, 12), "20.00", utc(1, 12, 0, 1)),
    tx("t5", utc(1, 13), "3.00", utc(1, 13, 0, 1)),
    tx("t6", utc(1, 14), "100.00", utc(1, 14, 0, 1)),
    tx("t10", utc(1, 15), "40.00", utc(1, 15, 0, 1)),
    tx("t7", utc(2, 9), "50.00", utc(2, 9, 0, 1)),
    tx("t8", utc(2, 23, 59, 59), "1.11", utc(3, 0, 0, 1)),
]
ALERTS = [(1, "t1", "high", utc(1, 10, 6)), (2, "t2", "high", utc(1, 11, 1)),
          (3, "t3", "medium", utc(1, 23, 32)), (4, "t5", "low", utc(1, 13, 1))]
LABELS = [("t1", True, "burst", "dev"), ("t2", True, "burst", "dev"), ("t3", False, "benign", "dev"),
          ("t4", True, "travel", "dev"), ("t6", False, "benign", "dev"), ("t10", False, "benign", "dev"),
          ("t9", True, "burst", "dev")]

# Worked out by hand from the rows above.
EXPECTED = [
    dict(date_key=20260301, txn_count=6, txn_value=D("182.75"), labeled_txn_count=5, fraud_txn_count=2,
         fraud_value=D("32.50"), flagged_txn_count=3, true_positives=1, false_positives=1, false_negatives=1,
         actual_negatives=3, fraud_rate=2 / 5, flagged_rate=3 / 6, precision=1 / 2, recall=1 / 2,
         false_positive_rate=1 / 3),
    dict(date_key=20260302, txn_count=2, txn_value=D("51.11"), labeled_txn_count=0, fraud_txn_count=0,
         fraud_value=D("0.00"), flagged_txn_count=0, true_positives=0, false_positives=0, false_negatives=0,
         actual_negatives=0, fraud_rate=None, flagged_rate=0.0, precision=None, recall=None,
         false_positive_rate=None),
]
EXPECTED_SCHEMA = ("date_key int, txn_count bigint, txn_value decimal(38,2), labeled_txn_count bigint, "
                   "fraud_txn_count bigint, fraud_value decimal(38,2), flagged_txn_count bigint, "
                   "true_positives bigint, false_positives bigint, false_negatives bigint, actual_negatives bigint, "
                   "fraud_rate double, flagged_rate double, precision double, recall double, "
                   "false_positive_rate double")


@pytest.fixture(scope="module")
def sources(spark):
    return (spark.createDataFrame(ROWS, TX),
            spark.createDataFrame(ALERTS, "alert_id bigint, transaction_id string, severity string, "
                                          "created_at timestamp"),
            spark.createDataFrame(LABELS, "transaction_id string, is_fraud boolean, scenario string, "
                                          "dataset_id string"))


@pytest.fixture(scope="module")
def gold(sources):
    raw, alerts, labels = sources
    return gold_metrics_daily(silver_labeled(silver_transactions(raw), alerts, labels))


def expected_df(spark, rows=EXPECTED):
    return spark.createDataFrame([tuple(r.values()) for r in rows], EXPECTED_SCHEMA)


def test_latest_ingestion_wins_and_bad_amounts_drop(sources):
    rows = {r["transaction_id"]: r for r in silver_transactions(sources[0]).collect()}
    assert sorted(rows) == ["t1", "t10", "t3", "t4", "t5", "t6", "t7", "t8"]
    assert rows["t1"]["amount"] == D("12.50") and rows["t1"]["currency"] == "EUR"


def test_day_is_the_utc_day_whatever_the_session_time_zone(spark, sources):
    before = spark.conf.get("spark.sql.session.timeZone")
    try:
        for zone in ("UTC", "Europe/Berlin", "America/Los_Angeles"):
            spark.conf.set("spark.sql.session.timeZone", zone)
            days = {r["transaction_id"]: r["event_date"] for r in silver_transactions(sources[0]).collect()}
            assert days["t3"] == date(2026, 3, 1), zone
            assert days["t8"] == date(2026, 3, 2), zone
    finally:
        spark.conf.set("spark.sql.session.timeZone", before)


def test_metrics_match_hand_worked_values(gold):
    rows = [r.asDict() for r in gold.collect()]
    assert [r["date_key"] for r in rows] == [20260301, 20260302]
    for got, want in zip(rows, EXPECTED, strict=True):
        for col, value in want.items():
            if isinstance(value, float):
                assert got[col] == pytest.approx(value, abs=1e-12), col
            else:
                assert got[col] == value, col


def test_compare_finds_nothing_on_equal_tables_and_every_planted_difference(spark, gold):
    assert compare(gold, expected_df(spark)) == []
    changed = [dict(EXPECTED[0], txn_value=D("182.76"), recall=0.6), EXPECTED[1]]
    problems = compare(gold, expected_df(spark, changed))
    assert len(problems) == 2
    assert any("txn_value" in p for p in problems) and any("recall" in p for p in problems)
    assert compare(gold, expected_df(spark, EXPECTED[:1])) == ["day 20260302: only in Spark"]


def test_build_and_check_with_delta_tables(spark, sources, tmp_path):
    landing, lake_root = tmp_path / "landing", tmp_path / "lakehouse"
    for name, df in zip(("transactions", "fraud_alerts", "fraud_labels"), sources, strict=True):
        df.write.parquet(str(landing / f"{name}.parquet"))
    expected_df(spark).write.parquet(str(landing / "expected_metrics_daily.parquet"))
    lake = Lakehouse(spark, root=str(lake_root))
    build(spark, str(landing), lake)
    check(spark, str(landing), lake)  # raises if Spark and the expected table differ
    assert (lake_root / "gold" / "metrics_daily" / "_delta_log").is_dir()
    assert lake.read("silver", "transactions").count() == 8
