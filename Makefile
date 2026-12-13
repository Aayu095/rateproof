PY := .venv/bin/python

.PHONY: setup data smoke hydra-smoke eval audit demo matching
setup:
	python3 -m venv .venv
	.venv/bin/pip install -r requirements.txt -r eval/requirements-eval.txt

data:
	$(PY) eval/download_data.py

smoke:
	$(PY) src/smoke_test.py

hydra-smoke:
	$(PY) src/hydradb_smoke_test.py

eval:
	$(PY) eval/run_eval.py

audit:
	$(PY) src/audit_cli.py data/demo_item_master.csv --explain

demo:
	$(PY) src/demo_amendment.py

matching:
	$(PY) eval/matching_eval.py
