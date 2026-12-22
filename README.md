# Шаблон для отчётов по дисциплине "Анализ алгоритмов"

Установка в папку с лабораторной работой:

- Linux/MacOS
  ```bash
  git clone --depth 1 -b subject/algorithm-analysis https://github.com/malyinik/bmstu-typst-template.git report/ && \
  cd report && \
  rm -rf .git README.md
  ```
- Windows
  ```powershell
  git clone --depth 1 -b subject/algorithm-analysis https://github.com/malyinik/bmstu-typst-template.git report/;
  if ($?) { cd report; rm -Recurse -Force .git, README.md }
  ```

Сборка PDF:

```bash
make
```

Для сборки нужен `python3` без сторонних пакетов. После Typst файл PDF дорабатывают два скрипта на стандартной библиотеке Python:

- `tools/fix-pdf-spaces.py` переназначает пробелы в таблице `ToUnicode` на `U+00A0` и оборачивает их глифы в `ActualText` с `U+0020`, чтобы документ принимала программа предварительной проверки TestVkr и при этом не склеивались слова при извлечении текста;
- `tools/optimize-pdf-images.py` заново сжимает растровые картинки без потерь, чтобы проверка `check-gs-pdfs` кафедрального CI не требовала дополнительного сжатия.
