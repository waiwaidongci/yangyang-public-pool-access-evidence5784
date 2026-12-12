.PHONY: test demo run handover-demo load-handover
test:
	python3 -m unittest
demo:
	python3 -m service demo
run:
	python3 -m service serve
handover-demo:
	python3 -m service --db state/handover-demo.sqlite3 demo --scenario fixtures/handover-pack.json
load-handover:
	python3 scripts/load_review_packs.py --mode http-inproc --duration $(LOAD_DURATION)
