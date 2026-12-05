.PHONY: test lint format typecheck audit coverage build exe docker-run clean

test:
	python -m pytest -q

lint:
	python -m ruff check .
	python -m ruff format --check .

format:
	python -m ruff format .

typecheck:
	python -m mypy

audit:
	python -m pip_audit

coverage:
	python -m pytest --cov=github_tool --cov-report=term-missing

build:
	docker build -t github-tool .

exe:
	python scripts/build_exe.py

docker-run:
	docker run --rm -v $(PWD)/data:/data github-tool

clean:
	python -c "import pathlib, shutil; [shutil.rmtree(p, ignore_errors=True) for p in pathlib.Path('.').rglob('__pycache__')]"
