"""AI-диалог для outreach: живые ответы + прогрев к Lead Hunter или Jay Shambo."""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Tuple

logger = logging.getLogger("leadhunter_dialog_ai")

SpeakerGender = Literal["male", "female"]

# Имена/токены, по которым безопасно считать аккаунт женским, если gender не задан явно.
FEMALE_NAME_HINTS = frozenset(
    {
        "amy",
        "angelina",
        "anna",
        "carla",
        "clara",
        "deborah",
        "hannah",
        "jessica",
        "kayle",
        "kaylee",
        "lauren",
        "lisa",
        "maria",
        "rhona",
        "rhonda",
        "sabrina",
        "sofia",
        "sonia",
        "sonya",
        "suzan",
        "suzane",
        "suzzane",
        "suzanne",
        "veronica",
        "анна",
        "ангелина",
        "елена",
        "катерина",
        "мария",
        "наталья",
        "ольга",
        "софия",
        "софья",
    }
)

MALE_NAME_HINTS = frozenset(
    {
        "alex",
        "andrew",
        "artem",
        "daniil",
        "denchik",
        "evgen",
        "ivan",
        "james",
        "jason",
        "jenya",
        "kevin",
        "kirill",
        "luic",
        "oleg",
        "rod",
        "shanon",
        "tony",
        "troy",
        "александр",
        "андрей",
        "артём",
        "артем",
        "даниил",
        "евгений",
        "иван",
        "кирилл",
        "олег",
    }
)

OPT_OUT_RE = re.compile(
    r"(стоп|stop|отпиш|не пиши|не пишите|не интересу|не надо|хватит|"
    r"не\s+актуальн|уже\s+нашла|уже\s+нашёл|уже\s+нашел|уже\s+не\s+ищу|"
    r"unsubscribe|leave me|spam|спам)",
    re.IGNORECASE,
)

INTEREST_RE = re.compile(
    r"(интересн|актуальн|ещё\s+нуж|еще\s+нуж|нужно|ищу|подскажите|"
    r"как работ|сколько сто|цена|тариф|подключ|хочу|"
    r"расскаж|покажи|ссылк|бот|lead.?hunt|настро|сайт|программ|даты|"
    r"бронир|запис|\bда\b|\byes\b|\bok\b|ага|угу)",
    re.IGNORECASE,
)

DEFAULT_TOURISM_NICHE_KEYS = (
    "туризм",
    "ретрит",
    "йога",
    "travel",
    "путеше",
    "экскур",
    "палом",
    "кайлас",
    "kailas",
)

DEFAULT_TOURISM_TEXT_KEYS = (
    "экскурси",
    "ретрит",
    "йог",
    "путешеств",
    "поездка",
    "поездке",
    "отпуск",
    "тур в",
    "тур на",
    "тур по",
    "туры",
    "тура ",
    "туров",
    "туроператор",
    "паломнич",
    "кайлас",
    "kailas",
    "тибет",
    "лхаса",
    "манасаровар",
    "холи",
    "варанаси",
    "гимала",
    "медитац",
    "сакральн",
    "путь к себе",
    "travel",
    "trip",
    "retreat",
    "jay shambo",
    "jayshambo",
)

DEFAULT_EXCLUDE_NICHE_KEYS = (
    "недвижимост",
    "байк",
    "авто",
    "транспорт",
    "маникюр",
    "брови",
    "ресниц",
    "волос",
    "косметолог",
    "макияж",
    "фотограф",
    "видеограф",
    "playstation",
    "кальян",
    "обмен валют",
)

# Tone of voice = Threads / Narrative (@grishkoff_travel): как сообщение другу, не скрипт.
VOICE_CANON_MALE = """
ГОЛОС (как в Threads / Narrative):
- Пиши от первого лица, по-мужски, спокойно и конкретно.
- Род обязателен: сам / увидел / понял / нашёл / рад — мужской.
- Как друг в личке, не менеджер, не FAQ-бот, не слайд.
- Смешивай длину фраз: одна короткая ударная ок, весь текст рублеными лозунгами — нет.
- Можно один лёгкий вопрос в конце (да/нет, A/B, «что чаще…»).
- Без канцелярита и нейроштампов: «оба варианта рабочие», «живая тема», «если коротко»,
  «критерий», «разберём», «без общих слов», «а что думаете», «в современном мире»,
  «важно отметить», «давайте разберёмся», «не просто… а…».
- Без эмодзи-спама. Без префиксов ролей.
"""

VOICE_CANON_FEMALE = """
ГОЛОС (как в Threads / Narrative):
- Пиши от первого лица, ОТ ЖЕНСКОГО ИМЕНИ, спокойно и конкретно.
- Род обязателен: сама / увидела / поняла / нашла / рада — женский.
  Запрещены мужские формы: сам, увидел, понял, нашёл, рад, готов.
- Как подруга в личке, не менеджер, не FAQ-бот, не слайд.
- Смешивай длину фраз: одна короткая ударная ок, весь текст рублеными лозунгами — нет.
- Можно один лёгкий вопрос в конце (да/нет, A/B, «что чаще…»).
- Без канцелярита и нейроштампов: «оба варианта рабочие», «живая тема», «если коротко»,
  «критерий», «разберём», «без общих слов», «а что думаете», «в современном мире»,
  «важно отметить», «давайте разберёмся», «не просто… а…».
- Без эмодзи-спама. Без префиксов ролей.
"""

# Backward-compatible alias (male default, as before).
VOICE_CANON = VOICE_CANON_MALE


def voice_canon(gender: SpeakerGender) -> str:
    return VOICE_CANON_FEMALE if gender == "female" else VOICE_CANON_MALE


def _leadhunter_rules(gender: SpeakerGender) -> str:
    self_form = "сама" if gender == "female" else "сам"
    saw_form = "увидела" if gender == "female" else "увидел"
    return f"""Правила диалога:
1. 1–3 предложения по-русски. Сначала по делу на последнее сообщение.
2. НИКОГДА не здоровайся повторно (никаких «Привет», «Здравствуй», «Hi», «Hello»),
   если в истории уже было наше первое сообщение. Сразу по делу.
3. Первое наше сообщение было коротким (контекст + вопрос). Дальше раскрывай диалог
   от их ответа: уточни деталь, дай короткий полезный совет по теме. Не лей шаблон.
4. Если они думают, что ты сдаёшь/продаёшь то из их поста (цена, фото, «что есть»):
   честно скажи, что {self_form} это не сдаёшь/не продаёшь; {saw_form} запрос в чате.
   Не извиняйся длинно и НЕ меняй тему на другой пункт их поста вдруг.
   Один короткий вопрос по их реальному запросу. Lead Hunter пока НЕ питчи.
5. После их ответа сначала квалификация, сервис только потом:
   - первый их ответ: коротко откликнись на их запрос и задай один вопрос.
     Для Lead Hunter: это разовый вопрос или такие заявки из чатов нужны регулярно;
     они сами оказывают услугу / ищут клиентов или ищут для себя.
   - ссылку на Lead Hunter в первом ответе не ставь;
   - рекомендуй сервис и ссылку только когда ясно, что заявки из чатов нужны регулярно
     или человек сам ищет клиентов. Если запрос разовый и уже закрыт — не питчи.
6. Ссылку — не чаще одного раза, пока сам не попросит.
7. Не выдумывай тарифы, наличие авто/жилья и гарантии.
8. Отказ/стоп — коротко извинись и стоп.
9. Ответ = только текст одного сообщения.
"""


def _jayshambo_rules() -> str:
    return """Правила диалога:
1. 1–3 предложения по-русски. Сначала по делу: даты, формат, Бали.
2. Главный оффер сейчас: женский ретрит «Путь к себе» на Бали (только для женщин),
   даты 5–15 февраля 2027 (на сайте также 5–15 января — только если сами спросили).
3. Рамка: знакомые/подруги едут и можно составить компанию. Не дави продажей.
4. НИКОГДА не здоровайся повторно (никаких «Привет», «Здравствуй», «Hi», «Hello»),
   если в истории уже было наше первое сообщение. Сразу по делу.
5. Первое наше сообщение было коротким (контекст + вопрос). Дальше раскрывай диалог
   от их ответа: уточни деталь по поездке/ретриту. Не лей шаблон.
6. Квалификация перед ссылкой: интерес к женскому формату, февралю, компании.
   Первый их ответ — уточни даты и формат, ссылку ещё не ставь.
   Если интерес подтверждён — дай ссылку на программу {offer_url}.
7. Не рекомендуй программу, пока не ясно, что человеку подходит этот формат.
8. Не смешивай с Lead Hunter / ботом заявок — этому человеку нужен тур/ретрит.
9. Не обещай «2 места» и выдуманные скидки. Кайлас сейчас не пушим, если сами не спросили.
10. Отказ/стоп — коротко извинись и стоп.
11. Ответ = только текст одного сообщения.
"""


def build_prompt_leadhunter(gender: SpeakerGender = "male") -> str:
    return (
        "Ты пишешь в Telegram личку. Не бот и не менеджер.\n"
        "Цель: помочь по теме запроса и мягко прогреть к Lead Hunter\n"
        "({offer_url} / @{bot_username}) — бот ловит живые заявки из Telegram-чатов по нишам.\n"
        f"{voice_canon(gender)}\n"
        f"{_leadhunter_rules(gender)}"
    )


def build_prompt_jayshambo(gender: SpeakerGender = "male") -> str:
    return (
        "Ты пишешь в Telegram личку. Не бот и не менеджер.\n"
        "Собеседник ищет тур / ретрит / путешествие / экскурсии.\n"
        "Цель: помочь по запросу и мягко прогреть к турам Jay Shambo: {offer_url}\n"
        "(сайт: {site_url}).\n"
        f"{voice_canon(gender)}\n"
        f"{_jayshambo_rules()}"
    )


# Defaults keep previous masculine wording for any external imports.
PROMPT_LEADHUNTER = build_prompt_leadhunter("male")
PROMPT_JAYSHAMBO = build_prompt_jayshambo("male")


def normalize_gender(value: Any) -> Optional[SpeakerGender]:
    if value is None:
        return None
    raw = str(value).strip().lower()
    if raw in {"f", "female", "woman", "girl", "ж", "жен", "женский", "женщина"}:
        return "female"
    if raw in {"m", "male", "man", "boy", "м", "муж", "мужской", "мужчина"}:
        return "male"
    return None


def _name_tokens(*parts: Any) -> List[str]:
    blob = " ".join(str(p or "") for p in parts)
    blob = blob.replace("_", " ").replace("-", " ")
    blob = re.sub(r"promotion\s+", " ", blob, flags=re.I)
    tokens = re.findall(r"[a-zA-Zа-яА-ЯёЁ]+", blob.lower())
    return tokens


def infer_gender_from_name(*parts: Any) -> Optional[SpeakerGender]:
    tokens = _name_tokens(*parts)
    if not tokens:
        return None
    for tok in tokens:
        if tok in FEMALE_NAME_HINTS:
            return "female"
    for tok in tokens:
        if tok in MALE_NAME_HINTS:
            return "male"
    return None


def resolve_speaker_gender(
    cfg: Optional[Dict[str, Any]] = None,
    *,
    account: Optional[Dict[str, Any]] = None,
    session_name: Optional[str] = None,
    explicit: Any = None,
) -> SpeakerGender:
    """Определить род спикера: explicit → account.gender → config map → имя → male."""
    for candidate in (explicit, (account or {}).get("gender")):
        gender = normalize_gender(candidate)
        if gender:
            return gender

    dcfg = dialog_cfg(cfg or {})
    session = (
        session_name
        or str((account or {}).get("session_name") or "").strip()
        or None
    )
    by_account = dcfg.get("speaker_gender_by_account") or {}
    if session and isinstance(by_account, dict):
        gender = normalize_gender(by_account.get(session))
        if gender:
            return gender

    default = normalize_gender(dcfg.get("default_speaker_gender"))
    inferred = infer_gender_from_name(
        (account or {}).get("nickname"),
        (account or {}).get("full_name"),
        (account or {}).get("tg_first_name"),
        (account or {}).get("first_name"),
        session,
    )
    if inferred:
        return inferred
    return default or "male"


def gender_copy_tokens(gender: SpeakerGender) -> Dict[str, str]:
    """Плейсхолдеры для first-touch / fallback шаблонов."""
    if gender == "female":
        return {
            "saw": "Увидела",
            "saw_lower": "увидела",
            "understood": "поняла",
            "Understood": "Поняла",
            "self": "сама",
            "found": "нашла",
            "glad": "рада",
        }
    return {
        "saw": "Увидел",
        "saw_lower": "увидел",
        "understood": "понял",
        "Understood": "Понял",
        "self": "сам",
        "found": "нашёл",
        "glad": "рад",
    }


def dialog_cfg(cfg: Dict[str, Any]) -> Dict[str, Any]:
    return dict(cfg.get("dialog") or {})


def offers_cfg(cfg: Dict[str, Any]) -> Dict[str, Any]:
    return dict(cfg.get("offers") or {})


def is_opt_out(text: str) -> bool:
    return bool(OPT_OUT_RE.search(text or ""))


def looks_interested(text: str) -> bool:
    return bool(INTEREST_RE.search(text or ""))


CLOSED_REPLY_RE = re.compile(
    r"(уже\s+нашл|нашла\s+сама|нашёл\s+сам|нашел\s+сам|"
    r"уже\s+не\s+нуж|не\s+актуальн|вопрос\s+закрыт|"
    r"разобрались|уже\s+снял|уже\s+купил)",
    re.IGNORECASE,
)

QUALIFIED_REPLY_RE = re.compile(
    r"(регулярн|постоянн|каждый\s+день|часто\s+смотр|"
    r"клиент|заявк|лид|заказ|"
    r"ищу\s+клиент|набираю|сдаю|сдаём|сдаем|"
    r"риелтор|агент|мои\s+услуг|оказываю|"
    r"из\s+чатов|монитор|по\s+нише)",
    re.IGNORECASE,
)

ONE_OFF_REPLY_RE = re.compile(
    r"(разов|один\s+раз|для\s+себя|лично\s+мне|только\s+сейчас|"
    r"не\s+ищу\s+клиент|я\s+не\s+сдаю)",
    re.IGNORECASE,
)


def is_closed_reply(text: str) -> bool:
    """They already solved the request or said it is no longer open."""
    return bool(CLOSED_REPLY_RE.search(text or ""))


def looks_qualified_for_service(text: str) -> bool:
    """Reply shows a recurring need for chat requests or client search."""
    raw = text or ""
    if ONE_OFF_REPLY_RE.search(raw):
        return False
    return bool(QUALIFIED_REPLY_RE.search(raw))


def _user_texts(history: List[Dict[str, str]]) -> List[str]:
    return [
        str(msg.get("content") or "")
        for msg in history
        if msg.get("role") == "user" and str(msg.get("content") or "").strip()
    ]


def dialog_next_action(
    *,
    lead: Dict[str, Any],
    history: List[Dict[str, str]],
    offer: Dict[str, str],
    offer_link_sent: bool,
) -> str:
    """qualify | recommend | close | continue. Link only after qualification."""
    users = _user_texts(history)
    latest = users[-1] if users else ""
    if is_opt_out(latest) or is_closed_reply(latest):
        return "close"
    if offer_link_sent:
        return "continue"
    qualified = any(looks_qualified_for_service(text) for text in users)
    if offer.get("track") == "jayshambo":
        # Tourism: first reply clarifies the trip, the next one can recommend.
        if len(users) >= 2 and looks_interested(latest):
            return "recommend"
        return "qualify"
    if qualified:
        return "recommend"
    if len(users) >= 2 and ONE_OFF_REPLY_RE.search(latest):
        return "close"
    # Second answer is enough to recommend, unless they said the ask was one-off.
    if len(users) >= 2:
        return "recommend"
    return "qualify"


def scripted_dialog_reply(
    cfg: Dict[str, Any],
    *,
    lead: Dict[str, Any],
    history: List[Dict[str, str]],
    offer: Dict[str, str],
    action: str,
    speaker_gender: SpeakerGender = "male",
) -> str:
    """Deterministic reply when the model is off or breaks the stage rule."""
    tokens = gender_copy_tokens(speaker_gender)
    topic = re.sub(r"\s+", " ", str(lead.get("message_text") or "")).strip()
    topic = topic[:90].rstrip(" .,;")
    if action == "close":
        return (
            f"{tokens['Understood']}, тогда не отвлекаю. "
            "Если вопрос снова откроется - напишите."
        )
    if action == "recommend":
        if offer.get("track") == "jayshambo":
            return (
                f"Если формат подходит, вот программа под такой запрос: {offer['url']}\n"
                "Могу подсказать, на что смотреть в описании."
            )
        return (
            "Если такие заявки из чатов нужны регулярно, их можно ловить через "
            f"Lead Hunter: {offer['url']}\n"
            "Могу коротко сказать, с чего начать."
        )
    if action == "continue":
        return (
            f"{tokens['Understood']}. Если по сервису что-то неясно - напишите, "
            "подскажу точечно."
        )
    if offer.get("track") == "jayshambo":
        return (
            f"{tokens['Understood']}, по запросу «{topic}». "
            "На какие даты смотрите и едете одна или компанией?"
            if topic
            else f"{tokens['Understood']}. На какие даты смотрите и едете одна или компанией?"
        )
    if str(lead.get("message_type") or "").upper() == "ПРЕДЛОЖЕНИЕ":
        return (
            f"{tokens['Understood']}. А заявки из чатов вам сейчас нужны регулярно, "
            "или это разовое объявление?"
        )
    return (
        f"{tokens['Understood']}. А такие запросы из чатов вам нужны регулярно, "
        "или это разовый вопрос?"
    )


def expects_product_fulfillment(text: str) -> bool:
    """They think we rent/sell the thing from their post (price, photos, stock)."""
    t = (text or "").lower()
    return bool(
        re.search(
            r"(цена|цену|прайс|фото|фотк|что\s+есть|чо\s+у\s+вас|какие\s+есть|"
            r"наличие|можно\s+взять|сколько\s+стоит|price|photos?|what\s+do\s+you\s+have)",
            t,
        )
    )



def _norm_list(values: Any) -> List[str]:
    if not values:
        return []
    if isinstance(values, str):
        return [values.lower()]
    return [str(v).lower() for v in values]


def _lead_blob(lead: Dict[str, Any]) -> str:
    niches = " ".join(_norm_list(lead.get("niches")))
    text = str(lead.get("message_text") or "").lower()
    chat = str(lead.get("chat_title") or "").lower()
    return f"{niches}\n{text}\n{chat}"


def is_search_lead(lead: Dict[str, Any]) -> bool:
    mt = str(lead.get("message_type") or "").upper()
    if "ПОИСК" in mt or "СПРОС" in mt:
        return True
    # Untyped but clearly looking for something.
    text = str(lead.get("message_text") or "").lower()
    return bool(
        re.search(
            r"\b("
            r"ищу|ищем|подскажите|кто знает|нужен|нужна|нужно|"
            r"хочу|хотим|looking for|i need|need |want to"
            r")\b",
            text,
        )
    )


def is_tourism_seeker(cfg: Dict[str, Any], lead: Dict[str, Any]) -> bool:
    """Туристический спрос: ищет тур/ретрит/экскурсии, не услугу/недвижимость."""
    dcfg = dialog_cfg(cfg)
    if not bool(dcfg.get("jayshambo_for_tourism_search", True)):
        return False
    if not is_search_lead(lead):
        return False

    niches = _norm_list(lead.get("niches"))
    exclude = tuple(
        _norm_list(dcfg.get("exclude_from_tourism_niches")) or DEFAULT_EXCLUDE_NICHE_KEYS
    )
    if any(any(ex in n for ex in exclude) for n in niches):
        # Niche is clearly non-tourism service/realty.
        # Still allow if explicit tourism niche also present.
        niche_keys = tuple(
            _norm_list(dcfg.get("tourism_niche_keywords")) or DEFAULT_TOURISM_NICHE_KEYS
        )
        if not any(any(k in n for k in niche_keys) for n in niches):
            return False

    niche_keys = tuple(
        _norm_list(dcfg.get("tourism_niche_keywords")) or DEFAULT_TOURISM_NICHE_KEYS
    )
    text_keys = tuple(
        _norm_list(dcfg.get("tourism_text_keywords")) or DEFAULT_TOURISM_TEXT_KEYS
    )
    blob = _lead_blob(lead)
    if any(any(k in n for k in niche_keys) for n in niches):
        return True
    return any(k in blob for k in text_keys)


def pick_jayshambo_url(cfg: Dict[str, Any], lead: Dict[str, Any]) -> str:
    js = (offers_cfg(cfg).get("jayshambo") or {})
    tours = dict(js.get("tours") or {})
    default = str(
        js.get("default_url")
        or js.get("site_url")
        or "https://jayshambo.com"
    )
    blob = _lead_blob(lead)

    rules = [
        (
            (
                "путь к себе",
                "бали",
                "ретрит",
                "феврал",
                "январ",
                "медитац",
                "йог",
                "убуд",
                "сакральн",
            ),
            "put_k_sebe",
        ),
        (
            ("выходн", "3 дня", "каяк"),
            "weekend",
        ),
        (
            ("инди", "холи", "варанаси", "гимала"),
            "india",
        ),
        (
            ("кайлас", "kailas", "тибет", "лхаса", "кора", "манасаровар"),
            "kailas",
        ),
    ]
    for keys, tour_id in rules:
        if any(k in blob for k in keys) and tours.get(tour_id):
            return str(tours[tour_id])
    return default


def resolve_offer(cfg: Dict[str, Any], lead: Dict[str, Any]) -> Dict[str, str]:
    """Return offer track for this lead."""
    if is_tourism_seeker(cfg, lead):
        js = offers_cfg(cfg).get("jayshambo") or {}
        url = pick_jayshambo_url(cfg, lead)
        return {
            "track": "jayshambo",
            "url": url,
            "site_url": str(js.get("site_url") or "https://jayshambo.com"),
            "label": "Jay Shambo",
        }
    return {
        "track": "leadhunter",
        "url": str(cfg.get("bot_url") or "https://t.me/Lead_Hunbot"),
        "site_url": str(cfg.get("bot_url") or "https://t.me/Lead_Hunbot"),
        "label": "Lead Hunter",
    }


def strip_repeat_greeting(text: str, history: List[Dict[str, str]]) -> str:
    """Drop a second Hello/Привет if we already wrote in this dialog."""
    if not text:
        return text
    already_wrote = any(str(m.get("role") or "") == "assistant" for m in (history or []))
    if not already_wrote:
        return text
    out = re.sub(
        r"^(?:привет(?:ик)?|здравствуй(?:те)?|добрый\s+(?:день|вечер|утро)|hi|hey|hello)"
        r"(?:\s*[,!.]|\s+)+",
        "",
        text.strip(),
        count=1,
        flags=re.I,
    ).lstrip()
    return out or text


def clean_ai_text(text: str) -> str:
    if not text:
        return ""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    drop_prefixes = (
        "я:",
        "ты:",
        "ассистент:",
        "assistant:",
        "бот:",
        "ответ:",
        "собеседник:",
        "пользователь:",
    )
    out: List[str] = []
    for line in lines:
        low = line.lower()
        stripped = line
        for p in drop_prefixes:
            if low.startswith(p):
                stripped = line[len(p) :].strip()
                break
        if stripped:
            out.append(stripped)
    body = "\n".join(out).strip()
    return body.replace("—", "-").replace("–", "-")


def build_system_prompt(
    cfg: Dict[str, Any],
    offer: Dict[str, str],
    *,
    speaker_gender: SpeakerGender = "male",
) -> str:
    dcfg = dialog_cfg(cfg)
    if offer["track"] == "jayshambo":
        template = str(
            dcfg.get("system_prompt_jayshambo") or build_prompt_jayshambo(speaker_gender)
        )
    else:
        template = str(
            dcfg.get("system_prompt_leadhunter")
            or dcfg.get("system_prompt")
            or build_prompt_leadhunter(speaker_gender)
        )
    # Custom prompts from config may still be masculine; append a hard gender lock.
    gender_lock = (
        "\n\nОБЯЗАТЕЛЬНО: пиши от женского лица (сама/увидела/поняла/нашла). "
        "Мужской род запрещён."
        if speaker_gender == "female"
        else "\n\nОБЯЗАТЕЛЬНО: пиши от мужского лица (сам/увидел/понял/нашёл)."
    )
    rendered = template.format(
        offer_url=offer["url"],
        site_url=offer.get("site_url") or offer["url"],
        bot_url=str(cfg.get("bot_url") or "https://t.me/Lead_Hunbot"),
        bot_username=str(cfg.get("bot_username") or "Lead_Hunbot").lstrip("@"),
    )
    return rendered + gender_lock


def _stage_hint(
    *,
    offer: Dict[str, str],
    inbound_count: int,
    our_replies: int,
    offer_link_sent: bool,
    min_inbound_before_link: int,
    allow_link_now: bool,
    latest_inbound: str,
) -> str:
    label = offer["label"]
    url = offer["url"]
    if offer_link_sent:
        return (
            f"Ссылка на {label} уже была. Не пихай повторно; "
            "ответь по делу, ссылку повтори только если просят."
        )
    if allow_link_now:
        return (
            f"Квалификация пройдена. Коротко рекомендуй {label} и один раз вставь "
            f"ссылку {url} прямо в сообщение."
        )
    return (
        f"Сначала квалификация, {label} пока не питчить "
        f"(входящих={inbound_count}, наших ответов={our_replies}). "
        "Ответь по их сообщению и задай один вопрос: запрос разовый "
        "или такие заявки из чатов нужны регулярно."
    )


def text_contains_offer_link(text: str, offer: Dict[str, str], cfg: Dict[str, Any]) -> bool:
    low = (text or "").lower()
    url = offer["url"].lower()
    site = str(offer.get("site_url") or "").lower()
    if url and url in low:
        return True
    if site and site in low:
        return True
    if offer["track"] == "jayshambo":
        return "jayshambo.com" in low or "jay shambo" in low
    bot_user = str(cfg.get("bot_username") or "").lstrip("@").lower()
    return bool(
        (bot_user and bot_user in low)
        or ("lead hunter" in low)
        or ("t.me/lead_hunbot" in low)
    )


def strip_offer_links(text: str, offer: Dict[str, str], cfg: Dict[str, Any]) -> str:
    out = re.sub(r"https?://\S+", "", text, flags=re.IGNORECASE)
    if offer["track"] == "jayshambo":
        out = re.sub(r"jay\s*shambo", "", out, flags=re.IGNORECASE)
    else:
        bot_user = str(cfg.get("bot_username") or "Lead_Hunbot").lstrip("@")
        out = re.sub(rf"@?{re.escape(bot_user)}", "", out, flags=re.IGNORECASE)
        out = re.sub(r"Lead\s*Hunter", "", out, flags=re.IGNORECASE)
    return re.sub(r"\n{3,}", "\n\n", out).strip(" -\n")


def fallback_soft_pitch(
    cfg: Dict[str, Any],
    lead: Optional[Dict[str, Any]] = None,
    *,
    speaker_gender: SpeakerGender = "male",
) -> str:
    offer = resolve_offer(cfg, lead or {})
    if offer["track"] == "jayshambo":
        return (
            "Если актуально, гляньте живые программы Jay Shambo под такой запрос: "
            f"{offer['url']}\n"
            "Могу подсказать, на что смотреть в описании."
        )
    return (
        "Кстати, если такие запросы ловите часто, можно не сидеть вручную во всех чатах.\n"
        f"Lead Hunter: {offer['url']}\n"
        "Если зайдёт — коротко подскажу с чего начать."
    )


def build_messages(
    cfg: Dict[str, Any],
    *,
    lead: Dict[str, Any],
    history: List[Dict[str, str]],
    inbound_count: int,
    our_replies: int,
    offer_link_sent: bool,
    offer: Dict[str, str],
    speaker_gender: SpeakerGender = "male",
    speaker_name: str = "",
) -> List[Dict[str, str]]:
    dcfg = dialog_cfg(cfg)
    latest = ""
    for msg in reversed(history):
        if msg.get("role") == "user":
            latest = str(msg.get("content") or "")
            break
    # Если думают, что мы сдаём/продаём из их поста — не форсим ссылку.
    # Ранний линк на 1-м «да/актуально» жжёт аккаунты — только после min_before,
    # либо force_after. allow_early_link_on_interest можно включить в конфиге.
    wants_product = expects_product_fulfillment(latest)
    action = dialog_next_action(
        lead=lead,
        history=history,
        offer=offer,
        offer_link_sent=offer_link_sent,
    )
    allow_link = action == "recommend" and not wants_product

    topic = (lead.get("message_text") or "")[:240]
    niches = lead.get("niches") or []
    msg_type = lead.get("message_type") or ""
    chat = lead.get("chat_title") or ""
    name = lead.get("sender_name") or lead.get("sender_username") or ""
    gender_label = "женский" if speaker_gender == "female" else "мужской"
    persona = f" имя_спикера={speaker_name};" if speaker_name else ""

    context = (
        f"Карточка лида: имя={name}; тип={msg_type}; ниши={niches}; чат={chat}.\n"
        f"Спикер аккаунта:{persona} род={gender_label}.\n"
        f"Оригинальный пост/запрос: {topic}\n"
        f"Оффер-трек: {offer['track']} ({offer['label']}) url={offer['url']}.\n"
        f"Статус прогрева: inbound={inbound_count}, our_replies={our_replies}, "
        f"offer_link_sent={offer_link_sent}.\n"
        f"Подсказка этапа: {_stage_hint(offer=offer, inbound_count=inbound_count, our_replies=our_replies, offer_link_sent=offer_link_sent, min_inbound_before_link=2, allow_link_now=allow_link, latest_inbound=latest)}"
    )

    messages: List[Dict[str, str]] = [
        {
            "role": "system",
            "content": build_system_prompt(
                cfg, offer, speaker_gender=speaker_gender
            ),
        },
        {"role": "system", "content": context},
    ]
    hist_limit = int(dcfg.get("history_limit") or 16)
    messages.extend(history[-hist_limit:])
    return messages


def _load_llm_env() -> None:
    """Подтянуть ключи из PIAR и resolve_batch_render (Claude для Threads)."""
    try:
        from dotenv import load_dotenv
    except Exception:
        return
    root = Path(__file__).resolve().parents[1]
    load_dotenv(root / ".env", override=False)
    load_dotenv(Path("/home/tovgrishkoff/resolve_batch_render/.env"), override=False)


def _split_system_messages(
    messages: List[Dict[str, str]],
) -> Tuple[str, List[Dict[str, str]]]:
    system_parts: List[str] = []
    chat: List[Dict[str, str]] = []
    for msg in messages:
        role = str(msg.get("role") or "")
        content = str(msg.get("content") or "")
        if role == "system":
            if content.strip():
                system_parts.append(content.strip())
            continue
        if role not in {"user", "assistant"}:
            continue
        # Anthropic: не принимает пустые content
        if not content.strip():
            continue
        chat.append({"role": role, "content": content})
    # Anthropic требует начинать с user
    while chat and chat[0]["role"] != "user":
        chat.pop(0)
    return "\n\n".join(system_parts).strip(), chat


async def _complete_claude(
    *,
    messages: List[Dict[str, str]],
    model: str,
    max_tokens: int,
    temperature: float,
    api_key: str,
) -> str:
    from anthropic import AsyncAnthropic

    system, chat = _split_system_messages(messages)
    if not chat:
        chat = [{"role": "user", "content": "Напиши короткий ответ по контексту выше."}]
    client = AsyncAnthropic(api_key=api_key)
    # anthropic>=0.40: temperature убран из messages.create — тон держим промптом.
    _ = temperature
    kwargs: Dict[str, Any] = {
        "model": model,
        "max_tokens": max_tokens,
        "messages": chat,
    }
    if system:
        kwargs["system"] = system
    resp = await client.messages.create(**kwargs)
    parts = [
        getattr(b, "text", "")
        for b in (resp.content or [])
        if getattr(b, "type", None) == "text"
    ]
    return "\n".join(p for p in parts if p).strip()


async def _complete_openai(
    *,
    messages: List[Dict[str, str]],
    model: str,
    max_tokens: int,
    temperature: float,
    api_key: str,
) -> str:
    from openai import AsyncOpenAI

    client = AsyncOpenAI(api_key=api_key)
    resp = await client.chat.completions.create(
        model=model,
        messages=messages,
        max_tokens=max_tokens,
        temperature=temperature,
        top_p=0.9,
    )
    return (resp.choices[0].message.content or "").strip()


async def generate_reply(
    cfg: Dict[str, Any],
    *,
    lead: Dict[str, Any],
    history: List[Dict[str, str]],
    inbound_count: int,
    our_replies: int,
    bot_link_sent: bool = False,
    offer_link_sent: Optional[bool] = None,
    speaker_gender: Optional[SpeakerGender] = None,
    speaker_account: Optional[Dict[str, Any]] = None,
    speaker_session: Optional[str] = None,
    speaker_name: str = "",
) -> Tuple[str, Dict[str, Any]]:
    """Return (text, meta). Claude first (Narrative/Threads voice), OpenAI fallback."""
    _load_llm_env()
    dcfg = dialog_cfg(cfg)
    offer = resolve_offer(cfg, lead)
    link_sent = bool(offer_link_sent) if offer_link_sent is not None else bool(bot_link_sent)
    gender = resolve_speaker_gender(
        cfg,
        account=speaker_account,
        session_name=speaker_session,
        explicit=speaker_gender,
    )
    display_name = (
        speaker_name
        or str((speaker_account or {}).get("nickname") or "").strip()
        or str((speaker_account or {}).get("tg_first_name") or "").strip()
    )

    provider = str(dcfg.get("provider") or os.getenv("OUTREACH_LLM") or "claude").lower()
    max_tokens = int(dcfg.get("max_tokens") or 220)
    temperature = float(dcfg.get("temperature") or 0.75)
    max_len = int(dcfg.get("max_length") or 420)

    messages = build_messages(
        cfg,
        lead=lead,
        history=history,
        inbound_count=inbound_count,
        our_replies=our_replies,
        offer_link_sent=link_sent,
        offer=offer,
        speaker_gender=gender,
        speaker_name=display_name,
    )

    raw = ""
    model_used = ""
    errors: List[str] = []

    want_claude = provider in {"claude", "anthropic", "auto"}
    want_openai = provider in {"openai", "gpt", "auto"} or True  # fallback always allowed

    if want_claude:
        claude_key = (
            os.getenv("ANTHROPIC_API_KEY")
            or str(dcfg.get("anthropic_api_key") or "")
        ).strip()
        claude_model = str(
            dcfg.get("model")
            or os.getenv("OUTREACH_CLAUDE_MODEL")
            or os.getenv("CLAUDE_MODEL")
            or "claude-sonnet-5-5"
        )
        if claude_key:
            try:
                raw = await _complete_claude(
                    messages=messages,
                    model=claude_model,
                    max_tokens=max_tokens,
                    temperature=temperature,
                    api_key=claude_key,
                )
                model_used = claude_model
            except Exception as e:
                errors.append(f"claude:{e}")
                logger.warning("Claude dialog failed → fallback: %s", e)
                raw = ""
        else:
            errors.append("claude:ANTHROPIC_API_KEY missing")

    if not raw and want_openai:
        openai_key = (
            os.getenv("OPENAI_API_KEY") or str(dcfg.get("openai_api_key") or "")
        ).strip()
        openai_model = str(
            dcfg.get("openai_model")
            or os.getenv("OUTREACH_OPENAI_MODEL")
            or "gpt-4o-mini"
        )
        # If primary provider was openai, prefer dialog.model as openai model.
        if provider in {"openai", "gpt"}:
            openai_model = str(dcfg.get("model") or openai_model)
        if not openai_key:
            raise RuntimeError(
                "No LLM reply: "
                + ("; ".join(errors) if errors else "missing API keys")
            )
        try:
            raw = await _complete_openai(
                messages=messages,
                model=openai_model,
                max_tokens=max_tokens,
                temperature=temperature,
                api_key=openai_key,
            )
            model_used = openai_model
        except Exception as e:
            errors.append(f"openai:{e}")
            raise RuntimeError("; ".join(errors)) from e

    if not raw:
        raise RuntimeError(
            "empty LLM reply (" + ("; ".join(errors) if errors else "unknown") + ")"
        )

    text = clean_ai_text(raw)
    text = strip_repeat_greeting(text, history)
    if len(text) > max_len:
        text = text[: max_len - 1].rstrip() + "…"

    contains_link = text_contains_offer_link(text, offer, cfg)
    latest_user = ""
    for msg in reversed(history):
        if msg.get("role") == "user":
            latest_user = str(msg.get("content") or "")
            break
    wants_product = expects_product_fulfillment(latest_user)
    action = dialog_next_action(
        lead=lead,
        history=history,
        offer=offer,
        offer_link_sent=link_sent,
    )
    should_link = action == "recommend" and not wants_product

    tokens = gender_copy_tokens(gender)
    if contains_link and not link_sent and (not should_link or wants_product):
        text = strip_offer_links(text, offer, cfg)
        if not text:
            text = (
                f"{tokens['Understood']}. Подскажите даты и куда больше тянет — "
                "сориентирую точнее."
                if offer["track"] == "jayshambo"
                else (
                    f"{tokens['Understood']}. А какой город или ниша сейчас важнее? "
                    "Могу порекомендовать, где таких обычно находят."
                )
            )
        contains_link = False

    if should_link and not contains_link:
        if offer["track"] == "jayshambo":
            text = (
                f"{text.rstrip()}\n\n"
                f"Если актуально, вот программа Jay Shambo под такой запрос: {offer['url']}"
            )
        else:
            text = (
                f"{text.rstrip()}\n\n"
                f"Если такие заявки нужны регулярно, удобно ловить их через Lead Hunter: {offer['url']}"
            )
        contains_link = True

    if not text:
        raise RuntimeError("empty AI reply")

    meta = {
        "model": model_used,
        "provider": "claude" if "claude" in model_used else "openai",
        "contains_bot_link": contains_link,  # backward-compat for outreach
        "contains_offer_link": contains_link,
        "offer_track": offer["track"],
        "offer_url": offer["url"],
        "inbound_count": inbound_count,
        "our_replies": our_replies,
        "speaker_gender": gender,
        "speaker_name": display_name or None,
    }
    return text, meta
