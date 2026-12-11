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
