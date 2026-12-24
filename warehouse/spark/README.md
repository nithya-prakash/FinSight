# metrics_daily in PySpark and Delta

FinSight's dbt model `metrics_daily` (daily volume, fraud, alerts, confusion matrix and rates) rebuilt as a PySpark job that writes Delta tables in three layers. The point is to show that the same business logic gives exactly the same numbers on Spark, on a laptop and as a Databricks job.

```
PostgreSQL --export_sources.py--> Parquet landing files --metrics_daily.py build--> bronze / silver / gold Delta tables
                                                                          check --> compared with dbt's own metrics_daily
```

| Layer | Table | What happens (dbt model it copies) |
|---|---|---|
| bronze | `transactions`, `fraud_alerts`, `fraud_labels` | the landing Parquet files as Delta tables, plus a load time |
| silver | `transactions` | latest ingestion per transaction wins, then amounts <= 0 are dropped; money as `decimal(14,2)`; UTC day (`stg_transactions`) |
| silver | `transactions_labeled` | alert flag and offline-evaluation label joined on (`int_transactions_labeled`) |
| gold | `metrics_daily` | one row per UTC day (`metrics_daily`) |

## Result

Both runs read the same export of the local demo database: 3,000 transactions, 113 alerts and 5,018 labels (the labels table also covers transactions that were never streamed).

| Run | Days | Transactions | Total value | Fraud value | TP / FP / FN | Differences from dbt |
|---|---|---|---|---|---|---|
| Local: Docker, Spark 4.3, Delta 4.5 | 18 | 3,000 | 247,761.03 | 38,591.57 | 97 / 16 / 2 | **0** |
| Databricks Free Edition: serverless job, environment 2 | 18 | 3,000 | 247,761.03 | 38,591.57 | 97 / 16 / 2 | **0** |

"0 differences" means every day, every count and amount exactly, and every rate within 1e-12. The Databricks job took 78 s (build 57 s, check 13 s, the rest start-up) and left six managed Delta tables in `workspace.finsight`. Locally, `make spark-run` took about 40 s.

Tests: 5 pass (`make spark-test`), on a hand-made dataset: a transaction ingested twice, a latest version with amount 0, a payment at 00:30 Berlin time that belongs to the previous UTC day, a label with no transaction, and a comparison that must catch planted differences.

## Run it locally

Needs the FinSight stack with demo data (see the main README) and Docker. Java and Spark run in the `spark` container.

```bash
make spark-export   # PostgreSQL -> warehouse/spark/data/landing/*.parquet (sources + dbt's metrics_daily)
make spark-run      # build bronze/silver/gold Delta tables under warehouse/spark/data/lakehouse, then check against dbt
make spark-test     # 5 tests on a hand-made dataset with values worked out by hand
```

## Run it on Databricks

`databricks.yml` is a Databricks Asset Bundle: a schema, a managed volume for the landing files, and a job with two tasks (`build`, then `check`) on serverless compute. Its daily schedule is paused.

```bash
cd warehouse/spark
databricks bundle deploy
databricks fs cp -r data/landing dbfs:/Volumes/workspace/finsight/landing --overwrite
databricks bundle run metrics_daily     # the check task fails the run if anything differs from dbt
databricks bundle destroy               # removes the job, the volume and the schema with its tables
```

## Design decisions

- **The same rules in the same order as dbt.** Deduplicate first, then drop amounts <= 0: a transaction whose latest version is invalid disappears even if an earlier version was valid.
- **UTC day from epoch seconds**, not from the session time zone, like PostgreSQL's `(event_time at time zone 'UTC')::date`. A test runs it in three time zones.
- **Money stays decimal**, so totals compare exactly. Rates are doubles and NULL when the denominator is 0 (`try_divide`, like `nullif` in the dbt model).
- **The check fails loudly.** It compares every day, count and amount exactly and every rate within 1e-12, and raises an error on any difference, so a Databricks run that finishes green means the numbers match. `metrics_daily` has one row per day, so the check collects both tables.
- **The job reads only files.** Databricks cannot reach the local PostgreSQL, so both runs start from the same exported Parquet files.
- **Left out:** the velocity and customer-history window features of `fact_transactions`. They are one-to-one joins and do not change any row of `metrics_daily`.

## Limitations

- 3,000 synthetic transactions. This shows the logic matches dbt; it says nothing about speed at scale, which was not measured.
- Each run overwrites every table from a full export; there is no incremental load.
- Databricks Free Edition is serverless only, has a daily compute quota and is meant for learning.
- Only one dbt model is rebuilt. Microsoft Fabric is not covered.
