"""Technical AI/data roles shared by matching and unstructured source parsing."""

import re

AI_DOMAIN = (
    r"\b(?:ai|ml|machine learning|deep learning|data scien(?:ce|tist)|nlp|"
    r"natural language processing|computer vision|llm|generative ai)\b|"
    r"машинн\w* обучен|искусственн\w* интеллект|компьютерн\w* зрени|"
    r"(?:анализ|исследовани|исследоват\w*) данных|дата.?са[йи]ентист"
)
AI_TECHNICAL_ROLE = (
    r"\b(?:engineer|developer|scientist|research\w*|intern(?:s|ship)?|trainee|graduate)\b|"
    r"инженер|разработчик|исследоват|стаж[её]р|стажиров"
)


def is_ai_data_role(title: str) -> bool:
    if re.search(
        r"\b(?:sales|recruiter|marketing|manager|annotator|annotation|trainer|labeling)\b|"
        r"продаж|рекрутер|маркет|менеджер|размет|тренер",
        title,
        re.I,
    ):
        return False
    return bool(re.search(AI_DOMAIN, title, re.I)) and bool(
        re.search(AI_TECHNICAL_ROLE, title, re.I)
    )


def is_data_analyst_role(title: str) -> bool:
    """Technical data analysis; business/system/sales analysts are separate roles."""
    if re.search(
        r"\b(?:business|system[s]?|sales|marketing|financial|investment|product)\s+analyst\b|"
        r"бизнес.?аналитик|системн\w* аналитик|аналитик\w* продаж|финансов\w* аналитик|"
        r"\b(?:manager|lead|head)\b|руководител",
        title,
        re.I,
    ):
        return False
    return bool(
        re.search(
            r"\b(?:data|bi)[ -]+analyst\b|аналитик\w*\s+данных|\bbi[- ]аналитик\w*|"
            r"\bdata analytics (?:intern(?:ship)?|trainee|graduate)\b|"
            r"\b(?:intern(?:ship)?|trainee|graduate)\s*[-–—:,]?\s*(?:in )?data analytics\b|"
            r"стаж(?:[её]р|ировк\w*) (?:по )?анализу данных",
            title,
            re.I,
        )
    )


def is_data_engineering_role(title: str) -> bool:
    return bool(
        re.search(
            r"\b(?:data|analytics)[ -]engineer(?:ing)?\b|инженер (?:по )?данны[хм]", title, re.I
        )
    )


def is_target_data_role(title: str) -> bool:
    return is_ai_data_role(title) or is_data_analyst_role(title) or is_data_engineering_role(title)
