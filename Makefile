.PHONY: test demo boards-demo run
test:
	python3 -m unittest
demo:
	python3 -m service demo
boards-demo:
	rm -f state/boards-demo.sqlite3 state/boards-demo.sqlite3-wal state/boards-demo.sqlite3-shm
	python3 -m service --db state/boards-demo.sqlite3 demo --scenario fixtures/boards-demo.json
run:
	python3 -m service serve
