# Параметры для формирования имён файлов в цели dist.
GROUP ?= ИУ7-71Б
STUDENT ?= Иванов-Иван

# Если на машине есть локальная копия msttcorefonts из кафедрального образа, подключаем её ради полного совпадения с CI.
CI_FONTS_DIR := $(HOME)/.local/share/iu7-msttcorefonts
ifneq ($(wildcard $(CI_FONTS_DIR)),)
TYPST_FLAGS ?= --ignore-system-fonts --font-path "$(CI_FONTS_DIR)"
endif

include iu7-nir-student.mk

.PHONY: report slides dist
report: release/report.pdf
slides: release/slides.pdf
dist: release/report.pdf release/slides.pdf
	mkdir -p dist
	cp release/report.pdf "dist/$(GROUP)-$(STUDENT)-НИР-РПЗ.pdf"
	cp release/slides.pdf "dist/$(GROUP)-$(STUDENT)-НИР-През.pdf"
