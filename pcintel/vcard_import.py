"""Small transport adapter around vobject, with isolated card failures.

vobject owns content-line grammar, escaping, quoted-printable and structured
properties. This module frames records and decodes declared byte charsets before
handing Unicode to that parser. Uploaded bytes remain in the import batch.
"""

import io
import re
from typing import Any

import vobject
from vobject.base import getLogicalLines, parseLine


def _decode_value(value: str, charset: str | None = None) -> str:
    payload = value.encode("latin-1")
    if charset:
        return payload.decode(charset)
    try:
        return payload.decode("utf-8")
    except UnicodeDecodeError:
        # Preserve compatibility with legacy Windows phone books. An explicit
        # CHARSET always takes precedence over this existing fallback.
        return payload.decode("cp1251")


def _prepare(block: bytes) -> tuple[str, str]:
    complete, without_photo = [], []
    photo_continuation = False
    # latin-1 is a reversible byte transport, not a guessed source encoding.
    # Unfold before UTF-8 decoding, including folds splitting a multibyte codepoint.
    for line, number in getLogicalLines(io.StringIO(block.decode("latin-1")), allowQP=True):
        try:
            name, params, value, _ = parseLine(line, number)
        except vobject.base.ParseError:
            if photo_continuation and re.fullmatch(r"[A-Za-z0-9+/=\s]+", line):
                complete.append(line)
                continue
            raise
        is_photo = name.upper() in {"PHOTO", "LOGO", "SOUND"}
        photo_continuation = is_photo
        parameter_map = {part[0].upper(): part[1:] for part in params if len(part) > 1}
        charset_values = parameter_map.get("CHARSET", [])
        charset = charset_values[0] if charset_values else None
        quoted_printable = any(
            part.upper() == "QUOTED-PRINTABLE" for values in parameter_map.values() for part in values
        ) or any(len(part) == 1 and part[0].upper() == "QUOTED-PRINTABLE" for part in params)
        header = line[:-len(value)] if value else line
        header = _decode_value(header)
        if quoted_printable:
            # vobject's QP decoder expects the conventional uppercase token.
            header = re.sub(r'(?i)(;encoding=)("?)quoted-printable\2', r"\1QUOTED-PRINTABLE", header)
            header = re.sub(r"(?i);quoted-printable(?=;|:)", ";QUOTED-PRINTABLE", header)
            decoded_value = value  # ASCII QP bytes are decoded by vobject using CHARSET.
        else:
            decoded_value = _decode_value(value, charset)
        prepared = header + decoded_value
        complete.append(prepared)
        if not is_photo:
            without_photo.append(prepared)
    return "\r\n".join(complete) + "\r\n", "\r\n".join(without_photo) + "\r\n"


def _text(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        return " ".join(part for item in value if (part := _text(item)))
    return "" if value is None else str(value).strip()


def _project(card, block: bytes, canonical: str) -> dict[str, Any] | None:
    def values(key):
        return [_text(item.value) for item in card.contents.get(key, []) if _text(item.value)]

    names = values("fn")
    if not names and "n" in card.contents:
        names = [_text(card.contents["n"][0].value)]
    # TEL in vCard 4.0 may use an RFC3966 URI. This removes only its declared
    # scheme, retaining extension parameters for libphonenumber and original raw.
    phones = [value[4:] if value.lower().startswith("tel:") else value for value in values("tel")]
    emails = [value[7:] if value.lower().startswith("mailto:") else value for value in values("email")]
    facts: dict[str, list[str]] = {}

    def add(kind, value):
        text = _text(value)
        if text and text not in facts.setdefault(kind, []):
            facts[kind].append(text)

    for property_name, field_name in (
        ("org", "organization"), ("title", "role"), ("note", "notes"),
        ("adr", "address"), ("categories", "tags"), ("url", "url"),
    ):
        for item in card.contents.get(property_name, []):
            value = item.value
            if property_name == "adr":
                value = ", ".join(filter(None, (_text(getattr(value, attr, "")) for attr in
                    ("box", "extended", "street", "city", "region", "code", "country"))))
                for attr in ("city", "region", "country"):
                    add(attr, getattr(item.value, attr, ""))
            if isinstance(value, (list, tuple)):
                for part in value:
                    add(field_name, part)
            else:
                add(field_name, value)
    for item in card.contents.get("n", []):
        for attribute, kind in (("given", "name_given"), ("family", "name_family"),
                                ("additional", "name_middle"), ("prefix", "name_prefix"), ("suffix", "name_suffix")):
            add(kind, getattr(item.value, attribute, ""))
    for property_name, items in card.contents.items():
        if property_name.startswith("x-") and len(property_name) <= 34:
            for item in items:
                if isinstance(item.value, str) and len(item.value) <= 2000:
                    add("field:" + property_name, item.value)
    if not any(names) and not phones and not emails and not facts:
        return None
    try:
        raw_vcard = block.decode("utf-8-sig")
        raw_encoding = "utf-8"
    except UnicodeDecodeError:
        raw_vcard, raw_encoding = block.decode("latin-1"), "latin-1-byte-preserving"
    uids = values("uid")
    return {"uid": uids[0] if uids else None, "canonical": canonical,
            "name": names[0] if names else "", "phones": phones, "emails": emails, "facts": facts,
            "raw": {"vcard": raw_vcard, "vcard_text_encoding": raw_encoding}}


def read_vcards(data: bytes, limit: int) -> dict[str, Any]:
    """Frame BEGIN/END records; let vobject parse every complete record separately."""
    cards: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    current: list[bytes] | None = None
    total, failed = 0, 0

    def warn(index, code, message, *, failure=True):
        nonlocal failed
        failed += int(failure)
        if len(warnings) < 100:
            warnings.append({"index": index, "code": code, "message": message})

    for line in data.removeprefix(b"\xef\xbb\xbf").splitlines(keepends=True):
        marker = line.strip().upper()
        if marker == b"BEGIN:VCARD":
            if current is not None:
                warn(total, "unclosed_card", "Карточка не закрыта END:VCARD; пропущена.")
            total += 1
            if total > limit:
                raise ValueError(f"В файле больше {limit} записей. Разделите телефонную книгу.")
            current = [line]
            continue
        if current is None:
            continue
        current.append(line)
        if marker != b"END:VCARD":
            continue
        block, current = b"".join(current), None
        try:
            prepared, no_photo = _prepare(block)
            try:
                card = vobject.readOne(prepared, validate=False, allowQP=True)
            except Exception:
                if prepared == no_photo:
                    raise
                card = vobject.readOne(no_photo, validate=False, allowQP=True)
                warn(total, "photo_ignored", "Не удалось прочитать вложение карточки; контакт сохранён.", failure=False)
            # Preserve old stable hash signatures for already supported cards.
            # Serialization is never used as raw evidence or strict validation.
            canonical = card.serialize(validate=False)
            projected = _project(card, block, canonical)
            if projected is None:
                warn(total, "empty_card", "Пустая карточка без доступных полей; пропущена.")
            else:
                cards.append(projected)
        except Exception:  # noqa: BLE001 - one bad card must not abort its neighbors or expose source data
            warn(total, "invalid_card", "Не удалось прочитать отдельную карточку VCF; пропущена.")
    if current is not None:
        warn(total, "unclosed_card", "Карточка не закрыта END:VCARD; пропущена.")
    if not total:
        raise ValueError("В файле не найдены блоки BEGIN:VCARD. Пришлите экспорт контактов в VCF.")
    if not cards:
        raise ValueError("Не удалось прочитать ни одной карточки VCF. Проверьте BEGIN/END:VCARD и кодировку CHARSET.")
    return {"cards": cards, "warnings": warnings, "total_count": total, "failed_count": failed}
