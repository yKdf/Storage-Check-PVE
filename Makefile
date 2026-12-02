PYTHON ?= python3

.PHONY: deb test clean

deb:
	$(PYTHON) tools/build_deb.py

test:
	PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src $(PYTHON) -m unittest discover -s tests -v
	PYTHONDONTWRITEBYTECODE=1 $(PYTHON) -m unittest discover -s web -v
	prove -Ilib tests/test-volumes.t

clean:
	rm -f dist/proxmox-storage-dependencies.deb
