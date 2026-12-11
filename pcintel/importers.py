"""Bounded file adapters. Parsing is delegated to csv, vobject, openpyxl and ijson."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import posixpath
import re
import unicodedata
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import PurePosixPath
from typing import Any

import openpyxl


class _ImportFailure(ValueError):
    """Already localized, actionable import failure."""


@dataclass
class ParsedRecord:
    source_key: str
    name: str
    phones: list[str] = field(default_factory=list)
    emails: list[str] = field(default_factory=list)
    telegram_ids: list[str] = field(default_factory=list)
    usernames: list[str] = field(default_factory=list)
    facts: dict[str, list[str]] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)
    category: str = "DIRECT"
    interaction: dict[str, Any] | None = None
    phone_international_digits: bool = False
    raw_only: bool = False
    fact_metadata: dict[str, dict[str, Any]] = field(default_factory=dict)


class ParsedRecords(list[ParsedRecord]):
    """Backward-compatible records plus bounded, source-free import diagnostics."""

    def __init__(self, records=(), *, warnings=None, total_count=None, failed_count=0):
        super().__init__(records)
        self.warnings = list(warnings or [])
        self.total_count = len(self) if total_count is None else total_count
        self.failed_count = failed_count


def _json_value(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _stable_key(kind: str, raw: dict[str, Any]) -> str:
    stable = json.dumps(_json_value(raw), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return f"{kind}:{hashlib.sha256(stable.encode('utf-8')).hexdigest()}"


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _append(facts: dict[str, list[str]], key: str, value: Any) -> None:
    text = _text(value)
    if text and text not in facts.setdefault(key, []):
        facts[key].append(text)


def _decode(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            return data.decode("cp1251")
        except UnicodeDecodeError as exc:
            raise _ImportFailure(
                "Не удалось прочитать кодировку файла. Сохраните его в UTF-8 или Windows-1251."
            ) from exc


def _header(value: Any) -> str:
    value = unicodedata.normalize("NFKC", _text(value)).casefold().replace("ё", "е")
    return re.sub(r"[^a-z0-9а-я]+", " ", value).strip()


def _column_kind(value: Any) -> str:
    text = _header(value)
    if text in {
        "фио",
        "ф и о",
        "имя контакта",
        "полное имя",
        "fio",
        "f i o",
        "name",
        "full name",
        "display name",
        "formatted name",
        "imya kontakta",
    }:
        return "name"
    if text in {"first name", "firstname", "given name", "imya", "имя"}:
        return "first_name"
    if text in {"last name", "lastname", "family name", "surname", "familiya", "фамилия"}:
        return "last_name"
    if text in {"middle name", "additional name", "otchestvo", "отчество"}:
        return "middle_name"
    if text in {
        "telegram id",
        "telegram user id",
        "telegram userid",
        "tg id",
        "телеграм id",
        "telegram идентификатор",
    }:
        return "telegram_id"
    if text in {
        "telegram",
        "telegram username",
        "username",
        "tg",
        "telegramm",
        "telegram login",
        "телеграм",
        "телеграмм",
    }:
        return "username"
    if text in {"id", "uid", "contact id", "record id"}:
        return "id"
    if (
        any(token in text for token in ("phone", "telefon", "mobile", "mobil", "tel ", "телефон", "мобиль"))
        or text == "tel"
    ):
        return "phone"
    if any(token in text for token in ("e mail", "email", "pochta", "почта")):
        return "email"
    if any(
        token in text
        for token in (
            "company",
            "organization",
            "organisation",
            "kompaniya",
            "organizatsiya",
            "компани",
            "организац",
        )
    ):
        if "title" in text or "dolzhnost" in text or "должност" in text:
            return "role"
        return "organization"
    if text in {"org", "rabota", "mesto raboty", "работа", "место работы"}:
        return "organization"
    if any(
        token in text
        for token in ("role", "title", "position", "dolzhnost", "professiya", "должност", "професси", "роль")
    ):
        return "role"
    if any(
        token in text
        for token in ("note", "comment", "zametk", "kommentar", "opisani", "заметк", "коммент", "описан")
    ):
        return "notes"
    if any(token in text for token in ("address", "adres", "адрес")):
        return "address"
    if any(token in text for token in ("city", "gorod", "город")):
        return "city"
    if any(token in text for token in ("country", "strana", "страна")):
        return "country"
    if any(token in text for token in ("region", "oblast", "respublika", "регион", "област", "республик")):
        return "region"
    if any(token in text for token in ("location", "lokatsiya", "локаци", "местополож")):
        return "location"
    if text in {"group membership", "groups", "group", "label", "labels", "группы", "группа", "метка", "тег"}:
        return "tags"
    if any(
        token in text
        for token in ("tag", "category", "categories", "kategori", "metki", "категори", "метки", "теги")
    ):
        return "tags"
    if any(token in text for token in ("url", "website", "sait", "ssylka", "сайт", "ссылка")):
        return "url"
    return "other"


def _split_channels(value: Any) -> list[str]:
    return [part.strip() for part in re.split(r"[;\n]|\s+:::?\s+", _text(value)) if part.strip()]


def parse_tags(value: Any) -> list[str]:
    """Explicit table/custom-export labels only; unknown object shapes remain raw."""
    values = value if isinstance(value, (list, tuple)) else [value]
    result: list[str] = []
    for item in values:
        if not isinstance(item, str):
            continue
        for tag in _split_channels(item):
            if tag not in result:
                result.append(tag)
    return result


def _row_record(
    headers: list[str], cells: list[Any], kind: str, sheet: str | None = None
) -> ParsedRecord | None:
    if not any(_text(cell) for cell in cells):
        return None
    raw: dict[str, Any] = {"columns": headers, "values": _json_value(cells)}
    if sheet is not None:
        raw["sheet"] = sheet
    fields: dict[str, list[str]] = {}
    for index, value in enumerate(cells):
        header = headers[index] if index < len(headers) else f"column_{index + 1}"
        field_name = _column_kind(header)
        if field_name == "tags":
            values = parse_tags(value)
        elif field_name in {"phone", "email", "username", "telegram_id"}:
            values = _split_channels(value)
        else:
            values = [_text(value)]
        for text in values:
            _append(fields, field_name, text)
        if field_name == "other" and _text(value):
            _append(fields, f"field:{header}", value)
    pieces = [*fields.get("first_name", []), *fields.get("middle_name", []), *fields.get("last_name", [])]
    name = " ".join(fields.get("name", [])) or " ".join(pieces)
    known = {
        "name",
        "first_name",
        "last_name",
        "middle_name",
        "phone",
        "email",
        "telegram_id",
        "username",
        "id",
        "other",
    }
    facts = {key: values for key, values in fields.items() if key not in known}
    source_id = fields.get("id", [])
    key = f"{kind}:{sheet or ''}:id:{source_id[0]}" if source_id else _stable_key(kind, raw)
    if not name and not any(fields.get(key) for key in ("phone", "email", "telegram_id", "username")):
        return None
    return ParsedRecord(
        key,
        name,
        fields.get("phone", []),
        fields.get("email", []),
        fields.get("telegram_id", []),
        fields.get("username", []),
        facts,
        raw,
    )


def _csv_records(data: bytes, limit: int) -> list[ParsedRecord]:
    content = _decode(data)
    try:
        dialect = csv.Sniffer().sniff(content[:32768], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    reader = csv.reader(io.StringIO(content, newline=""), dialect=dialect, strict=True)
    headers: list[str] | None = None
    records = []
    for row in reader:
        if not any(cell.strip() for cell in row):
            continue
        if headers is None:
            headers = [cell.strip() for cell in row]
            continue
        record = _row_record(headers, row, "csv")
        if record:
            records.append(record)
            _check_count(len(records), limit)
    return records


def _xlsx_preflight(data: bytes, max_bytes: int) -> None:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            total = 0
            for member in archive.infolist():
                path = member.filename.replace("\\", "/")
                if path.startswith("/") or ".." in PurePosixPath(path).parts or ":" in path:
                    raise _ImportFailure("Файл XLSX содержит небезопасные пути.")
                if member.flag_bits & 1:
                    raise _ImportFailure("Зашифрованные XLSX не поддерживаются. Снимите пароль с файла.")
                total += member.file_size
                if total > max_bytes:
                    raise _ImportFailure("Распакованный XLSX превышает допустимый размер.")
                if member.file_size > 1_000_000 and member.file_size > max(1, member.compress_size) * 200:
                    raise _ImportFailure("Файл XLSX имеет подозрительно высокую степень сжатия.")
            if "[Content_Types].xml" not in archive.namelist():
                raise _ImportFailure("Файл не является корректным XLSX.")
    except zipfile.BadZipFile as exc:
        raise _ImportFailure("Повреждённый XLSX: не удалось открыть архив.") from exc


def _xlsx_records(data: bytes, limit: int, max_bytes: int) -> list[ParsedRecord]:
    _xlsx_preflight(data, max_bytes)
    workbook = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=False, keep_links=False)
    records = []
    try:
        for sheet in workbook.worksheets:
            if sheet.max_column and sheet.max_column > 1000:
                raise _ImportFailure("В листе XLSX слишком много столбцов (максимум 1000).")
            if sheet.max_row and sheet.max_row > limit + 1:
                raise _ImportFailure(f"В листе XLSX больше {limit} строк. Разделите файл на части.")
            headers = None
            for row_index, row in enumerate(sheet.iter_rows(values_only=True), start=1):
                if row_index > limit + 1:
                    raise _ImportFailure(f"В листе XLSX больше {limit} строк. Разделите файл на части.")
                if not any(_text(cell) for cell in row):
                    continue
                if headers is None:
                    headers = [_text(cell) for cell in row]
                    continue
                record = _row_record(headers, list(row), "xlsx", sheet.title)
                if record:
                    records.append(record)
                    _check_count(len(records), limit)
    finally:
        workbook.close()
    return records


def _vcf_records(data: bytes, limit: int) -> list[ParsedRecord]:
    from pcintel.vcard_import import read_vcards

    try:
        result = read_vcards(data, limit)
    except ValueError as exc:
        raise _ImportFailure(str(exc)) from None
    records = ParsedRecords(warnings=result["warnings"], total_count=result["total_count"],
                            failed_count=result["failed_count"])
    for card in result["cards"]:
        source_key = f"vcf:uid:{card['uid']}" if card["uid"] else _stable_key("vcf", {"vcard": card["canonical"]})
        records.append(ParsedRecord(source_key, card["name"], card["phones"], card["emails"],
                                    facts=card["facts"], raw=card["raw"]))
    return records


def _telegram_user_id(value: Any) -> str | None:
    text = _text(value)
    match = re.fullmatch(r"(?:user)?([0-9]+)", text)
    return match.group(1) if match else None


def _contact_record(entry: dict[str, Any]) -> ParsedRecord | None:
    name = " ".join(filter(None, (_text(entry.get("first_name")), _text(entry.get("last_name")))))
    name = name or _text(entry.get("name"))
    phones = (
        [_text(entry.get("phone_number") or entry.get("phone"))]
        if entry.get("phone_number") or entry.get("phone")
        else []
    )
    # Retain the original spelling. The service validates the source's international
    # digits hint with libphonenumber rather than prefixing every numeric value.
    user_id = _telegram_user_id(entry.get("user_id", entry.get("id")))
    username = _text(entry.get("username"))
    if not name and not phones and not user_id and not username:
        return None
    key = f"telegram:contact:user:{user_id}" if user_id else _stable_key("telegram:contact", entry)
    facts: dict[str, list[str]] = {}
    for field_name in ("tags", "categories", "labels"):
        for tag in parse_tags(entry.get(field_name)):
            _append(facts, "tags", tag)
    return ParsedRecord(
        key,
        name,
        phones,
        telegram_ids=[user_id] if user_id else [],
        usernames=[username] if username else [],
        facts=facts,
        raw=entry,
        phone_international_digits=True,
    )


def _message_record(message: dict[str, Any], chat: dict[str, Any]) -> ParsedRecord | None:
    from pcintel.telegram_import import message_record

    return message_record(message, chat)


def _json_records(data: bytes, limit: int) -> list[ParsedRecord]:
    from pcintel.telegram_import import json_records

    return json_records(data, limit)


def _check_count(count: int, limit: int) -> None:
    if count > limit:
        raise _ImportFailure(f"В файле больше {limit} записей. Разделите экспорт на несколько файлов.")


def parse_file(
    filename: str,
    data: bytes,
    *,
    max_records: int = 50_000,
    max_uncompressed_bytes: int = 50_000_000,
) -> list[ParsedRecord]:
    """Parse entirely before database writes, so malformed/oversized uploads are atomic failures."""
    if max_records < 1 or max_uncompressed_bytes < 1:
        raise ValueError("Лимиты импорта должны быть положительными.")
    if not data:
        raise ValueError("Файл пуст.")
    if len(data) > max_uncompressed_bytes:
        raise ValueError("Файл превышает допустимый размер импорта.")
    extension = posixpath.splitext(filename.replace("\\", "/"))[1].lower()
    try:
        if extension in {".csv", ".tsv"}:
            return _csv_records(data, max_records)
        if extension == ".xlsx":
            return _xlsx_records(data, max_records, max_uncompressed_bytes)
        if extension in {".vcf", ".vcard"}:
            return _vcf_records(data, max_records)
        if extension == ".json":
            # JSON exports are UTF-8. Remove BOM before giving bytes to the streaming parser.
            return _json_records(data.removeprefix(b"\xef\xbb\xbf"), max_records)
        if extension in {".html", ".htm", ".zip"}:
            from pcintel.telegram_import import html_records, zip_records

            return (zip_records(data, max_records, max_uncompressed_bytes) if extension == ".zip" else
                    html_records(data, max_records))
        raise _ImportFailure("Поддерживаются VCF, CSV, TSV, XLSX и JSON/HTML/ZIP экспорты Telegram Desktop.")
    except _ImportFailure:
        raise
    except Exception as exc:
        raise _ImportFailure(
            "Не удалось прочитать файл: он повреждён или не соответствует выбранному формату."
        ) from exc
