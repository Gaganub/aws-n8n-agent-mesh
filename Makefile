# Everything a contributor or reviewer needs, without guessing flags.
#
#   make help          list targets
#   make ci            the same gates CI runs, minus docker/gitleaks
#
# PYTHON points at a virtualenv interpreter; override with `make test PYTHON=python3`.

PYTHON ?= .venv/bin/python
PIP    ?= $(PYTHON) -m pip
PYTHON_IMAGE ?= python:3.11-slim
IMAGE  ?= aws-n8n-agent-mesh-worker:dev

.DEFAULT_GOAL := help

.PHONY: help install lint format typecheck test cov eval charts load fixtures \
        check-fixtures image up down compose-check terraform-fmt terraform-validate ci clean

help: ## Show this help
	@grep -hE '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | \
		awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-18s\033[0m %s\n", $$1, $$2}'

install: ## Create .venv and install runtime + dev dependencies
	python3 -m venv .venv
	$(PIP) install --upgrade pip
	$(PIP) install -r requirements-dev.txt
	$(PIP) install --no-deps -e .

lint: ## ruff check
	$(PYTHON) -m ruff check .

format: ## ruff format + autofix
	$(PYTHON) -m ruff format .
	$(PYTHON) -m ruff check --fix .

typecheck: ## mypy on src/ and eval/ (tests are checked loosely by CI)
	$(PYTHON) -m mypy src/ eval/

test: ## Full test suite
	$(PYTHON) -m pytest

cov: ## Tests with the coverage gate CI enforces
	$(PYTHON) -m pytest --cov=src --cov-report=term-missing --cov-fail-under=90

fixtures: ## Regenerate eval/fixtures.jsonl from the generator
	$(PYTHON) eval/build_fixtures.py

check-fixtures: ## Fail if the corpus or the frozen v1 snapshot drifted
	$(PYTHON) eval/build_fixtures.py --check

eval: ## Run the evaluation (replay mode) against the committed baseline
	$(PYTHON) eval/run_eval.py --baseline eval/results.json --fail-on-regression

charts: ## Regenerate the charts in docs/assets/
	$(PYTHON) eval/generate_charts.py

load: ## Load test a running worker (needs one; see docs/EVIDENCE.md)
	REPLAY_LATENCY_MS=$${REPLAY_LATENCY_MS:-600} WORKER_THREADS=$${WORKER_THREADS:-80} \
		$(PYTHON) eval/load_test.py --clients 1,10,50 --duration 10

image: ## Build the worker image, digest-pinned base
	docker build --build-arg PYTHON_IMAGE=$(PYTHON_IMAGE) -t $(IMAGE) .

up: ## Full stack: redis + worker + n8n
	cp -n .env.example .env || true
	docker compose up -d

down: ## Stop the stack and drop volumes
	docker compose down -v

compose-check: ## Validate the compose file without starting anything
	docker compose config --quiet

terraform-fmt: ## terraform fmt + validate (needs terraform installed)
	terraform -chdir=infra/terraform fmt -recursive
	terraform -chdir=infra/terraform init -backend=false -input=false
	terraform -chdir=infra/terraform validate

ci: lint typecheck check-fixtures cov ## Local mirror of the CI gates (no docker)
	@echo "local CI passed"

clean: ## Remove caches and build artefacts
	rm -rf .pytest_cache .mypy_cache .ruff_cache .coverage htmlcov .hypothesis dist build
	find . -name __pycache__ -type d -prune -exec rm -rf {} +
