"""Search aliases for legal company names; never rewrite the source identity."""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping


_KOREAN_LONG_FORM = r"(?:주식회사|유한책임회사|유한회사|합자회사|합명회사|사단법인|재단법인)"
_KOREAN_ABBREVIATION = r"(?:주|유|합|사|재|" + _KOREAN_LONG_FORM + r")"
_KOREAN_FORM = r"(?:" + _KOREAN_LONG_FORM + r"|\(\s*" + _KOREAN_ABBREVIATION + r"\s*\)|\[\s*" + _KOREAN_ABBREVIATION + r"\s*\])"
_PREFIX = re.compile(r"^\s*" + _KOREAN_FORM + r"\s*")
_SUFFIX = re.compile(r"\s*" + _KOREAN_FORM + r"\s*$")
_ENGLISH_FORM = r"(?:(?:pte|pvt)\.?\s+ltd\.?|co\.?\s*,?\s*ltd\.?|incorporated|inc\.?|limited|ltd\.?|l\.?l\.?[cp]\.?|plc\.?|corporation|corp\.?|gmbh)"
_ENGLISH_SUFFIX = re.compile(r"(?:\s*,\s*|\s+)" + _ENGLISH_FORM + r"\s*$", re.I)
_OCR_INVISIBLE = str.maketrans("", "", "\u200b\u2060\ufeff")
_NON_NAME_STEMS = {"a", "an", "the"}
_PROTECTED_QUERY = re.compile(
    r'''(?:https?://|www\.|mailto:)\S+|(?<!\w)(?:site|inurl|allinurl|filetype|ext|related|cache):(?:"[^"]*"|'[^']*'|\S+)|[^\s"<>]+@[^\s"<>]+''', re.I,
)

COMPANY_NAME_FIELDS = (
    "회사명", "회사", "법인명", "기업명", "company_name", "company", "corp_name", "current_company",
    "회사명(Company)", "식별정보(회사명)",
)


def company_names_from_payload(payload: Mapping[str, object]) -> list[str]:
    """Collect every supplied alias without flattening unrelated identity fields."""
    def key(value: object) -> str:
        return re.sub(r"[\s_\-./()]+", "", str(value)).casefold()

    def values(value: object) -> list[str]:
        if isinstance(value, str):
            return [value] if value.strip() else []
        if isinstance(value, (list, tuple, set)):
            return [text for item in value for text in values(item)]
        return []

    wanted = {key(name) for name in COMPANY_NAME_FIELDS}
    sources = [payload]
    reference = payload.get("reference")
    for container in (reference, payload):
        if isinstance(container, Mapping):
            if container is not payload:
                sources.append(container)
            for field in ("company", "Company", "company_data", "person", "Person", "person_data"):
                nested = container.get(field)
                if isinstance(nested, Mapping):
                    sources.append(nested)
    return list(dict.fromkeys(text for source in sources for field, value in source.items()
                             if key(field) in wanted for text in values(value)))


def has_corporate_legal_form(value: object) -> bool:
    """Recognize business legal forms at boundaries; foundations are not companies."""
    name = " ".join(unicodedata.normalize("NFKC", str(value or "")).translate(_OCR_INVISIBLE).split())
    if _ENGLISH_SUFFIX.search(name):
        return True
    for pattern in (_PREFIX, _SUFFIX):
        match = pattern.search(name)
        if match and re.sub(r"[\s()\[\]]", "", match.group()) in {
            "주", "유", "합", "주식회사", "유한책임회사", "유한회사", "합자회사", "합명회사",
        }:
            return True
    return False


def company_search_name(value: object) -> str:
    """Strip only legal forms at name boundaries (유한양행/주성엔지니어링 stay)."""
    original = " ".join(unicodedata.normalize("NFKC", str(value or "")).translate(_OCR_INVISIBLE).split())
    text = original
    while True:
        korean_trimmed = _SUFFIX.sub("", _PREFIX.sub("", text)).strip()
        english_suffix = _ENGLISH_SUFFIX.search(korean_trimmed)
        trimmed = _ENGLISH_SUFFIX.sub("", korean_trimmed).strip()
        if (trimmed.casefold() in _NON_NAME_STEMS and english_suffix
                and english_suffix.group().strip(" ,").casefold() in {"limited", "corporation", "incorporated"}):
            trimmed = korean_trimmed
        if trimmed == text or not trimmed:
            break
        text = trimmed
    return text


def company_name_aliases(value: object) -> list[str]:
    original = " ".join(str(value or "").split())
    normalized = company_search_name(original)
    return list(dict.fromkeys(name for name in (normalized, original) if name))


def company_search_query(value: object, company_names: Iterable[object]) -> str:
    """Remove legal forms around known companies, not arbitrary query words.

    Explicit queries can put a company in the middle of a phrase or inside
    quotes. Keep their operators, other entities and real brand names intact.
    Legal-name aliases remain available separately for identity matching.
    """
    text = " ".join(str(value or "").split())
    names = {company_search_name(name) for name in company_names} - {""}
    if not names:
        return text
    # Match against a folded view, then edit only company spans in the original.
    # NFKC of the entire query would also rewrite unrelated units, numbers, URLs.
    folded, offsets = _query_match_view(text)
    protected = [match.span() for match in _PROTECTED_QUERY.finditer(folded)]
    name_pattern = "|".join(r"\s+".join(re.escape(part) for part in name.split())
                            for name in sorted(names, key=lambda name: (-len(name), name)))
    prefix = r"(?P<prefix>(?:" + _KOREAN_FORM + r"\s*)*)"
    suffix = r"(?P<suffix>(?:\s*" + _KOREAN_FORM + r"|(?:\s*,\s*|\s+)" + _ENGLISH_FORM + r"(?![\w.]))*)"
    pattern = re.compile(prefix + r"(?P<name>" + name_pattern + r")" + suffix, re.I)
    parts: list[str] = []
    cursor = 0
    for match in pattern.finditer(folded):
        start, end = match.span()
        if (start and offsets[start] == offsets[start - 1]) or (end < len(offsets) and offsets[end - 1] == offsets[end]):
            # Never rewrite only part of a compatibility character such as ㈜.
            continue
        if any(start < right and end > left for left, right in protected):
            continue
        before_word = start > 0 and (folded[start - 1].isalnum() or folded[start - 1] == "_")
        after_word = end < len(folded) and (folded[end].isalnum() or folded[end] == "_")
        # A bracketed legal marker is itself a boundary, even when OCR joins
        # the person and company. Bare name substrings are never boundaries.
        if before_word and not match.group("prefix").startswith(("(", "[")):
            continue
        if after_word and not match.group("suffix").endswith((")", "]")):
            continue
        raw_start, raw_end = offsets[start][0], offsets[end - 1][1]
        replacement = (" " if before_word else "") + match.group("name") + (" " if after_word else "")
        parts.extend((text[cursor:raw_start], replacement))
        cursor = raw_end
    parts.append(text[cursor:])
    return " ".join("".join(parts).split())


def _query_match_view(text: str) -> tuple[str, list[tuple[int, int]]]:
    """NFKC view with original offsets, including composed/decomposed Hangul."""
    folded: list[str] = []
    offsets: list[tuple[int, int]] = []
    start = 0
    while start < len(text):
        end = start + 1
        while end < len(text):
            char, previous = text[end], text[end - 1]
            hangul_continuation = "\u1100" <= char <= "\u11ff" and (
                "\u1100" <= previous <= "\u11ff" or "\uac00" <= previous <= "\ud7a3"
            )
            if not unicodedata.combining(char) and not hangul_continuation:
                break
            end += 1
        value = unicodedata.normalize("NFKC", text[start:end]).translate(_OCR_INVISIBLE)
        folded.append(value)
        offsets.extend([(start, end)] * len(value))
        start = end
    return "".join(folded), offsets
