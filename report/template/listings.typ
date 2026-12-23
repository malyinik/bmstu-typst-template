/**
 * Блоки кода: строки в рамке с номерами слева и, для листингов, подпись под рамкой.
 *
 * Блок собирается таблицей из номеров строк и самих строк, поэтому он разрывается между страницами по границам строк.
 * Рамка закрывается на каждой странице: верхнюю линию даёт повторяющийся `table.header`, нижнюю - повторяющийся `table.footer`.
 * Начало и конец блока удерживаются по несколько строк, чтобы одиночная строка кода не оставалась на границе страницы.
 * Подпись листинга занимает последнюю строку той же таблицы и переходит на новую страницу вместе с последними строками кода.
 */

/// Линия рамки блока кода.
#let code-stroke = black + 0.8pt

/// Минимальное число строк кода на странице в начале и конце разорванного блока.
/// У листингов с подписью столько же последних строк удерживается вместе с подписью.
#let min-edge-lines = 2

/// Нижняя линия рамки на странице, где блок кода, начатый в месте `origin`, продолжается дальше.
/// На последней странице блока над подписью уже есть своя линия, и функция ничего не рисует.
#let bottom-line(origin) = context {
  let ends = query(selector(<code-block-end>).after(origin).before(here()))
  if ends.len() == 0 or ends.last().location().page() != here().page() {
    line(length: 100%, stroke: code-stroke)
  }
}

/// Блок кода `it` (элемент `raw` с `block: true`) в виде таблицы с номерами строк.
/// При `highlight: false` строки выводятся без подсветки синтаксиса независимо от указанного языка.
/// Подпись `caption`, если она задана, ставится под рамкой вплотную, поэтому промежуток до неё входит в саму подпись.
/// Первые и последние строки блока удерживаются группами не меньше `min-edge-lines`, а подпись не отрывается от последних строк кода.
#let code-block(it, highlight: true, caption: none) = context {
  // Размер шрифта блока закрепляется, чтобы на код не действовали правила оформления таблиц документа.
  show table: set text(size: text.size)
  // Перевод строки в конце файла не даёт пустой последней строки.
  let lines = it.lines
  if lines.len() > 1 and lines.last().text == "" {
    lines = lines.slice(0, -1)
  }
  // Перенесённая часть длинной строки начинается на отступе самой строки и ещё на четыре символа правее.
  let char-width = measure[0].width
  let rows = lines.map(line => {
    let body = if highlight {
      line.body
    } else {
      line.text
    }
    let indent = line.text.len() - line.text.trim(at: start).len()
    let wrapped = par(
      first-line-indent: 0pt,
      justify: false,
      hanging-indent: (indent + 4) * char-width,
      body,
    )
    ([#line.number], wrapped)
  })

  // Третья колонка нулевой ширины держит неразрывные ячейки, которые не оставляют одиночную строку кода на границе страницы и удерживают последние строки вместе с подписью.
  let keep-together(group, extra-rows: 0) = (
    ..group.first(),
    table.cell(rowspan: group.len() + extra-rows, breakable: false)[],
    ..group.slice(1).flatten(),
  )
  let caption-row = if caption == none {
    ()
  } else {
    (
      table.cell(
        colspan: 2,
        inset: 0pt,
        align: center,
        stroke: (top: code-stroke, rest: none),
      )[#metadata(none)<code-block-end>#caption],
    )
  }
  let extra = caption-row.len()
  let cells = if rows.len() == 0 {
    if extra > 0 { (..caption-row, []) } else { () }
  } else if rows.len() < 2 * min-edge-lines {
    (..keep-together(rows, extra-rows: extra), ..caption-row)
  } else {
    let head = rows.slice(0, min-edge-lines)
    let middle = rows.slice(min-edge-lines, rows.len() - min-edge-lines)
    let tail = rows.slice(rows.len() - min-edge-lines)
    (
      ..keep-together(head),
      ..middle.map(row => (..row, [])).flatten(),
      ..keep-together(tail, extra-rows: extra),
      ..caption-row,
    )
  }

  table(
    columns: (auto, 1fr, 0pt),
    inset: (x, y) => if x < 2 { 0.48em } else { 0pt },
    align: (right + top, left + top, left),
    // Строка 0 - пустой заголовок нулевой высоты, у строк кода есть только боковые линии.
    stroke: (x, y) => if y > 0 {
      (
        left: if x == 0 { code-stroke },
        right: if x == 1 { code-stroke },
      )
    },
    table.header(table.cell(colspan: 3, inset: 0pt, stroke: (bottom: code-stroke))[]),
    ..cells,
    table.footer(table.cell(colspan: 3, inset: 0pt, stroke: none, bottom-line(here()))),
  )
}
