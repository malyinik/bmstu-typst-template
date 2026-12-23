# Шаблон для курсовых работ (РПЗ)

Исходники отчёта лежат в `report/`, минимальный пример презентации — в `slides/`, а собранные файлы попадают в `release/report.pdf` и `release/slides.pdf`.

Установка в папку с курсовой работой:

- Linux/MacOS
  ```bash
  git clone --depth 1 -b subject/coursework https://github.com/malyinik/bmstu-typst-template.git coursework/ && \
  cd coursework && \
  rm -rf .git README.md
  ```
- Windows
  ```powershell
  git clone --depth 1 -b subject/coursework https://github.com/malyinik/bmstu-typst-template.git coursework/;
  if ($?) { cd coursework; rm -Recurse -Force .git, README.md }
  ```

Сборка PDF (отчёта и презентации сразу, по отдельности или с именами для отправки в `dist/`):

```bash
make
make report
make slides
make dist
```

Для сборки нужен `python3` без сторонних пакетов. После Typst файл отчёта дорабатывают два скрипта на стандартной библиотеке Python:

- `report/tools/fix-pdf-spaces.py` переназначает пробелы в таблице `ToUnicode` на `U+00A0` и оборачивает их глифы в `ActualText` с `U+0020`, чтобы документ принимала программа предварительной проверки TestVkr и при этом не склеивались слова при извлечении текста;
- `report/tools/optimize-pdf-images.py` заново сжимает растровые картинки без потерь, чтобы проверка `check-gs-pdfs` кафедрального CI не требовала дополнительного сжатия.

Если на машине есть локальная копия `msttcorefonts` в `~/.local/share/iu7-msttcorefonts`, `Makefile` автоматически передаёт Typst флаги `--ignore-system-fonts --font-path`, чтобы шрифтовые метрики и рендер полностью совпадали с Linux CI.

Ghostscript в сборке не используется. После него TestVkr перестаёт распознавать в PDF из Typst титульный лист и структуру документа, а сжимать после Typst ему почти нечего. Файл после Ghostscript выходит даже больше исходного.

Пример отчёта из шаблона проходит программу предварительной проверки TestVkr.exe версии 1.0.0.232 (вид работы КуР) без замечаний, а также PDF-проверки CI из открытого доступа на GitLab кафедры ИУ7 по состоянию на 9 октября 2026 года.
