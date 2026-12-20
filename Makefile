# Parcelwise shipments data platform - common tasks.
# `make help` lists targets. Kubernetes targets need: docker, kind, kubectl (helm optional).

SHELL := /bin/bash
PYTHON ?= python3
CLUSTER ?= shipdata
NS ?= shipdata-dev
TAG ?= 0.1.0
API_IMAGE ?= shipdata-api:$(TAG)
ETL_IMAGE ?= shipdata-etl:$(TAG)
SPARK_IMAGE ?= shipdata-spark:$(TAG)
END_DATE ?= 2026-12-01
export PYTHONPATH := src

.DEFAULT_GOAL := help
.PHONY: help setup data etl api test lint fmt validate clean up down images \
        kind-up ingress kind-load deploy-dev render-prod helm-template helm-install \
        demo status logs kind-down

help: ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | \
	  awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-14s\033[0m %s\n", $$1, $$2}'

# ----------------------------------------------------------------- local Python
setup: ## Create .venv and install dev dependencies
	$(PYTHON) -m venv .venv && . .venv/bin/activate && pip install -r requirements-dev.txt

data: ## Generate 7 days of raw sample data into data/raw
	$(PYTHON) -m shipdata.datagen --out data/raw --end-date $(END_DATE) --days 7

etl: data ## Run the ETL for every generated day (no Docker, no k8s)
	$(PYTHON) scripts/run_local_etl.py --end-date $(END_DATE) --days 7

api: ## Serve the API on :8080 (auth disabled unless SHIPDATA_API_KEY is set)
	SHIPDATA_WAREHOUSE_PATH=data/warehouse/shipdata.duckdb \
	  $(PYTHON) -m uvicorn --factory shipdata.api.main:create_app --port 8080 --reload

test: ## Run unit tests (Python + manifest policy checks)
	$(PYTHON) -m pytest -q

lint: ## Lint Python with ruff
	$(PYTHON) -m ruff check . && $(PYTHON) -m ruff format --check .

fmt: ## Auto-format Python
	$(PYTHON) -m ruff check --fix . && $(PYTHON) -m ruff format .

validate: ## Policy-check every Kubernetes manifest
	$(PYTHON) scripts/validate_manifests.py k8s

clean: ## Remove generated data and caches
	$(PYTHON) scripts/clean.py

# ----------------------------------------------------------------- Docker Compose
up: ## Run seed -> etl -> api with Docker Compose (no Kubernetes)
	docker compose up --build

down: ## Stop Compose and delete its volume
	docker compose down -v

images: ## Build the ETL, API and Spark images
	docker build -f docker/etl.Dockerfile -t $(ETL_IMAGE) .
	docker build -f docker/api.Dockerfile -t $(API_IMAGE) .
	docker build -f docker/spark.Dockerfile -t $(SPARK_IMAGE) .

# ----------------------------------------------------------------- kind / Kubernetes
kind-up: ## Create the local kind cluster
	kind create cluster --name $(CLUSTER) --config k8s/kind-config.yaml

ingress: ## Install ingress-nginx (kind flavour) and metrics-server (for the HPA)
	kubectl apply -f https://kind.sigs.k8s.io/examples/ingress/deploy-ingress-nginx.yaml
	kubectl -n ingress-nginx rollout status deploy/ingress-nginx-controller --timeout=180s
	kubectl apply -f https://github.com/kubernetes-sigs/metrics-server/releases/latest/download/components.yaml
	kubectl -n kube-system patch deploy metrics-server --type=json \
	  -p='[{"op":"add","path":"/spec/template/spec/containers/0/args/-","value":"--kubelet-insecure-tls"}]'

kind-load: ## Copy locally built images into the kind nodes (no registry needed)
	kind load docker-image $(ETL_IMAGE) $(API_IMAGE) --name $(CLUSTER)

deploy-dev: ## Render and apply the dev overlay
	kubectl apply -k k8s/overlays/dev

render-prod: ## Render the prod overlay to rendered/prod.yaml (inspect / kubeconform)
	mkdir -p rendered && kubectl kustomize k8s/overlays/prod > rendered/prod.yaml
	@echo "wrote rendered/prod.yaml"

helm-template: ## Lint and render the Helm chart (needs helm)
	helm lint charts/data-api
	helm template data-api charts/data-api -n $(NS) > /dev/null && echo "chart renders"

helm-install: ## Install the chart into a separate namespace (alternative to kustomize)
	helm upgrade --install data-api charts/data-api -n shipdata-helm --create-namespace

demo: ## Full local demo: cluster, images, deploy, run ETL, call the API
	./scripts/demo.sh

status: ## Show everything in the dev namespace
	kubectl -n $(NS) get all,pvc,cronjob,ingress,hpa,pdb,networkpolicy

logs: ## Tail the API logs
	kubectl -n $(NS) logs -l app.kubernetes.io/name=data-api -f --tail=50

kind-down: ## Delete the kind cluster
	kind delete cluster --name $(CLUSTER)
