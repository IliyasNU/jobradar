"""Evidence of an entry role that does not require previous employment.

This does not label a vacancy's original experience field. It is an eligibility
predicate for matching/filtering; practical skills gained while studying count.
"""

import re

# A junior/младший title is a level, not proof that no previous work is required.
ENTRY = (
    r"\b(?:intern(?:ship)?|trainee|graduate|entry[ -]?level|noexperience)\b|"
    r"стаж[её]р|стажиров|начинающ|без\s+опыта|нет\s+опыта|no\s+(?:prior\s+)?experience"
)
JUNIOR = r"\b(?:junior|jr)\b|младш"
OPTIONAL = r"nice.to.have|preferred|preferably|желательно|будет плюсом|необязател"
ACADEMIC = r"academic|coursework|course project|student project|university|учебн|курсов|студенческ"
PROFESSIONAL = (
    r"professional|commercial|employment|work experience|коммерческ|профессиональн|опыт работы|"
    r"\b(?:previous|prior)\b|предыдущ|internship experience|опыт\s+(?:прохождения\s+)?стажиров"
)
# "Candidates without experience are not considered" negates a no-experience phrase.
NEGATED_NO_EXPERIENCE = (
    r"без\s+опыта[^.;\n]{0,40}(?:не\s+рассматр|не\s+подход|не\s+бер[её]м|не\s+примем)|"
    r"(?:without|no)\s+(?:prior\s+|relevant\s+|work\s+)?experience[^.;\n]{0,40}"
    r"(?:will\s+not|won't|not\s+be\s+considered|need\s+not\s+apply|not\s+eligible)"
)
# Age limits ("от 18 лет") and programme length ("internship lasts 3 months") are not
# experience requirements; they are blanked before duration rules are applied.
AGE = (
    r"(?:возраст\w*|\bages?\b|\baged\b)\s*[:\-–]?\s*(?:от\s+)?\d{2}(?:\s*[-–]\s*\d{2})?\s*\+?"
    r"\s*(?:лет|years?)?|(?:от|старше)\s+(?:1[4-9]|2\d)\s*(?:лет|года?)(?!\s+опыт)|"
    r"\b(?:1[4-9]|2\d)\s*\+?\s*(?:лет\s+и\s+старше|years?\s+(?:old|of\s+age))|\b1[6-9]\s*\+"
)
PROGRAMME = (
    r"(?:стажировк\w*|internship|program\w*|курс\w*|обучени\w*|contract|контракт\w*)"
    r"\s+(?:длится|продлится|продолжается|lasts?|runs?\s+for|is|на\s+срок)"
    r"|(?:duration|длительность|продолжительность|срок)"
    r"(?:\s+(?:of\s+(?:the\s+)?internship|стажировки|программы|обучения))?"
    r"(?:\s+is|\s*[:\-–])?(?:\s+(?:от|minimum|at\s+least))?"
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


def _blank_non_experience(text: str) -> str:
    text = re.sub(AGE, " AGE_LIMIT ", text, flags=re.I)
    # Remove the programme phrase together with the duration that follows it.
    text = re.sub(
        rf"(?:{PROGRAMME})\s*{NUMBER}\s*(?:[-–—]\s*\d+)?\s*"
        r"(?:years?|months?|weeks?|лет|года?|месяц\w*|недел\w*)",
        " PROGRAMME_LENGTH ",
        text,
        flags=re.I,
    )
    return re.sub(
        r"\b\d+[- ](?:month|week)\s+(?:paid\s+)?(?:internship|program\w*)|\b\d+[- ]?месячн\w*",
        " PROGRAMME_LENGTH ",
        text,
        flags=re.I,
    )


def _requires_work(text: str, *, structured: bool = False) -> bool:
    if _has(NEGATED_NO_EXPERIENCE, text):
        return True
    text = _blank_non_experience(text)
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


SENIOR_TITLE = r"\b(?:senior|staff|principal|lead|middle|manager)\b|старш|ведущ|руководител"


def requires_work_experience(title: str, experience: str | None, description: str | None) -> bool:
    """True when the posting states that previous work (or a senior level) is mandatory."""
    if _has(SENIOR_TITLE, title):
        return True
    return _requires_work(experience or "", structured=True) or _requires_work(description or "")


def junior_level(title: str, experience: str | None) -> bool:
    """Junior level without confirmation that previous work is optional."""
    return _has(JUNIOR, f"{title}\n{experience or ''}")


def accepts_no_work_experience(title: str, experience: str | None, description: str | None) -> bool:
    """True only with entry/no-experience evidence and no mandatory work requirement.

    A junior title alone is not evidence: unknown requirements stay unknown.
    """
    level, body = experience or "", description or ""
    if requires_work_experience(title, level, body):
        return False
    if _has(ENTRY, f"{title}\n{level}"):
        return True
    if _has(r"\b0\s*[-–—]\s*\d+\s*(?:years?|months?|лет|года?|месяц\w*)", level):
        return True
    return _has(NO_EXPERIENCE, body)
