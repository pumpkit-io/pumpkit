# CI calls these targets (.github/workflows/ci.yml), so a target that passes here passes there.
# The production stack; pass COMPOSE="docker compose -p NAME" to run it beside another one.
COMPOSE ?= docker compose
SMOKE_URL ?= http://localhost:8080
# The app e2e runs against. For a worktree's own stack, pass the Dev URL `scripts/dev-stack up` prints.
E2E_BASE_URL ?= http://localhost:5173

.PHONY: dev check check-backend check-frontend check-e2e test test-backend test-frontend fmt e2e e2e-managed-payments e2e-wait smoke

dev:
	scripts/dev-stack up

check: check-backend check-frontend check-e2e
	python3 scripts/tests/test_dev_stack.py

check-backend:
	cd backend && uv run ruff check .
	cd backend && uv run ruff format --check .
	cd backend && uv run ruff check --config pyproject.toml ../scripts/posthog_signup_funnel.py
	cd backend && uv run ruff format --check --config pyproject.toml ../scripts/posthog_signup_funnel.py
	cd backend && uv run --extra dev pyright
	cd backend && uv run --extra dev lint-imports

check-frontend:
	cd frontend && npm run lint
	cd frontend && npm run format:check
	cd frontend && npm run typecheck
	cd frontend && npm run build

check-e2e:
	cd e2e && npm run test:safety
	cd e2e && npm run format:check
	cd e2e && npm run typecheck

test: test-backend test-frontend

test-backend:
	cd backend && uv run --extra dev pytest

test-frontend:
	cd frontend && npm test

fmt:
	cd backend && uv run ruff format .
	cd backend && uv run ruff format --config pyproject.toml ../scripts/posthog_signup_funnel.py
	cd frontend && npm run format
	cd e2e && npm run format

# Starts the dev stack in the background if it is not already up, and leaves it running.
# Given E2E_BASE_URL, it only waits for the stack already serving there.
e2e:
ifeq ($(origin E2E_BASE_URL),file)
	@set -e; url=$$(scripts/dev-stack up); \
	$(MAKE) e2e-wait E2E_BASE_URL="$$url"; \
	cd e2e && E2E_BASE_URL="$$url" npm test
else
	$(MAKE) e2e-wait
	cd e2e && npm test
endif

# Restarts the dev stack with Stripe as the seller, then reruns the Emulator Checkout specs against it.
e2e-managed-payments:
	@set -e; url=$$(STRIPE_MANAGED_PAYMENTS=true scripts/dev-stack up); \
	$(MAKE) e2e-wait E2E_BASE_URL="$$url"; \
	cd e2e && E2E_BASE_URL="$$url" E2E_STRIPE_MANAGED_PAYMENTS=1 npx playwright test tests/stripe-emulator.spec.ts

e2e-wait:
	@for url in $(E2E_BASE_URL)/api/v1/health $(E2E_BASE_URL); do \
		tries=0; \
		until curl -sf -o /dev/null $$url; do \
			tries=$$((tries + 1)); \
			if [ $$tries -ge 90 ]; then echo "Timed out waiting for $$url" >&2; exit 1; fi; \
			sleep 2; \
		done; \
	done

# Builds and starts the production stack from this checkout's .env, then checks it over HTTP.
# The checks expect the PostHog relay exactly when the running web service has it turned on.
smoke:
	$(COMPOSE) up -d --build --wait --wait-timeout 300
	POSTHOG_RELAY=$$($(COMPOSE) exec -T web printenv POSTHOG_RELAY) sh scripts/check-stack.sh $(SMOKE_URL)
