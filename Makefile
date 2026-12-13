PY := .venv/bin/python

.PHONY: setup smoke eval
setup:
	python3 -m venv .venv
	.venv/bin/pip install -r requirements.txt

smoke:
	$(PY) src/smoke_test.py

eval:
	$(PY) eval/run_eval.py
