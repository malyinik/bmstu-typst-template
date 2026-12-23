# Параметры для формирования имён файлов в цели dist.
GROUP ?= ИУ7-51Б
STUDENT ?= Иванов-Иван
SUBJECT ?= КГ

REPORT_SOURCES := $(wildcard report/*.typ report/*.yml report/template/* report/template/images/* report/images/* report/listings/* report/data/* report/tools/*.py)
SLIDES_SOURCES := $(wildcard slides/*.typ slides/images/*)
PYTHON ?= python3

# Если на машине есть локальная копия msttcorefonts из кафедрального образа, подключаем её ради полного совпадения с CI.
CI_FONTS_DIR := $(HOME)/.local/share/iu7-msttcorefonts
ifneq ($(wildcard $(CI_FONTS_DIR)),)
TYPST_FLAGS ?= --ignore-system-fonts --font-path "$(CI_FONTS_DIR)"
endif
TYPST_FLAGS ?=

.PHONY: all report slides dist
all: release/report.pdf release/slides.pdf
report: release/report.pdf
slides: release/slides.pdf
dist: release/report.pdf release/slides.pdf
	mkdir -p dist
	cp release/report.pdf "dist/$(GROUP)-$(STUDENT)-КуР-$(SUBJECT)-РПЗ.pdf"
	cp release/slides.pdf "dist/$(GROUP)-$(STUDENT)-КуР-$(SUBJECT)-През.pdf"

release/report.pdf: $(REPORT_SOURCES)
	mkdir -p release
	typst compile --no-pdf-tags --pdf-standard 1.4 $(TYPST_FLAGS) report/report.typ release/report.typst.pdf
	$(PYTHON) report/tools/fix-pdf-spaces.py release/report.typst.pdf release/report.spaces.pdf
	$(PYTHON) report/tools/optimize-pdf-images.py release/report.spaces.pdf $@
	rm release/report.typst.pdf release/report.spaces.pdf

release/slides.pdf: $(SLIDES_SOURCES)
	mkdir -p release
	typst compile --no-pdf-tags --pdf-standard 1.4 $(TYPST_FLAGS) slides/slides.typ $@
