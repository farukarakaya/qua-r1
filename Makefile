# Qua: development entrypoints. `make help` lists targets.
.DEFAULT_GOAL := help
.PHONY: help dev lint smoke test

help:  ## list targets
	@grep -E '^[a-z-]+:.*##' $(MAKEFILE_LIST) | sed 's/:.*##/\t/' | sort

dev:  ## run the hosted SaaS API and worker locally
	uv run trading-r1 saas dev

test:  ## run offline Python and web unit tests
	uv run --locked python -m unittest discover -s tests
	cd web && npm test

lint:  ## ruff check and format check
	uv run ruff check .
	uv run ruff format --check .

smoke:  ## verify CLI help and web production build
	uv run trading-r1 --version
	uv run trading-r1 saas --help > /dev/null
	for c in migrate provision api worker dev deep-dive; do \
	  uv run trading-r1 saas $$c --help > /dev/null || exit 1; done
	cd web && npm run build
