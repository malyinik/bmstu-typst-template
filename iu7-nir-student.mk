REPORT_SOURCES := $(wildcard report/*.typ report/*.yml report/template/* report/template/images/* report/images/* report/listings/* report/data/* report/tools/*.py)
SLIDES_SOURCES := $(wildcard slides/*.typ slides/images/*)
PYTHON ?= python3
TYPST_FLAGS ?=

.PHONY: all
all: release/report.pdf release/slides.pdf

release/report.pdf: $(REPORT_SOURCES)
	mkdir -p release
	typst compile --no-pdf-tags --pdf-standard 1.4 $(TYPST_FLAGS) report/report.typ release/report.typst.pdf
	$(PYTHON) report/tools/fix-pdf-spaces.py release/report.typst.pdf release/report.spaces.pdf
	$(PYTHON) report/tools/optimize-pdf-images.py release/report.spaces.pdf $@
	rm release/report.typst.pdf release/report.spaces.pdf

release/slides.pdf: $(SLIDES_SOURCES)
	mkdir -p release
	typst compile --no-pdf-tags --pdf-standard 1.4 $(TYPST_FLAGS) slides/slides.typ $@
