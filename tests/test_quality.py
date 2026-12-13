import pytest

from jobradar.matching import Matcher
from jobradar.providers.telegram_channels import pick_title
from jobradar.quality import (
    detect_location,
    fingerprint,
    non_vacancy_reason,
    source_label,
    source_rank,
)
from jobradar.search import SearchConfig


@pytest.mark.parametrize(
    "title,description,source,reason",
    [
        ("Ищу работу Python junior", "Резюме: 1 год опыта", "telegram", "Резюме"),
        ("Python Developer", "#резюме\nОпыт: FastAPI", "telegram", "Резюме"),
        ("Набор на курс Python", "Онлайн-курс с трудоустройством, промокод", "telegram", "Реклама"),
        ("Junior Python", "#реклама Скидка 50% на буткемп", "telegram", "Реклама"),
        ("Дайджест IT-событий недели", "Митап в Астане", "telegram", "Новость"),
        ("Python developer", "#news #meetup Python Astana", "telegram", "Новость"),
        (
            "AI Research Intern",
            "🔴 Ask Me Anything Session #39\nGuest: AI Research Intern",
            "telegram",
            "Новость",
        ),
        ("Junior Python Developer [closed]", "FastAPI", "greenhouse:x", "закрыта"),
        ("Junior Python Developer", "UPD: вакансия закрыта, спасибо", "telegram", "закрыта"),
        ("AI Trainer (Python)", "Remote contract", "himalayas", "разметка"),
        ("Data Annotator", "Labeling", "himalayas", "разметка"),
        (
            "Junior Machine Learning Engineer",
            "We are looking for experts to contribute to an AI training project. "
            "Pay is per accepted task.",
            "himalayas",
            "разметка",
        ),
    ],
)
def test_non_vacancy_classifier(title, description, source, reason):
    result = non_vacancy_reason(title, description, source)
    assert result is not None and reason.lower() in result.lower()


@pytest.mark.parametrize(
    "title,description,source",
    [
        (
            "Junior Python Backend Developer",
            "Python, FastAPI. Курсы английского за счёт компании.",
            "greenhouse:x",
        ),
        ("Стажёр Python", "Обучение и менторство, офис в Астане.", "telegram"),
        ("Machine Learning Engineer", "Train and deploy models for our product.", "jobicy"),
        ("Backend Intern", "Help us build the AI platform; you will train models.", "lever:x"),
    ],
)
def test_real_vacancies_are_not_rejected(title, description, source):
    assert non_vacancy_reason(title, description, source) is None


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Локация: Астана\nКомпания в Алматы", ("Astana", "Kazakhstan")),
        ("📍 Алматы, гибрид", ("Almaty", "Kazakhstan")),
        ("Город: Ташкент\nОфис партнёров в Астане", ("Ташкент", None)),
        ("Резидент Astana Hub ищет Python-разработчика, удалённо", (None, None)),
        ("Remote. Candidates from Kazakhstan welcome", ("Kazakhstan", "Kazakhstan")),
        ("Remote, anywhere", (None, None)),
    ],
)
def test_detect_location_prefers_explicit_line_and_ignores_org_names(text, expected):
    assert detect_location(text) == expected


def test_fingerprint_matches_same_posting_across_sources_only_with_evidence():
    ats = fingerprint(
        "greenhouse:canonical", "Junior Python Engineer (Remote)", "Canonical Ltd", None
    )
    feed = fingerprint("himalayas", "Junior Python Engineer", "Canonical", "other text")
    channel = fingerprint("telegram", "junior python engineer — full-time", "CANONICAL", "x")
    assert ats == feed == channel and len(ats) == 40
    assert fingerprint("himalayas", "Junior Python Engineer", "Other Co", None) != ats
    # No company: only long unstructured text can identify a repost.
    assert fingerprint("greenhouse:x", "Python Developer", None, "long text " * 20) is None
    assert fingerprint("telegram", "Python Developer", None, "short") is None
    post = "Ищем Junior Python разработчика в Астане. FastAPI, PostgreSQL, Docker. " * 2
    assert fingerprint("telegram", "a", None, post) == fingerprint(
        "telegram", "b", None, post + " #python https://t.me/x/1"
    )


def test_source_rank_and_labels():
    assert source_rank("greenhouse:wolt") == 0 < source_rank("himalayas") < source_rank("telegram")
    assert source_rank("telegram") < source_rank("linkedin_search")
    assert source_label("greenhouse:wolt", "Wolt") == "Greenhouse · Wolt"
    assert source_label("rss:habr_career") == "Хабр Карьера (RSS)"
    assert source_label("himalayas") == "Himalayas"


@pytest.mark.parametrize(
    "lines,expected",
    [
        (
            ["🔥 Горячая вакансия!", "Вакансия: Junior Python Developer", "Компания: X"],
            "Junior Python Developer",
        ),
        (
            ["Мы — финтех-стартап из Астаны", "Python Backend Intern", "FastAPI"],
            "Python Backend Intern",
        ),
        (["Position — Data Engineer (junior)", "Almaty"], "Data Engineer (junior)"),
        (["Стажёр", "Должность: Аналитик данных", "Алматы"], "Стажёр Аналитик данных"),
        (["Internship", "Data Engineer", "Астана"], "Internship Data Engineer"),
        (
            ["Должность: Младший IT-специалист", "Наставничество от разработчика Python"],
            "Младший IT-специалист",
        ),
    ],
)
def test_telegram_title_prefers_labelled_role(lines, expected):
    assert pick_title(lines) == expected


@pytest.mark.parametrize(
    "location,country,description,employment,expected",
    [
        ("Astana", "Kazakhstan", "", None, "Астана"),
        ("Almaty, Kazakhstan", "Kazakhstan", "", None, "Алматы"),
        ("Shymkent", "Kazakhstan", "", None, "Казахстан"),
        ("Remote", None, "Remote from Kazakhstan is welcome", "Remote", "удалённая"),
        ("Remote, Global", None, "", None, "удалённая"),
    ],
)
def test_geography_priority_order(
    settings, vacancy, location, country, description, employment, expected
):
    matcher = Matcher(settings, SearchConfig())
    row = vacancy.model_copy(
        update={
            "location": location,
            "country": country,
            "employment_format": employment,
            "description": f"{vacancy.description} {description}",
        }
    )
    result = matcher.evaluate(row)
    assert result.eligible and expected in result.reason


def test_geography_scores_follow_owner_priority(settings, vacancy):
    matcher = Matcher(settings, SearchConfig())

    def score(**update):
        return matcher.evaluate(vacancy.model_copy(update=update)).score

    astana = score(location="Astana", country="Kazakhstan")
    almaty = score(location="Almaty", country="Kazakhstan")
    remote = score(
        location="Remote",
        country=None,
        employment_format="Remote",
        description=f"{vacancy.description} Fully remote, worldwide.",
    )
    assert astana > almaty > remote


def test_source_level_above_entry_is_rejected(settings, vacancy):
    matcher = Matcher(settings, SearchConfig())
    for level in ("Senior", "Director", "Mid-Senior level"):
        result = matcher.evaluate(vacancy.model_copy(update={"experience_requirement": level}))
        assert not result.eligible
    for level in ("Entry-level", "Internship", "Junior", "Mid-level, Entry-level"):
        assert matcher.evaluate(
            vacancy.model_copy(update={"experience_requirement": level})
        ).eligible
