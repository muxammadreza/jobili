# Jobili — direct source-run developer command surface
# Run `make help` (or just `make`) for the full target list.
# Requirements: make, uv, git, Rust + Maturin build prerequisites for BrowserOxide source builds

.DEFAULT_GOAL := help

.PHONY: help tools sync run dev lint typecheck test quality benchmark provider-benchmark

help: ## Print all public targets with descriptions
	@grep -E '^[a-zA-Z_-]+:.*##' $(MAKEFILE_LIST) \
	  | sort \
	  | awk 'BEGIN {FS = ":.*##"}; {printf "  \033[36m%-20s\033[0m %s\n", $$1, $$2}'

tools: ## Install pinned development tools under .tools/bin/
	sh scripts/bootstrap-tools.sh

sync: ## Install Python dependencies and build BrowserOxide Python bindings from pinned upstream source
	uv sync --locked --reinstall-package browser-oxide

run: sync ## Run Jobili directly
	uv run jobili

dev: sync ## Run Jobili with Python source watching
	uv run watchfiles "uv run jobili" src

lint: ## Run Ruff over src/ and tests/
	uv run ruff check src tests

typecheck: ## Run Mypy over src/
	uv run mypy src

test: ## Run the Pytest suite
	uv run pytest -q

quality: lint typecheck test ## Run the full Python quality gate

benchmark: ## Run the BrowserOxide cold-navigation benchmark (1 round)
	uv run jobili-browser-benchmark --rounds 1

provider-benchmark: ## Run provider search fetch SLA benchmark
	PYTHONPATH=src uv run python scripts/benchmark_provider_fetches.py
