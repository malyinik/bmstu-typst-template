SOURCES := $(wildcard *.typ *.yml template/* images/* listings/* data/*)
PYTHON ?= python3

report.pdf: $(SOURCES)
	typst compile --no-pdf-tags --pdf-standard 1.4 report.typ report.typst.pdf
	$(PYTHON) tools/fix-pdf-spaces.py report.typst.pdf report.spaces.pdf
	$(PYTHON) tools/optimize-pdf-images.py report.spaces.pdf report.pdf
	rm report.typst.pdf report.spaces.pdf
