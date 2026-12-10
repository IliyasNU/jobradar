from decimal import Decimal

import pytest
from pydantic import ValidationError

from jobradar.matching import Matcher
from jobradar.search import SearchConfig


def test_strong_python_backend(settings, vacancy):
    match = Matcher(settings, SearchConfig()).evaluate(vacancy)
    assert match.eligible and 85 <= match.score <= 100
    assert "Python" in match.reason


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
