"""Чтение и запись PDF-файлов на стандартной библиотеке Python.

PDF-файл состоит из набора пронумерованных объектов, таблицы перекрёстных ссылок (xref) со смещениями этих объектов в файле и словаря trailer с указателем на корень документа.
Модуль читает файл с конца по цепочке xref, умеет работать с обычными текстовыми таблицами xref, потоками перекрёстных ссылок (/Type /XRef), гибридными файлами (/XRefStm) и потоками сжатых объектов (/ObjStm).
При сохранении неизменённые объекты копируются в выходной файл побайтово без повторной сериализации.
"""

from __future__ import annotations

import math
import re
import zlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any, NamedTuple


class Name(str):
    """Имя PDF-объекта, начинающееся с косой черты, например `/Type` или `/FlateDecode`.

    В PDF имена играют роль ключей словарей и перечислимых констант.
    Наследование от `str` позволяет сравнивать их с обычными строками, но отличать от операторов.
    """


class Operator(str):
    """Имя оператора в потоке содержимого страницы PDF, например `Tf`, `TJ` или `cm`."""


class Ref(NamedTuple):
    """Косвенная ссылка на объект PDF вида `N G R`.

    Вместо того чтобы вкладывать большой объект (шрифт, картинку или страницу) прямо в словарь, PDF ссылается на него по номеру `num` и поколению `gen`.
    Номер поколения увеличивается, если номер объекта когда-то освобождался и использовался повторно, но в большинстве файлов равен нулю.
    """

    num: int
    """Номер объекта в таблице перекрёстных ссылок."""
    gen: int
    """Номер поколения объекта."""


class InlineImage(NamedTuple):
    """Встроенное изображение внутри потока содержимого между операторами `BI`, `ID` и `EI`.

    В отличие от обычных картинок (отдельных объектов `/Image`), мелкие растры могут лежать прямо среди команд рисования страницы.
    Скрипты такие изображения не трогают, но разбор потока сохраняет их целиком, чтобы не потерять при пересборке.
    """

    params: list[Any]
    """Токены параметров изображения между операторами `BI` и `ID`."""
    data: bytes
    """Сырые байты изображения между операторами `ID` и `EI`."""


class Instruction(NamedTuple):
    """Команда потока содержимого PDF в постфиксной записи: сначала операнды, затем оператор."""

    operands: list[Any]
    """Операнды команды в порядке следования в потоке."""
    operator: Operator
    """Имя оператора команды."""


class Stream:
    """Поток PDF, объединяющий словарь метаданных и байты содержимого.

    Так в PDF хранятся длинные двоичные данные: команды рисования страниц, таблицы шрифтов, картинки и сжатые служебные структуры.
    Словарь `info` описывает длину потока (`/Length`), способ сжатия (`/Filter`) и параметры декодирования (`/DecodeParms`).
    """

    def __init__(self, info: dict[Name, Any], raw: bytes) -> None:
        """Создаёт поток из словаря атрибутов и сырых (возможно сжатых) байтов."""
        self.info = info
        self.raw = raw

    def write(self, data: bytes, *, compress: bool = True, level: int = 9) -> None:
        """Записывает новые распакованные данные в поток, сжимая их алгоритмом Deflate при необходимости."""
        if compress:
            self.raw = zlib.compress(data, level)
            self.info[Name("/Filter")] = Name("/FlateDecode")
        else:
            self.raw = data
            self.info.pop("/Filter", None)
        # Старые параметры декодирования и подсказка распакованного размера /DL после перезаписи уже неверны.
        self.info.pop("/DecodeParms", None)
        self.info.pop("/DL", None)
        self.info[Name("/Length")] = len(self.raw)

    def set_raw(
        self,
        raw: bytes,
        *,
        pdf_filter: Name | list[Any] | None = None,
        decode_parms: dict[Name, Any] | list[Any] | None = None,
    ) -> None:
        """Записывает уже подготовленные (например, сжатые вручную) байты потока вместе с фильтром и параметрами декодирования."""
        self.raw = raw
        if pdf_filter is None:
            self.info.pop("/Filter", None)
        else:
            self.info[Name("/Filter")] = pdf_filter
        if decode_parms is None:
            self.info.pop("/DecodeParms", None)
        else:
            self.info[Name("/DecodeParms")] = decode_parms
        self.info.pop("/DL", None)
        self.info[Name("/Length")] = len(self.raw)


class _XRefEntry(NamedTuple):
    """Запись таблицы перекрёстных ссылок PDF, описывающая, где искать объект с данным номером."""

    kind: str
    """Тип записи: `free` (объект удалён), `normal` (лежит отдельно в файле) или `compressed` (упакован в поток `/ObjStm`)."""
    offset: int
    """Смещение в байтах от начала файла для `normal` или номер объекта-контейнера `/ObjStm` для `compressed`."""
    gen: int
    """Номер поколения для `normal` и `free` или порядковый индекс внутри `/ObjStm` для `compressed`."""


# По стандарту PDF (ISO 32000-1, таблицы 1 и 2) пробельными считаются ровно шесть байтов: NUL, табуляция, LF, FF, CR и пробел.
# Десять символов ()<>[]{}/% служат разделителями и обрывают любой токен даже без пробела.
_WS_BYTES = b"\x00\t\n\x0c\r "
_DELIM_BYTES = b"()<>[]{}/%"
_TOKEN_END_BYTES = _WS_BYTES + _DELIM_BYTES
_DELIM_OR_END = rb"(?=[\x00\t\n\x0c\r ()<>\[\]{}/%]|$)"

# Пробелы и однострочные комментарии, начинающиеся с символа "%".
_WS_RE = re.compile(rb"(?:[\x00\t\n\x0c\r ]|%[^\r\n]*)+")
# Шестнадцатеричная строка вида <001F0020>; пробелы внутри неё по стандарту игнорируются.
_HEX_RE = re.compile(rb"<([0-9A-Fa-f\x00\t\n\x0c\r ]*)>")
# Имя PDF: косая черта и любые непробельные символы до ближайшего разделителя.
_NAME_RE = re.compile(rb"/[^\x00\t\n\x0c\r ()<>\[\]{}/%]*")
# Экранированный байт внутри имени PDF вида "#20".
_NAME_HEX_RE = re.compile(rb"#([0-9A-Fa-f]{2})")
# Косвенная ссылка вида "12 0 R", завершающаяся пробелом, разделителем или концом буфера.
_REF_RE = re.compile(rb"(\d+)(?:[\x00\t\n\x0c\r ]|%[^\r\n]*)+(\d+)(?:[\x00\t\n\x0c\r ]|%[^\r\n]*)+R" + _DELIM_OR_END)
# Целое или вещественное число со знаком; экспоненциальная запись в PDF запрещена.
_NUM_RE = re.compile(rb"[+-]?(?:\d+\.\d*|\.\d+|\d+)" + _DELIM_OR_END)
# Ключевое слово или оператор потока содержимого (true, false, null, TJ, Tf, cm и т. п.).
_KW_RE = re.compile(rb"[^\x00\t\n\x0c\r ()<>\[\]{}/%]+")
# Заголовок в начале файла вида "%PDF-1.7".
_VERSION_RE = re.compile(rb"%PDF-(\d+\.\d+)")
# Запасной поиск конца потока, если значение /Length в стороннем файле оказалось неточным.
_ENDSTREAM_FALLBACK_RE = re.compile(rb"(?:\r\n|\r|\n)?endstream(?:[\x00\t\n\x0c\r ]|%[^\r\n]*)+endobj" + _DELIM_OR_END)
# Конец встроенного изображения в потоке содержимого: пробельный байт, затем EI и разделитель.
_INLINE_EI_RE = re.compile(rb"[\x00\t\n\x0c\r ]EI" + _DELIM_OR_END)

# Число цветовых каналов для сокращённых и полных имён цветовых пространств встроенных изображений.
_INLINE_CS_COMPONENTS: dict[str, int] = {
    "/G": 1,
    "/DeviceGray": 1,
    "/RGB": 3,
    "/DeviceRGB": 3,
    "/CMYK": 4,
    "/DeviceCMYK": 4,
    "/I": 1,
    "/Indexed": 1,
}


def _skip_ws(data: bytes, pos: int) -> int:
    """Пропускает пробельные символы и комментарии PDF начиная с позиции `pos`."""
    match = _WS_RE.match(data, pos)
    return match.end() if match else pos


def _at_keyword(data: bytes, pos: int, keyword: bytes) -> bool:
    """Проверяет, стоит ли в позиции `pos` целое ключевое слово `keyword`, ограниченное пробелом, разделителем или концом буфера."""
    end = pos + len(keyword)
    return data[pos:end] == keyword and (end >= len(data) or data[end] in _TOKEN_END_BYTES)


def _decode_name(raw: bytes) -> Name:
    """Декодирует имя PDF с учётом шестнадцатеричных экранирований `#XX` (ISO 32000-1, п. 7.3.5)."""
    if b"#" not in raw:
        return Name(raw.decode("latin1"))
    decoded = _NAME_HEX_RE.sub(lambda m: bytes([int(m.group(1), 16)]), raw)
    return Name(decoded.decode("latin1"))


def _encode_name(name: Name) -> bytes:
    """Сериализует имя PDF, экранируя пробелы, разделители, `#` и непечатные байты через `#XX`."""
    raw = name.encode("latin1")
    out = bytearray(b"/")
    for byte_val in raw[1:]:
        if byte_val < 0x21 or byte_val > 0x7E or byte_val in _DELIM_BYTES or byte_val == 0x23:
            out += f"#{byte_val:02X}".encode("ascii")
        else:
            out.append(byte_val)
    return bytes(out)


def _read_literal_string(data: bytes, pos: int) -> tuple[bytes, int]:
    """Читает литеральную строку PDF в круглых скобках с учётом экранирования и переносов.

    Ожидает, что открывающая скобка `(` уже прочитана и `pos` указывает на первый байт внутри строки.
    Возвращает декодированные байты строки и позицию сразу после закрывающей скобки `)`.
    """
    out = bytearray()
    # В PDF парные круглые скобки внутри строки разрешены без экранирования, поэтому отслеживается глубина вложенности.
    depth = 1
    total = len(data)
    while pos < total and depth > 0:
        byte_val = data[pos]
        pos += 1
        if byte_val == 0x28:  # "("
            depth += 1
            out.append(byte_val)
        elif byte_val == 0x29:  # ")"
            depth -= 1
            if depth > 0:
                out.append(byte_val)
        elif byte_val == 0x0D:  # "\r"
            # По ISO 32000-1 (п. 7.3.4.2) неэкранированный перевод строки CR или CRLF всегда читается как один LF.
            if pos < total and data[pos] == 0x0A:
                pos += 1
            out.append(0x0A)
        elif byte_val == 0x5C:  # "\"
            if pos >= total:
                raise ValueError("Незавершённое экранирование в литеральной строке PDF")
            esc = data[pos]
            pos += 1
            if esc == ord("n"):
                out.append(0x0A)
            elif esc == ord("r"):
                out.append(0x0D)
            elif esc == ord("t"):
                out.append(0x09)
            elif esc == ord("b"):
                out.append(0x08)
            elif esc == ord("f"):
                out.append(0x0C)
            elif esc in (0x28, 0x29, 0x5C):
                out.append(esc)
            elif esc == 0x0D:
                # Обратный слеш в самом конце строки склеивает перенесённую строку, ничего не добавляя в результат.
                if pos < total and data[pos] == 0x0A:
                    pos += 1
            elif esc == 0x0A:
                pass
            elif 0x30 <= esc <= 0x37:
                # Восьмеричный код байта из 1-3 цифр, например "\040" (пробел) или "\000" (нулевой байт).
                oct_val = esc - 0x30
                for _ in range(2):
                    if pos < total and 0x30 <= data[pos] <= 0x37:
                        oct_val = (oct_val << 3) | (data[pos] - 0x30)
                        pos += 1
                    else:
                        break
                out.append(oct_val & 0xFF)
            else:
                # По стандарту неизвестная экранированная буква читается просто как сама буква без слеша.
                out.append(esc)
        else:
            out.append(byte_val)
    if depth > 0:
        raise ValueError("Незакрытая литеральная строка PDF")
    return bytes(out), pos


def _parse_obj(data: bytes, pos: int, *, allow_ref: bool = True) -> tuple[Any, int]:
    """Разбирает один синтаксический элемент PDF начиная с позиции `pos`.

    Флаг `allow_ref` отключают внутри потоков содержимого и заголовков таблиц: там два числа перед словом не являются ссылкой `N G R`.
    """
    pos = _skip_ws(data, pos)
    total = len(data)
    if pos >= total:
        return None, pos

    # Словарь PDF записывается в двойных угловых скобках: << /Ключ Значение ... >>.
    head = data[pos : pos + 2]
    if head == b"<<":
        pos += 2
        res_dict: dict[Name, Any] = {}
        while True:
            pos = _skip_ws(data, pos)
            if pos >= total:
                raise ValueError("Незакрытый словарь PDF")
            if data[pos : pos + 2] == b">>":
                pos += 2
                break
            key, pos = _parse_obj(data, pos, allow_ref=allow_ref)
            if not isinstance(key, Name):
                raise ValueError(f"Ожидался ключ-имя в словаре PDF, получено: {key!r}")
            val, pos = _parse_obj(data, pos, allow_ref=allow_ref)
            res_dict[key] = val
        return res_dict, pos

    first = data[pos]
    # Массив PDF: [ элемент1 элемент2 ... ].
    if first == 0x5B:  # "["
        pos += 1
        arr: list[Any] = []
        while True:
            pos = _skip_ws(data, pos)
            if pos >= total:
                raise ValueError("Незакрытый массив PDF")
            if data[pos] == 0x5D:  # "]"
                pos += 1
                break
            val, pos = _parse_obj(data, pos, allow_ref=allow_ref)
            arr.append(val)
        return arr, pos

    # Литеральная строка в круглых скобках: (текст).
    if first == 0x28:  # "("
        return _read_literal_string(data, pos + 1)

    # Шестнадцатеричная строка в одиночных угловых скобках: <48656C6C6F>.
    if first == 0x3C:  # "<"
        match = _HEX_RE.match(data, pos)
        if match:
            hex_clean = re.sub(rb"[\x00\t\n\x0c\r ]+", b"", match.group(1))
            # По стандарту PDF нечётное число шестнадцатеричных цифр дополняется нулём справа.
            if len(hex_clean) % 2 == 1:
                hex_clean += b"0"
            return bytes.fromhex(hex_clean.decode("ascii")), match.end()

    # Имя PDF: /Type, /FlateDecode, /f0.
    if first == 0x2F:  # "/"
        match = _NAME_RE.match(data, pos)
        if match:
            return _decode_name(match.group(0)), match.end()

    # Косвенная ссылка проверяется раньше чисел, иначе её номер разберётся как обычное целое.
    if allow_ref:
        match = _REF_RE.match(data, pos)
        if match:
            return Ref(int(match.group(1)), int(match.group(2))), match.end()

    match = _NUM_RE.match(data, pos)
    if match:
        raw = match.group(0)
        return (float(raw) if b"." in raw else int(raw)), match.end()

    match = _KW_RE.match(data, pos)
    if match:
        kw = match.group(0).decode("latin1")
        if kw == "true":
            return True, match.end()
        if kw == "false":
            return False, match.end()
        if kw == "null":
            return None, match.end()
        return Operator(kw), match.end()

    raise ValueError(f"Неожиданный байт PDF 0x{first:02X} на позиции {pos}")


def _format_float(val: float) -> bytes:
    """Форматирует вещественное число для PDF без экспоненциальной записи."""
    if not math.isfinite(val):
        raise ValueError(f"Неконечное вещественное число недопустимо в PDF: {val}")
    if val.is_integer():
        return str(int(val)).encode("ascii")
    text = str(val)
    # Стандарт PDF (ISO 32000-1, п. 7.3.3) запрещает запись вроде "1e-5", поэтому малые числа разворачиваются в десятичную дробь.
    if "e" in text or "E" in text:
        text = f"{val:.10f}".rstrip("0").rstrip(".")
        if text in ("", "-0"):
            text = "0"
    return text.encode("ascii")


def serialize_obj(val: Any) -> bytes:
    """Сериализует объект Python обратно в байты синтаксиса PDF."""
    if val is None:
        return b"null"
    # bool является подклассом int в Python, поэтому проверяется раньше int.
    if isinstance(val, bool):
        return b"true" if val else b"false"
    if isinstance(val, int):
        return str(val).encode("ascii")
    if isinstance(val, float):
        return _format_float(val)
    if isinstance(val, bytes):
        # Все строки записываются в шестнадцатеричном виде <...>: это валидно в любом месте PDF и не требует экранирования.
        return b"<" + val.hex().upper().encode("ascii") + b">"
    if isinstance(val, Ref):
        return f"{val.num} {val.gen} R".encode("ascii")
    if isinstance(val, Name):
        return _encode_name(val)
    if isinstance(val, Operator):
        return val.encode("latin1")
    if isinstance(val, list):
        return b"[" + b" ".join(serialize_obj(item) for item in val) + b"]"
    if isinstance(val, dict):
        if not val:
            return b"<<>>"
        # Пробелы внутри угловых скобок исключают слипание "<HEX>" с ">>" в последовательность ">>>".
        parts = [_encode_name(key) + b" " + serialize_obj(item) for key, item in val.items()]
        return b"<< " + b" ".join(parts) + b" >>"
    if isinstance(val, Stream):
        info = dict(val.info)
        info[Name("/Length")] = len(val.raw)
        return serialize_obj(info) + b"\nstream\n" + val.raw + b"\nendstream"
    if isinstance(val, InlineImage):
        params = b" ".join(serialize_obj(token) for token in val.params)
        return b"BI " + params + b" ID\n" + val.data + b"\nEI"
    raise TypeError(f"Неподдерживаемый тип объекта PDF: {type(val).__name__}")


def _inline_image_expected_length(params: list[Any]) -> int | None:
    """Вычисляет точную длину данных встроенного изображения в байтах, если она известна из его параметров."""
    info: dict[str, Any] = {}
    for idx in range(0, len(params) - 1, 2):
        if isinstance(params[idx], Name):
            info[str(params[idx])] = params[idx + 1]

    # В PDF 2.0 длина встроенного изображения может быть указана явно ключом /L.
    explicit_length = info.get("/L")
    if isinstance(explicit_length, int) and explicit_length >= 0:
        return explicit_length

    # Для сжатых изображений длину до распаковки по размерам вычислить нельзя.
    if info.get("/F") is not None or info.get("/Filter") is not None:
        return None

    width = info.get("/W", info.get("/Width"))
    height = info.get("/H", info.get("/Height"))
    if not isinstance(width, int) or not isinstance(height, int) or width <= 0 or height <= 0:
        return None

    is_mask = info.get("/IM", info.get("/ImageMask")) is True
    if is_mask:
        components = 1
        bits = 1
    else:
        cs = info.get("/CS", info.get("/ColorSpace"))
        if isinstance(cs, list) and cs:
            cs = cs[0]
        if not isinstance(cs, Name) or str(cs) not in _INLINE_CS_COMPONENTS:
            return None
        components = _INLINE_CS_COMPONENTS[str(cs)]
        bpc_val = info.get("/BPC", info.get("/BitsPerComponent"))
        if not isinstance(bpc_val, int) or bpc_val <= 0:
            return None
        bits = bpc_val

    row_bytes = (width * components * bits + 7) // 8
    return row_bytes * height


def _is_ascii_inline_filter(params: list[Any]) -> bool:
    """Проверяет, использует ли встроенное изображение ASCII-фильтр (ASCIIHex или ASCII85)."""
    for idx in range(0, len(params) - 1, 2):
        if params[idx] in ("/F", "/Filter"):
            val = params[idx + 1]
            first = val[0] if isinstance(val, list) and val else val
            return first in ("/AHx", "/ASCIIHexDecode", "/A85", "/ASCII85Decode")
    return False


def _looks_like_content_after_ei(data: bytes, pos: int) -> bool:
    """Проверяет, похож ли фрагмент потока сразу после кандидата `EI` на валидные команды PDF, а не на двоичный мусор."""
    probe = _skip_ws(data, pos)
    if probe >= len(data):
        return True
    # Пробуем разобрать до нескольких следующих токенов: если это реальные команды PDF, все они будут чистым синтаксисом без сырых непечатных байтов.
    try:
        for _ in range(4):
            probe = _skip_ws(data, probe)
            if probe >= len(data):
                return True
            tok, probe = _parse_obj(data, probe, allow_ref=False)
            if isinstance(tok, Operator):
                raw_op = tok.encode("latin1")
                if any(b < 0x21 or b > 0x7E for b in raw_op):
                    return False
    except ValueError:
        return False
    return True


def parse_content_stream(data: bytes) -> list[Instruction | InlineImage]:
    """Разбирает поток содержимого PDF на список команд и встроенных изображений.

    Поток содержимого описывает рисование страницы в постфиксной нотации: операнды накапливаются в списке, пока не встретится оператор, который их потребляет.
    Например, `/f0 14 Tf` превращается в команду с операндами `[/f0, 14]` и оператором `Tf`.
    """
    instructions: list[Instruction | InlineImage] = []
    operands: list[Any] = []
    pos = 0
    total = len(data)
    while pos < total:
        pos = _skip_ws(data, pos)
        if pos >= total:
            break
        tok, pos = _parse_obj(data, pos, allow_ref=False)
        if isinstance(tok, Operator):
            if tok == "BI":
                # Встроенное изображение (ISO 32000-1, п. 8.9.7): между BI и ID идут пары параметров без скобок << >>, а после ID лежат сырые байты до EI.
                params: list[Any] = []
                while pos < total:
                    pos = _skip_ws(data, pos)
                    if pos >= total:
                        break
                    item, pos = _parse_obj(data, pos, allow_ref=False)
                    if isinstance(item, Operator) and item == "ID":
                        break
                    params.append(item)
                # По ISO 32000-1 (п. 8.9.7) для двоичных данных после ID идёт ровно один пробельный байт.
                # Для ASCII-фильтров допускаются любые пробелы.
                if _is_ascii_inline_filter(params):
                    pos = _skip_ws(data, pos)
                elif pos < total and data[pos] in _WS_BYTES:
                    pos += 1

                img_data: bytes | None = None
                expected_len = _inline_image_expected_length(params)
                if expected_len is not None and pos + expected_len <= total:
                    after_data = _skip_ws(data, pos + expected_len)
                    if _at_keyword(data, after_data, b"EI"):
                        img_data = data[pos : pos + expected_len]
                        pos = after_data + 2

                if img_data is None:
                    # Если длину вычислить нельзя (например, сжатое изображение без /L), ищем EI, после которого идёт корректный поток команд.
                    search_pos = pos
                    fallback_match: re.Match[bytes] | None = None
                    while True:
                        end_match = _INLINE_EI_RE.search(data, search_pos)
                        if end_match is None:
                            break
                        if fallback_match is None:
                            fallback_match = end_match
                        if _looks_like_content_after_ei(data, end_match.end()):
                            img_data = data[pos : end_match.start()]
                            pos = end_match.end()
                            break
                        search_pos = end_match.start() + 1

                    if img_data is None:
                        if fallback_match is None:
                            raise ValueError("Не найден маркер EI для встроенного изображения")
                        img_data = data[pos : fallback_match.start()]
                        pos = fallback_match.end()

                instructions.append(InlineImage(params, img_data))
                operands = []
            else:
                instructions.append(Instruction(operands, tok))
                operands = []
        else:
            operands.append(tok)
    return instructions


def unparse_content_stream(instructions: list[Instruction | InlineImage]) -> bytes:
    """Собирает список команд обратно в байтовый поток содержимого PDF."""
    lines: list[bytes] = []
    for item in instructions:
        if isinstance(item, InlineImage):
            lines.append(serialize_obj(item))
        else:
            tokens = [serialize_obj(op) for op in item.operands]
            tokens.append(item.operator.encode("latin1"))
            lines.append(b" ".join(tokens))
    return b"\n".join(lines)


def png_unpredict(data: bytes, columns: int, colors: int = 1, bits_per_component: int = 8) -> bytes:
    """Восстанавливает исходные байты после PNG-предиктора PDF (`Predictor` 10-15).

    Параметры соответствуют словарю `/DecodeParms`: `columns` - ширина строки в пикселях (или записях), `colors` - число цветовых каналов на пиксель, `bits_per_component` - разрядность одного канала в битах.
    PNG-предиктор улучшает сжатие Deflate: вместо самих байтов строки он хранит разность каждого байта с предсказанием по соседним байтам.
    В PDF такой предиктор применяется и к растровым картинкам, и к сжатым таблицам перекрёстных ссылок (/Type /XRef).
    Каждая закодированная строка начинается с одного служебного байта - номера фильтра (0-4), за которым идут `row_bytes` байтов разностей.
    """
    if columns <= 0 or colors <= 0 or bits_per_component <= 0:
        raise ValueError("Параметры PNG-предиктора должны быть положительными")
    # Длина одной распакованной строки в байтах с округлением вверх до целого байта.
    row_bytes = (columns * colors * bits_per_component + 7) // 8
    # Расстояние в байтах до одноимённого канала соседнего пикселя слева (для RGB 8 бит это 3 байта, для таблицы XRef это 1 байт).
    bpp = max(1, (colors * bits_per_component + 7) // 8)
    # В закодированном буфере перед каждой строкой стоит дополнительный байт с номером фильтра.
    stride = row_bytes + 1
    if stride <= 1 or len(data) % stride != 0:
        raise ValueError("Размер данных не кратен длине строки PNG-предиктора")

    out = bytearray()
    # Для самой первой строки верхнего соседа нет, и спецификация PNG считает предыдущую строку заполненной нулями.
    prev_row = bytes(row_bytes)
    for pos in range(0, len(data), stride):
        filter_kind = data[pos]
        encoded_row = data[pos + 1 : pos + stride]
        if filter_kind == 0:
            # Фильтр 0 (None): байты записаны как есть, без предсказания.
            cur_row = bytearray(encoded_row)
        elif filter_kind == 1:
            # Фильтр 1 (Sub): хранилась разность с левым соседом, поэтому к каждому байту прибавляем уже восстановленный байт на bpp левее.
            cur_row = bytearray(encoded_row)
            for i in range(bpp, row_bytes):
                cur_row[i] = (cur_row[i] + cur_row[i - bpp]) & 0xFF
        elif filter_kind == 2:
            # Фильтр 2 (Up): хранилась разность с верхним соседом из предыдущей строки.
            cur_row = bytearray((encoded_row[i] + prev_row[i]) & 0xFF for i in range(row_bytes))
        elif filter_kind == 3:
            # Фильтр 3 (Average): хранилась разность со средним арифметическим левого и верхнего соседей (округлённым вниз).
            cur_row = bytearray(encoded_row)
            # У первого пикселя строки левого соседа нет (он считается нулём), поэтому берётся половина верхнего соседа.
            for i in range(bpp):
                cur_row[i] = (cur_row[i] + (prev_row[i] >> 1)) & 0xFF
            for i in range(bpp, row_bytes):
                cur_row[i] = (cur_row[i] + ((cur_row[i - bpp] + prev_row[i]) >> 1)) & 0xFF
        elif filter_kind == 4:
            # Фильтр 4 (Paeth, RFC 2083, п. 6.6): предсказание выбирается из трёх соседей - слева, сверху и по диагонали сверху-слева.
            # Вычисляется линейная оценка left + up - up_left, и берётся тот из трёх соседей, который ближе всего к этой оценке.
            cur_row = bytearray(encoded_row)
            for i in range(row_bytes):
                left = cur_row[i - bpp] if i >= bpp else 0
                up = prev_row[i]
                up_left = prev_row[i - bpp] if i >= bpp else 0
                estimate = left + up - up_left
                dist_left = abs(estimate - left)
                dist_up = abs(estimate - up)
                dist_up_left = abs(estimate - up_left)
                if dist_left <= dist_up and dist_left <= dist_up_left:
                    predicted = left
                elif dist_up <= dist_up_left:
                    predicted = up
                else:
                    predicted = up_left
                cur_row[i] = (cur_row[i] + predicted) & 0xFF
        else:
            raise ValueError(f"Неизвестный фильтр строки PNG: {filter_kind}")
        out += cur_row
        prev_row = cur_row
    return bytes(out)


class Pdf:
    """Документ PDF с ленивым чтением объектов и побайтовым сохранением неизменённых объектов.

    При открытии разбирается только оглавление объектов (таблицы xref и trailer).
    Сами объекты читаются по требованию при обращении через `get_object` или `resolve`.
    """

    def __init__(self, raw_data: bytes) -> None:
        """Разбирает заголовок и таблицы перекрёстных ссылок PDF из байтов файла."""
        self._raw = raw_data
        header_match = _VERSION_RE.search(raw_data[:1024])
        self.version: bytes = header_match.group(1) if header_match else b"1.7"
        self.trailer: dict[Name, Any] = {}
        # Соответствие номера объекта его расположению в файле из всех секций xref.
        self._xref: dict[int, _XRefEntry] = {}
        # Кеш уже разобранных объектов Python.
        self._parsed: dict[int, Any] = {}
        # Границы "(начало, конец)" неизменённых объектов в исходном буфере _raw для побайтового копирования.
        self._spans: dict[int, tuple[int, int]] = {}
        # Распакованные фрагменты объектов из сжатых контейнеров /ObjStm: по номеру контейнера хранится словарь сырых байтов объектов.
        self._objstm_raw: dict[int, dict[int, bytes]] = {}
        # Множество объектов, которые читаются прямо сейчас, для защиты от циклических косвенных ссылок (например, в /Length).
        self._loading: set[int] = set()
        # Номера объектов, изменённых или добавленных скриптом; при сохранении сериализуются только они.
        self._modified: set[int] = set()
        # Служебные объекты (/XRef и /ObjStm), которые не переносятся в выходной файл, так как таблица xref строится заново.
        self._skip_on_save: set[int] = set()
        self._load_xrefs()
        if self.resolve(self.trailer.get("/Encrypt")) is not None:
            raise ValueError("Зашифрованные PDF-файлы не поддерживаются")
        self._next_obj_num = max(self._xref.keys(), default=0) + 1

    @classmethod
    def open(cls, path: str | Path) -> Pdf:
        """Читает PDF-файл с диска."""
        return cls(Path(path).read_bytes())

    def _load_xrefs(self) -> None:
        """Читает цепочку таблиц и потоков перекрёстных ссылок начиная с маркера `startxref` в конце файла."""
        # Чтение PDF всегда начинается с конца: перед %%EOF записано "startxref <смещение>", указывающее на последнюю таблицу xref.
        startxref_pos = self._raw.rfind(b"startxref")
        if startxref_pos == -1:
            raise ValueError("В PDF не найден маркер startxref")
        offset_obj, _ = _parse_obj(self._raw, startxref_pos + 9, allow_ref=False)
        if not isinstance(offset_obj, int):
            raise ValueError("Некорректное смещение startxref")

        # PDF допускает инкрементальные правки, дописанные в конец файла, каждая со своей таблицей xref и ссылкой /Prev на предыдущую.
        # Мы идём от самой новой секции к старым, поэтому более свежая запись для объекта и свежие ключи trailer всегда побеждают.
        visited: set[int] = set()
        xref_offset: int | None = offset_obj
        while xref_offset is not None and xref_offset not in visited:
            if not (0 <= xref_offset < len(self._raw)):
                raise ValueError(f"Смещение таблицы xref выходит за границы файла: {xref_offset}")
            visited.add(xref_offset)
            pos = _skip_ws(self._raw, xref_offset)
            if _at_keyword(self._raw, pos, b"xref"):
                # Классическая текстовая таблица xref (PDF 1.0-1.7, такую пишет Typst).
                section_entries, section_trailer = self._read_xref_table(pos + 4)
                # В гибридных файлах (ISO 32000-1, п. 7.5.8.4) классическая таблица помечает сжатые объекты как свободные,
                # а их реальные записи типа 2 лежат в дополнительном потоке /XRefStm.
                xref_stm_offset = section_trailer.get("/XRefStm")
                if isinstance(xref_stm_offset, int):
                    if not (0 <= xref_stm_offset < len(self._raw)):
                        raise ValueError(f"Смещение потока /XRefStm выходит за границы файла: {xref_stm_offset}")
                    stm_entries, _ = self._read_xref_stream(xref_stm_offset)
                    for obj_num, entry in stm_entries.items():
                        if obj_num not in section_entries or section_entries[obj_num].kind == "free":
                            section_entries[obj_num] = entry
            else:
                # Двоичный поток перекрёстных ссылок /Type /XRef (PDF 1.5+, такой пишут qpdf и современные редакторы).
                section_entries, section_trailer = self._read_xref_stream(pos)

            for obj_num, entry in section_entries.items():
                self._xref.setdefault(obj_num, entry)
            for key, val in section_trailer.items():
                self.trailer.setdefault(key, val)

            prev = section_trailer.get("/Prev")
            xref_offset = prev if isinstance(prev, int) else None

    def _read_xref_table(self, pos: int) -> tuple[dict[int, _XRefEntry], dict[Name, Any]]:
        """Разбирает классическую текстовую таблицу xref и следующий за ней словарь trailer.

        Таблица состоит из секций вида "первый_номер количество", за которыми идут строки "смещение поколение n|f", где "n" означает живой объект, а "f" - свободный слот.
        """
        data = self._raw
        total = len(data)
        entries: dict[int, _XRefEntry] = {}
        while pos < total:
            pos = _skip_ws(data, pos)
            if _at_keyword(data, pos, b"trailer"):
                trailer_dict, _ = _parse_obj(data, pos + 7, allow_ref=True)
                if not isinstance(trailer_dict, dict):
                    raise ValueError("Словарь trailer повреждён")
                return entries, trailer_dict
            first_num, pos = _parse_obj(data, pos, allow_ref=False)
            count, pos = _parse_obj(data, pos, allow_ref=False)
            if not isinstance(first_num, int) or not isinstance(count, int) or first_num < 0 or count < 0:
                raise ValueError("Повреждён заголовок секции xref")
            for i in range(count):
                off, pos = _parse_obj(data, pos, allow_ref=False)
                gen, pos = _parse_obj(data, pos, allow_ref=False)
                flag, pos = _parse_obj(data, pos, allow_ref=False)
                if not isinstance(off, int) or not isinstance(gen, int) or flag not in ("n", "f"):
                    raise ValueError("Повреждена строка таблицы xref")
                obj_num = first_num + i
                if obj_num not in entries:
                    if flag == "n":
                        entries[obj_num] = _XRefEntry("normal", off, gen)
                    else:
                        entries[obj_num] = _XRefEntry("free", 0, gen)
        raise ValueError("Не найден словарь trailer после таблицы xref")

    def _read_xref_stream(self, pos: int) -> tuple[dict[int, _XRefEntry], dict[Name, Any]]:
        """Разбирает двоичный поток перекрёстных ссылок `/Type /XRef` (ISO 32000-1, п. 7.5.8).

        Такой поток заменяет сразу и таблицу xref, и словарь trailer: метаданные (/Root, /Info, /ID) лежат в его словаре, а записи таблицы упакованы в двоичные строки фиксированной ширины.
        """
        obj_num, _, obj, _ = self._read_indirect_at(pos)
        if not isinstance(obj, Stream) or obj.info.get("/Type") != "/XRef":
            raise ValueError("Ожидался поток перекрёстных ссылок /Type /XRef")
        self._skip_on_save.add(obj_num)

        stream_info = obj.info
        raw_bytes = self.read_stream(obj)
        # Массив /W задаёт размеры в байтах для трёх полей каждой записи: тип записи, второе поле и третье поле.
        w = stream_info.get("/W")
        if not isinstance(w, list) or len(w) != 3 or not all(isinstance(item, int) for item in w):
            raise ValueError("Отсутствует или повреждён массив /W в потоке XRef")
        type_width, field2_width, field3_width = w[0], w[1], w[2]
        row_len = type_width + field2_width + field3_width
        if min(type_width, field2_width, field3_width) < 0 or row_len == 0:
            raise ValueError("Некорректные ширины полей /W в потоке XRef")

        size = int(stream_info.get("/Size", 0))
        # /Index перечисляет пары [начальный_номер, количество]; если его нет, охвачены номера от 0 до /Size.
        index = stream_info.get("/Index")
        ranges = [int(x) for x in index] if isinstance(index, list) else [0, size]
        if len(ranges) % 2 != 0:
            raise ValueError("Нечётное число элементов в массиве /Index потока XRef")
        total_entries = sum(ranges[i + 1] for i in range(0, len(ranges), 2))
        if any(r < 0 for r in ranges) or total_entries * row_len > len(raw_bytes):
            raise ValueError("Поток XRef короче, чем требуется по /Index и /W")

        entries: dict[int, _XRefEntry] = {}
        cursor = 0
        for range_idx in range(0, len(ranges), 2):
            first_num = ranges[range_idx]
            count = ranges[range_idx + 1]
            for i in range(count):
                # Если ширина поля типа равна 0, по стандарту PDF тип записи считается равным 1 (обычный несжатый объект).
                entry_type = int.from_bytes(raw_bytes[cursor : cursor + type_width], "big") if type_width else 1
                field2 = (
                    int.from_bytes(raw_bytes[cursor + type_width : cursor + type_width + field2_width], "big")
                    if field2_width
                    else 0
                )
                field3 = (
                    int.from_bytes(raw_bytes[cursor + type_width + field2_width : cursor + row_len], "big")
                    if field3_width
                    else 0
                )
                cursor += row_len
                cur_num = first_num + i
                if cur_num not in entries:
                    if entry_type == 0:
                        # Тип 0: свободный слот, field3 - номер поколения.
                        entries[cur_num] = _XRefEntry("free", 0, field3)
                    elif entry_type == 1:
                        # Тип 1: обычный объект в файле, field2 - смещение в байтах, field3 - номер поколения.
                        entries[cur_num] = _XRefEntry("normal", field2, field3)
                    elif entry_type == 2:
                        # Тип 2: объект внутри сжатого контейнера /ObjStm, field2 - номер контейнера, field3 - индекс в нём.
                        entries[cur_num] = _XRefEntry("compressed", field2, field3)
                    else:
                        # По ISO 32000-1 (п. 7.5.8.3) неизвестный тип записи трактуется как ссылка на null (свободный объект).
                        entries[cur_num] = _XRefEntry("free", 0, 0)
        return entries, stream_info

    def _read_indirect_at(self, offset: int) -> tuple[int, int, Any, int]:
        """Читает косвенный объект вида `N G obj ... endobj` по смещению в файле.

        Возвращает кортеж `(номер, поколение, значение, позиция_после_endobj)`.
        """
        data = self._raw
        pos = _skip_ws(data, offset)
        obj_num, pos = _parse_obj(data, pos, allow_ref=False)
        gen, pos = _parse_obj(data, pos, allow_ref=False)
        kw, pos = _parse_obj(data, pos, allow_ref=False)
        if not isinstance(obj_num, int) or not isinstance(gen, int) or kw != "obj":
            raise ValueError(f"Некорректный заголовок объекта на смещении {offset}")

        pos = _skip_ws(data, pos)
        # Пустой косвенный объект "N G obj endobj" по стандарту PDF эквивалентен значению null.
        if _at_keyword(data, pos, b"endobj"):
            return obj_num, gen, None, pos + 6

        val, cur = _parse_obj(data, pos, allow_ref=True)
        cur = _skip_ws(data, cur)
        # Если сразу после словаря идёт ключевое слово stream, это объект-поток с двоичным содержимым.
        if data[cur : cur + 6] == b"stream" and isinstance(val, dict):
            cur += 6
            # После слова stream обязан стоять перевод строки (CRLF или LF), и только за ним начинаются байты потока.
            if data[cur : cur + 2] == b"\r\n":
                cur += 2
            elif data[cur : cur + 1] in (b"\n", b"\r"):
                cur += 1

            # Длина потока /Length может быть как числом, так и ссылкой на отдельный числовой объект (если генератор писал файл за один проход).
            length_obj = val.get("/Length")
            if isinstance(length_obj, Ref):
                length_obj = self.get_object(length_obj.num)

            raw: bytes | None = None
            end_pos = -1
            # В первую очередь перепрыгиваем ровно на /Length байтов, чтобы не споткнуться о случайное "endstream" внутри двоичных данных.
            if isinstance(length_obj, int) and length_obj >= 0 and cur + length_obj <= len(data):
                after = _skip_ws(data, cur + length_obj)
                if _at_keyword(data, after, b"endstream"):
                    after_end = _skip_ws(data, after + 9)
                    if _at_keyword(data, after_end, b"endobj"):
                        raw = data[cur : cur + length_obj]
                        end_pos = after_end + 6

            if raw is None:
                # Запасной поиск границы потока на случай неточного /Length в стороннем PDF.
                match = _ENDSTREAM_FALLBACK_RE.search(data, cur)
                if match is None:
                    raise ValueError(f"Не найден endstream/endobj для объекта {obj_num}")
                raw = data[cur : match.start()]
                end_pos = match.end()

            return obj_num, gen, Stream(val, raw), end_pos

        if not _at_keyword(data, cur, b"endobj"):
            raise ValueError(f"Не найден endobj для объекта {obj_num}")
        return obj_num, gen, val, cur + 6

    def _load_objstm(self, objstm_num: int) -> dict[int, bytes]:
        """Распаковывает поток объектов `/ObjStm` и возвращает словарь сырых фрагментов для каждого объекта внутри.

        В PDF 1.5+ мелкие словари и массивы могут упаковываться вместе в один сжатый поток `/ObjStm`.
        В начале распакованного потока идут `/N` пар чисел "(номер_объекта, смещение)", а с байта `/First` лежат тексты самих объектов подряд.
        """
        if objstm_num in self._objstm_raw:
            return self._objstm_raw[objstm_num]

        stm = self.get_object(objstm_num)
        if not isinstance(stm, Stream) or stm.info.get("/Type") != "/ObjStm":
            raise ValueError(f"Объект {objstm_num} не является потоком объектов /ObjStm")
        self._skip_on_save.add(objstm_num)

        data = self.read_stream(stm)
        count = int(self.resolve(stm.info["/N"]))
        first = int(self.resolve(stm.info["/First"]))
        header_pos = 0
        pairs: list[tuple[int, int]] = []
        for _ in range(count):
            obj_num, header_pos = _parse_obj(data, header_pos, allow_ref=False)
            rel_offset, header_pos = _parse_obj(data, header_pos, allow_ref=False)
            pairs.append((int(obj_num), int(rel_offset)))

        # Сортируем пары по смещению, чтобы для каждого объекта знать точную границу до начала следующего.
        ordered = sorted(pairs, key=lambda pair: pair[1])
        slices: dict[int, bytes] = {}
        for idx, (obj_num, rel_offset) in enumerate(ordered):
            start = first + rel_offset
            end = first + ordered[idx + 1][1] if idx + 1 < len(ordered) else len(data)
            slices[obj_num] = data[start:end].strip(_WS_BYTES)

        self._objstm_raw[objstm_num] = slices
        return slices

    def get_object(self, num: int) -> Any:
        """Возвращает объект PDF по номеру или `None`, если объект отсутствует или помечен свободным."""
        if num in self._parsed:
            return self._parsed[num]
        entry = self._xref.get(num)
        if entry is None or entry.kind == "free":
            return None
        if num in self._loading:
            raise ValueError(f"Циклическая зависимость при чтении объекта {num}")
        self._loading.add(num)
        try:
            if entry.kind == "normal":
                if not (0 <= entry.offset < len(self._raw)):
                    raise ValueError(f"Смещение объекта {num} выходит за границы файла: {entry.offset}")
                start = _skip_ws(self._raw, entry.offset)
                read_num, read_gen, obj, end_pos = self._read_indirect_at(start)
                if read_num != num or read_gen != entry.gen:
                    raise ValueError(
                        f"Несоответствие заголовка объекта в xref: ожидался {num} {entry.gen}, найден {read_num} {read_gen}"
                    )
                self._spans[num] = (start, end_pos)
                self._parsed[num] = obj
                if isinstance(obj, Stream) and obj.info.get("/Type") in ("/ObjStm", "/XRef"):
                    self._skip_on_save.add(num)
                return obj
            if entry.kind == "compressed":
                slices = self._load_objstm(entry.offset)
                raw_slice = slices.get(num)
                if raw_slice is None:
                    return None
                obj, _ = _parse_obj(raw_slice, 0, allow_ref=True)
                self._parsed[num] = obj
                return obj
            return None
        finally:
            self._loading.discard(num)

    def resolve(self, val: Any) -> Any:
        """Разыменовывает косвенную ссылку `Ref` до конечного объекта, защищаясь от циклов."""
        seen: set[int] = set()
        while isinstance(val, Ref):
            if val.num in seen:
                raise ValueError(f"Циклическая ссылка на объект {val.num}")
            seen.add(val.num)
            val = self.get_object(val.num)
        return val

    def read_stream(self, stream: Stream) -> bytes:
        """Возвращает распакованные байты потока с учётом `/Filter` и `/DecodeParms`."""
        pdf_filter = self.resolve(stream.info.get("/Filter"))
        parms = self.resolve(stream.info.get("/DecodeParms"))
        if pdf_filter is None or pdf_filter == []:
            return stream.raw

        # В PDF фильтр может быть задан как одним именем (/FlateDecode), так и списком из одного имени ([/FlateDecode]).
        if isinstance(pdf_filter, list):
            if len(pdf_filter) != 1:
                raise NotImplementedError(f"Цепочка фильтров PDF не поддерживается: {pdf_filter}")
            pdf_filter = self.resolve(pdf_filter[0])
            if isinstance(parms, list):
                parms = self.resolve(parms[0]) if parms else None

        if pdf_filter != "/FlateDecode":
            raise NotImplementedError(f"Неподдерживаемый фильтр PDF: {pdf_filter}")

        data = zlib.decompress(stream.raw)
        if not isinstance(parms, dict):
            return data

        # Predictor 1 означает отсутствие предсказания, значения 10-15 соответствуют строчным фильтрам PNG.
        predictor_obj = self.resolve(parms.get("/Predictor"))
        predictor = 1 if predictor_obj is None else int(predictor_obj)
        if predictor == 1:
            return data
        if 10 <= predictor <= 15:
            columns = int(self.resolve(parms.get("/Columns")) or 1)
            colors = int(self.resolve(parms.get("/Colors")) or 1)
            bits_per_component = int(self.resolve(parms.get("/BitsPerComponent")) or 8)
            return png_unpredict(data, columns, colors, bits_per_component)
        raise NotImplementedError(f"Неподдерживаемый предиктор PDF: {predictor}")

    def mark_modified(self, num: int) -> None:
        """Помечает существующий объект как изменённый, чтобы при сохранении записать его новую версию."""
        self._modified.add(num)

    def add_object(self, obj: Any) -> Ref:
        """Добавляет новый косвенный объект в документ и возвращает ссылку `Ref` на него."""
        num = self._next_obj_num
        self._next_obj_num += 1
        self._xref[num] = _XRefEntry("normal", -1, 0)
        self._parsed[num] = obj
        self._modified.add(num)
        return Ref(num, 0)

    def iter_objects(self) -> Iterator[tuple[Ref, Any]]:
        """Перебирает все живые пользовательские объекты документа в порядке номеров."""
        for num in sorted(self._xref.keys()):
            entry = self._xref[num]
            if num == 0 or entry.kind == "free" or num in self._skip_on_save:
                continue
            obj = self.get_object(num)
            # После чтения могло выясниться, что объект - служебный поток /ObjStm или /XRef.
            if num in self._skip_on_save:
                continue
            gen = entry.gen if entry.kind == "normal" else 0
            yield Ref(num, gen), obj

    def iter_pages(self) -> Iterator[tuple[Ref, dict[Name, Any], Any]]:
        """Обходит дерево страниц документа в порядке чтения и возвращает `(ref, page_dict, resources)`.

        В PDF корень `/Root` (Catalog) ссылается на узел `/Pages`, который через `/Kids` ведёт к страницам `/Page`.
        """
        root = self.resolve(self.trailer.get("/Root"))
        if not isinstance(root, dict):
            return
        pages_ref = root.get("/Pages")
        if not isinstance(pages_ref, Ref):
            return
        yield from self._walk_pages(pages_ref, None, set())

    def _walk_pages(
        self,
        node_ref: Ref,
        inherited_resources: Any,
        seen: set[int],
    ) -> Iterator[tuple[Ref, dict[Name, Any], Any]]:
        """Рекурсивно обходит узлы `/Pages` и листья `/Page` с наследованием словаря `/Resources`.

        По стандарту PDF ресурсы (шрифты, картинки, формы) могут быть заданы не на самой странице, а на родительском узле `/Pages`, и дочерние страницы их наследуют.
        """
        if node_ref.num in seen:
            return
        seen.add(node_ref.num)
        node = self.resolve(node_ref)
        if not isinstance(node, dict):
            return
        resources = node.get("/Resources")
        effective_resources = resources if resources is not None else inherited_resources
        node_type = node.get("/Type")
        if node_type == "/Pages":
            kids = self.resolve(node.get("/Kids"))
            if isinstance(kids, list):
                for kid in kids:
                    if isinstance(kid, Ref):
                        yield from self._walk_pages(kid, effective_resources, seen)
        elif node_type == "/Page":
            yield node_ref, node, effective_resources

    def to_bytes(self) -> bytes:
        """Собирает итоговый PDF в байты с новой классической таблицей xref и словарём trailer."""
        # Вторая строка с четырьмя байтами >= 128 - стандартная метка для программ передачи файлов, что PDF является двоичным файлом.
        out = bytearray(b"%PDF-" + self.version + b"\n%\xe2\xe3\xcf\xd3\n")
        offsets: dict[int, tuple[int, int]] = {}

        for num in sorted(self._xref.keys()):
            entry = self._xref[num]
            if num == 0 or entry.kind == "free" or num in self._skip_on_save:
                continue

            if num in self._modified:
                # Изменённые и новые объекты сериализуются заново.
                gen = entry.gen if entry.kind == "normal" else 0
                offsets[num] = (len(out), gen)
                out += f"{num} {gen} obj\n".encode("ascii")
                out += serialize_obj(self._parsed[num])
                out += b"\nendobj\n"
            elif entry.kind == "normal":
                # Неизменённые обычные объекты копируются прямо из исходных байтов файла.
                if num not in self._spans:
                    self.get_object(num)
                if num in self._skip_on_save:
                    continue
                start, end = self._spans[num]
                offsets[num] = (len(out), entry.gen)
                out += self._raw[start:end]
                out += b"\n"
            elif entry.kind == "compressed":
                # Объекты, которые раньше жили внутри сжатого /ObjStm, распаковываются в обычные верхнеуровневые объекты.
                slices = self._load_objstm(entry.offset)
                raw_slice = slices.get(num)
                if raw_slice is None:
                    continue
                offsets[num] = (len(out), 0)
                out += f"{num} 0 obj\n".encode("ascii")
                out += raw_slice
                out += b"\nendobj\n"

        # Строим таблицу xref.
        # По ISO 32000-1 (п. 7.5.4) каждая запись занимает ровно 20 байтов.
        # Свободные номера объектов образуют связный список, начинающийся с нулевой записи (0000000000 65535 f).
        xref_offset = len(out)
        max_obj = max(offsets.keys(), default=0)
        size = max_obj + 1

        free_nums = [i for i in range(1, size) if i not in offsets]
        first_free = free_nums[0] if free_nums else 0
        next_free = dict(zip(free_nums, [*free_nums[1:], 0]))

        out += f"xref\n0 {size}\n{first_free:010d} 65535 f \n".encode("ascii")
        for i in range(1, size):
            if i in offsets:
                off, gen = offsets[i]
                out += f"{off:010d} {gen:05d} n \n".encode("ascii")
            else:
                out += f"{next_free[i]:010d} 65535 f \n".encode("ascii")

        # В trailer переносим только актуальный размер таблицы и ссылки на корень (/Root), метаданные (/Info) и идентификатор (/ID).
        clean_trailer: dict[Name, Any] = {Name("/Size"): size}
        for key in ("/Root", "/Info", "/ID"):
            if key in self.trailer:
                clean_trailer[Name(key)] = self.trailer[key]

        out += b"trailer\n" + serialize_obj(clean_trailer)
        out += f"\nstartxref\n{xref_offset}\n%%EOF\n".encode("ascii")
        return bytes(out)

    def save(self, path: str | Path) -> None:
        """Сохраняет PDF-документ в файл."""
        Path(path).write_bytes(self.to_bytes())
