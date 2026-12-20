# syntax=docker/dockerfile:1.7
# Image for the SparkApplication (k8s/spark/sparkapplication.yaml).
# The official apache/spark image already runs as a non-root user (uid 185).
#   docker build -f docker/spark.Dockerfile -t shipdata-spark:0.1.0 .
ARG SPARK_IMAGE=apache/spark:3.5.3-python3
FROM ${SPARK_IMAGE}

# Driver and executors both load the job file from inside the image ("local://" scheme).
COPY spark/jobs/daily_route_metrics.py /opt/spark/work-dir/daily_route_metrics.py

USER 185
