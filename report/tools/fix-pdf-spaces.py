"""Исправляет кодирование пробелов в составных шрифтах PDF, собранного Typst.

Typst рисует пробел обычным глифом внутри CID-шрифта и отображает его в U+0020 в таблице ToUnicode.
Программа предварительной проверки TestVkr такой пробел в Identity-H не распознаёт и считает, что в документе нет таблиц перекодировки в Юникод.

Скрипт обрабатывает два случая.
В основном случае, когда коды пробела заданы одиночными парами в `beginbfchar` (так делает Typst), запись в ToUnicode меняется на неразрывный пробел U+00A0, а сам глиф пробела в потоке страницы оборачивается в `/Span << /ActualText <FEFF0020> >> BDC ... EMC` (ISO 32000-1, п. 14.9.4).
Так один файл корректно читают оба вида программ.
TestVkr не поддерживает `ActualText`, смотрит напрямую в ToUnicode и получает допустимый U+00A0 без ошибок.
Современные просмотрщики, `pdftotext`, Ghostscript `txtwrite` и копирование читают `ActualText` и извлекают обычный пробел U+0020 вместо неразрывного U+00A0, без склейки слов.
При этом рисуется исходный глиф с родной шириной, поэтому внешний вид страницы не меняется.

В запасном случае, когда пробел в стороннем PDF попал внутрь диапазона `beginbfrange` и переписать одно значение в ToUnicode напрямую нельзя, глиф пробела убирается из текста и заменяется отрицательным числовым сдвигом на его ширину внутри `TJ`.
Картинка страницы остаётся прежней, а пробелы при извлечении текста восстанавливаются по промежуткам между словами.

Использование: python fix-pdf-spaces.py входной.pdf выходной.pdf
"""

from __future__ import annotations

import re
import sys
from typing import Any, NamedTuple

from _pdf import (
    InlineImage,
    Instruction,
    Name,
    Operator,
    Pdf,
    Ref,
    Stream,
    parse_content_stream,
    unparse_content_stream,
)

# Таблица ToUnicode в PDF - это текст на языке PostScript, который сопоставляет двухбайтовые номера глифов кодам Юникода.
# В ней встречаются три вида секций: begincodespacerange (границы допустимых кодов), beginbfchar (одиночные пары) и beginbfrange (диапазоны).
# Секция одиночных пар вида "<000A> <0020>", где глифу 0x000A назначен символ U+0020 (именно так пишет Typst).
_BFCHAR_BLOCK_RE = re.compile(rb"beginbfchar\b(.*?)\bendbfchar\b", re.DOTALL)
# Секция диапазонов для подряд идущих глифов, встречающаяся в PDF других генераторов и встроенных рисунках.
_BFRANGE_BLOCK_RE = re.compile(rb"beginbfrange\b(.*?)\bendbfrange\b", re.DOTALL)
# Одна запись внутри beginbfchar: двухбайтовый код глифа и соответствующий код Юникода в угловых скобках.
_BFCHAR_ENTRY_RE = re.compile(rb"<([0-9A-Fa-f]{4})>\s*(<([0-9A-Fa-f]+)>)")
# Одна запись внутри beginbfrange бывает двух видов: "<от> <до> <первый_Юникод>" или "<от> <до> [<u1> <u2> ...]".
_BFRANGE_ENTRY_RE = re.compile(rb"<([0-9A-Fa-f]{4})>\s*<([0-9A-Fa-f]{4})>\s*(?:<([0-9A-Fa-f]+)>|\[([^\]]*)\])")
# Отдельный шестнадцатеричный код Юникода вида "<0020>" внутри квадратных скобок второй формы beginbfrange.
_HEX_TOKEN_RE = re.compile(rb"<([0-9A-Fa-f]+)>")
# Текстовая подмена для обычного пробела в кодировке UTF-16BE с меткой порядка байтов (ISO 32000-1, п. 7.9.2.2).
_ACTUAL_SPACE_UTF16BE = b"\xfe\xff\x00\x20"

_FontCacheKey = tuple[str, int]


class SpaceMapping(NamedTuple):
    """Описание кодов пробела в составном шрифте и способа их обработки."""

    preserve: bool
    """При `True` глиф пробела сохраняется внутри `ActualText`, а его запись в ToUnicode уже переписана на U+00A0."""
    widths: dict[bytes, float]
    """Соответствие двухбайтового кода глифа пробела его ширине в тысячных долях кегля (используется при `preserve=False`)."""


def _find_space_codes(cmap: bytes) -> tuple[set[int], list[tuple[int, int]], bool]:
    """Ищет двухбайтовые коды глифа пробела (U+0020) в `beginbfchar` и `beginbfrange`.

    Возвращает множество всех найденных кодов пробела, список байтовых интервалов `(start, end)` для токенов `<0020>` из `beginbfchar` и признак того, что хотя бы один пробел встретился внутри `beginbfrange`.
    """
    codes: set[int] = set()
    bfchar_spans: list[tuple[int, int]] = []
    has_bfrange = False
    # Ищем строго внутри секций beginbfchar и beginbfrange, чтобы не принять за пробел границы из begincodespacerange вроде "<0000> <0020>".
    for block_match in _BFCHAR_BLOCK_RE.finditer(cmap):
        block_offset = block_match.start(1)
        for entry in _BFCHAR_ENTRY_RE.finditer(block_match.group(1)):
            # U+0020 - обычный пробел, неразрывный пробел (U+00A0) не трогаем.
            if entry.group(3).upper() == b"0020":
                codes.add(int(entry.group(1), 16))
                bfchar_spans.append((block_offset + entry.start(2), block_offset + entry.end(2)))

    for block in _BFRANGE_BLOCK_RE.findall(cmap):
        for start_hex, end_hex, dst_hex, arr_body in _BFRANGE_ENTRY_RE.findall(block):
            start_code = int(start_hex, 16)
            end_code = int(end_hex, 16)
            if dst_hex:
                # Первая форма: глифы от start_code до end_code отображаются в подряд идущие коды Юникода начиная с dst_start.
                # Проверяем только 4-символьные коды (один символ Юникода из BMP, без суррогатных пар и лигатур).
                if len(dst_hex) == 4:
                    dst_start = int(dst_hex, 16)
                    if dst_start <= 0x0020 <= dst_start + (end_code - start_code):
                        codes.add(start_code + (0x0020 - dst_start))
                        has_bfrange = True
            elif arr_body:
                # Вторая форма: каждому глифу начиная со start_code по порядку соответствует элемент из массива "[<u1> <u2> ...]".
                for offset, item_hex in enumerate(_HEX_TOKEN_RE.findall(arr_body)):
                    if item_hex.upper() == b"0020":
                        codes.add(start_code + offset)
                        has_bfrange = True
    return codes, bfchar_spans, has_bfrange


def _glyph_width(pdf: Pdf, cid_font: dict[Name, Any], code: int) -> float:
    """Возвращает ширину глифа `code` из массива `/W` дочернего CID-шрифта или `/DW` по умолчанию."""
    w = pdf.resolve(cid_font.get("/W"))
    widths: list[Any] = list(w) if isinstance(w, list) else []
    i = 0
    # /W - плоский список записей разной длины, поэтому записи перебираются по очереди в поисках той, что покрывает код пробела.
    # Массив /W чередует две формы: "c [w1 w2 ...]" и "c_first c_last w".
    while i + 1 < len(widths):
        first = int(pdf.resolve(widths[i]))
        second = pdf.resolve(widths[i + 1])
        if isinstance(second, list):
            # Первая форма: глифы first, first + 1, ... получают ширины из вложенного массива по порядку.
            if first <= code < first + len(second):
                return float(pdf.resolve(second[code - first]))
            i += 2
        else:
            # Вторая форма: все глифы от first до last включительно имеют одну ширину w.
            if i + 2 >= len(widths):
                break
            if first <= code <= int(second):
                return float(pdf.resolve(widths[i + 2]))
            i += 3

    # Пробела в /W нет, и действует ширина по умолчанию /DW.
    # Если /DW нет, спецификация PDF (ISO 32000-1:2008, таблица 117) считает её равной 1000.
    dw = pdf.resolve(cid_font.get("/DW"))
    return 1000.0 if dw is None else float(dw)


def prepare_font_spaces(
    pdf: Pdf,
    font_obj: Any,
    cache: dict[_FontCacheKey, SpaceMapping | None],
) -> SpaceMapping | None:
    """Находит коды пробела составного шрифта и при возможности переписывает его ToUnicode на U+00A0.

    Результаты кэшируются по номеру объекта шрифта и по переписанному потоку ToUnicode, чтобы после правки ToUnicode на первой странице остальные страницы и шрифты с общим ToUnicode видели те же коды пробела.
    """
    cache_key: _FontCacheKey = ("font", font_obj.num) if isinstance(font_obj, Ref) else ("inline", id(font_obj))
    if cache_key in cache:
        return cache[cache_key]

    # Составной шрифт (Type0) кодирует каждый символ двумя байтами, номер глифа выбирает сам Typst.
    # Понять, какой из номеров означает пробел, можно только по таблице ToUnicode, которая сопоставляет номерам символы Юникода.
    font = pdf.resolve(font_obj)
    if not isinstance(font, dict) or font.get("/Subtype") != "/Type0" or "/ToUnicode" not in font:
        cache[cache_key] = None
        return None

    to_unicode_obj = font["/ToUnicode"]
    if isinstance(to_unicode_obj, Ref):
        tounicode_key: _FontCacheKey = ("tounicode", to_unicode_obj.num)
        if tounicode_key in cache:
            mapping = cache[tounicode_key]
            cache[cache_key] = mapping
            return mapping

    to_unicode = pdf.resolve(to_unicode_obj)
    if not isinstance(to_unicode, Stream):
        cache[cache_key] = None
        return None

    cmap = pdf.read_stream(to_unicode)
    codes, bfchar_spans, has_bfrange = _find_space_codes(cmap)
    if not codes:
        cache[cache_key] = None
        return None

    # Если все коды пробела заданы одиночными парами в beginbfchar, переписываем их в ToUnicode на U+00A0.
    # Это избавляет TestVkr от проблемного U+0020 в Identity-H, не удаляя сам глиф пробела из потока страницы.
    if not has_bfrange and bfchar_spans and isinstance(to_unicode_obj, Ref):
        patched = bytearray(cmap)
        for start, end in sorted(bfchar_spans, reverse=True):
            patched[start:end] = b"<00A0>"
        to_unicode.write(bytes(patched))
        pdf.mark_modified(to_unicode_obj.num)
        mapping = SpaceMapping(preserve=True, widths={code.to_bytes(2, "big"): 0.0 for code in codes})
        cache[cache_key] = mapping
        cache[("tounicode", to_unicode_obj.num)] = mapping
        return mapping

    # Запасной путь для сторонних шрифтов, где пробел попал внутрь диапазона beginbfrange.
    # Переписать одиночный символ внутри диапазона нельзя, поэтому глиф заменяется числовым сдвигом.
    descendants = pdf.resolve(font.get("/DescendantFonts"))
    if not isinstance(descendants, list) or not descendants:
        cache[cache_key] = None
        return None
    cid_font = pdf.resolve(descendants[0])
    if not isinstance(cid_font, dict):
        cache[cache_key] = None
        return None

    widths = {code.to_bytes(2, "big"): _glyph_width(pdf, cid_font, code) for code in codes}
    mapping = SpaceMapping(preserve=False, widths=widths)
    cache[cache_key] = mapping
    return mapping


def rewrite_text_show(items: list[Any], space: SpaceMapping) -> tuple[list[Instruction], bool]:
    """Переписывает элементы оператора `TJ` или `Tj` для корректного извлечения пробелов.

    При `space.preserve=True` глиф пробела остаётся в потоке с родной шириной, но выделяется в `/Span << /ActualText <FEFF0020> >> BDC ... Tj EMC`.
    При `space.preserve=False` каждый пробел заменяется отрицательным числовым сдвигом на его ширину внутри `TJ`.
    """
    if not space.preserve:
        result: list[Any] = []
        changed = False
        for item in items:
            if not isinstance(item, bytes):
                result.append(item)
                continue
            chunk = bytearray()
            for k in range(0, len(item), 2):
                glyph = item[k : k + 2]
                width = space.widths.get(glyph)
                if width is not None:
                    if chunk:
                        result.append(bytes(chunk))
                        chunk.clear()
                    result.append(-width)
                    changed = True
                else:
                    chunk += glyph
            if chunk:
                result.append(bytes(chunk))
        return ([Instruction([result], Operator("TJ"))] if changed else []), changed

    # В режиме preserve собираем последовательность TJ для обычных глифов и BDC/Tj/EMC для каждого пробела.
    instructions: list[Instruction] = []
    pending_tj: list[Any] = []
    changed = False

    def flush_tj() -> None:
        if pending_tj:
            instructions.append(Instruction([list(pending_tj)], Operator("TJ")))
            pending_tj.clear()

    for item in items:
        if not isinstance(item, bytes):
            pending_tj.append(item)
            continue
        chunk = bytearray()
        for k in range(0, len(item), 2):
            glyph = item[k : k + 2]
            if glyph in space.widths:
                if chunk:
                    pending_tj.append(bytes(chunk))
                    chunk.clear()
                flush_tj()
                # В ToUnicode глиф пробела переназначен на U+00A0 ради TestVkr, который игнорирует ActualText.
                # Обёртка BDC/EMC возвращает обычный пробел U+0020 для pdftotext, Ghostscript и копирования, не меняя отрисовку глифа.
                instructions.append(
                    Instruction(
                        [Name("/Span"), {Name("/ActualText"): _ACTUAL_SPACE_UTF16BE}],
                        Operator("BDC"),
                    )
                )
                instructions.append(Instruction([glyph], Operator("Tj")))
                instructions.append(Instruction([], Operator("EMC")))
                changed = True
            else:
                chunk += glyph
        if chunk:
            pending_tj.append(bytes(chunk))

    if not changed:
        return [], False
    flush_tj()
    return instructions, True


def _read_page_content(pdf: Pdf, page: dict[Name, Any]) -> bytes | None:
    """Читает и склеивает поток содержимого страницы из поля `/Contents`."""
    contents = pdf.resolve(page.get("/Contents"))
    if isinstance(contents, Stream):
        return pdf.read_stream(contents)
    if isinstance(contents, list):
        parts: list[bytes] = []
        for item in contents:
            stm = pdf.resolve(item)
            if isinstance(stm, Stream):
                parts.append(pdf.read_stream(stm))
        return b"\n".join(parts) if parts else None
    return None


def _count_contents_refs(pdf: Pdf, pages: list[tuple[Ref, dict[Name, Any], Any]]) -> dict[int, int]:
    """Подсчитывает, на скольких страницах встречается каждый объект потока содержимого из `/Contents`."""
    counts: dict[int, int] = {}
    for _, page, _ in pages:
        raw_contents = page.get("/Contents")
        resolved = pdf.resolve(raw_contents)
        if isinstance(resolved, list):
            for item in resolved:
                if isinstance(item, Ref):
                    counts[item.num] = counts.get(item.num, 0) + 1
        elif isinstance(raw_contents, Ref):
            counts[raw_contents.num] = counts.get(raw_contents.num, 0) + 1
    return counts


def fix_content(
    pdf: Pdf,
    owner_ref: Ref,
    owner: dict[Name, Any] | Stream,
    resources_obj: Any,
    visited: set[Ref],
    font_cache: dict[_FontCacheKey, SpaceMapping | None],
    contents_counts: dict[int, int] | None = None,
) -> None:
    """Переписывает поток содержимого страницы или формы и рекурсивно обходит вложенные формы.

    Считается, что межсимвольный интервал `Tc` равен нулю, как в выводе Typst.
    """
    # Ресурсы перечисляют шрифты и вложенные объекты, на которые поток ссылается по коротким именам вроде /f0.
    resources = pdf.resolve(resources_obj)
    if not isinstance(resources, dict):
        return

    # Форма (Form XObject) - вложенный фрагмент со своим потоком команд, который страница вставляет целиком.
    # В нём тоже может быть текст, поэтому формы обрабатываются той же функцией.
    # Одна форма может встречаться на многих страницах, и visited не даёт переписать её дважды.
    xobjects = pdf.resolve(resources.get("/XObject"))
    if isinstance(xobjects, dict):
        for _, xobj_ref in xobjects.items():
            if not isinstance(xobj_ref, Ref) or xobj_ref in visited:
                continue
            xobject = pdf.resolve(xobj_ref)
            if isinstance(xobject, Stream) and xobject.info.get("/Subtype") == "/Form":
                visited.add(xobj_ref)
                # По ISO 32000-1 (таблица 95) словарь /Resources у формы необязателен.
                # При его отсутствии используются ресурсы вызывающего контекста.
                form_resources = xobject.info.get("/Resources")
                fix_content(
                    pdf,
                    xobj_ref,
                    xobject,
                    form_resources if form_resources is not None else resources,
                    visited,
                    font_cache,
                )

    # Для каждого шрифта из ресурсов подготавливаем отображение пробелов.
    spaces: dict[str, SpaceMapping] = {}
    fonts = pdf.resolve(resources.get("/Font"))
    if isinstance(fonts, dict):
        for name, font_ref in fonts.items():
            mapping = prepare_font_spaces(pdf, font_ref, font_cache)
            if mapping:
                spaces[str(name)] = mapping
    # Без составных шрифтов с пробелом переписывать нечего.
    if not spaces:
        return

    stream_data = pdf.read_stream(owner) if isinstance(owner, Stream) else _read_page_content(pdf, owner)
    if stream_data is None:
        return

    # Поток содержимого - последовательность команд в постфиксной записи: сначала операнды, потом имя оператора.
    instructions = parse_content_stream(stream_data)

    # Операторы q и Q сохраняют и восстанавливают графическое состояние: систему координат, цвет, текущий шрифт и прочее.
    # Стек повторяет эти сохранения, чтобы после Q снова знать, каким шрифтом рисуется текст.
    font_stack: list[str | None] = [None]
    new_instructions: list[Instruction | InlineImage] = []
    changed = False
    for instruction in instructions:
        if isinstance(instruction, InlineImage):
            new_instructions.append(instruction)
            continue
        operands = instruction.operands
        name = instruction.operator
        if name == "q":
            font_stack.append(font_stack[-1])
            new_instructions.append(instruction)
        # Лишний Q без парного q не должен опустошить стек.
        elif name == "Q" and len(font_stack) > 1:
            font_stack.pop()
            new_instructions.append(instruction)
        elif name == "Tf" and operands:
            # Tf выбирает текущий шрифт и кегль, и все следующие Tj и TJ рисуют им, пока шрифт не сменят.
            font_stack[-1] = str(operands[0])
            new_instructions.append(instruction)
        elif name in ("TJ", "Tj") and operands and (space := spaces.get(font_stack[-1] or "")):
            # Tj рисует одну строку, TJ - массив строк и сдвигов.
            items = list(operands[0]) if name == "TJ" and isinstance(operands[0], list) else [operands[0]]
            rewritten, replaced = rewrite_text_show(items, space)
            if replaced:
                new_instructions.extend(rewritten)
                changed = True
            else:
                new_instructions.append(instruction)
        else:
            new_instructions.append(instruction)

    if not changed:
        return

    data = unparse_content_stream(new_instructions)
    if isinstance(owner, Stream):
        # Форма сама является потоком, и её содержимое заменяется на месте.
        owner.write(data)
        pdf.mark_modified(owner_ref.num)
    else:
        # У страницы содержимое лежит в /Contents.
        # Одиночный неразделяемый поток обновляется на месте, иначе создаётся новый поток.
        contents_ref = owner.get("/Contents")
        if contents_counts is not None and isinstance(contents_ref, Ref) and contents_counts.get(contents_ref.num, 0) == 1:
            stm = pdf.resolve(contents_ref)
            if isinstance(stm, Stream):
                stm.write(data)
                pdf.mark_modified(contents_ref.num)
                return
        new_stream = Stream({}, b"")
        new_stream.write(data)
        owner[Name("/Contents")] = pdf.add_object(new_stream)
        pdf.mark_modified(owner_ref.num)


def main() -> None:
    """Читает PDF из первого аргумента и сохраняет исправленный во второй."""
    if len(sys.argv) != 3:
        sys.exit("Использование: python fix-pdf-spaces.py входной.pdf выходной.pdf")
    source, target = sys.argv[1:]
    pdf = Pdf.open(source)
    pages = list(pdf.iter_pages())
    contents_counts = _count_contents_refs(pdf, pages)

    # Множество обработанных форм и кэш шрифтов общие для всего документа.
    visited: set[Ref] = set()
    font_cache: dict[_FontCacheKey, SpaceMapping | None] = {}
    for page_ref, page, resources in pages:
        fix_content(pdf, page_ref, page, resources, visited, font_cache, contents_counts)
    pdf.save(target)


if __name__ == "__main__":
    main()
