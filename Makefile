UV ?= uv
ifneq (,$(wildcard .tools/bin/uv))
UV := .tools/bin/uv
export UV_CACHE_DIR := $(CURDIR)/.tools/cache
export UV_PYTHON_INSTALL_DIR := $(CURDIR)/.tools/python
endif

.PHONY: sync run demo test lint typecheck check

sync:
	$(UV) sync --locked

run:
	$(UV) run --locked python -m lets_apply

demo:
	$(UV) run --offline --locked python -m lets_apply.offline

test:
	$(UV) run --locked python -m pytest -q

lint:
	$(UV) run --locked ruff check .
	$(UV) run --locked ruff format --check .

typecheck:
	$(UV) run --locked python -m mypy lets_apply

check: lint typecheck test
