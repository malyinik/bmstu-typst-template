SOURCES := $(wildcard *.typ *.yml template/* images/* listings/* data/*)
PYTHON ?= python3

report.pdf: $(SOURCES)
	typst compile --no-pdf-tags report.typ report.pdf

# Сборка со сжатием растровых картинок без потерь.
.PHONY: compressed
compressed: $(SOURCES)
	typst compile --no-pdf-tags report.typ report.typst.pdf
	$(PYTHON) tools/optimize-pdf-images.py report.typst.pdf report.pdf
	rm report.typst.pdf
