from decimal import Decimal

import pytest
from pydantic import ValidationError

from jobradar.experience import accepts_no_work_experience
from jobradar.matching import Matcher
from jobradar.roles import is_data_analyst_role
from jobradar.search import SearchConfig


def test_support_is_not_backend_even_if_python_mentioned(settings, vacancy):
    job = vacancy.model_copy(
        update={"title": "Technical Support Engineer (L1/Frontline Support), APAC"}
    )
    assert not Matcher(settings, SearchConfig()).evaluate(job).eligible


@pytest.mark.parametrize(
    "title,experience,description",
    [
        ("Data Analyst Intern", None, "SQL, Excel, Power BI and statistics. Mentorship."),
        ("Junior Data Analyst", None, "SQL, Tableau, Excel. No work experience required."),
        ("Entry-level Data Analyst", None, "SQL, Excel, Power BI and statistics."),
        ("Аналитик данных", "noExperience", "SQL, Excel, статистика, визуализация данных."),
        ("Стажёр аналитик данных", None, "SQL, Excel, Power BI. Опыт учебных проектов."),
        ("Data Analyst", "0–1 years", "SQL, Excel and Tableau."),
        ("Junior Data Analyst", None, "One year academic experience in coursework projects."),
        ("Data Analyst Intern", None, "SQL. 1 year commercial experience preferred."),
        ("Data Analyst Intern", None, "Our company has 10 years of experience. SQL and Excel."),
        ("Junior Data Analyst", None, "Salary: 300000 KZT. Mentorship from senior analysts."),
    ],
)
def test_data_analyst_entry_without_backend(settings, vacancy, title, experience, description):
    v = vacancy.model_copy(
        update={
            "title": title,
            "experience_requirement": experience,
            "description": description,
            "skills": ["SQL", "Excel", "Power BI", "Statistics"],
        }
    )
    match = Matcher(settings, SearchConfig()).evaluate(v)
    assert match.eligible and match.score >= 70
    assert "Data Analyst" in match.reason and "SQL" in match.skills
    assert "FastAPI" not in match.skills


@pytest.mark.parametrize(
    "experience,description",
    [
        ("between1And3", "SQL and Excel. Mentorship."),
        ("От 1 года до 3 лет", "SQL and Excel."),
        (None, "Requires 1+ years of commercial experience with SQL."),
        (None, "Опыт работы от 6 месяцев. SQL, Excel."),
        (None, "At least one year as a data analyst. SQL."),
        (None, "SQL experience minimum 1 year; Python preferred."),
        (None, "Prior professional experience is required. SQL."),
        (None, "Требуется коммерческий опыт от года."),
        (None, "1 year SQL experience required, Python is preferred."),
        (None, "1 year work experience required, 2 years preferred."),
        (None, "No experience in Python required, 1 year commercial experience required."),
        (None, "Required 1 year experience and 2 years preferred."),
        (None, "No experience in Python required and 1 year work experience required."),
    ],
)
def test_data_analyst_rejects_required_work_even_junior(settings, vacancy, experience, description):
    v = vacancy.model_copy(
        update={
            "title": "Junior Data Analyst",
            "experience_requirement": experience,
            "description": description,
            "skills": ["SQL", "Excel"],
        }
    )
    assert not Matcher(settings, SearchConfig()).evaluate(v).eligible


@pytest.mark.parametrize(
    "title",
    [
        "Business Analyst Intern",
        "Junior Systems Analyst",
        "Financial Analyst Intern",
        "Sales Analyst Intern",
        "Product Analyst Intern",
    ],
)
def test_unrelated_analyst_is_not_data_analyst(title):
    assert not is_data_analyst_role(title)


@pytest.mark.parametrize(
    "location,description,country",
    [
        ("Remote", "SQL, Excel. Remote US only.", None),
        ("Remote", "SQL, Excel. Remote.", None),
        ("Astana", "SQL, Excel. Must reside in the EU.", "Kazakhstan"),
    ],
)
def test_data_analyst_requires_kazakhstan_access(settings, vacancy, location, description, country):
    v = vacancy.model_copy(
        update={
            "title": "Data Analyst Intern",
            "experience_requirement": None,
            "location": location,
            "description": description,
            "country": country,
        }
    )
    assert not Matcher(settings, SearchConfig()).evaluate(v).eligible


def test_no_experience_unknown_is_not_evidence():
    assert not accepts_no_work_experience("Data Analyst", None, "SQL and Excel.")
    assert accepts_no_work_experience(
        "Data Analyst", None, "SQL and Excel. No experience required."
    )
    assert not accepts_no_work_experience("Data Analyst", None, "Высшее образование не требуется.")
    assert not accepts_no_work_experience("Data Analyst", None, "SQL не обязателен.")
    assert accepts_no_work_experience("Аналитик данных", None, "Опыт работы не требуется.")


def test_strong_python_backend(settings, vacancy):
    match = Matcher(settings, SearchConfig()).evaluate(vacancy)
    assert match.eligible and 85 <= match.score <= 100
    assert "Python" in match.reason


@pytest.mark.parametrize(
    "title",
    [
        "Data Science Intern",
        "Junior Data Scientist",
        "Machine Learning Intern",
        "AI Research Intern",
        "NLP Intern",
        "Computer Vision Intern",
        "Стажёр Data Science",
        "Младший исследователь данных",
        "Стажер машинное обучение",
        "Graduate AI Engineer",
        "Entry-level ML Engineer",
    ],
)
def test_entry_ai_ds_without_backend_stack(settings, vacancy, title):
    v = vacancy.model_copy(
        update={
            "title": title,
            "experience_requirement": None,
            "description": "Python, pandas, NumPy, scikit-learn and statistics. Mentorship.",
            "skills": ["Python", "pandas", "NumPy", "scikit-learn", "Statistics"],
        }
    )
    match = Matcher(settings, SearchConfig()).evaluate(v)
    assert match.eligible and match.score >= 70
    assert "ML/AI/Data Science" in match.reason and "pandas" in match.skills
    assert "FastAPI" not in match.skills


@pytest.mark.parametrize(
    "title,experience,description,location,country",
    [
        ("Senior Data Scientist", None, "Python pandas statistics", "Astana", "Kazakhstan"),
        ("Data Scientist", "Mid-Senior", "Python pandas statistics", "Astana", "Kazakhstan"),
        ("Data Scientist", None, "Python pandas statistics", "Astana", "Kazakhstan"),
        ("ML Intern", None, "Minimum 5 years experience. Python.", "Astana", "Kazakhstan"),
        ("AI Trainer Intern", None, "Rate AI responses. Python", "Astana", "Kazakhstan"),
        ("Data Science Intern", None, "Python pandas statistics. Remote US only", "Remote", None),
        ("Data Science Intern", None, "Python pandas statistics. Remote", "Remote", None),
    ],
)
def test_ai_ds_still_rejects_wrong_level_role_and_geo(
    settings, vacancy, title, experience, description, location, country
):
    v = vacancy.model_copy(
        update={
            "title": title,
            "experience_requirement": experience,
            "description": description,
            "location": location,
            "country": country,
            "skills": [],
        }
    )
    assert not Matcher(settings, SearchConfig()).evaluate(v).eligible


def test_data_scientist_structured_entry_and_worldwide(settings, vacancy):
    v = vacancy.model_copy(
        update={
            "title": "Data Scientist",
            "experience_requirement": "Entry-level",
            "location": "Remote",
            "country": None,
            "skills": [],
            "description": "Remote worldwide. Python pandas scikit-learn statistics. Mentorship.",
        }
    )
    match = Matcher(settings, SearchConfig()).evaluate(v)
    assert match.eligible and match.score >= settings.storage_min_score


def test_sparse_data_science_intern_is_stored_but_not_auto_notified(settings, vacancy):
    v = vacancy.model_copy(
        update={
            "title": "Data Science Intern",
            "skills": [],
            "description": None,
            "experience_requirement": None,
        }
    )
    match = Matcher(settings, SearchConfig()).evaluate(v)
    assert (
        match.eligible and settings.storage_min_score <= match.score < settings.min_relevance_score
    )
    assert "backend" not in match.reason and "стек: не указан" in match.reason


@pytest.mark.parametrize(
    "title",
    [
        "Python Backend Intern",
        "Software Engineering Intern",
        "Junior AI Engineer",
        "ML Engineer Intern",
        "Junior Data Engineer",
        "Junior Full Stack Python Developer",
    ],
)
def test_entry_roles(settings, vacancy, title):
    match = Matcher(settings, SearchConfig()).evaluate(vacancy.model_copy(update={"title": title}))
    assert match.eligible and match.score >= 70


@pytest.mark.parametrize(
    "title",
    [
        "Senior Python Developer",
        "Staff Engineer",
        "Principal Engineer",
        "Lead Python Backend",
        "Engineering Manager",
        "Python Architect",
        "Middle Python Developer",
        "Менеджер продаж Python",
        "Junior Java Developer",
    ],
)
def test_excluded_roles(settings, vacancy, title):
    v = vacancy.model_copy(update={"title": title, "description": "Java spring", "skills": []})
    assert not Matcher(settings, SearchConfig()).evaluate(v).eligible


@pytest.mark.parametrize(
    "description",
    [
        "Requires 3+ years of commercial experience with Python.",
        "Опыт коммерческой разработки от 3 лет. Python.",
        "Python experience: minimum 5 years.",
        "Ищем senior Python разработчика.",
    ],
)
def test_description_overrides_junior_title(settings, vacancy, description):
    assert (
        not Matcher(settings, SearchConfig())
        .evaluate(vacancy.model_copy(update={"description": description}))
        .eligible
    )


@pytest.mark.parametrize(
    "description",
    [
        "Experience 1–2 years. Python backend.",
        "Опыт работы от 1 года до 3 лет. Python.",
        "Our company is 10 years old. We develop Python services. No experience required.",
        "Python; 3 years experience preferred.",
        "Python experience from 1 to 3 years.",
    ],
)
def test_accessible_experience(settings, vacancy, description):
    v = vacancy.model_copy(
        update={"description": description, "experience_requirement": "От 1 года до 3 лет"}
    )
    assert Matcher(settings, SearchConfig()).evaluate(v).eligible


@pytest.mark.parametrize(
    "location,description,country,allowed",
    [
        ("New York", "Remote US only", None, False),
        ("Remote", "Python backend, remote", None, False),
        ("London", "UK-based remote", None, False),
        ("Remote", "Remote worldwide. Python.", None, True),
        ("Remote", "Remote from Kazakhstan. Python.", None, True),
        ("Astana", "Must reside in the EU. Python.", "Kazakhstan", False),
        ("Almaty", "Python backend", "Kazakhstan", True),
        ("Karaganda", "Python backend", "Kazakhstan", True),
    ],
)
def test_location(settings, vacancy, location, description, country, allowed):
    v = vacancy.model_copy(
        update={
            "location": location,
            "description": description,
            "country": country,
            "employment_format": "Remote",
        }
    )
    assert Matcher(settings, SearchConfig()).evaluate(v).eligible is allowed


def test_missing_description_and_salary(settings, vacancy):
    v = vacancy.model_copy(update={"description": None, "salary_from": None, "salary_to": None})
    match = Matcher(settings, SearchConfig()).evaluate(v)
    assert match.eligible and 0 <= match.score <= 100
    assert "описание отсутствует" in match.reason


def test_salary_optional_and_currency_specific(settings, vacancy):
    settings.salary_minimum, settings.salary_currency = 300_000, "KZT"
    matcher = Matcher(settings, SearchConfig())
    assert matcher.evaluate(vacancy).eligible
    assert not matcher.evaluate(
        vacancy.model_copy(
            update={
                "salary_currency": "KZT",
                "salary_to": Decimal(200_000),
            }
        )
    ).eligible
    assert matcher.evaluate(
        vacancy.model_copy(
            update={
                "salary_currency": "USD",
                "salary_to": Decimal(1000),
            }
        )
    ).eligible


def test_weights_and_score_boundaries(settings, vacancy):
    for component in ("role", "stack", "experience", "location", "other"):
        weights = {k: 100 if k == component else 0 for k in SearchConfig().weights}
        assert 0 <= Matcher(settings, SearchConfig(weights=weights)).evaluate(vacancy).score <= 100
    with pytest.raises(ValidationError):
        SearchConfig(weights={"role": 101})
