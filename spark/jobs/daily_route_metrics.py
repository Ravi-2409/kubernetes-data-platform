"""PySpark job run by the Spark Operator (k8s/spark/sparkapplication.yaml).

Reads the shipments Parquet export written by the nightly ETL (partitioned by
run_date) and computes lane-level KPIs. It is intentionally simple: the point of this
file is to show what a Spark-on-Kubernetes job looks like, not Spark tuning.

Local run (needs pyspark installed, not part of this repo's requirements):
    spark-submit spark/jobs/daily_route_metrics.py \
        --input data/exports/shipments --output data/exports/route_metrics
"""

from __future__ import annotations

import argparse

from pyspark.sql import SparkSession
from pyspark.sql import functions as F


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()

    spark = (
        SparkSession.builder.appName("daily-route-metrics")
        # Overwrite only the partitions present in this run (idempotent reruns).
        .config("spark.sql.sources.partitionOverwriteMode", "dynamic")
        .getOrCreate()
    )

    shipments = spark.read.parquet(args.input)  # discovers run_date=... partitions

    route_metrics = (
        shipments.groupBy("run_date", "lane", "carrier")
        .agg(
            F.count("*").alias("shipments"),
            F.sum(F.when(F.col("status") == "delivered", 1).otherwise(0)).alias("delivered"),
            F.sum(F.col("on_time").cast("int")).alias("on_time"),
            F.expr("percentile_approx(transit_hours, 0.95)").alias("p95_transit_hours"),
            F.round(F.sum("cost_usd"), 2).alias("total_cost_usd"),
        )
        .withColumn("on_time_rate", F.round(F.col("on_time") / F.col("delivered"), 4))
    )

    route_metrics.write.mode("overwrite").partitionBy("run_date").parquet(args.output)
    spark.stop()


if __name__ == "__main__":
    main()
