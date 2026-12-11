"""Mature Unicode, phone metadata and fuzzy scoring adapters.

Phone geography describes numbering metadata, never a person's residence.
Names are search signals, never sufficient identity merge evidence.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

import phonenumbers
from anyascii import anyascii
from phonenumbers import geocoder, timezone
from rapidfuzz import fuzz


def normalize_text(value: str | None) -> str:
    """Search representation, preserving the original value in the caller's evidence."""
    text = unicodedata.normalize("NFKC", str(value or "")).casefold().replace("ё", "е")
    return " ".join(anyascii(text).casefold().split())


def normalize_phone(
    raw: str, default_region: str | None = None, *, international_digits: bool = False,
) -> dict[str, Any]:
    """Parse with libphonenumber; local numbers require an explicit numbering region."""
    result: dict[str, Any] = {
        "raw": str(raw),
        "e164": None,
        "valid": False,
        "region": None,
        "calling_code": None,
        "type": "UNKNOWN",
        "geography": "",
        "timezones": [],
        "input_region": default_region.upper() if default_region else None,
        "international_digits": international_digits,
    }
    value = str(raw).strip()
    # Exported contacts often use the standard international 00 prefix.
    if value.startswith("00"):
        value = "+" + value[2:]
    candidates: list[tuple[str, str | None]] = []
    if value.startswith("+"):
        candidates.append((value, None))
    else:
        # Telegram exports international digits without '+'. This source hint is
        # never used for ordinary national phone fields, nor accepted without
        # libphonenumber validation. Raw input remains byte-for-byte available.
        if international_digits and re.fullmatch(r"[0-9]{7,15}", value):
            candidates.append(("+" + value, None))
        if default_region:
            candidates.append((value, default_region.upper()))
    number = None
    for candidate, region in candidates:
        try:
            parsed = phonenumbers.parse(candidate, region)
        except phonenumbers.NumberParseException:
            continue
        result["calling_code"] = parsed.country_code
        if phonenumbers.is_valid_number(parsed):
            number = parsed
            break
    if number is None:
        return result
    result["valid"] = True
    result["e164"] = phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.E164)
    result["region"] = phonenumbers.region_code_for_number(number) or None
    kind = phonenumbers.number_type(number)
    type_names = {
        value: name
        for name, value in vars(phonenumbers.PhoneNumberType).items()
        if name.isupper() and isinstance(value, int)
    }
    result["type"] = type_names.get(kind, "UNKNOWN")
    result["geography"] = geocoder.description_for_number(number, "ru")
    result["timezones"] = [zone for zone in timezone.time_zones_for_number(number) if zone != "Etc/Unknown"]
    # E.164 excludes extensions, which remain available from the raw source string.
    if number.extension:
        result["extension"] = number.extension
    return result


def phone_display(raw: str, details: dict[str, Any] | None = None) -> str:
    """Show verified E.164 or the original source value, without guessing a country."""
    details = details or {}
    stored = details.get("e164") if details.get("valid") else None
    if isinstance(stored, str):
        verified = normalize_phone(stored)
        if verified["valid"]:
            return str(verified["e164"])
    region = details.get("input_region")
    verified = normalize_phone(
        raw, region if isinstance(region, str) else None,
        international_digits=details.get("international_digits") is True,
    )
    return str(verified["e164"]) if verified["valid"] else str(raw)


def name_match(left: str, right: str) -> float:
    """RapidFuzz token-sort score in [0, 100]; a review/search signal only."""
    first, second = normalize_text(left), normalize_text(right)
    if not first or not second:
        return 0.0
    first = re.sub(r"[^\w\s]", " ", first)
    second = re.sub(r"[^\w\s]", " ", second)
    return float(fuzz.token_sort_ratio(first, second))
