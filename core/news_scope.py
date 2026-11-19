"""Public professional scope for academic/research news, without caller metadata."""
from __future__ import annotations

import re
from collections.abc import Mapping
from urllib.parse import urlsplit

from .company_names import has_corporate_legal_form

_UNIVERSITY = re.compile(r"대학교|대학원|대학(?:\s|$)|서울대(?:\s|$)|카이스트|과학기술원|\b(?:university|college|kaist)\b", re.I)
_RESEARCH_UNIT = re.compile(r"연구실|연구소|연구원|센터|\b(?:laboratory|lab|research (?:institute|cent(?:er|re)))\b", re.I)
_RESEARCH_INSTITUTION = re.compile(r"연구실|연구소|연구원|연구센터|\b(?:laboratory|research (?:institute|cent(?:er|re)))\b", re.I)
_RESEARCH_SECTOR = re.compile(r"^연구계$|연구기관|공공연구|\bresearch (?:institution|institute|organization)\b", re.I)
_SECTOR = re.compile(r"^(?:학계|연구계|academia|academic)$|대학교|고등교육|연구기관|\b(?:higher education|research institution)\b", re.I)


def public_news_person(person: object) -> dict[str, str]:
    if not isinstance(person, Mapping):
        return {}
    return {key: person[key].strip()[:500] for key in ("이름", "영문명", "직책", "부서")
            if isinstance(person.get(key), str) and person[key].strip()}


def research_unit_name(value: object) -> bool:
    """A supplied named unit can narrow discovery; Decisions still verifies affiliation."""
    if not isinstance(value, str):
        return False
    name = value.strip()
    return bool(_RESEARCH_UNIT.search(name)) and name.casefold() not in {
        "연구실", "연구소", "연구원", "센터", "lab", "laboratory", "research institute", "research center",
    }


def research_institution(company: Mapping[str, object]) -> bool:
    name, industry = company.get("회사명"), company.get("업종")
    name = name if isinstance(name, str) else ""
    industry = industry if isinstance(industry, str) else ""
    return (bool(_RESEARCH_INSTITUTION.search(name)) and research_unit_name(name)
            or bool(_RESEARCH_SECTOR.search(industry)) and not _UNIVERSITY.search(name))


def academic_news_scope(company: object, person: object) -> dict[str, object]:
    """Recognize supplied institutional clues, not a complete organization registry.

    Unknown abbreviations without sector/site evidence keep the company path;
    education history and a corporate research job never establish this scope.
    """
    if not isinstance(company, Mapping):
        return {}
    name = company.get("회사명")
    name = name if isinstance(name, str) else ""
    industry = company.get("업종")
    industry = industry if isinstance(industry, str) else ""
    homepage = company.get("홈페이지")
    homepage = homepage if isinstance(homepage, str) else ""
    try:
        host = (urlsplit(homepage if "://" in homepage else "//" + homepage).hostname or "").lower()
    except ValueError:
        host = ""
    explicit = bool(_SECTOR.search(industry))
    institution = (bool(_UNIVERSITY.search(name))
                   or research_institution(company)
                   or host.endswith((".ac.kr", ".edu")))
    if not (explicit or institution and not has_corporate_legal_form(name)):
        return {}
    return {"scope": "academic_research", "person": public_news_person(person)}
