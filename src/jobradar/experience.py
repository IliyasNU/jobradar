"""Evidence of an entry role that does not require previous employment.

This does not label a vacancy's original experience field. It is an eligibility
predicate for matching/filtering; practical skills gained while studying count.
"""

import re

ENTRY = (
    r"\b(?:junior|jr|intern(?:ship)?|trainee|graduate|entry[ -]?level|noexperience)\b|"
    r"стаж[её]р|стажиров|младш|начинающ|без\s+опыта|нет\s+опыта|no\s+(?:prior\s+)?experience"
)
OPTIONAL = r"nice.to.have|preferred|preferably|желательно|будет плюсом|необязател"
ACADEMIC = r"academic|coursework|course project|student project|university|учебн|курсов|студенческ"
PROFESSIONAL = (
    r"professional|commercial|employment|work experience|коммерческ|профессиональн|опыт работы"
)
NUMBER = r"(?:\d+(?:[.,]\d+)?|one|two|three|four|five|six|a|an|одного|один|двух|два|тр[её]х|три)"
DURATION = (
    rf"(?:\b{NUMBER}\s*(?:\+|[-–—]\s*\d+)?\s*(?:years?|months?|лет|года?|месяц\w*)|"
    r"(?:от|не менее)\s+(?:года|полугода)|\bполгода\b)"
)
EXPERIENCE = r"experience|опыт"
NO_EXPERIENCE = (
    r"no\s+(?:(?:prior|previous|professional|commercial|work)\s+)*experience\s*(?:is\s+)?(?:needed|required|necessary)?|"
    r"(?:previous\s+|prior\s+|work\s+)?experience\s+(?:is\s+)?not\s+(?:required|necessary)|"
    r"опыт\s+(?:работы\s+)?(?:не\s+требуется|не\s+обязател\w*|не\s+нужен)|без\s+опыта"
)


def _has(pattern: str, text: str) -> bool:
    return bool(re.search(pattern, text, re.I))


def is_company_history_clause(clause: str) -> bool:
    return (
        _has(r"our company|the company|наша компания", clause)
        and _has(
            r"founded|established|years? old|на рынке|существ|has .*years? (?:of )?experience",
            clause,
        )
        and not _has(r"requires?|must|требу|обязател", clause)
    )


def _requires_work(text: str, *, structured: bool = False) -> bool:
    # A range beginning at zero is evidence that no previous work is mandatory.
    text = re.sub(
        r"\b0\s*[-–—]\s*\d+\s*(?:years?|months?|лет|года?|месяц\w*)",
        "ZERO_MINIMUM",
        text,
        flags=re.I,
    )
    text = re.sub(r"\b0\s*(?:years?|months?|лет|года?|месяц\w*)", "ZERO_MINIMUM", text, flags=re.I)
    for clause in re.split(
        r"[;,\n]|(?<!\d)[.](?!\d)|\bbut\b|\bhowever\b|\band\b|\bи\b|но\s+", text
    ):
        if is_company_history_clause(clause):
            continue
        if _has(OPTIONAL, clause):
            continue
        if _has(ACADEMIC, clause) and not _has(PROFESSIONAL, clause):
            continue
        if _has(NO_EXPERIENCE, clause):
            continue
        if "ZERO_MINIMUM" in clause and not _has(DURATION, clause):
            continue
        if _has(DURATION, clause) and (
            structured
            or _has(
                EXPERIENCE + r"|at least|minimum|must have|required|на позиции|в должности|"
                r"работ|не менее|от\s+",
                clause,
            )
        ):
            return True
        if structured and _has(
            r"between1and3|between3and6|morethan6|mid[ -]?senior|\b(?:middle|senior|experienced)\b",
            clause,
        ):
            return True
        if _has(PROFESSIONAL, clause) and _has(
            r"required|must have|mandatory|обязател|требуется|необходим", clause
        ):
            return True
    return False


def accepts_no_work_experience(title: str, experience: str | None, description: str | None) -> bool:
    """True only with entry/no-experience evidence and no mandatory work requirement."""
    level, body = experience or "", description or ""
    if _has(r"\b(?:senior|staff|principal|lead|middle|manager)\b|старш|ведущ|руководител", title):
        return False
    if _requires_work(level, structured=True) or _requires_work(body):
        return False
    if _has(ENTRY, f"{title}\n{level}"):
        return True
    if _has(r"\b0\s*[-–—]\s*\d+\s*(?:years?|months?|лет|года?|месяц\w*)", level):
        return True
    return _has(NO_EXPERIENCE, body)
