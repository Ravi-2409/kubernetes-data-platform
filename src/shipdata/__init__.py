"""shipdata: a small logistics data platform built to run on Kubernetes.

Sub-packages:
    shipdata.datagen  - deterministic sample-data generator (raw shipment files)
    shipdata.etl      - nightly batch ETL (raw CSV -> cleaned tables in a DuckDB warehouse)
    shipdata.api      - FastAPI data-serving API that reads the warehouse
"""

__version__ = "0.1.0"
