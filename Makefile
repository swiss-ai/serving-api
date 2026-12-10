.PHONY: install install-dev lock lock-check format check test test-e2e run stop reset dummy-run seed-usage idp-up idp-down db-up db-down migrate

UV_EXTRA ?=

# Explicit file: legacy host .env files and Compose overrides do not configure
# the local application. Only the LOCAL_* options in docker-compose.yml do.
COMPOSE := docker compose -f docker-compose.yml

# backend/pyproject.toml lists what we depend on; backend/uv.lock pins the
# exact versions, for every platform, so macOS dev, CI and the linux image
# install the same ones. Both install targets read the lock only.
UV_EXPORT := uv export --quiet --project backend --frozen --no-emit-project --no-hashes

install:
	$(UV_EXPORT) --no-dev | uv pip install $(UV_EXTRA) -r -

install-dev:
	$(UV_EXPORT) | uv pip install $(UV_EXTRA) -r -

# After editing backend/pyproject.toml, run `make lock`. It keeps existing
# pins; bump one package with `make lock LOCK_ARGS="--upgrade-package sqlmodel"`
# or all with `make lock LOCK_ARGS=--upgrade`.
LOCK_ARGS ?=

lock:
	uv lock --project backend $(LOCK_ARGS)

# CI: fail if pyproject.toml changed without re-locking.
lock-check:
	uv lock --project backend --check

format:
	ruff check --fix backend/
	ruff format backend/

check:
	ruff check backend/
	ruff format --check backend/

test:
	pytest backend/tests/ -v -m "not e2e"

# Real sign-up flow: Postgres + Authentik (+ the backend image when
# E2E_BACKEND_IMAGE is set) in testcontainers. Needs Docker; ~1-2 min.
test-e2e:
	pytest backend/tests/ -v -m e2e

# Docker/Compose is the only runtime prerequisite. Completed bootstrap is a
# dependency of the app, so migrations and seeds finish before it accepts users.
run:
	$(COMPOSE) up --build --wait --wait-timeout 600 || { $(COMPOSE) logs --tail=30 bootstrap; exit 1; }
	@echo "Website: http://localhost:4321  API: http://localhost:8080  Chat: http://localhost:8081"
	@echo "Log in as admin@localhost / admin or user@localhost / user. Stop with make stop."

# Named volumes survive stop. Reset explicitly discards this local stack's data.
stop:
	$(COMPOSE) down

reset:
	$(COMPOSE) down --volumes

db-up:
	$(COMPOSE) up -d --wait postgres

db-down:
	$(COMPOSE) stop postgres

migrate: db-up
	$(COMPOSE) run --build --rm --no-deps --entrypoint alembic bootstrap upgrade head

idp-up: db-up
	$(COMPOSE) up -d --build --wait authentik-server authentik-worker
	$(COMPOSE) run --build --rm --no-deps bootstrap

idp-down:
	$(COMPOSE) stop authentik-server authentik-worker authentik-db authentik-redis

# Model fixtures are now the default; retain the existing alias for callers.
dummy-run: run
	$(MAKE) seed-usage

# Optional demo data for the leaderboard / My Usage pages.
seed-usage: migrate
	$(COMPOSE) exec -T postgres psql -v ON_ERROR_STOP=1 -U serving -d serving -c "\
	  INSERT INTO usage_daily (day, owner_email, model, requests, prompt_tokens, completion_tokens, updated_at) VALUES \
	    (CURRENT_DATE,                       'user@localhost', 'swissai/apertus3-70b', 120, 1500000, 350000, now()), \
	    (CURRENT_DATE,                       'user@localhost', 'swissai/apertus3-8b',   60,  400000,  90000, now()), \
	    (CURRENT_DATE - INTERVAL '3 days',   'user@localhost', 'swissai/apertus3-70b',  80,  900000, 210000, now()), \
	    (CURRENT_DATE - INTERVAL '10 days',  'user@localhost', 'swissai/apertus3-8b',  200, 2200000, 480000, now()), \
	    (CURRENT_DATE - INTERVAL '45 days',  'user@localhost', 'swissai/apertus3-70b', 300, 5000000, 950000, now()) \
	  ON CONFLICT DO NOTHING;"
