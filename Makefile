PYTHON ?= python3
MARKDOWNLINT_CLI2_VERSION ?= 0.18.1

.PHONY: check test lint snapshot

# Local verification: unit tests then markdown lint. Must stay offline.
check: test lint

test:
	$(PYTHON) -m unittest discover -s .github/scripts -p 'test_*.py'

lint:
	npx --yes markdownlint-cli2@$(MARKDOWNLINT_CLI2_VERSION) README.md AGENTS.md

# Refreshes assets/top-languages.svg and the README alt; idempotent.
snapshot:
	OWNER=PEPEGRILLO79 GH_TOKEN="$$(gh auth token)" $(PYTHON) .github/scripts/update_language_snapshot.py
