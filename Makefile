# Developer entry points for vcsql-verify.
# Windows note: run these from git-bash / WSL where GNU make is available.

PYTHON ?= python
PIP    ?= $(PYTHON) -m pip
SRC    := src tests

.PHONY: help install lint format type test gates demo clean

help:
	@echo "install  - editable install with dev extras"
	@echo "lint     - ruff check $(SRC)"
	@echo "format   - ruff format $(SRC)"
	@echo "type     - mypy (src/)"
	@echo "test     - pytest with coverage gate"
	@echo "gates    - lint + type + test"
	@echo "demo     - python run_demo.py"

install:
	$(PIP) install -e ".[dev]"

lint:
	$(PYTHON) -m ruff check $(SRC)

format:
	$(PYTHON) -m ruff format $(SRC)

type:
	$(PYTHON) -m mypy

test:
	$(PYTHON) -m pytest

gates: lint type test

demo:
	$(PYTHON) run_demo.py

clean:
	rm -rf .pytest_cache .mypy_cache .ruff_cache .coverage htmlcov build dist
	find . -name '__pycache__' -type d -prune -exec rm -rf {} +
