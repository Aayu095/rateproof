PY := .venv/bin/python

.PHONY: setup smoke eval audit demo
setup:
	python3 -m venv .venv
	.venv/bin/pip install -r requirements.txt -r eval/requirements-eval.txt

smoke:
	$(PY) src/smoke_test.py

eval:
	$(PY) eval/run_eval.py

audit:
	$(PY) src/audit_cli.py data/demo_item_master.csv --explain

demo:
	$(PY) src/demo_amendment.py
