import re
from dataclasses import dataclass

from jobradar.config import Settings
from jobradar.experience import (
    accepts_no_work_experience,
    is_company_history_clause,
    junior_level,
    requires_work_experience,
)
from jobradar.quality import names_foreign_place, non_vacancy_reason, worldwide_remote
from jobradar.roles import is_ai_data_role, is_data_analyst_role, is_data_engineering_role
from jobradar.schemas import NormalizedVacancy
from jobradar.search import SearchConfig

SKILLS = {
    "Python": r"\bpython\b|питон",
    "FastAPI": r"\bfastapi\b",
    "PostgreSQL": r"\bpostgres(?:ql)?\b",
    "SQLAlchemy": r"\bsqlalchemy\b",
    "Docker": r"\bdocker\b",
    "REST API": r"\brest(?:ful)?\b",
    "Git": r"\bgit(?:hub|lab)?\b",
    "CI/CD": r"\bci\s*[/&]\s*cd\b",
}
AI_SKILLS = {
    "Python": SKILLS["Python"],
    "SQL": r"\bsql\b|\bpostgres(?:ql)?\b",
    "pandas": r"\bpandas\b",
    "NumPy": r"\bnumpy\b",
    "scikit-learn": r"\bscikit[ -]learn\b|\bsklearn\b",
    "PyTorch": r"\bpytorch\b",
    "TensorFlow": r"\btensorflow\b|\bkeras\b",
    "Statistics": r"\bstatistic\w*\b|статистик",
    "Machine Learning": r"\bmachine learning\b|\bml\b|машинн\w* обучен",
    "NLP": r"\bnlp\b|\bnatural language processing\b",
    "Computer Vision": r"\bcomputer vision\b|компьютерн\w* зрени",
    "LLM": r"\bllms?\b|\blarge language models?\b|\brag\b",
    "Git": SKILLS["Git"],
    "Docker": SKILLS["Docker"],
}
DATA_ENGINEERING_SKILLS = {
    "Python": SKILLS["Python"],
    "SQL": AI_SKILLS["SQL"],
    "ETL": r"\b(?:etl|elt)\b",
    "Airflow": r"\bairflow\b",
    "Spark": r"\b(?:py)?spark\b",
    "dbt": r"\bdbt\b",
    "Kafka": r"\bkafka\b",
    "Git": SKILLS["Git"],
    "Docker": SKILLS["Docker"],
}
ANALYST_SKILLS = {
    "SQL": AI_SKILLS["SQL"],
    "Excel": r"\bexcel\b|эксель",
    "Power BI": r"\bpower\s*bi\b",
    "Tableau": r"\btableau\b",
    "Python": SKILLS["Python"],
    "pandas": AI_SKILLS["pandas"],
    "Statistics": AI_SKILLS["Statistics"],
    "Data visualization": r"\bdata visuali[sz]ation\b|визуализаци\w* данных",
    "Google Sheets": r"\bgoogle sheets\b|гугл.?таблиц",
    "Git": SKILLS["Git"],
}
SENIOR = (
    r"\b(senior|sr\.?|staff|principal|lead|architect|engineering manager|teamlead)\b|"
    r"старш|ведущ|руководител|архитектор|тимлид"
)
JUNIOR = (
    r"\b(junior|jr|intern|internship|trainee|graduate|entry.level)\b|"
    r"стаж[её]р|стажиров|младш|начинающ"
)
BACKEND = r"\bback[ -]?end\b|бэкенд|бекенд|серверн"
ENGINEER = r"\b(developer|engineer|programmer|software|full.?stack)\b|разработ|программист|инженер"
REMOTE = r"remote|удал[её]н|дистанцион"


@dataclass(frozen=True)
class Match:
    score: int
    reason: str
    eligible: bool
    skills: tuple[str, ...] = ()


def has(pattern: str, text: str) -> bool:
    return bool(re.search(pattern, text, re.I))


def required_three_plus(text: str) -> bool:
    # Only explicit experience requirements, not a product's age or team size.
    text = " ".join(
        clause for clause in re.split(r"[.;\n]", text) if not is_company_history_clause(clause)
    )
    text = re.sub(r"\b([0-2])\s*(?:[-–]|to)\s*\d+", r"\1", text, flags=re.I)
    patterns = [
        r"(?:experience|опыт)[^.;\n\d]{0,60}"
        r"(?:[3-9]|\d{2,})\s*(?:\+|[-–]\s*\d+)?\s*(?:years?|лет|года?)",
        r"(?<![\d–\-])\b(?:[3-9]|\d{2,})\s*\+?\s*years?\s+(?:of\s+)?"
        r"(?:commercial\s+|professional\s+)?experience",
        r"(?:от|минимум|не менее|at least|minimum)\s*(?:[3-9]|\d{2,})\s*(?:years?|лет|года?)",
    ]
    return any(has(p, text) for p in patterns)


def location_score(v: NormalizedVacancy) -> tuple[float, str] | None:
    """Owner priority: Astana, then Almaty/other Kazakhstan, then confirmed remote access."""
    description = v.description or ""
    location = (v.location or "").lower()
    text = f"{location} {description}"
    restricted = (
        r"\b(?:us|usa|united states|uk|eu|europe|canada|russia|росси[яи]|сша|ес|великобритани[яи])"
        r"[ -]?(?:only|based|residents? only|только)\b|"
        r"(?:only|must (?:be |reside |live )?(?:based |located )?in|только|проживани[ея] в)"
        r"\s+(?:the\s+)?"
        r"(?:us\b|usa\b|united states|uk\b|eu\b|europe|canada|russia|росси|сша|ес\b)|"
        r"(?:right to work|work authori[sz]ation|гражданство)[^.;]{0,35}"
        r"(?:united states|usa\b|eu\b|uk\b|росси|сша)"
    )
    if has(restricted, text):
        return None
    kz = v.country == "Kazakhstan" or has(r"казахстан|kazakhstan", location)
    global_remote = bool(re.fullmatch(r"remote[ ,/-]+global|global[ ,/-]+remote", location.strip()))
    remote = global_remote or has(REMOTE, f"{v.employment_format or ''} {v.title} {description}")
    explicit_kz = (
        global_remote
        or has(r"worldwide|anywhere|любой стран|по всему миру", location)
        or worldwide_remote(description)
        or has(
            r"(?:remote|удал[её]н)[^.;]{0,60}(?:kazakhstan|казахстан)|"
            r"(?:kazakhstan|казахстан)[^.;]{0,60}(?:remote|удал[её]н)",
            text,
        )
    )
    astana = has(r"астана|astana|нур.султан", location)
    almaty = has(r"алмат|almat", location)
    if location and not kz and names_foreign_place(location):
        # An explicit foreign location wins over incidental prose in the description.
        return None
    if astana:
        return 1.0, "Астана"
    if almaty:
        return 0.85, "Алматы"
    if kz and not remote:
        return 0.7, "Казахстан"
    if remote and (kz or explicit_kz):
        return 0.65, "удалённая работа с доступностью для Казахстана"
    if kz:
        return 0.7, "Казахстан"
    return None  # Bare 'remote' never proves Kazakhstan eligibility.


class Matcher:
    def __init__(self, settings: Settings, search: SearchConfig):
        self.settings, self.weights = settings, search.weights

    def evaluate(self, v: NormalizedVacancy) -> Match:
        title, description = v.title.lower(), (v.description or "").lower()
        text = f"{title} {description} {' '.join(v.skills)}"

        def reject(reason: str) -> Match:
            return Match(0, reason, False)

        if not v.is_active:
            return reject("Вакансия закрыта")
        not_job = non_vacancy_reason(v.title, v.description, v.source)
        if not_job:
            return reject(not_job)
        if has(r"\b(?:technical support engineer|help[ -]?desk)\b|инженер техподдержки", title):
            return reject("Техническая поддержка вне выбранных направлений")
        if has(SENIOR, title):
            return reject("Требуется старший специалист")
        level = (v.experience_requirement or "").lower()
        if has(SENIOR + r"|\b(?:director|executive|manager|mid-senior)\b", level) and not has(
            JUNIOR + r"|entry", level
        ):
            return reject("Источник указывает уровень старше начинающего")
        if has(r"\bmiddle\b|мид[дл]|средний уровень", title) and not has(JUNIOR, description):
            return reject("Middle без явной доступности для начинающих")
        experience = v.experience_requirement or ""
        if required_three_plus(f"опыт {experience}"):
            return reject("Опыт от трёх лет")
        # Ignore optional clauses; keep mandatory requirements in other clauses.
        required = " ".join(
            part
            for part in re.split(r"[.;,\n]|\bbut\b", description)
            if not has(
                r"nice.to.have|preferred|желательно|будет плюсом|не (?:требуется|обязател)", part
            )
        )
        if required_three_plus(required):
            return reject("Явное требование опыта от трёх лет")
        if has(r"\b(sales|recruiter|account manager|designer)\b|продаж|рекрутер|дизайнер", title):
            return reject("Не целевая инженерная роль")
        geo = location_score(v)
        if geo is None:
            return reject("Не подтверждена доступность для Казахстана")
        python = has(SKILLS["Python"], text)
        backend = has(BACKEND, title)
        intern = has(r"\bintern(?:ship)?\b|стаж[её]р|стажиров", title)
        junior = has(JUNIOR, title)
        entry_level = has(r"нет опыта|no experience|entry|intern|стаж|junior|graduate", experience)
        data_engineering = is_data_engineering_role(title)
        ai_data = is_ai_data_role(title) or data_engineering
        analyst = is_data_analyst_role(title)
        no_work = accepts_no_work_experience(title, experience, description)
        analyst_entry = analyst and no_work
        # Junior without any stated requirement stays "unknown", never "no experience".
        analyst_junior = (
            analyst
            and not analyst_entry
            and junior_level(title, experience)
            and not requires_work_experience(title, experience, description)
        )
        if analyst and not (analyst_entry or analyst_junior):
            return reject(
                "Data Analyst: требуется опыт работы или начальный уровень не подтверждён"
            )
        ai_entry = ai_data and (junior or intern or entry_level)
        if ai_data and not ai_entry and not (has(ENGINEER, title) or backend):
            return reject("ML/AI/Data Science: начальный уровень не подтверждён")
        engineering = has(ENGINEER, title) or backend
        ai = has(
            r"\b(ai|ml|machine learning|data engineer|platform engineer)\b|"
            r"машинн.*обуч|инженер данных",
            title,
        )
        if not (ai_entry or analyst_entry or analyst_junior) and (
            not engineering or not (python or backend or (junior and has(r"software", title)))
        ):
            return reject("Недостаточное пересечение с Python/backend")
        if has(
            r"\b(java|golang|go|php|ruby|kotlin|rust|javascript|node\.?js)\b|c\+\+|\.net|c#",
            title,
        ) and not has(SKILLS["Python"], title):
            return reject("Другая основная технология")
        if has(r"front.?end|\bqa\b|tester|devops|тестиров|системный администратор", title):
            if not backend and not has(r"full.?stack", title):
                return reject("Не целевая backend/инженерная специализация")
        # A junior title with explicitly senior responsibilities is still unsuitable.
        if has(r"(?:seeking|looking for|ищем|требуется)[^.;]{0,25}(?:" + SENIOR + ")", required):
            return reject("Описание требует старшего специалиста")
        role = 1.0 if python and backend else 0.92 if backend and junior else 0.85
        if ai:
            role = 0.8 if junior or intern else 0.65
        elif has(r"full.?stack", title):
            role = 0.9
        if ai_entry or analyst_entry or analyst_junior:
            role = 0.9
        skill_patterns = ANALYST_SKILLS if analyst else AI_SKILLS if ai_entry else SKILLS
        if data_engineering and ai_entry:
            skill_patterns = DATA_ENGINEERING_SKILLS
        found = tuple(name for name, pattern in skill_patterns.items() if has(pattern, text))
        # Skills in title / explicit key_skills have stronger evidence than incidental prose.
        strong = f"{title} {' '.join(v.skills)}"
        stack_units = sum(1.0 if has(skill_patterns[s], strong) else 0.5 for s in found)
        stack = min(1.0, stack_units / 5)
        exp = 1.0 if junior or intern or entry_level or analyst_entry else 0.45
        if analyst_junior:
            exp = 0.7
        if has(r"1.*3|1.*2|one.*two", experience) and not (junior or intern):
            exp = 0.4
        other = min(
            1.0,
            (0.5 if len(description) >= 150 else 0)
            + (
                0.5 if has(r"mentор|mentor|наставник|стажиров|intern|разработ|develop", text) else 0
            ),
        )
        components = {
            "role": role,
            "stack": stack,
            "experience": exp,
            "location": geo[0],
            "other": other,
        }
        score = max(0, min(100, round(sum(self.weights[k] * v for k, v in components.items()))))
        if (
            self.settings.salary_minimum is not None
            and v.salary_currency == self.settings.salary_currency
        ):
            top = v.salary_to if v.salary_to is not None else v.salary_from
            if top is not None and top < self.settings.salary_minimum:
                return reject("Указанная зарплата ниже настроенного порога")
        role_label = (
            "Data Analyst: начальная роль без обязательного опыта работы"
            if analyst_entry
            else "Data Analyst: junior, обязательность опыта работы не указана"
            if analyst_junior
            else "Data Engineering: стажировка или начальная роль"
            if data_engineering and ai_entry
            else "ML/AI/Data Science: стажировка или начальная роль"
            if ai_entry
            else "Инженерная роль"
        )
        reason = f"{role_label}; {geo[1]}; "
        fallback_stack = "не указан" if ai_entry or analyst else "частичное backend-пересечение"
        reason += "стек: " + (", ".join(found) if found else fallback_stack)
        if no_work:
            reason += "; опыт работы не обязателен (указано в вакансии)"
        elif junior or intern or entry_level or analyst_junior:
            reason += "; начинающий уровень, требования к опыту проверьте"
        else:
            reason += "; опыт требует проверки"
        if not description:
            reason += "; описание отсутствует"
        return Match(score, reason, True, found)
