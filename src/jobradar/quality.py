"""Deterministic content-quality rules shared by parsers, the matcher and deduplication.

Rules only use text that a source actually provided. They never invent a company,
location, salary, experience or date; unknown values remain unknown.
"""

import hashlib
import re
import unicodedata

# Sources that publish structured, employer-owned postings rank before aggregators,
# community channels and search-index snippets when the same job is seen twice.
STRUCTURED_KINDS = ("greenhouse", "lever", "ashby", "smartrecruiters", "wordpress", "hh")
SOURCE_LABELS = {
    "greenhouse": "Greenhouse",
    "lever": "Lever",
    "ashby": "Ashby",
    "smartrecruiters": "SmartRecruiters",
    "wordpress": "Карьерный сайт",
    "hh": "HeadHunter",
    "himalayas": "Himalayas",
    "jobicy": "Jobicy",
    "youngjunior": "Young&Junior",
    "rss": "RSS",
    "telegram": "Telegram",
    "linkedin_search": "LinkedIn (поисковый индекс)",
}


def source_kind(source: str) -> str:
    return source.split(":", 1)[0]


def source_rank(source: str) -> int:
    kind = source_kind(source)
    if kind in STRUCTURED_KINDS:
        return 0
    if kind in ("himalayas", "jobicy", "rss", "youngjunior"):
        return 1
    if kind == "telegram":
        return 2
    return 3


def source_label(source: str, company: str | None = None) -> str:
    kind = source_kind(source)
    label = SOURCE_LABELS.get(kind, kind)
    detail = source.split(":", 1)[1] if ":" in source else None
    if kind == "rss" and detail == "habr_career":
        return "Хабр Карьера (RSS)"
    if kind in STRUCTURED_KINDS and kind != "hh" and company:
        return f"{label} · {company}"
    if detail and kind not in STRUCTURED_KINDS:
        return f"{label} · {detail}"
    return label


# Aggregators whose terms ask for visible attribution with a link back.
SOURCE_HOMES = {
    "youngjunior": "https://youngjunior.ru",
    "himalayas": "https://himalayas.app",
    "jobicy": "https://jobicy.com",
    "rss:habr_career": "https://career.habr.com",
}


def source_home(source: str) -> str | None:
    return SOURCE_HOMES.get(source) or SOURCE_HOMES.get(source_kind(source))


def _has(pattern: str, text: str) -> bool:
    return bool(re.search(pattern, text, re.I))


HASHTAG = re.compile(r"#[\w-]+", re.U)
RESUME = (
    r"#(?:резюме|ищу_?работу|ищуработу|resume|cv|opentowork|lookingforjob|ищу)\b|"
    r"\bищу (?:работу|вакансию|стажировку|подработку)|\bв поиске работы\b|"
    r"\b(?:open to work|looking for (?:a |an )?(?:job|work|position|internship|opportunit))|"
    r"\b(?:my|моё|мое) (?:resume|cv|резюме)\b|рассмотрю (?:предложения|вакансии)|"
    r"\bищ(?:у|ет)\s+(?:работу|вакансию|стажировку|подработку|первую работу)|"
    r"#(?:кандидат|candidate|ищу_стажировку|ищустажировку)\b"
)
# Explicit signs of a real opening; soft advertising/event wording needs their absence.
JOB_MARKERS = (
    r"зарплат|оклад|заработн|\bзп\b|обязанност|responsibilit|salary|\bвакансия\b|"
    r"\bvacancy\b|we.?re hiring|\bhiring\b|ищем в команду|в нашу команду|в штат|"
    r"оформлени\w* по тк|откликнуться|apply (?:now|here|via)|присылайте резюме|"
    r"отправляйте резюме|send (?:your )?(?:cv|resume)"
)
SOFT_ADVERT = (
    r"\bнабор на (?:программу|курс\w*|обучение|поток|интенсив)(?!\s+стажиров)|"
    r"при[её]м заявок на (?:обучение|курс\w*|программу обучения)|"
    r"бесплатн\w+ обучени\w*|грант\w* на обучение|старт (?:курса|потока|обучения)|"
    r"\b(?:course|training program(?:me)?|bootcamp) (?:registration|applications) (?:is |are )?open"
)
EVENT_NOUN = (
    r"хакатон|hackathon|митап|meetup|вебинар|webinar|конференц|conference|воркшоп|"
    r"workshop|demo\s?day|мастер.?класс|master.?class|лекци|\bфорум|\bforum\b|"
    r"ярмарк\w* ваканс|job fair|career fair|день открытых дверей|open day|\bama\b"
)
EVENT_ACTION = (
    r"регистрац|зарегистр|\bregist|приглаша|\binvit|состоится|пройд[её]т|will take place|"
    r"присоединяйтесь|join us|спикер|speaker|участ|жд[её]м вас|приходи"
)
ADVERT = (
    r"#(?:реклама|ad|ads|промо|promo|sponsored|партнер|партнёр)\b|\bпромокод|"
    r"\bскидк[аиуе]\b|\bзаписаться на (?:курс|обучение|интенсив|вебинар)|"
    r"\bнабор на (?:курс|обучение|поток|интенсив)|\bонлайн[- ]курс|"
    r"\b(?:бесплатн\w+|платн\w+) (?:курс|вебинар|урок|интенсив|марафон)|"
    r"\bbootcamp\b|\bбуткемп|\bобучение с (?:нуля|трудоустройством)|"
    r"гаранти\w+ трудоустройств|стоимость обучения|\bcourse (?:enrollment|starts)|"
    r"\benroll (?:now|today)"
)
NEWS = (
    r"#(?:новост\w*|news|digest|дайджест|event|events|ивент|митап|meetup|анонс|"
    r"мероприяти\w*|конференци\w*|хакатон|hackathon)\b"
)
NEWS_TITLE = (
    r"^\W*(?:новост|news\b|дайджест|digest\b|анонс\b|митап|meetup\b|конференци|conference\b|"
    r"хакатон|hackathon\b|вебинар|webinar\b|ивент\b|мероприяти|итоги\b|поздравля|"
    r"ask me anything\b|ama\s+(?:session\b|#)|"
    r"приглашаем (?:на|вас на) (?:митап|встреч|конференц|вебинар|мероприят))"
)
CLOSED = (
    r"вакансия (?:уже )?(?:закрыта|неактуальна)|набор (?:уже )?закрыт|позиция закрыта|"
    r"\b(?:upd|update|апд)\s*[:.]?\s*(?:вакансия )?закрыт|#закрыто\b|#closed\b|"
    r"\[(?:closed|закрыто)\]|\((?:closed|закрыто)\)|"
    r"\b(?:position|vacancy|role|job) (?:is |has been )?(?:now )?(?:closed|filled)\b|"
    r"\bno longer (?:accepting|available|hiring)\b|\bhiring (?:is )?closed\b"
)
# Contract "AI training" gigs and data-labelling are not software-engineering roles.
GIG_TITLE = (
    r"\b(?:ai|llm|model) (?:trainer|training|tutor)\b|\bannotat(?:or|ion)\b|\brlhf\b|"
    r"\b(?:data|search|ads?|internet) (?:rater|evaluator|assessor)\b|\btranscri(?:ber|ption)|"
    r"\b(?:ai|coding) tasks?\b|\bprompt (?:writer|engineer(?:ing)? contractor)\b|"
    r"\bopen[- ]source contribut|\bgithub contributor\b|\bразметчик|\bразметк[аи] данных"
)
# The same gigs often carry an engineering title; their descriptions say what the work is.
GIG_TEXT = (
    r"\bai[- ]training (?:project|work|tasks?|platform)\b|"
    r"\bhelp train next[- ]generation ai\b|\bpaid per (?:accepted |approved )?task\b|"
    r"\bdata (?:annotation|labell?ing) project\b|"
    r"\bimprove how (?:advanced |frontier )?ai (?:systems|models) (?:reason|write code)"
)
UNSTRUCTURED_KINDS = ("telegram", "rss")


def non_vacancy_reason(title: str, description: str | None, source: str = "") -> str | None:
    """Return a reason when the item is not an open vacancy, else None."""
    text = description or ""
    head = f"{title}\n{text[:400]}"
    hashtags = " ".join(HASHTAG.findall(text[:3000]))
    unstructured = source_kind(source) in UNSTRUCTURED_KINDS
    if _has(CLOSED, f"{title}\n{text[:3000]}"):
        return "Вакансия закрыта"
    if _has(GIG_TITLE, title) or _has(GIG_TEXT, text[:1500]):
        return "Разовая разметка/обучение моделей, не инженерная вакансия"
    if _has(RESUME, title) or (unstructured and (_has(RESUME, head) or _has(RESUME, hashtags))):
        return "Резюме или поиск работы, не вакансия"
    intro = text.splitlines()[0] if text else ""
    if source == "telegram" and _has(r"подборка (?:вакансий|стажировок)", intro):
        return "Подборка разных позиций без общей локации"
    if _has(NEWS_TITLE, title) or (
        unstructured and (_has(NEWS, hashtags) or _has(NEWS_TITLE, intro))
    ):
        return "Новость или мероприятие, не вакансия"
    if unstructured and (_has(ADVERT, head) or _has(ADVERT, hashtags)):
        return "Реклама или платный курс, не вакансия"
    if unstructured and not _has(JOB_MARKERS, text[:3000]):
        if _has(EVENT_NOUN, head) and _has(EVENT_ACTION, f"{title}\n{text[:1500]}"):
            return "Новость или мероприятие, не вакансия"
        if _has(SOFT_ADVERT, f"{title}\n{text[:1500]}"):
            return "Набор на обучение или курс, не вакансия"
    return None


# --- geography -------------------------------------------------------------------

ASTANA = r"\bastana\b|астан[аеуы]|нур.?султан"
ALMATY = r"\balmaty\b|алмат[аыи]"
KAZAKHSTAN = r"\bkazakhstan\b|казахстан"
REGIONAL_CITY = re.compile(
    r"\b(?:шымкент|shymkent|караганда|karaganda|atyrau|атырау|актобе|aktobe|актау|aktau|"
    r"павлодар|pavlodar|костанай|kostanay|усть-каменогорск|oskemen|семей|semey|"
    r"уральск|uralsk|кызылорда|kyzylorda|тараз|taraz)\b",
    re.I,
)
OTHER_PLACES = (
    r"москв|moscow|санкт|петербург|petersburg|росси|russia|\bрф\b|ташкент|tashkent|узбекистан|"
    r"uzbekistan|бишкек|bishkek|кыргызстан|kyrgyzstan|минск|minsk|беларус|belarus|тбилиси|"
    r"tbilisi|грузи|georgia|баку|\bbaku\b|азербайджан|azerbaijan|ереван|yerevan|армени|armenia|"
    r"\busa\b|united states|\bсша\b|europe|европ|\buk\b|london|лондон|dubai|дубай|"
    r"кипр|cyprus|сербия|serbia|turkey|турци|india|индия|poland|польш|germany|германи"
)
FOREIGN_PLACES = (
    OTHER_PLACES + r"|\bus\b|\bu\.s\.|canada|mexico|brazil|argentina|latam|latin america|"
    r"\bemea\b|\bapac\b|americas|spain|france|netherlands|ireland|portugal|italy|"
    r"sweden|finland|norway|denmark|switzerland|austria|romania|ukraine|philippines|"
    r"pakistan|nigeria|singapore|japan|australia|new zealand|israel|egypt|south africa|"
    r"united kingdom|england|berlin|paris|amsterdam|warsaw|madrid|lisbon|toronto|"
    r"new york|san francisco|seattle|austin|texas|california"
)
# "Worldwide" proves access only when it is about who can work/apply remotely,
# not "our customers worldwide".
WORLD = (
    r"(?:worldwide|globally|anywhere(?:\s+in\s+the\s+world)?\b|any\s+country|"
    r"из\s+любой\s+страны|по\s+всему\s+миру)"
)
WORLDWIDE_REMOTE = (
    # "Remote worldwide", "Remote (anywhere)", "удалённо из любой страны".
    rf"(?:remote|удал[её]нн?\w*|work)(?:\s+(?:работа|work|job|position|role))?"
    rf"[\s,:()\-–—/]*(?:from\s+|из\s+)?{WORLD}|"
    # Hiring words may sit further away: "we hire candidates worldwide".
    rf"(?:\bhire|hiring|candidates?|applicants?|open\s+to|eligible|принима\w+)[^.;\n]{{0,40}}{WORLD}|"
    r"(?:worldwide|anywhere in the world|из любой страны)[\s,:()\-–—/]*(?:remote|удал[её]н)"
)


def worldwide_remote(text: str) -> bool:
    return _has(WORLDWIDE_REMOTE, text)


def names_foreign_place(location: str) -> bool:
    """An explicit location outside Kazakhstan with no worldwide/Kazakhstan access."""
    if _has(ASTANA + "|" + ALMATY + "|" + KAZAKHSTAN, location):
        return False
    if _has(r"worldwide|anywhere|global|любой стран|по всему миру", location):
        return False
    return _has(FOREIGN_PLACES, location)


LOCATION_LINE = re.compile(
    r"^\W*(?:локация|город|location|местоположение|место работы|офис|office|📍)\W*(.*)$",
    re.I | re.M,
)
# Organisation names that contain a city but do not locate a vacancy by themselves.
GEO_NOISE = re.compile(r"astana\s*hub|астана\s*хаб|astana it university|\baitu\b", re.I)


def detect_location(text: str) -> tuple[str | None, str | None]:
    """Return (location, country) from explicit text, or (None, None) when unknown."""
    cleaned = GEO_NOISE.sub(" ", text)
    for match in LOCATION_LINE.finditer(cleaned[:5000]):
        line = match.group(1).strip()[:200]
        if not line:
            continue
        if _has(ASTANA, line):
            return "Astana", "Kazakhstan"
        if _has(ALMATY, line):
            return "Almaty", "Kazakhstan"
        if _has(KAZAKHSTAN, line):
            return "Kazakhstan", "Kazakhstan"
        if _has(OTHER_PLACES, line):
            # An explicit non-Kazakhstan location must not be overridden by a passing mention.
            return line, None
        if city := REGIONAL_CITY.search(line):
            return city[0].title(), "Kazakhstan"
    if _has(ASTANA, cleaned):
        return "Astana", "Kazakhstan"
    if _has(ALMATY, cleaned):
        return "Almaty", "Kazakhstan"
    if _has(KAZAKHSTAN, cleaned):
        return "Kazakhstan", "Kazakhstan"
    return None, None


# --- deduplication ---------------------------------------------------------------

COMPANY_SUFFIX = re.compile(
    r"\b(?:inc|llc|llp|ltd|limited|gmbh|corp|corporation|co|plc|sa|bv|ag|тoo|too|тоо|ао|"
    r"оао|зао|ип)\b\.?",
    re.I,
)
TITLE_NOISE = re.compile(
    r"\b(?:remote|удал[её]нно?|hybrid|гибрид|onsite|f/m/d|m/w/d|m/f/d|all genders|"
    r"full[- ]time|part[- ]time)\b",
    re.I,
)


def normalize_text(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).lower().replace("ё", "е")
    value = HASHTAG.sub(" ", value)
    value = re.sub(r"https?://\S+", " ", value)
    value = re.sub(r"[^\w]+", " ", value, flags=re.U)
    return " ".join(value.split())


def normalize_company(value: str) -> str:
    return normalize_text(COMPANY_SUFFIX.sub(" ", value))


def normalize_title(value: str) -> str:
    return normalize_text(TITLE_NOISE.sub(" ", value))


def fingerprint(
    source: str, title: str, company: str | None, description: str | None
) -> str | None:
    """Stable cross-source identity of the same posting; None when evidence is too weak."""
    if company and normalize_company(company) and normalize_title(title):
        key = f"c|{normalize_company(company)}|{normalize_title(title)}"
    elif source_kind(source) in UNSTRUCTURED_KINDS and description:
        text = normalize_text(description)
        if len(text) < 80:
            return None
        key = f"t|{text[:500]}"
    else:
        # Title-only matching ("Python Developer") would merge unrelated employers.
        return None
    return hashlib.sha256(key.encode()).hexdigest()[:40]
