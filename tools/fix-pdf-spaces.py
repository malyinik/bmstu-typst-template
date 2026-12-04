"""Убирает глифы пробелов из составных шрифтов PDF, собранного Typst.

Typst рисует пробел обычным глифом внутри CID-шрифта.
Программа предварительной проверки TestVkr такой пробел не распознаёт и считает, что в документе нет таблиц перекодировки в Юникод.
Скрипт заменяет каждый такой глиф в операторах `TJ` и `Tj` сдвигом на ширину пробела.
Изображение страницы не меняется, а программы извлечения текста восстанавливают пробелы по промежуткам между словами.
Закладки, ссылки и шрифты остаются нетронутыми.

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
# Секция диапазонов для подряд идущих глифов; встречается в PDF других генераторов и встроенных рисунках.
_BFRANGE_BLOCK_RE = re.compile(rb"beginbfrange\b(.*?)\bendbfrange\b", re.DOTALL)
# Одна запись внутри beginbfchar: двухбайтовый код глифа и соответствующий код Юникода в угловых скобках.
_BFCHAR_ENTRY_RE = re.compile(rb"<([0-9A-Fa-f]{4})>\s*<([0-9A-Fa-f]+)>")
# Одна запись внутри beginbfrange бывает двух видов: "<от> <до> <первый_Юникод>" или "<от> <до> [<u1> <u2> ...]".
_BFRANGE_ENTRY_RE = re.compile(rb"<([0-9A-Fa-f]{4})>\s*<([0-9A-Fa-f]{4})>\s*(?:<([0-9A-Fa-f]+)>|\[([^\]]*)\])")
# Отдельный шестнадцатеричный код Юникода вида "<0020>" внутри квадратных скобок второй формы beginbfrange.
_HEX_TOKEN_RE = re.compile(rb"<([0-9A-Fa-f]+)>")


class SpaceGlyph(NamedTuple):
    """Глиф пробела в составном шрифте."""

    code: bytes
    """Двухбайтовый код глифа в строках оператора `TJ`."""
    width: float
    """Ширина глифа в тысячных долях кегля."""


def _find_space_code_in_cmap(cmap: bytes) -> int | None:
    """Ищет двухбайтовый код глифа обычного пробела (U+0020) в секциях `bfchar` и `bfrange` таблицы ToUnicode."""
    # Ищем строго внутри секций beginbfchar и beginbfrange, чтобы не принять за пробел границы из begincodespacerange вроде "<0000> <0020>".
    for block in _BFCHAR_BLOCK_RE.findall(cmap):
        for src, dst in _BFCHAR_ENTRY_RE.findall(block):
            # U+0020 - обычный пробел, неразрывный пробел (U+00A0) остаётся глифом.
            if dst.upper() == b"0020":
                return int(src, 16)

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
                        return start_code + (0x0020 - dst_start)
            elif arr_body:
                # Вторая форма: каждому глифу начиная со start_code по порядку соответствует элемент из массива "[<u1> <u2> ...]".
                for offset, item_hex in enumerate(_HEX_TOKEN_RE.findall(arr_body)):
                    if item_hex.upper() == b"0020":
                        return start_code + offset
    return None


def space_glyph(pdf: Pdf, font_obj: Any) -> SpaceGlyph | None:
    """Возвращает глиф пробела составного шрифта.

    Код берётся из таблицы ToUnicode, ширина - из массива `/W` дочернего CID-шрифта.
    Для простых шрифтов и шрифтов без пробела возвращает `None`.
    """
    # Составной шрифт (Type0) кодирует каждый символ двумя байтами, номер глифа выбирает сам Typst.
    # Понять, какой из номеров означает пробел, можно только по таблице ToUnicode, которая сопоставляет номерам символы Юникода.
    font = pdf.resolve(font_obj)
    if not isinstance(font, dict) or font.get("/Subtype") != "/Type0" or "/ToUnicode" not in font:
        return None

    to_unicode = pdf.resolve(font["/ToUnicode"])
    if not isinstance(to_unicode, Stream):
        return None

    cmap = pdf.read_stream(to_unicode)
    code = _find_space_code_in_cmap(cmap)
    if code is None:
        return None

    # Ширины глифов хранятся не в самом составном шрифте, а в единственном дочернем CID-шрифте.
    descendants = pdf.resolve(font.get("/DescendantFonts"))
    if not isinstance(descendants, list) or not descendants:
        return None
    cid_font = pdf.resolve(descendants[0])
    if not isinstance(cid_font, dict):
        return None

    glyph = code.to_bytes(2, "big")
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
                return SpaceGlyph(glyph, float(pdf.resolve(second[code - first])))
            i += 2
        else:
            # Вторая форма: все глифы от first до last включительно имеют одну ширину w.
            if i + 2 >= len(widths):
                break
            if first <= code <= int(second):
                return SpaceGlyph(glyph, float(pdf.resolve(widths[i + 2])))
            i += 3

    # Пробела в /W нет, и действует ширина по умолчанию /DW.
    # Если /DW нет, спецификация PDF (ISO 32000-1:2008, таблица 117) считает её равной 1000.
    dw = pdf.resolve(cid_font.get("/DW"))
    return SpaceGlyph(glyph, 1000.0 if dw is None else float(dw))


def split_spaces(items: list[Any], space: SpaceGlyph) -> tuple[list[Any], bool]:
    """Разбивает элементы оператора `TJ` по глифам пробела.

    Возвращает новый список элементов, где каждый пробел заменён сдвигом на его ширину, и признак того, что замены были.
    Сдвиг отрицательный, потому что в `TJ` положительное число двигает перо назад.
    """
    # Оператор TJ получает массив, в котором строки глифов чередуются с числами.
    # Строка рисуется глиф за глифом, а число сдвигает перо между ними, не рисуя ничего.
    result: list[Any] = []
    changed = False
    for item in items:
        # Числа (кернинг, межбуквенная разрядка и растяжение пробелов при выключке) переносятся как есть.
        if not isinstance(item, bytes):
            result.append(item)
            continue
        # В chunk копятся глифы до очередного пробела, чтобы затем записать их одной строкой.
        chunk = bytearray()
        # Строка составного шрифта - последовательность двухбайтовых номеров глифов, поэтому шаг равен двум.
        for k in range(0, len(item), 2):
            glyph = item[k : k + 2]
            if glyph == space.code:
                # Пробел закрывает накопленную строку и превращается в сдвиг на свою ширину.
                if chunk:
                    result.append(bytes(chunk))
                    chunk.clear()
                result.append(-space.width)
                changed = True
            else:
                chunk += glyph
        # Глифы после последнего пробела тоже нужно сохранить.
        if chunk:
            result.append(bytes(chunk))
    return result, changed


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
                fix_content(pdf, xobj_ref, xobject, form_resources if form_resources is not None else resources, visited)

    # Для каждого шрифта из ресурсов запоминается его глиф пробела, если он есть.
    spaces: dict[str, SpaceGlyph] = {}
    fonts = pdf.resolve(resources.get("/Font"))
    if isinstance(fonts, dict):
        for name, font_ref in fonts.items():
            glyph = space_glyph(pdf, font_ref)
            if glyph:
                spaces[str(name)] = glyph
    # Без составных шрифтов с пробелом переписывать нечего.
    if not spaces:
        return

    stream_data = pdf.read_stream(owner) if isinstance(owner, Stream) else _read_page_content(pdf, owner)
    if stream_data is None:
        return

    # Поток содержимого - последовательность команд в постфиксной записи: сначала операнды, потом имя оператора.
    instructions = parse_content_stream(stream_data)

    # Операторы q и Q сохраняют и восстанавливают графическое состояние: систему координат, цвет, текущий шрифт и прочее.
    # Всё, что изменилось между q и парным ему Q, после Q отменяется, как при save() и restore() в canvas.
    # Стек повторяет эти сохранения, чтобы после Q снова знать, каким шрифтом рисуется текст.
    font_stack: list[str | None] = [None]
    changed = False
    for i, instruction in enumerate(instructions):
        if isinstance(instruction, InlineImage):
            continue
        operands = instruction.operands
        name = instruction.operator
        if name == "q":
            font_stack.append(font_stack[-1])
        # Лишний Q без парного q не должен опустошить стек.
        elif name == "Q" and len(font_stack) > 1:
            font_stack.pop()
        elif name == "Tf" and operands:
            # Tf выбирает текущий шрифт и кегль, и все следующие Tj и TJ рисуют им, пока шрифт не сменят.
            # В "/f0 14 Tf" это шрифт /f0 кеглем 14, а скрипту нужно только имя шрифта.
            font_stack[-1] = str(operands[0])
        elif name in ("TJ", "Tj") and operands and (space := spaces.get(font_stack[-1] or "")):
            # Tj рисует одну строку, TJ - массив строк и сдвигов.
            # Строка Tj приводится к массиву из одного элемента, и результат в обоих случаях записывается через TJ.
            items = list(operands[0]) if name == "TJ" and isinstance(operands[0], list) else [operands[0]]
            split, replaced = split_spaces(items, space)
            if replaced:
                instructions[i] = Instruction([split], Operator("TJ"))
                changed = True

    if not changed:
        return

    data = unparse_content_stream(instructions)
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

    # Множество уже обработанных форм общее для всех страниц.
    visited: set[Ref] = set()
    for page_ref, page, resources in pages:
        fix_content(pdf, page_ref, page, resources, visited, contents_counts)
    pdf.save(target)


if __name__ == "__main__":
    main()
