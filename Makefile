SHELL := pwsh.exe
PYTHON := python

.PHONY: build up down test e2e ci ablation retrieval audit local-load

build:
	docker compose build api

up:
	docker compose up -d --build --wait

down:
	docker compose stop

test:
	$(PYTHON) tests/api_smoke_test.py
	$(PYTHON) tests/python_integration.py -v
	$(PYTHON) -m unittest discover -s tests -p test_python_provider.py -v

e2e:
	npm run test:e2e

ci: build test e2e

ablation:
	$(PYTHON) tests/evaluate_python.py context

retrieval:
	$(PYTHON) tests/evaluate_python.py retrieval

audit:
	$(PYTHON) tests/evaluate_python.py audit

local-load:
	$(PYTHON) tests/evaluate_python.py load
