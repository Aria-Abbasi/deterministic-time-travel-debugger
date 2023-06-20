VENV := .venv
PYTHON ?= $(if $(wildcard $(VENV)/bin/python),$(VENV)/bin/python,python3)
HOST ?= 127.0.0.1
PORT ?= 8040

.PHONY: install test lint run record replay diff clean

install:
	$(PYTHON) -m venv .venv
	./.venv/bin/python -m pip install --upgrade pip
	./.venv/bin/python -m pip install -e ".[dev]"

test:
	$(PYTHON) -m pytest -q

lint:
	$(PYTHON) -m ruff check .

run:
	$(PYTHON) -m uvicorn dtt.server.app:create_app --factory --host $(HOST) --port $(PORT)

record:
	$(PYTHON) dtt/cli.py record --target $(TARGET) --out traces/$(NAME).dtt.gz

replay:
	$(PYTHON) dtt/cli.py replay traces/$(NAME).dtt.gz --target $(TARGET)

diff:
	$(PYTHON) dtt/cli.py diff traces/$(A).dtt.gz traces/$(B).dtt.gz

clean:
	rm -rf .pytest_cache .ruff_cache traces dist build
