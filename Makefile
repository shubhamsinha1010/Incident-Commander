.PHONY: install dev demo demo-local test test-unit test-integration lint typecheck clean docker-up docker-down pre-commit-install

install:
	pip install -e ".[dev]"

dev:
	python main.py

test:
	pytest tests/ -v

test-unit:
	pytest tests/unit/ -v

test-integration:
	pytest tests/integration/ -v

lint:
	ruff check .
	ruff format --check .

format:
	ruff format .
	ruff check --fix .

typecheck:
	mypy incident_commander api

pre-commit-install:
	pre-commit install

pre-commit-run:
	pre-commit run --all-files

clean:
	find . -type d -name __pycache__ -exec rm -rf {} +
	find . -name "*.pyc" -delete
	rm -rf .pytest_cache .mypy_cache .ruff_cache htmlcov .coverage

docker-up:
	docker compose up --build -d

docker-down:
	docker compose down -v

# One command: Postgres + API + a scripted PagerDuty alert that pauses for
# approval and then resumes. No API keys required (LLM_PROVIDER=fake). The login token and
# webhook secret are random and new on every run, so no working password sits in this repo.
demo:
	@export API_TOKEN=$$(openssl rand -hex 32) PAGERDUTY_WEBHOOK_SECRET=$$(openssl rand -hex 32); \
	hash=$$(printf %s "$$API_TOKEN" | openssl dgst -sha256 -r | cut -d' ' -f1); \
	export API_USERS="{\"$$hash\": {\"name\": \"demo\", \"role\": \"approver\"}}"; \
	docker compose --profile demo up --build --abort-on-container-exit --exit-code-from demo

# Same walkthrough against an already-running local API (make dev in another shell).
# Needs API_TOKEN and PAGERDUTY_WEBHOOK_SECRET, matching what that API was started with.
demo-local:
	LLM_PROVIDER=fake python scripts/demo_incident_flow.py
