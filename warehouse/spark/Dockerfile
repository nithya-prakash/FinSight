# Local PySpark + Delta for warehouse/spark (Spark needs Java; the rest of FinSight does not).
FROM python:3.12-slim-trixie
RUN apt-get update && apt-get install -y --no-install-recommends openjdk-21-jre-headless \
    && rm -rf /var/lib/apt/lists/* && useradd --create-home spark
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt
USER spark
WORKDIR /work
# Download the Delta jars once at build time, so later runs need no network.
RUN python -c "from delta import configure_spark_with_delta_pip as c; from pyspark.sql import SparkSession as S; c(S.builder.master('local[1]')).getOrCreate().stop()"
CMD ["python", "jobs/metrics_daily.py", "all", "--landing", "data/landing", "--lakehouse", "data/lakehouse"]
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
