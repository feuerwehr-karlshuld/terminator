.PHONY: help venv install migrate makemigrations initadmin test run collectstatic refresh-calendar sync-pending check build up down restart logs

PYTHON ?= .venv/bin/python
DATA_DIR ?= ./data
MANAGE = DATA_DIR=$(DATA_DIR) $(PYTHON) manage.py

help: ## Show available targets
	@grep -E '^[a-zA-Z0-9_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-18s\033[0m %s\n", $$1, $$2}'

venv: ## Create Python 3.12 virtualenv with uv
	uv venv --python 3.12 .venv

install: ## Install Python dependencies into .venv
	uv pip install --python $(PYTHON) -r requirements.txt

migrate: ## Apply database migrations
	$(MANAGE) migrate

makemigrations: ## Generate new Django migrations
	$(MANAGE) makemigrations

initadmin: ## Create/update admin user from ADMIN_USERNAME / ADMIN_PASSWORD
	$(MANAGE) initadmin

test: ## Run the Django test suite
	$(MANAGE) test

check: ## Run Django system checks and migration verification
	$(MANAGE) check
	$(MANAGE) makemigrations --check --dry-run

run: ## Start local development server on 0.0.0.0:8000
	$(MANAGE) runserver 0.0.0.0:8000

collectstatic: ## Collect static files
	$(MANAGE) collectstatic --noinput

refresh-calendar: ## Fetch Google Calendar .ics into SQLite (never pushes to targets)
	$(MANAGE) refresh_calendar

sync-pending: ## Explicitly sync eligible pending/out-of-sync appointments
	$(MANAGE) sync_pending

build: ## Build container image with podman
	podman build -t terminator .

up: ## Start container stack via podman compose
	podman compose up -d --build

down: ## Stop container stack via podman compose
	podman compose down

restart: ## Rebuild and restart container stack
	podman compose down && podman compose up -d --build

logs: ## Follow container logs
	podman compose logs -f

fresh-run:
	rm -rf data
	mkdir data
	chmod 777 data
	podman build -t terminator .
	podman run -ti --rm --name terminator --env-file .env -p 8000:8000 -v "$(DATA_DIR):/data:Z" terminator
