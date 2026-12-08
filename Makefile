SHELL := /bin/bash
DB_URL ?= postgresql://vela:vela@localhost:5433/vela
SMOKE_URL ?= http://127.0.0.1:8000
PY := $(shell test -x .venv/bin/python && echo .venv/bin/python || echo python3)
UVICORN := $(shell test -x .venv/bin/uvicorn && echo .venv/bin/uvicorn || echo uvicorn)
RUN := PYTHONPATH=src DATABASE_URL=$(DB_URL) $(PY)

.PHONY: help install db migrate reset seed run worker worker-once test lint fmt demo evals eval-gate up down smoke web-smoke typecheck check

help:
	@grep -E '^[a-z-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN{FS=":.*?## "}{printf "%-12s %s\n", $$1, $$2}'

install: ## install python deps (editable + dev)
	$(PY) -m pip install -e ".[dev]"

db migrate: ## apply pending SQL migrations
	$(RUN) -m vela.migrate

reset: ## drop and recreate the public schema, then migrate and seed
	psql "$(DB_URL)" -v ON_ERROR_STOP=1 -c "drop schema public cascade; create schema public;"
	$(MAKE) migrate
	$(MAKE) seed

seed: ## insert demo jobs, companies and one demo candidate
	$(RUN) -m vela.demo

run: ## run the API and web UI
	PYTHONPATH=src DATABASE_URL=$(DB_URL) $(UVICORN) vela.main:app --reload --port 8000

worker: ## run the queue worker (digests, email, deletion, delivery, maintenance)
	$(RUN) -m vela.workers.runner

worker-once: ## drain ready queue jobs and exit
	$(RUN) -m vela.workers.runner --once

test: ## unit tests (no database needed)
	PYTHONPATH=src $(PY) -m pytest -q

lint: ## ruff (style + imports + bugs)
	$(PY) -m ruff check src tests scripts

typecheck: ## mypy (best effort; asyncpg rows are loosely typed)
	$(PY) -m mypy src

fmt: ## auto-fix lint
	$(PY) -m ruff check --fix src tests scripts

demo: ## run the full local digest demo (requires db + seed)
	$(RUN) -m vela.demo --match

evals: ## run offline eval suites and persist results
	$(RUN) -m vela.evals

eval-gate: ## run eval suites and fail the build on any regression
	$(RUN) -m vela.evals --gate

up: ## docker compose up
	docker compose up --build

down: ## docker compose down
	docker compose down

web-smoke: ## browser + OAuth + company billing smoke test (ENV=dev for OTP 000000)
	BASE_URL=$(SMOKE_URL) $(PY) scripts/web_smoke.py

smoke: ## end-to-end API smoke test against a running, seeded server
	BASE_URL=$(SMOKE_URL) $(PY) scripts/smoke.py

check: lint test eval-gate ## lint + unit tests + eval gate
