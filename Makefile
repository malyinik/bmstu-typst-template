REPORT_SOURCES := $(wildcard report/*.typ report/*.yml report/template/* report/template/images/* report/images/* report/listings/* report/data/* report/tools/*.py)
PYTHON ?= python3

release/report.pdf: $(REPORT_SOURCES)
	mkdir -p release
	typst compile --no-pdf-tags --pdf-standard 1.4 report/report.typ release/report.typst.pdf
	$(PYTHON) report/tools/fix-pdf-spaces.py release/report.typst.pdf release/report.spaces.pdf
	$(PYTHON) report/tools/optimize-pdf-images.py release/report.spaces.pdf $@
	rm release/report.typst.pdf release/report.spaces.pdf
