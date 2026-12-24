"""FinSight's dbt model metrics_daily, rebuilt in PySpark with Delta tables in three layers.

bronze  the landing Parquet files as Delta tables, unchanged apart from a load time
silver  transactions deduplicated and typed like dbt's stg_transactions, then joined to alerts and labels
gold    metrics_daily: one row per UTC day with volume, fraud, alert and confusion-matrix counts and rates

The same file runs locally (Delta tables under a folder) and as a Databricks job (tables in a Unity Catalog schema):

    python jobs/metrics_daily.py all --landing data/landing --lakehouse data/lakehouse
    python jobs/metrics_daily.py build --landing /Volumes/workspace/finsight/landing --schema workspace.finsight

"check" compares gold with dbt's own metrics_daily (exported next to the sources) and fails on any difference.
"""

from __future__ import annotations

import argparse
import os

from pyspark.sql import Column, DataFrame, SparkSession, Window
from pyspark.sql import functions as F

SOURCES = ("transactions", "fraud_alerts", "fraud_labels")
COUNTS = ("txn_count", "labeled_txn_count", "fraud_txn_count", "flagged_txn_count",
          "true_positives", "false_positives", "false_negatives", "actual_negatives")
MONEY = ("txn_value", "fraud_value")
RATES = ("fraud_rate", "flagged_rate", "precision", "recall", "false_positive_rate")
RATE_TOLERANCE = 1e-12


def get_spark() -> SparkSession:
    if "DATABRICKS_RUNTIME_VERSION" in os.environ:  # on Databricks the session and Delta are already set up
        return SparkSession.builder.getOrCreate()
    from delta import configure_spark_with_delta_pip

    builder = (
        SparkSession.builder.master("local[2]")
        .appName("finsight-metrics-daily")
        .config("spark.sql.extensions", "io.delta.sql.DeltaSparkSessionExtension")
        .config("spark.sql.catalog.spark_catalog", "org.apache.spark.sql.delta.catalog.DeltaCatalog")
        .config("spark.sql.session.timeZone", "UTC")
        .config("spark.sql.shuffle.partitions", "4")
        .config("spark.databricks.delta.snapshotPartitions", "2")  # small tables: fewer tasks per Delta read
        .config("spark.ui.enabled", "false")
        .config("spark.ui.showConsoleProgress", "false")
    )
    spark = configure_spark_with_delta_pip(builder).getOrCreate()
    spark.sparkContext.setLogLevel("WARN")
    return spark


class Lakehouse:
    """Delta tables under a local folder (root) or in a Unity Catalog schema such as workspace.finsight."""

    def __init__(self, spark: SparkSession, root: str | None = None, schema: str | None = None) -> None:
        if (root is None) == (schema is None):
            raise ValueError("give exactly one of root or schema")
        self.spark, self.root, self.schema = spark, root, schema

    def _where(self, layer: str, name: str) -> str:
        return f"{self.schema}.{layer}_{name}" if self.schema else f"{self.root}/{layer}/{name}"

    def write(self, df: DataFrame, layer: str, name: str) -> None:
        writer = df.write.format("delta").mode("overwrite").option("overwriteSchema", "true")
        if self.schema:
            writer.saveAsTable(self._where(layer, name))
        else:
            writer.save(self._where(layer, name))

    def read(self, layer: str, name: str) -> DataFrame:
        if self.schema:
            return self.spark.read.table(self._where(layer, name))
        return self.spark.read.format("delta").load(self._where(layer, name))


def utc_date(ts: Column) -> Column:
    """Calendar day in UTC whatever the session time zone, like PostgreSQL's (ts at time zone 'UTC')::date."""
    return F.date_from_unix_date(F.floor(F.unix_seconds(ts) / 86400).cast("int"))


def silver_transactions(raw: DataFrame) -> DataFrame:
    """Like stg_transactions: the latest ingestion of each transaction wins, then amounts <= 0 are dropped."""
    latest_first = Window.partitionBy("transaction_id").orderBy(F.col("ingested_at").desc())
    return (
        raw.withColumn("_rn", F.row_number().over(latest_first))
        .where((F.col("_rn") == 1) & (F.col("amount") > 0))
        .select(
            "transaction_id", "event_time", utc_date(F.col("event_time")).alias("event_date"),
            "customer_id", "account_id", "merchant_id",
            F.col("amount").cast("decimal(14,2)").alias("amount"), F.upper("currency").alias("currency"),
            "transaction_type", "channel", "status", "ingested_at",
        )
    )


def silver_labeled(transactions: DataFrame, alerts: DataFrame, labels: DataFrame) -> DataFrame:
    """Like int_transactions_labeled, for the columns metrics_daily needs: alert flag and evaluation label."""
    flags = alerts.select("transaction_id", "alert_id")
    truth = labels.select("transaction_id", F.col("is_fraud").alias("is_fraud_label"), F.lit(True).alias("_labelled"))
    return (
        transactions.join(flags, "transaction_id", "left")
        .join(truth, "transaction_id", "left")
        .withColumn("is_flagged", F.col("alert_id").isNotNull())
        .withColumn("has_label", F.col("_labelled").isNotNull())
        .withColumn("date_key", F.date_format("event_date", "yyyyMMdd").cast("int"))
        .drop("_labelled")
    )


def gold_metrics_daily(labeled: DataFrame) -> DataFrame:
    """Like dbt's metrics_daily. A rate is NULL when its denominator is 0, as with nullif() in PostgreSQL."""
    fraud, flagged, labelled = F.col("is_fraud_label"), F.col("is_flagged"), F.col("has_label")
    daily = labeled.groupBy("date_key").agg(
        F.count(F.lit(1)).alias("txn_count"),
        F.sum("amount").alias("txn_value"),
        F.count_if(labelled).alias("labeled_txn_count"),
        F.count_if(fraud).alias("fraud_txn_count"),
        F.coalesce(F.sum(F.when(fraud, F.col("amount"))), F.lit(0).cast("decimal(24,2)")).alias("fraud_value"),
        F.count_if(flagged).alias("flagged_txn_count"),
        F.count_if(flagged & fraud).alias("true_positives"),
        F.count_if(flagged & labelled & ~fraud).alias("false_positives"),
        F.count_if(~flagged & fraud).alias("false_negatives"),
        F.count_if(labelled & ~fraud).alias("actual_negatives"),
    )
    c = F.col
    return daily.select(
        "date_key", "txn_count", "txn_value", "labeled_txn_count", "fraud_txn_count", "fraud_value",
        "flagged_txn_count", "true_positives", "false_positives", "false_negatives", "actual_negatives",
        F.try_divide(c("fraud_txn_count"), c("labeled_txn_count")).alias("fraud_rate"),
        F.try_divide(c("flagged_txn_count"), c("txn_count")).alias("flagged_rate"),
        F.try_divide(c("true_positives"), c("true_positives") + c("false_positives")).alias("precision"),
        F.try_divide(c("true_positives"), c("true_positives") + c("false_negatives")).alias("recall"),
        F.try_divide(c("false_positives"), c("actual_negatives")).alias("false_positive_rate"),
    ).orderBy("date_key")


def compare(actual: DataFrame, expected: DataFrame) -> list[str]:
    """Every difference between two metrics_daily tables; an empty list means they are identical.

    metrics_daily has one row per day, so both sides are collected: counts and money compare exactly as
    integers and Decimals, rates within RATE_TOLERANCE.
    """
    got = {r["date_key"]: r.asDict() for r in actual.collect()}
    want = {r["date_key"]: r.asDict() for r in expected.collect()}
    problems = [f"day {d}: only in Spark" for d in sorted(got.keys() - want.keys())]
    problems += [f"day {d}: missing in Spark" for d in sorted(want.keys() - got.keys())]
    for day in sorted(got.keys() & want.keys()):
        g, w = got[day], want[day]
        for col in COUNTS + MONEY:
            if g[col] != w[col]:
                problems.append(f"day {day}: {col} is {g[col]} in Spark, {w[col]} in dbt")
        for col in RATES:
            if (g[col] is None) != (w[col] is None) or (
                g[col] is not None and abs(g[col] - w[col]) > RATE_TOLERANCE
            ):
                problems.append(f"day {day}: {col} is {g[col]} in Spark, {w[col]} in dbt")
    return problems


def totals(df: DataFrame) -> dict[str, object]:
    row = df.agg(F.count(F.lit(1)).alias("days"), *[F.sum(c).alias(c) for c in COUNTS + MONEY]).first()
    return row.asDict() if row else {}


def build(spark: SparkSession, landing: str, lake: Lakehouse) -> None:
    for name in SOURCES:
        lake.write(spark.read.parquet(f"{landing}/{name}.parquet").withColumn("_loaded_at", F.current_timestamp()),
                   "bronze", name)
    lake.write(silver_transactions(lake.read("bronze", "transactions")), "silver", "transactions")
    labeled = silver_labeled(lake.read("silver", "transactions"), lake.read("bronze", "fraud_alerts"),
                             lake.read("bronze", "fraud_labels"))
    lake.write(labeled, "silver", "transactions_labeled")
    lake.write(gold_metrics_daily(lake.read("silver", "transactions_labeled")), "gold", "metrics_daily")
    for layer, name in [*[("bronze", s) for s in SOURCES], ("silver", "transactions"),
                        ("silver", "transactions_labeled"), ("gold", "metrics_daily")]:
        print(f"{layer}.{name}: {lake.read(layer, name).count()} rows")


def check(spark: SparkSession, landing: str, lake: Lakehouse) -> None:
    actual = lake.read("gold", "metrics_daily")
    expected = spark.read.parquet(f"{landing}/expected_metrics_daily.parquet")
    spark_totals, dbt_totals = totals(actual), totals(expected)
    for key in spark_totals:
        print(f"{key:>18}: Spark {spark_totals[key]}   dbt {dbt_totals.get(key)}")
    problems = compare(actual, expected)
    if problems:
        print("\n".join(problems[:20]))
        raise RuntimeError(f"metrics_daily differs from dbt in {len(problems)} places")
    print("metrics_daily is identical to dbt's: every day, count, amount and rate")


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("stage", choices=["build", "check", "all"])
    p.add_argument("--landing", required=True, help="folder with the exported Parquet files")
    where = p.add_mutually_exclusive_group(required=True)
    where.add_argument("--lakehouse", help="local folder for the Delta tables")
    where.add_argument("--schema", help="Unity Catalog schema for the Delta tables, e.g. workspace.finsight")
    args = p.parse_args(argv)
    spark = get_spark()
    lake = Lakehouse(spark, root=args.lakehouse, schema=args.schema)
    if args.stage in ("build", "all"):
        build(spark, args.landing, lake)
    if args.stage in ("check", "all"):
        check(spark, args.landing, lake)


if __name__ == "__main__":
    main()
