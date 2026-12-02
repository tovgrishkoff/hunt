from telethon import TelegramClient, events
from telethon.tl.types import PeerChannel, PeerChat, PeerUser
import re
import html
import os
from patterns import PATTERNS, NICHES_KEYWORDS
import spam_blocklist
from datetime import datetime, timezone
import asyncio
import logging
import json
import time
from config import (
    API_ID,
    API_HASH,
    PHONE_NUMBER,
    MONITORING_CONFIG,
    BOT_TOKEN,
    DB_DSN,
    MANAGER_URL,
    ADMIN_CHAT_ID,
    NEWS_CHANNEL,
    NEWS_CHANNEL_URL,
    REQUIRE_CHANNEL_SUB,
    REQUIRE_CHANNEL_DURING_TRIAL,
    CHANNEL_MEMBER_CACHE_SEC,
    CHANNEL_NUDGE_COOLDOWN_SEC,
)
from aiogram import Bot, Dispatcher, types
from aiogram.dispatcher.filters import Command
from aiogram.types import Message
from database import Database
from content import MONITORING_TOPICS
from typing import Dict, List, Optional, Set
from ai_classifier import AIClassifier
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.utils.exceptions import TelegramAPIError

try:
    from ai_sniper import SemanticSniper
except Exception as _sniper_import_err:  # numpy/sentence-transformers могут отсутствовать
    SemanticSniper = None  # type: ignore
    logging.getLogger(__name__).warning(
        "SemanticSniper unavailable: %s", _sniper_import_err
    )

logger = logging.getLogger(__name__)

STOP_PHRASES = [
    "добро пожаловать в группу",
    "welcome to",
    "chatkeeperbot",
    "научись работать с данными",
    "вступил в группу",
    "joined the group",
]

_VARIATION_SELECTORS_RE = re.compile(r"[\u200d\uFE0F]")  # ZWJ + VS16
_EMOJI_RE = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]", re.UNICODE)

# Жёсткие блокировки (до паттернов/AI): запрещённый/опасный/мошеннический контент.
# Важно: держим максимально точные триггеры, чтобы не ловить легитимные "фото на документы".
_HARD_BAN_REGEXES = [
    # CSAM / Детская порнография - расширенный список
    re.compile(r"(детск\w{0,10}\s*порн|child\s*porn|kids\s*porn)", re.IGNORECASE),
    
    # Ловим сленг из вашего лога (наиболее эффективно)
    re.compile(r"(педомамк|износ\b|инцест|зоо\s*порн|скрыты\w*\s*камер\w*)", re.IGNORECASE),
    
    # Ловим комбинации ДП/ЦП даже если они слиплись или с символами
    # Убрали \b, так как "ДП/ЦП" может быть написано как "ПРОДАЖАДП"
    re.compile(r"(?:dp|cp|дп|цп)[^a-zA-Zа-яА-Я0-9\s]{1,3}(?:dp|cp|дп|цп)", re.IGNORECASE),
    re.compile(r"продажа\s*(?:dp|cp|дп|цп)", re.IGNORECASE),
    
    # Ловим "Малышки / Школьницы" в контексте "паков"
    re.compile(r"(?:малышки|школьницы|подростки).{0,20}(?:пак\w*|налич\w*|жанр\w*)", re.IGNORECASE | re.DOTALL),

    # Подделка документов (оставляем как было)
    re.compile(
        r"(?:photoshop|фотошоп).{0,40}(?:документ|выписк|справк|договор)", re.IGNORECASE
    ),
    re.compile(
        r"(?:сдела|оформ|нарис|поддел|фальсифиц).{0,40}(?:документ|выписк|справк|договор)", re.IGNORECASE
    ),

    # Эскорт/порно под видом «жилья»: «Приму у себя, без предоплат🔞»
    re.compile(
        r"приму\s+у\s+себя.{0,80}(?:предоплат|🔞|приятн\w*\s+цен)",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"(?:без\s+предоплат|приятн\w*\s+цен).{0,40}🔞|🔞.{0,40}(?:без\s+предоплат|приятн\w*\s+цен|приму\s+у\s+себя)",
        re.IGNORECASE | re.DOTALL,
    ),
    # BDSM/эскорт-поиск («ищу госпожу») — иначе local sniper → Аренда байков
    re.compile(
        r"госпож\w*",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"(?:ищу|ищем|нужн\w*|хочу|ищут).{0,40}"
        r"(?:господин\w*|рабын\w*|раба\b|доминант\w*|саб\w*|сабмиссив\w*|mistress|dominatrix)",
        re.IGNORECASE | re.DOTALL,
    ),
    # Массовый пинг через невидимые tg://user?id= (типичный эскорт-спам)
    re.compile(r"(?:tg://user\?id=\d+.?){3,}", re.IGNORECASE),

    # Массовка / кастинг за деньги — скам, не Медиа-студия
    re.compile(
        r"массовк\w*.{0,80}(?:парн|девушк|людей|человек|\d[\d\s]{2,5}\s*(?:р|руб|₽))",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"(?:на\s+)?массовк\w*.{0,40}нужн",
        re.IGNORECASE | re.DOTALL,
    ),

    # «Ищу человека в авто направление… сделок… N р в день» — курьер/обнал-скам, не аренда авто
    re.compile(
        r"(?:ищу|ищем|нужен|нужна).{0,40}человек\w*.{0,60}авто\s*направл",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"авто\s*направл\w*.{0,120}(?:сделок|сопровожден|подбор).{0,80}"
        r"\d[\d\s]{2,5}\s*(?:р|руб|₽).{0,20}(?:в\s+день|за\s+день|\/день)",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"(?:подбор|сопровожден).{0,40}(?:организац\w*\s+)?сделок.{0,80}"
        r"\d[\d\s]{2,5}\s*(?:р|руб|₽).{0,20}(?:в\s+день|за\s+день)",
        re.IGNORECASE | re.DOTALL,
    ),

    # «Требуется перевозчик / рейсы / не наркотики / оклад» — закладки под видом логистики
    re.compile(
        r"(?:требуется|ищем|нужен).{0,40}перевозчик",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"перевозчик\w*.{0,120}(?:рейс|дальн\w*\s+расстоян|не\s+наркотик)",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"не\s+наркотик\w*.{0,80}(?:легальн|граждане|оклад|рейс)",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"рейс\w*.{0,80}(?:до\s+)?\d+\s*км.{0,120}(?:оклад|руб|₽|р\b)",
        re.IGNORECASE | re.DOTALL,
    ),

    # Мульти-вакансии «от 80–100к в неделю» + эскорт-наживка (не Фотограф)
    re.compile(
        r"ваканси\w*.{0,120}(?:от\s+)?\d[\d\s]{3,6}.{0,30}в\s+неделю",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"(?:прибыль|ставк\w*|получать|будешь\s+получать).{0,40}"
        r"от\s+\d[\d\s]{3,6}.{0,20}в\s+неделю",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"(?:открываем\s+)?набор\s+людей\s+на\s+ваканси",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"устал\w*\s+от\s+одиночеств",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"скоротать\s+(?:твои\s+)?дни",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"фотограф\w*.{0,80}(?:любой\s+пол|ставк\w*\s+от\s+\d[\d\s]{3,6}.{0,20}в\s+неделю)",
        re.IGNORECASE | re.DOTALL,
    ),

    # «Исполнители на поручения / квесты / съёмки / от N за день» — эскорт-bait, не Фотограф
    re.compile(
        r"приглашаем\s+исполнител",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"исполнител\w*.{0,80}поручен",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"(?:интересн\w*\s+)?поручен\w*.{0,100}(?:квест|съ[её]мк|мероприяти)",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"квест\w*.{0,80}съ[её]мк",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"(?:исполнител|поручен|квест).{0,120}от\s+\d[\d\s]{2,6}\s*(?:р|руб|₽)?\s*за\s+день",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"ответственно\s+подходить\s+к\s+поручен",
        re.IGNORECASE | re.DOTALL,
    ),

    # «Дворники / N тысяч в день / жильё предоставляем» — вакансия-скам, не спрос на жильё
    re.compile(
        r"(?:нужны|ищем|требуется|приглаша).{0,40}дворник",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"дворник\w*.{0,100}(?:оплат|тыс|в\s+день|жил)",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"жил[ьеёю]\s+предоставля",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"(?:оплат|зп|зарплат)\w*.{0,40}\d[\d\s]{0,6}\s*тысяч\w*.{0,20}в\s+день",
        re.IGNORECASE | re.DOTALL,
    ),

    # «Нужны люди для уборки квартиры» + калик/виски/бонус — шабашка, не спрос на жильё
    # Не баним amenity «ежедневная уборка» в арендных офферах.
    re.compile(
        r"(?:нужны|ищем|требуется|ищу|нужен|нужна).{0,80}(?:люди|человек\w*|помощник\w*|уборщиц\w*|клинер\w*|клининг\w*).{0,100}уборк",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"(?:нужны|ищем|требуется|ищу|нужен|нужна).{0,40}уборк\w*.{0,80}(?:квартир|апартамент|вилл|\bдом\w*|после\s+(?:дня\s+)?рождени|после\s+вечерин)",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"уборк\w*.{0,120}(?:калик|кальян|виски|whisky|whiskey|покурить|покормлю|веселух)",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"(?:калик|кальян|виски|whisky|whiskey|покурить|покормлю|веселух).{0,120}уборк",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"за\s+уборк\w*.{0,40}\d[\d\s\-]{0,6}\s*к\b",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"уборк\w*.{0,80}после\s+(?:дня\s+)?рождени|после\s+(?:дня\s+)?рождени.{0,80}уборк",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"уборк\w*.{0,80}после\s+вечерин|после\s+вечерин.{0,80}уборк",
        re.IGNORECASE | re.DOTALL,
    ),

    # «Нужны люди … с квартиры / погрузить вещи / грузовик» — грузчики, не спрос на жильё
    # Bare «нужны грузчики» тоже баним (local sniper иначе цепляет SMM)
    re.compile(
        r"грузчик\w*|movers?|loaders?",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"(?:нужны|ищем|требуется|ищу|нужен|нужна).{0,100}(?:люди|человек\w*|грузчик\w*).{0,160}(?:квартир|апартамент|вилл)",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"(?:погруз|выгруз|перенес|вынес|вывезти|загрузить|разгруз)\w*.{0,100}(?:вещ\w*|мебел\w*).{0,80}(?:квартир|апартамент|грузовик|фуру|фургон)",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"вещ\w*.{0,60}с\s+квартир|с\s+квартир\w*.{0,60}вещ",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"(?:нужны|ищем|требуется).{0,80}(?:люди|человек\w*).{0,120}(?:погруз|выгруз|грузовик|фуру|фургон|переезд)",
        re.IGNORECASE | re.DOTALL,
    ),

    # «Переклеить обои / умельцы / переведу на карту / такси оплачу» — шабашка, не Транспорт
    re.compile(
        r"перекле\w*\s+обои|обои\w*.{0,40}перекле|\bобои\b.{0,80}(?:умельц|помощ|перевед|на\s+карт|такси)",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"\bумельц\w*",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"перевед\w*.{0,40}на\s+карт\w*.{0,80}(?:такси|обои|умельц|комнат|помо)"
        r"|(?:такси|обои|умельц|комнат).{0,80}перевед\w*.{0,40}на\s+карт",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"(?:обои|умельц|перекле|ремонт|комнат).{0,120}"
        r"(?:такси\s+оплат|оплач\w*\s+такси|такси\s+оплачу|могу\s+и\s+такси)|"
        r"(?:такси\s+оплат|оплач\w*\s+такси|такси\s+оплачу|могу\s+и\s+такси).{0,120}"
        r"(?:обои|умельц|перекле|ремонт|комнат)",
        re.IGNORECASE | re.DOTALL,
    ),

    # «Личный помощник / задачи по дому / жильё предоставляется» — вакансия, не спрос на жильё
    re.compile(
        r"(?:личн\w*\s+)?помощник\w*.{0,140}(?:жил|ж[ае]ль|дом|оплат|преми|удобств)|"
        r"(?:жил|ж[ае]ль|оплат|преми|удобств|задач\w*\s+по\s+дому).{0,140}(?:личн\w*\s+)?помощник",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"задач\w*\s+по\s+дому|мелкие\s+задач\w*.{0,40}дом",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"(?:при)?доставля\w*.{0,20}ж[ае]ль[еёю]|ж[ае]ль[еёю].{0,40}(?:при)?доставля|"
        r"жил[ьеёю]\s+предоставля|предоставля\w*\s+жил",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"обсудим\s+оплат\w*.{0,40}преми|оплат\w*\s+и\s+преми",
        re.IGNORECASE | re.DOTALL,
    ),

    # «Помощь по дому / установка машинки» — handyman, не спрос на жильё
    re.compile(
        r"помощ\w*\s+по\s+дому|нужн\w*\s+помощ\w*.{0,40}по\s+дому",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"установк\w*.{0,40}(?:машинк|стиральн|посудомо|холодильн|кондицион)|"
        r"(?:машинк|стиральн|посудомо|холодильн|кондицион).{0,40}установк",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"(?:за\s+)?установк\w*.{0,20}\d[\d\s]{2,5}|в?\d[\d\s]{2,5}.{0,20}установк",
        re.IGNORECASE | re.DOTALL,
    ),

    # «Доставить документы по городу за N₽» — курьерский bait, не Транспорт
    re.compile(
        r"достав\w*.{0,60}документ\w*|документ\w*.{0,60}достав",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"(?:нужно|нужен|ищу|ищем).{0,40}достав\w*.{0,60}(?:по\s+городу|документ|пакет|посыл)",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"достав\w*\s+по\s+городу.{0,40}\d|\d[\d\s]{2,5}\s*(?:₽|руб|р\b).{0,40}достав",
        re.IGNORECASE | re.DOTALL,
    ),

    # «Муж на час / мебель / полки / по окончанию» — handyman/bait, не недвижимость
    re.compile(
        r"муж\s+на\s+час",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"(?:нужен|ищу|ищем).{0,40}муж\w*.{0,40}(?:час|мебел|полок|полк)",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"(?:подвинуть|перенести|перевоз).{0,40}мебел",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"(?:прикрутить|повесить|собрать).{0,40}(?:полк|мебел|шкаф)",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"(?:мебел|полк\w*).{0,80}(?:по\s+окончани|на\s+час|\d[\d\s]{2,5})",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"по\s+окончани\w*.{0,40}\d|\d[\d\s]{2,5}\s*по\s+окончани",
        re.IGNORECASE | re.DOTALL,
    ),

    # Dating/companionship bait под видом туризма:
    # «ищу того, кто покажет остров и будет приятной компанией. Гиды не пишите»
    re.compile(
        r"приятн\w*\s+компани",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"гид\w*.{0,60}не\s+пишите|не\s+пишите.{0,60}гид\w*",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"покажет\w*\s+(?:мне\s+)?остров.{0,120}"
        r"(?:компани|гид\w*|экскурси\w*\s+не\s+нужн)",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"(?:первую?\s+недел|только\s+прилетел|недавно\s+прилетел).{0,160}"
        r"(?:приятн\w*\s+компани|покажет\w*\s+(?:мне\s+)?остров)",
        re.IGNORECASE | re.DOTALL,
    ),

    # Серый FX/crypto OTC: «Без AML», займы под залог, без верификации
    re.compile(r"без\s*aml\b", re.IGNORECASE),
    re.compile(r"no\s*aml\b", re.IGNORECASE),
    re.compile(
        r"займ\w*\s+под\s+залог|под\s+залог\s+актив",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"без\s+верификац\w*.{0,100}(?:aml|usdt|обмен|крипт|cash\s*/\s*transfer)|"
        r"(?:aml|usdt|обмен\s+валют|крипт).{0,100}без\s+верификац",
        re.IGNORECASE | re.DOTALL,
    ),
]

# Самопромо исполнителя («ищу 2-3 проекта», «ищу работу», «пополнить портфолио»):
# это предложение своих услуг, а не спрос клиента, даже если есть «ищу» и слово ниши.
_PERFORMER_SELF_PROMO_RES = [
    re.compile(
        r"\bищ(?:у|ем|ет)\s+(?:\d+(?:\s*[-–]\s*\d+)?\s+)?"
        r"(?:(?:новых|новые|интересных|интересные|удал[её]нн\w*|постоянн\w*|любые|любую)\s+)?"
        r"(?:клиент(?:а|ов|ы)?|заказ(?:а|ов|ы)?|работу|работы|подработк\w*)\b"
    ),
    re.compile(r"\bищ(?:у|ем|ет)\s+(?:\d+(?:\s*[-–]\s*\d+)?\s+)?(?:(?:новых|интересных)\s+)?проект(?:а|ов|ы)\b"),
    re.compile(r"#ищу(?:проекты?|работу|клиентов|заказы?|подработку)\b"),
    re.compile(r"\bв\s+поиске\s+(?:новых\s+|интересных\s+)?(?:проект(?:ов|ы)?|клиентов|заказов|работы)\b"),
    re.compile(r"\bоткрыт[аоы]?\s+для\s+(?:новых\s+|интересных\s+)?(?:проект(?:ов|ы)?|клиентов|заказов)\b"),
    re.compile(
        r"\b(?:беру|берёт|возьму|возьмусь\s+за|готов[аоы]?\s+взять)\s+"
        r"(?:новые\s+|новый\s+|пару\s+|несколько\s+|\d+(?:-\d+)?\s+)?"
        r"(?:проект(?:ы|ов)?|заказ(?:ы|ов|а)?|клиентов)\b"
    ),
    re.compile(r"\b(?:пополн\w*|наполн\w*)\s+(?:своё\s+|свое\s+|моё\s+|мое\s+)?портфолио\b"),
    re.compile(r"\b(?:беру|берёт|возьму|возьмусь)\b[^.!?\n]{0,40}\bза\s+отзыв\w*"),
]


def _match_performer_self_promo(text_lower: str) -> Optional[str]:
    for rx in _PERFORMER_SELF_PROMO_RES:
        if rx.search(text_lower):
            return rx.pattern
    return None


REAL_ESTATE_NICHES = {
    "Продажа недвижимости",
    "Недвижимость (Спрос)",
    "Недвижимость (Предложение)",
    # legacy name still present in some subscriptions
    "Сдача недвижимости",
}

# Ниши, где нужен только спрос (ищу специалиста), не самореклама продавцов.
# Офферы оставляем лишь для rental/sale inventory.
OFFER_ALLOWED_NICHES = {
    "Недвижимость (Предложение)",
    "Сдача недвижимости",
    "Продажа недвижимости",
    "Аренда байков",
    "Аренда авто",
}

DEMAND_ONLY_NICHES = {
    "Фотограф",
    "Видеограф",
    "Маникюр",
    "Волосы",
    "Реснички",
    "Брови",
    "Макияж",
    "Косметология",
    "Медиа-студия",
    "Туризм",
    "Транспорт",
    "Мобилографы",
    "SMM",
    "UGC",
    "SEO",
    "Продюсирование",
    "PR-менеджеры",
    "Реклама TG/INST",
    "Медиабайеры",
    "Тех. специалисты",
    "Заказы по AI",
    "Удаленная работа",
    "Недвижимость (Спрос)",
}

# Legacy lookup only: old subscription name «Сдача недвижимости» == rental OFFER.
# Спрос и Предложение — разные ниши, их НЕ склеиваем.
# Продажа ≠ арендное предложение.
NICHE_ALIASES: Dict[str, Set[str]] = {
    "Сдача недвижимости": {"Сдача недвижимости", "Недвижимость (Предложение)"},
    "Недвижимость (Предложение)": {"Сдача недвижимости", "Недвижимость (Предложение)"},
    # Подписки в боте сохранялись как «Космеология»; монитор ищет «Косметология».
    "Косметология": {"Косметология", "Космеология"},
    "Космеология": {"Косметология", "Космеология"},
}

BEAUTY_AI_ROUTE_NICHES = (
    "Маникюр",
    "Реснички",
    "Брови",
    "Волосы",
    "Макияж",
    "Косметология",
)
# Разговорный спрос без явного «ищу/нужен»
SERVICE_QUESTION_MARKERS = [
    "кто то делает",
    "кто-то делает",
    "кто делает",
    "кто наращивает",
    "кто стриж",
    "кто стрижёт",
    "кто стрижет",
    "кто сдаёт",
    "кто сдает",
    "кто организует",
    "кто проводит",
    "кто занимается",
    "кто пишет",
    "кто снимает",
    "кто ведёт",
    "кто ведет",
    "кто продюсирует",
    "где сделать",
    "где делают",
    "где можно сделать",
    "делаешь",
    "делаете",
    "у кого",
    "есть мастер",
    "есть мастера",
    "посоветуйте",
    "подскажите",
]
BEAUTY_QUESTION_MARKERS = SERVICE_QUESTION_MARKERS
SERVICE_QUESTION_NICHES = BEAUTY_AI_ROUTE_NICHES + (
    "Медиа-студия",
    "Туризм",
    "Фотограф",
    "Видеограф",
    "Мобилографы",
    "SMM",
    "UGC",
    "SEO",
    "Продюсирование",
    "PR-менеджеры",
    "Реклама TG/INST",
    "Медиабайеры",
    "Тех. специалисты",
    "Заказы по AI",
)

REAL_ESTATE_NEGATIVE_KEYWORDS = {
    "топпер",
    "матрас",
    "одежда",
    "платье",
    "обувь",
    "состоянии",
}

REAL_ESTATE_LAND_CONTEXT_KEYWORDS = {"участок", "соток", "земля"}

TRANSPORT_CONTEXT_KEYWORDS = {
    "байк",
    "байки",
    "мото",
    "мотоцикл",
    "скутер",
    "scooter",
    "yamaha",
    "honda",
    "vespa",
    "helmet",
    "шлем",
}

HOUSING_CONTEXT_KEYWORDS = {
    "жиль",
    "квартир",
    # "дом" нельзя как substring — ловит «рядом», «переводом»
    "вилл",
    "апартамент",
    "апарт",
    "комната",
    "номер",
    "студи",
    "studio",
    "bedroom",
    " br",
    "прожив",
    "спальн",
    "ванн",
    "кухн",
    "уборк",
    "бель",
    "полотенц",
    "бассейн",
    "охраняем",
    "комьюнит",
}

# Жильё с границами слов (не «рядом»/«переводом»)
_HOUSING_WORD_RE = re.compile(
    r"(?i)\b("
    r"квартир\w*|вилл\w*|апартамент\w*|апарт\w*|недвижимост\w*|жиль[её]\w*|"
    r"комнат\w*|студи\w*|studio|bedroom|спальн\w*|бассейн\w*|"
    r"дом(?:а|у|ом|е|ов|ам|ами|ах)?"
    r")\b"
)
_FX_CRYPTO_RE = re.compile(
    r"(?i)(?:"
    r"\b(?:usdt|usdc|btc|bitcoin|ethereum|\beth\b|tether\w*|крипт\w*)\b|"
    # тезер / тезеер / тезееr (лат. r) / опечатки
    r"\bтезер\w*\b|"
    r"\bтез[еёe]{1,4}[рr]\w*\b|"
    # trc20 / trc-20 / трцц20 / трс20 (обфускация сети)
    r"\b(?:trc|erc|bep)[\s\-]?20\b|"
    r"\bтр[cсцkк]{1,3}[\s\-]?20\b|"
    r"usd[tт]|usd[cс]|"
    r"наличк\w*\s+на\s+руках|"
    r"обмен\s+валют|курс\s+валют"
    r")"
)
# Бытовая «машина» ≠ авто
_APPLIANCE_MACHINE_RE = re.compile(
    r"(?i)("
    r"кофе\s*машин|кофемашин|кофевар|espresso|эспрессо|"
    r"стиральн\w*\s*машин|посудомо\w*|посудомоеч|"
    r"швейн\w*\s*машин|вязальн\w*\s*машин|сушильн\w*\s*машин|"
    r"рожков\w*"
    r")"
)
# Бытовая техника «для дома» ≠ покупка дома
_HOUSEHOLD_FOR_HOME_RE = re.compile(
    r"(?i)(?:куплю|купить|покупаю|где\s+купить|подскажите).{0,100}"
    r"(?:обогрев|кондицион|холодильн|стиральн|пылесос|микроволн|телевизор|"
    r"варочн|духовк|посудомо|утюг|фен|heater|air[\s-]?con)"
)
# Наречие «(не) дома» / «он дома» / «чтобы дома стояли» ≠ объект «дом»
_AT_HOME_ADVERB_RE = re.compile(
    r"(?i)(?:"
    r"\bне\s+дома\b|"
    r"\bчтобы\s+дома\b|"
    r"\bдома\s+стоял\w*|"
    r"\bдома\s+стоят\b|"
    r"\bстоят\s+дома\b|"
    r"\bдержать\s+дома\b|"
    r"\b(?:я|ты|он|она|мы|вы|они|муж|жена|бывш\w*|кто|все|никто)\s+"
    r"(?:сейчас\s+)?(?:не\s+)?дома\b|"
    r"\b(?:буду|будет|будем|будете|будут|был|была|было|были)\s+(?:не\s+)?дома\b|"
    r"\bпока\s+(?:\w+\s+){0,4}(?:не\s+)?дома\b"
    r")"
)
# Цветы/растения «дома стояли» — не покупка жилья
_FLOWERS_AT_HOME_RE = re.compile(
    r"(?i)(?:"
    r"(?:цвет\w*|букет\w*|растен\w*|ваз\w*).{0,100}(?:дома|домой)|"
    r"(?:дома|домой).{0,60}(?:цвет\w*|букет\w*|растен\w*|ваз\w*)|"
    r"покупаю.{0,80}чтобы\s+дома\s+стоя"
    r")"
)
# Сильный жилищный контекст без голого «дом/дома» (наречие не считается)
_STRONG_HOUSING_RE = re.compile(
    r"(?i)(?:"
    r"\b("
    r"квартир\w*|вилл\w*|апартамент\w*|жиль[её]\w*|недвижимост\w*|"
    r"студи\w*|комнат\w*|bedroom|спальн\w*|"
    r"снять|сниму|снимаю|снимаем|арендовать|арендую|арендуем|"
    r"сдам|сдаю|сдаём|сдаем|сдаётся|сдается|посуточно|"
    r"for\s+rent|to\s+rent|rental"
    r")\b|"
    # объект покупки/продажи «дом», не наречие «дома стояли»
    r"\b(?:продам|продаю|продается|продаётся|куплю|купить|покупаю)\b"
    r".{0,40}\bдом(?:а|у|ом|е|ов)?\b(?!\s+стоя)"
    r")"
)
# «для занятий дома», «для себя дома» — «дома» место использования, не жильё
_HOME_PURPOSE_RE = re.compile(r"(?i)\bдля\s+(?:[а-яё]+\s+){0,2}дома\b")
# Реальный жилой/арендный объект; голое «дома» сюда не входит
_HOUSING_OBJECT_RE = re.compile(
    r"(?i)(?:"
    r"\b(?:квартир|вилл|апартамент|жиль[её]|недвижимост|студи|комнат|спальн|"
    r"участ(?:ок|ка|ке|ку|ком|ки|ков|ках)|земл|bedroom|rental|снять|сниму|снимаю|"
    r"снимаем|аренд|сдам|сдаю|сдаём|сдаем|сдаётся|сдается|посуточно|"
    r"for\s+rent|to\s+rent)\w*|"
    r"\b(?:продам|продаю|продаем|продается|продаётся|куплю|купить|покупаю|покупаем|"
    r"сниму|снять|сдам|сдаю)\s+(?:[а-яё]+\s+)?дом(?:а|у|ом|е|ов)?\b"
    r")"
)
# Барахолка / мелочь в лирах — не недвижимость
_FLEA_MARKET_RE = re.compile(
    r"(?i)("
    r"барахолк|"
    r"\b\d{1,5}\s*лир\w*\b|"
    r"\bлир\w*\b|"
    r"нижн\w*\s+ряд|"
    r"верхн\w*\s+ряд|"
    r"ряд\s+по\s+\d|"
    r"за\s+все\s+\d+\s*лир"
    r")"
)
_VEHICLE_STRONG_RE = re.compile(
    r"(?i)\b("
    r"авто(?:мобил\w*)?|toyota|bmw|mercedes|hyundai|kia|suzuki|"
    r"mitsubishi|honda\s+civic|toyota|avanza|innova|mobil|"
    r"седан|внедорожник|кроссовер|минивэн|кабриолет|"
    r"акпп|мкпп|автомат\w*\s+коробк|правый\s+руль|левый\s+руль"
    r")\b"
)

BIKE_STRONG_KEYWORDS = {
    "yamaha",
    "honda",
    "vespa",
    "xmax",
    "nmax",
    "aerox",
    "pcx",
    "vario",
    "click",
    "adv",
}

class MessageMonitor:
    def __init__(self, bot: Bot, db, openai_api_key: str = None):
        self.bot = bot
        self.db = db
        self.listening_chats = MONITORING_CONFIG["listening_chats"]
        self.disallowed_keywords = MONITORING_CONFIG["disallowed_keywords"]
        self.disallowed_users = MONITORING_CONFIG.get("disallowed_users") or {}
        self.disallowed_user_ids = {
            int(k): v
            for k, v in (MONITORING_CONFIG.get("disallowed_user_ids") or {}).items()
        }
        self.disallowed_display_names = {
            str(k).strip().lower(): v
            for k, v in (MONITORING_CONFIG.get("disallowed_display_names") or {}).items()
        }
        self.user_keywords: Dict[int, Dict[str, List[str]]] = {}
        self.topic_keywords: Dict[str, Set[str]] = {}
        self.user_topics: Dict[int, Set[str]] = {}
        self.user_settings: Dict[int, Dict] = {}
        self.message_queue: Dict[int, List[str]] = {}
        self.message_cache: Dict[str, Set[int]] = {}  # Cache for processed messages
        self.subscribers: Dict[int, Set[str]] = {}  # user_id -> set of niches
        self.patterns = NICHES_KEYWORDS  # Используем NICHES_KEYWORDS вместо PATTERNS
        self._load_topics()
        
        # Улучшенная дедупликация сообщений
        self.message_hashes: Dict[str, datetime] = {}  # message_hash -> timestamp
        self.duplicate_window = 3600  # 1 час - окно для дедупликации
        # Кэш подписки на канал новостей: user_id -> (ok: bool, checked_at: float)
        self._channel_member_cache: Dict[int, tuple] = {}
        # Когда слали nudge «вернись в канал»: user_id -> unix ts
        self._channel_nudge_at: Dict[int, float] = {}

        # AI классификатор (опционально)
        self.ai_classifier = None
        if openai_api_key:
            try:
                self.ai_classifier = AIClassifier(openai_api_key)
                logger.info("🤖 AI классификатор инициализирован")
            except Exception as e:
                logger.warning(f"⚠️ Не удалось инициализировать AI классификатор: {e}")
                self.ai_classifier = None

        # Локальный семантический fallback (бесплатно, когда GPT недоступен)
        self.semantic_sniper = None
        if SemanticSniper is not None:
            try:
                self.semantic_sniper = SemanticSniper()
                logger.info("🎯 Semantic sniper инициализирован (GPT fallback)")
            except Exception as e:
                logger.warning(f"⚠️ Не удалось инициализировать semantic sniper: {e}")
                self.semantic_sniper = None
        else:
            logger.warning("⚠️ Semantic sniper недоступен (нет зависимостей)")

    async def _is_news_channel_member(self, user_id: int) -> bool:
        """Подписка на канал новостей с коротким кэшем."""
        now = time.time()
        cached = self._channel_member_cache.get(user_id)
        if cached and (now - cached[1]) < CHANNEL_MEMBER_CACHE_SEC:
            return bool(cached[0])
        try:
            member = await self.bot.get_chat_member(NEWS_CHANNEL, user_id)
            status = getattr(member, "status", None)
            ok = status in ("member", "administrator", "creator")
            if status == "restricted":
                ok = bool(getattr(member, "is_member", True))
        except Exception as e:
            logger.warning(
                "channel membership check failed user=%s: %s", user_id, e
            )
            # fail-open на сбое API, чтобы не резать всех лидов из-за сети
            ok = True
        self._channel_member_cache[user_id] = (ok, now)
        return ok

    async def _nudge_resubscribe_channel(self, user_id: int) -> None:
        """Один раз в N часов: вернись в канал, иначе лиды на паузе."""
        now = time.time()
        last = self._channel_nudge_at.get(user_id, 0.0)
        if now - last < CHANNEL_NUDGE_COOLDOWN_SEC:
            return
        self._channel_nudge_at[user_id] = now
        text = (
            "📢 Лиды на паузе: нужна подписка на канал новостей Lead Hunter.\n\n"
            f"Подпишитесь: {NEWS_CHANNEL_URL}\n\n"
            "Как вернётесь в канал — заявки снова начнут приходить."
        )
        kb = InlineKeyboardMarkup(row_width=1)
        kb.add(
            InlineKeyboardButton("📢 Открыть канал", url=NEWS_CHANNEL_URL),
            InlineKeyboardButton(
                "✅ Я подписался — проверить", callback_data="check_news_sub"
            ),
        )
        try:
            await self.bot.send_message(user_id, text, reply_markup=kb)
        except Exception as e:
            logger.warning("channel nudge failed user=%s: %s", user_id, e)

    async def _allow_lead_for_user(self, user_id: int, sub_status: dict) -> bool:
        """На триале без канала — лиды не шлём. Платных не трогаем."""
        if not REQUIRE_CHANNEL_SUB or not REQUIRE_CHANNEL_DURING_TRIAL:
            return True
        if str(user_id) == str(ADMIN_CHAT_ID):
            return True
        if not sub_status.get("trial_active"):
            return True
        if await self._is_news_channel_member(user_id):
            return True
        logger.info(
            "🚫 Skip lead for trial user %s — not in %s", user_id, NEWS_CHANNEL
        )
        await self._nudge_resubscribe_channel(user_id)
        return False

    def _create_message_hash(self, message_text: str, sender_id: int) -> str:
        """
        Создает уникальный хеш сообщения на основе текста и отправителя
        """
        import hashlib
        # Нормализуем текст: убираем лишние пробелы, приводим к нижнему регистру
        normalized_text = ' '.join(message_text.lower().split())
        # Создаем хеш из нормализованного текста и ID отправителя
        hash_input = f"{normalized_text}:{sender_id}"
        return hashlib.md5(hash_input.encode('utf-8')).hexdigest()

    @staticmethod
    def _normalize_for_moderation(message_text: str) -> str:
        """
        Нормализация текста для модерации/антиспама.

        Убираем variation selectors/ZWJ, заменяем омоглифы (латинские буквы на кириллицу),
        чтобы повторяющиеся "эмодзи-сетки" детектировались регулярками, и приводим к нижнему регистру.
        """
        if not message_text:
            return ""
        
        # 1. Убираем ZWJ и Variation Selectors
        text = _VARIATION_SELECTORS_RE.sub("", message_text)
        
        # 2. Заменяем похожие латинские буквы на кириллицу (Омоглифы)
        # Спамеры часто пишут "P" (англ) вместо "Р" (рус) или "C" вместо "С"
        translation_table = str.maketrans({
            'a': 'а', 'c': 'с', 'e': 'е', 'o': 'о', 'p': 'р', 'x': 'х', 'y': 'у', 
            'A': 'а', 'C': 'с', 'E': 'е', 'O': 'о', 'P': 'р', 'X': 'х', 'Y': 'у',
            'H': 'н', 'B': 'в', 'K': 'к', 'M': 'м', 'T': 'т'
        })
        text = text.translate(translation_table)

        # 3. Приводим к нижнему регистру
        return text.lower()

    @staticmethod
    def _escape_html(value: str) -> str:
        """Экранирует текст для безопасного HTML parse_mode в Telegram."""
        return html.escape(value or "")

    def _is_blocked_sender(
        self,
        sender_id: Optional[int] = None,
        sender_username: Optional[str] = None,
        sender_first_name: Optional[str] = None,
        sender_last_name: Optional[str] = None,
    ) -> Optional[str]:
        """Бан автора по ID / @username / отображаемому имени."""
        if sender_id is not None:
            try:
                sid = int(sender_id)
            except (TypeError, ValueError):
                sid = None
            if sid is not None and sid in self.disallowed_user_ids:
                return f"user_id={sid} ({self.disallowed_user_ids[sid]})"

        if sender_username:
            uname = sender_username.strip().lstrip("@").lower()
            for key in self.disallowed_users:
                key_norm = str(key).strip().lstrip("@").lower()
                if key_norm and key_norm == uname:
                    return f"@{uname}"

        full_name = f"{sender_first_name or ''} {sender_last_name or ''}".strip().lower()
        if full_name:
            if full_name in self.disallowed_display_names:
                return f"name={full_name}"
            # Частичное совпадение по токенам (фамилия без имени)
            for banned_name in self.disallowed_display_names:
                if banned_name and banned_name in full_name.split():
                    return f"name_token={banned_name}"
                if banned_name and banned_name == full_name:
                    return f"name={banned_name}"
        try:
            blocked = spam_blocklist.is_sender_blocked(
                sender_username=sender_username,
                sender_name=full_name or None,
            )
            if blocked:
                return blocked
        except Exception as e:
            logger.error(f"❌ spam_blocklist sender check failed: {e}")
        return None

    def _is_hard_banned(self, message_text: str) -> Optional[str]:
        """
        Проверяет текст на жёсткие причины блокировки.

        Returns:
            Причина (строка) если нужно блокировать, иначе None.
        """
        text = self._normalize_for_moderation(message_text)
        for rx in _HARD_BAN_REGEXES:
            if rx.search(text):
                return f"HARD_BAN:{rx.pattern}"
        return None

    def _is_duplicate_message(self, message_text: str, sender_id: int) -> bool:
        """
        Проверяет, является ли сообщение дубликатом
        """
        message_hash = self._create_message_hash(message_text, sender_id)
        current_time = datetime.now()
        
        # Проверяем, есть ли такой хеш в кэше
        if message_hash in self.message_hashes:
            # Проверяем, не устарел ли хеш
            if (current_time - self.message_hashes[message_hash]).total_seconds() < self.duplicate_window:
                logger.info(f"🔄 Найден дубликат сообщения от пользователя {sender_id}")
                return True
        
        # Если хеша нет или он устарел, обновляем кэш
        self.message_hashes[message_hash] = current_time
        
        # Очищаем старые хеши (старше 24 часов)
        old_hashes = []
        for hash_key, timestamp in self.message_hashes.items():
            if (current_time - timestamp).total_seconds() > 86400:  # 24 часа
                old_hashes.append(hash_key)
        
        for hash_key in old_hashes:
            del self.message_hashes[hash_key]
        
        return False

    async def _hybrid_classify_message(self, message_text: str, sender_username: str = None) -> Dict:
        """
        Гибридная классификация:
        1) Спам-фильтр (дешево)
        2) Паттерны + intent (дешево, бесплатно)
        3) AI (дорого, только как fallback)
        """
        # 1. Быстрая проверка на спам
        if self.is_spam_message(message_text):
            return {
                "message_type": "СПАМ",
                "is_spam": True,
                "niches": [],
                "context": "Отфильтровано спам-фильтрами",
                "urgency": "не срочно",
                "budget": "",
                "confidence": 95,
                "reason": "Отфильтровано спам-фильтрами",
            }

        # 1.1. Проверка на информационные сообщения от ботов (правила чата, инструкции)
        text_lower = message_text.lower()
        informational_patterns = [
            r"уважаемые\s+участники\s+чата",
            r"наш\s+чат\s+—\s+площадка",
            r"правила\s+публикации",
            r"правила\s+чата",
            r"соблюдайте.*правила",
            r"бот.*поможет",
            r"ботик.*помоги",
            r"наш\s+помощник.*бот",
            r"для\s+безопасности\s+введены\s+меры",
            r"автоматизированная\s+модерация",
            r"профессиональные\s+участники",
            r"платные\s+пакеты",
            r"бесплатных\s+тариф",
            r"информация\s+о\s+правилах",
        ]

        is_informational = False
        for pattern in informational_patterns:
            if re.search(pattern, text_lower, re.IGNORECASE):
                is_informational = True
                break

        if is_informational and sender_username:
            username_lower = sender_username.lower()
            if "bot" in username_lower or "informant" in username_lower or "keeper" in username_lower:
                logger.info(f"🚫 Информационное сообщение от бота {sender_username}, блокируем")
                return {
                    "message_type": "ОБЩЕНИЕ",
                    "is_spam": True,
                    "niches": [],
                    "context": "Информационное сообщение от бота",
                    "urgency": "не срочно",
                    "budget": "",
                    "confidence": 100,
                    "reason": "Информационное сообщение от бота",
                }

        text = text_lower

        # 1.2. Спам о работе / эскорт-bait подработки (до паттернов/AI)
        bait_hit = self._match_job_bait_spam(text)
        if bait_hit:
            logger.info(f"🚫 Спам о работе/эскорт-bait обнаружен: {bait_hit}")
            return {
                "message_type": "СПАМ",
                "is_spam": True,
                "niches": [],
                "context": "Спам-подработка / эскорт-bait",
                "urgency": "не срочно",
                "budget": "",
                "confidence": 95,
                "reason": f"Спам о работе/эскорт-bait: {bait_hit}",
            }

        # 1.3. Спам о репликах/копиях брендов (до паттернов/AI)
        replica_spam_patterns = [
            r"реплик.*lux.*бренд",
            r"1:1\s*реплик",
            r"копии\s*ааа",
            r"копии\s*аа\b",
            r"реплик.*бренд",
            r"worldwide\s+shipping",
            r"прямые\s+поставщики",
            r"поиск\s+по\s+фото",
            r"полное\s+сопровождени",
        ]

        has_replica_keywords = any(
            re.search(pattern, text, re.IGNORECASE) for pattern in replica_spam_patterns
        )
        has_replica_and_delivery = bool(
            re.search(r"реплик|копии.*аа", text, re.IGNORECASE)
            and re.search(r"доставк|shipping", text, re.IGNORECASE)
        )

        if has_replica_keywords or has_replica_and_delivery:
            logger.info("🚫 Спам о репликах/копиях брендов обнаружен")
            return {
                "message_type": "СПАМ",
                "is_spam": True,
                "niches": [],
                "context": "Спам о репликах/копиях брендов",
                "urgency": "не срочно",
                "budget": "",
                "confidence": 95,
                "reason": "Спам о репликах/копиях брендов (не транспорт)",
            }

        # 2. PRE-FILTER: паттерны (бесплатно)
        found_niches = set()
        for niche, patterns in self.patterns.items():
            for pattern in patterns:
                try:
                    if re.search(pattern, text):
                        if niche == "Продажа недвижимости" and self._is_freelancer_context(text):
                            logger.info(
                                f"🔍 Пропускаем нишу '{niche}' - это поиск фрилансера, а не недвижимости"
                            )
                            continue
                        if niche == "Фотограф" and self._is_phone_sale_context(text):
                            logger.info(
                                f"🔍 Пропускаем нишу '{niche}' - это продажа телефона, а не поиск фотографа"
                            )
                            continue
                        found_niches.add(niche)
                        break
                except Exception as e:
                    logger.error(
                        f"❌ Ошибка при проверке паттерна '{pattern}' для ниши '{niche}': {e}"
                    )

        if found_niches:
            found_niches = self._filter_real_estate_niches_by_negative_keywords(
                message_text, found_niches
            )
            found_niches = self._postprocess_niches(message_text, found_niches)
            found_niches = self._resolve_realty_demand_vs_sale(message_text, found_niches)

        beauty_ai_route = False
        if found_niches:
            logger.info(f"✅ Pre-filter: ниши найдены по паттернам: {found_niches}. AI не вызываем.")

            msg_type = "ОБЩЕНИЕ"
            search_markers = [
                "ищу",
                "ищем",
                "нужен",
                "нужна",
                "нужны",
                "нужно",
                "требуется",
                "найти",
                "куплю",
                "покупаю",
                "покупаем",
                "сниму",
                "подскажите",
                "посоветуйте",
                "порекомендуйте",
                "кто знает",
                "есть ли",
                "кто может",
                "кто умеет",
                "кто снимет",
                "кто снимает",
                "кто делает",
                "посоветуй",
                "на заказ",
            ]
            offer_markers = [
                "предлагаю",
                "предлагаем",
                "сдам",
                "сдаю",
                "сдаем",
                "сдаётся",
                "сдается",
                "сдаются",
                "продам",
                "продаю",
                "продаем",
                "продается",
                "продаётся",
                "делаю",
                "работаю",
                "услуги",
                "оказываю",
                "записываю",
                "свободные окна",
                "прайс",
                # НЕ «в аренду» — ломает «ищу квартиру в аренду» (спрос)
                "прокат",
                "продакшн",
                "production",
                "бронирован",
                "партфолио",
            ]
            search_markers = search_markers + [
                "заказать",
                "заказ по",
                "заказ на",
                "есть заказ",
                "хочу",
                "арендую",
                "арендовать",
                "снять",
                "снимем",
                "кто сда",
                "кто сдает",
                "кто сдаёт",
                "в аренду",
                "looking for",
                "need a",
                "need an",
                "need",
                "seeking",
                "want to rent",
                "to rent",
                "video shooting",
                "videographer",
                "videograph",
                "ваканси",
                "требуется",
                "remote",
                "freelance",
                "фриланс",
            ]
            offer_markers = offer_markers + [
                "for rent",
                "available for rent",
                "renting out",
                "for sale",
                "генерирую",
                "генерируем",
                "портфолио",
                # НЕ голое «пишите» / «пишу в лс» — почти каждый лид так пишет
            ]
            if found_niches & set(SERVICE_QUESTION_NICHES):
                search_markers = search_markers + SERVICE_QUESTION_MARKERS
            # «делаю/шью X на заказ» у исполнителя ≠ спрос клиента.
            # Но «рилсы/видео/съёмка на заказ» — как раз клиентский спрос, не трогаем.
            # «вам не нужно» / «не нужно заниматься» — риторика продавца, не ПОИСК
            text_for_intent = re.sub(
                r"(?i)\b(?:делаю|делаем|шью|шьём|шьем|вяжу|готовлю|пеку|рисую|"
                r"создаю|принимаю)\b.{0,40}\bна\s+заказ\b",
                " ",
                text,
            )
            text_for_intent = re.sub(
                r"(?i)\b(?:вам\s+)?не\s+нуж(?:но|ен|на|ны)\b",
                " ",
                text_for_intent,
            )
            # Word-boundary markers: иначе «ищу» матчит «жарищу», «ем» внутри слов и т.п.
            has_search = self._text_has_phrase_markers(text_for_intent, search_markers)
            has_offer = self._text_has_phrase_markers(text, offer_markers)
            if has_search and has_offer and re.search(
                r"(?i)\b(продам|продаю|продаем|продается|продаётся|продаются|сдам|сдаю|сдаём|сдаем)\b",
                text,
            ):
                # «продаются … напишите хочу фото» — оффер, не поиск фотографа
                msg_type = "ПРЕДЛОЖЕНИЕ"
            elif has_search and has_offer and (found_niches & DEMAND_ONLY_NICHES):
                # Сервисные ниши: оффер+ложный «нужно» → ПРЕДЛОЖЕНИЕ (demand-only отрежет)
                msg_type = "ПРЕДЛОЖЕНИЕ"
            elif has_search:
                msg_type = "ПОИСК"
            elif has_offer:
                msg_type = "ПРЕДЛОЖЕНИЕ"
            elif found_niches & set(BEAUTY_AI_ROUTE_NICHES):
                logger.info(
                    f"🤔 Бьюти-ниша {found_niches} без маркера спроса — отправляем в AI"
                )
                beauty_ai_route = True
            else:
                # Голое упоминание ниши без спроса/оффера — не лид
                # (иначе «халтурка, фотограф участков» уходило как ОБЩЕНИЕ/фотограф)
                logger.info(
                    f"🚫 Паттерны нашли {found_niches}, но нет спроса/оффера → пропускаем как ОБЩЕНИЕ"
                )
                return {
                    "message_type": "ОБЩЕНИЕ",
                    "is_spam": False,
                    "niches": [],
                    "context": "Упоминание ниши без спроса/предложения услуги",
                    "urgency": "не срочно",
                    "budget": "",
                    "confidence": 90,
                    "reason": "ОБЩЕНИЕ без лид-интента — не рассылаем",
                }

            if not beauty_ai_route:
                result = {
                    "message_type": msg_type,
                    "is_spam": False,
                    "niches": list(found_niches),
                    "context": f"Найдены паттерны: {', '.join(found_niches)}",
                    "urgency": "не срочно",
                    "budget": "",
                    "confidence": 100,
                    "reason": "Pre-filter: ниши найдены паттернами, AI не нужен",
                }
                return self._apply_demand_only_filter(result, message_text)
            found_niches = set()

        # 3. INTENT FILTER (бесплатно)
        intent_keywords = [
            # RU: поиск/потребность
            r"ищ[уею]",
            r"нужен",
            r"нужна",
            r"нужны",
            r"требуется",
            r"посоветуйте",
            r"нужно",
            r"\bхочу\b",
            r"\bхотим\b",
            r"хотел(а|и|ось)?",
            r"подскажите",
            r"где\s+найти",
            r"кто\s+знает",
            r"кто\s+(может|умеет|сделает|снимет|пофоткает|поможет)",
            r"есть\s+ли",
            r"контакт(ы)?",
            r"как\s+связаться",
            r"подскажите\s+контакт(ы)?",
            r"в\s+лс",
            r"в\s+личк",
            r"в\s+директ",
            # RU: коммерция
            r"куплю",
            r"продам",
            r"сдам",
            r"сниму",
            r"аренд[ау]",
            r"цена",
            r"стоимость",
            r"бюджет",
            r"прайс",
            r"услуг[аи]",
            r"заказ",
            r"обмен",
            r"сколько\s+стоит",
            # EN: intent/commerce
            r"\blooking for\b",
            r"\bneed\b",
            r"\bwant\b",
            r"\brent\b",
            r"\bbuy\b",
            r"\bsell\b",
            r"\bprice\b",
            r"\bcost\b",
            r"\bbudget\b",
            # Срочность (без «сегодня/сейчас/$» — слишком широко, жрали AI-бюджет)
            r"срочно",
        ]

        # «Если вам нужен сайт — пишите» у продавца ≠ клиентский спрос
        text_for_intent = re.sub(
            r"(?i)если\s+(?:вам|тебе|кому)\s+нуж\w*",
            " ",
            text,
        )
        has_intent = any(
            re.search(kw, text_for_intent, re.IGNORECASE) for kw in intent_keywords
        ) or self._beauty_niche_hit(text_for_intent)
        if not has_intent:
            return {
                "message_type": "ОБЩЕНИЕ",
                "is_spam": False,
                "niches": [],
                "context": "Обычное общение (pre-filter: нет маркеров поиска/коммерции)",
                "urgency": "не срочно",
                "budget": "",
                "confidence": 0,
                "reason": "Pre-filter: нет intent-маркеров, AI пропущен",
            }

        # 3.1 FX/crypto без жилья — не гоняем в AI/sniper
        # (ниша «Обмен валют» снята; ловим и омоглифы USDТ)
        text_fx = spam_blocklist.normalize_crypto_homoglyphs(text)
        if _FX_CRYPTO_RE.search(text_fx) and not re.search(
            r"квартир|вилл|апартамент|жиль[её]|(?<!для\s)\bдом\w*\b|участ|недвижимост",
            text,
            re.IGNORECASE,
        ):
            logger.info("💸 FX/crypto без жилья — AI пропущен")
            return {
                "message_type": "ОБЩЕНИЕ",
                "is_spam": False,
                "niches": [],
                "context": "FX/crypto без недвижимости",
                "urgency": "не срочно",
                "budget": "",
                "confidence": 90,
                "reason": "Pre-filter: FX/crypto без жилья, AI пропущен",
            }

        # 4. Локальный sniper ДО GPT (экономит бюджет при росте потока listeners)
        prefer_sniper_first = os.getenv(
            "AI_PREFER_SNIPER_FIRST", "1"
        ).strip().lower() in ("1", "true", "yes", "on")
        if prefer_sniper_first and not beauty_ai_route:
            sniper_first = self._classify_with_sniper(message_text)
            if sniper_first is not None and sniper_first.get("niches"):
                logger.info(
                    "🎯 Sniper-first: ниши без GPT %s (score=%s)",
                    sniper_first.get("niches"),
                    sniper_first.get("confidence"),
                )
                return self._apply_demand_only_filter(sniper_first, message_text)

        # 5. AI FALLBACK (дорого) → при недоступности GPT — локальный sniper
        if self.ai_classifier:
            logger.info("🤔 Паттерны не справились, но есть intent. Вызываем AI...")
            try:
                ai_result = await self.ai_classifier.classify_message(message_text)

                if ai_result.get("niches"):
                    filtered_niches = self._filter_real_estate_niches_by_negative_keywords(
                        message_text, set(ai_result.get("niches", []))
                    )
                    filtered_niches = self._postprocess_niches(message_text, filtered_niches)
                    ai_result["niches"] = list(filtered_niches)

                ai_result.setdefault("message_type", "ОБЩЕНИЕ")
                ai_result.setdefault("is_spam", False)
                ai_result.setdefault("niches", [])
                ai_result.setdefault("context", "AI fallback")
                ai_result.setdefault("urgency", "не срочно")
                ai_result.setdefault("budget", "")
                ai_result.setdefault("confidence", 0)
                ai_result.setdefault("reason", "AI fallback")

                # GPT ответил нишами — ок (но режем seller-офферы в service-нишах)
                if ai_result.get("niches"):
                    return self._apply_demand_only_filter(ai_result, message_text)

                # GPT недоступен (quota/pause/budget) — резерв: локальный sniper
                if ai_result.get("ai_unavailable"):
                    sniper_result = self._classify_with_sniper(message_text)
                    if sniper_result is not None:
                        return self._apply_demand_only_filter(
                            sniper_result, message_text
                        )
                return self._apply_demand_only_filter(ai_result, message_text)
            except Exception as e:
                logger.error(f"❌ Ошибка AI: {e}")

        sniper_result = self._classify_with_sniper(message_text)
        if sniper_result is not None:
            return self._apply_demand_only_filter(sniper_result, message_text)

        return {
            "message_type": "ОБЩЕНИЕ",
            "is_spam": False,
            "niches": [],
            "context": "Fallback: AI недоступен/ошибка, паттерны не сработали",
            "urgency": "не срочно",
            "budget": "",
            "confidence": 0,
            "reason": "Fallback (ничего не найдено)",
        }

    def _classify_with_sniper(self, message_text: str) -> Optional[Dict]:
        """Локальный semantic fallback. None = sniper выключен / нет матча."""
        if not self.semantic_sniper:
            return None
        try:
            result = self.semantic_sniper.classify_fallback(message_text)
            niches = set(result.get("niches") or [])
            if niches:
                niches = self._filter_real_estate_niches_by_negative_keywords(
                    message_text, niches
                )
                niches = self._postprocess_niches(message_text, niches)
                result["niches"] = list(niches)
            if result.get("niches"):
                logger.info(
                    f"🎯 Sniper поймал ниши без GPT: {result.get('niches')} "
                    f"(score={result.get('confidence')})"
                )
                return result
            logger.info(f"🎯 Sniper: нет матча ({result.get('reason')})")
            return None
        except Exception as e:
            logger.error(f"❌ Ошибка semantic sniper: {e}")
            return None

    def _is_freelancer_context(self, text_lower: str) -> bool:
        """
        Признаки поиска фрилансера/исполнителя в контексте тематики (не поиск недвижимости).
        """
        is_freelancer_search = re.search(
            r"фрілансер|фрилансер|переводчик|перекладач|дизайнер|таргетолог|"
            r"оформлювати|контент|пости|каруселі|canva|instagram",
            text_lower,
            re.IGNORECASE,
        )
        has_real_estate_in_context = re.search(
            r"нерухомість|недвижимость|инвестиц", text_lower, re.IGNORECASE
        )
        return bool(is_freelancer_search and has_real_estate_in_context)

    def _is_phone_sale_context(self, text_lower: str) -> bool:
        """
        Продажа телефона/техники с упоминанием камеры (не запрос фотографа).
        """
        is_phone_sale = re.search(
            r"iphone|айфон|телефон|смартфон|продам.*\d+\s*(gb|гб|mln|млн)",
            text_lower,
            re.IGNORECASE,
        )
        has_camera = re.search(r"камер(а|ы|е|ой|у|ах)", text_lower, re.IGNORECASE)
        return bool(is_phone_sale and has_camera)

    def _load_topics(self):
        """Загружает темы и ключевые слова из content.py"""
        for topic, data in MONITORING_TOPICS.items():
            self.topic_keywords[topic] = set(data["keywords"])

    async def update_user_data(self):
        """Обновляет данные пользователей из базы"""
        users = await self.db.get_all_users()
        for user_data in users:
            user_id = user_data['user_id']
            # Получаем список ниш (categories)
            categories = json.loads(user_data.get('categories', '[]'))
            if user_id not in self.user_topics:
                self.user_topics[user_id] = set()
            for cat in categories:
                self.user_topics[user_id].add(cat.lower())
            # Обновляем настройки
            settings = json.loads(user_data.get('settings', '{}'))
            self.user_settings[user_id] = settings or {
                "notification_frequency": "instant",
                "is_paused": False,
                "custom_keywords": set()
            }
            # Инициализируем очередь сообщений
            if user_id not in self.message_queue:
                self.message_queue[user_id] = []

    async def process_message(self, message_text: str, chat_title: str = None, message_link: str = None):
        """
        Анализирует текст сообщения, определяет категории (ниши) и рассылает только тем, кто подписан на найденные ниши
        """
        if not message_text:
            return

        logger.info(f"🔍 Анализ сообщения из чата: {chat_title}")
        text = message_text.lower()
        found_niches = set()

        # Поиск по паттернам
        for niche, patterns in self.patterns.items():
            for pattern in patterns:
                try:
                    if re.search(pattern, text):
                        found_niches.add(niche)
                        logger.info(f"✅ Найдена ниша: {niche}")
                        break
                except Exception as e:
                    logger.error(f"❌ Ошибка при проверке паттерна '{pattern}' для ниши '{niche}': {e}")

        if not found_niches:
            logger.info("❌ Категории не найдены, сообщение не будет разослано")
            return

        logger.info(f"📊 Найдено ниш: {found_niches}")
        
        # Рассылка только тем, кто подписан на найденные ниши
        for user_id, user_niches in self.subscribers.items():
            if found_niches & user_niches:
                try:
                    user = await self.db.get_user(user_id)
                    if not user:
                        logger.warning(f"⚠️ Пользователь {user_id} не найден в базе")
                        continue

                    safe_niches = self._escape_html(", ".join(found_niches))
                    safe_text = self._escape_html(message_text)
                    safe_chat = self._escape_html(chat_title or "Неизвестный чат")
                    notification = (
                        f"🔔 <b>Новое сообщение в категориях:</b> {safe_niches}\n\n"
                        f"📝 {safe_text}\n\n"
                        f"💬 Чат: {safe_chat}\n"
                    )
                    if message_link:
                        safe_link = self._escape_html(message_link)
                        notification += f"🔗 Ссылка: <a href=\"{safe_link}\">{safe_link}</a>"

                    await self.bot.send_message(user_id, notification, parse_mode="HTML")
                    logger.info(f"✅ Уведомление отправлено пользователю {user_id}")
                except Exception as e:
                    logger.error(f"❌ Ошибка отправки уведомления пользователю {user_id}: {e}")

    async def schedule_daily_digest(self, user_id: int):
        """Планирует ежедневный дайджест"""
        while True:
            # Ждем до следующего дня
            now = datetime.now()
            next_day = now.replace(hour=20, minute=0, second=0, microsecond=0)
            if next_day <= now:
                next_day += timedelta(days=1)
            
            wait_seconds = (next_day - now).total_seconds()
            await asyncio.sleep(wait_seconds)
            
            # Отправляем дайджест
            if user_id in self.message_queue and self.message_queue[user_id]:
                messages = self.message_queue[user_id]
                self.message_queue[user_id] = []
                
                digest = (
                    "📊 Ежедневный дайджест:\n\n"
                    f"За последние 24 часа найдено {len(messages)} сообщений:\n\n"
                )
                
                # Добавляем первые 5 сообщений
                for msg in messages[:5]:
                    digest += f"• {msg}\n\n"
                
                if len(messages) > 5:
                    digest += f"... и еще {len(messages) - 5} сообщений"
                
                await self.bot.send_message(user_id, digest)

    async def schedule_weekly_digest(self, user_id: int):
        """Планирует еженедельный дайджест"""
        while True:
            # Ждем до следующего понедельника
            now = datetime.now()
            next_monday = now.replace(hour=20, minute=0, second=0, microsecond=0)
            while next_monday.weekday() != 0:  # 0 = понедельник
                next_monday += timedelta(days=1)
            
            if next_monday <= now:
                next_monday += timedelta(days=7)
            
            wait_seconds = (next_monday - now).total_seconds()
            await asyncio.sleep(wait_seconds)
            
            # Отправляем дайджест
            if user_id in self.message_queue and self.message_queue[user_id]:
                messages = self.message_queue[user_id]
                self.message_queue[user_id] = []
                
                digest = (
                    "📊 Еженедельный дайджест:\n\n"
                    f"За последнюю неделю найдено {len(messages)} сообщений:\n\n"
                )
                
                # Группируем сообщения по темам
                topics = {}
                for msg in messages:
                    for topic in self.user_topics[user_id]:
                        if topic in msg.lower():
                            if topic not in topics:
                                topics[topic] = []
                            topics[topic].append(msg)
                
                # Добавляем статистику по темам
                for topic, msgs in topics.items():
                    digest += f"📌 {topic.capitalize()}: {len(msgs)} сообщений\n"
                
                digest += "\n💡 Используйте /settings для изменения частоты уведомлений"
                
                await self.bot.send_message(user_id, digest)

    def _filter_real_estate_niches_by_negative_keywords(
        self, message_text: str, niches: Set[str]
    ) -> Set[str]:
        """
        Убирает ниши недвижимости, если текст явно про товары/вещи (топпер/матрас и т.п.).

        Правила:
        - Если найдено любое слово из REAL_ESTATE_NEGATIVE_KEYWORDS -> удаляем ниши недвижимости.
        - Если найдено слово "размер", но нет контекста земли ("участок/соток/земля") -> удаляем ниши недвижимости.
        """
        if not niches:
            return niches

        if not (niches & REAL_ESTATE_NICHES):
            return niches

        text_lower = (message_text or "").lower()

        has_negative = any(word in text_lower for word in REAL_ESTATE_NEGATIVE_KEYWORDS)
        has_transport_context = any(w in text_lower for w in TRANSPORT_CONTEXT_KEYWORDS)
        has_housing_context = bool(_HOUSING_WORD_RE.search(text_lower)) or any(
            w in text_lower for w in HOUSING_CONTEXT_KEYWORDS
        )

        has_size_word = "размер" in text_lower
        has_land_context = any(w in text_lower for w in REAL_ESTATE_LAND_CONTEXT_KEYWORDS)
        has_size_without_land = has_size_word and not has_land_context

        # Крипта/FX без явного жилья → не недвижимость («куплю … переводом», «ищу … рядом»)
        has_fx_crypto = bool(_FX_CRYPTO_RE.search(text_lower))
        if has_fx_crypto and not has_housing_context:
            return set(n for n in niches if n not in REAL_ESTATE_NICHES)

        # Барахолка / «продам по 250лир, нижний ряд» без жилья → не недвижимость
        if _FLEA_MARKET_RE.search(text_lower) and not has_housing_context:
            return set(n for n in niches if n not in REAL_ESTATE_NICHES)

        # «купить обогреватель для дома» — не продажа недвижимости
        if _HOUSEHOLD_FOR_HOME_RE.search(text_lower):
            return set(n for n in niches if n not in REAL_ESTATE_NICHES)

        # «пока он не дома» / «чтобы дома стояли» — наречие, не объект недвижимости
        if _AT_HOME_ADVERB_RE.search(text_lower) and not _STRONG_HOUSING_RE.search(
            text_lower
        ):
            return set(n for n in niches if n not in REAL_ESTATE_NICHES)

        # «покупаю цветы чтобы дома стояли» — не продажа недвижимости
        if _FLOWERS_AT_HOME_RE.search(text_lower) and not _STRONG_HOUSING_RE.search(
            text_lower
        ):
            return set(n for n in niches if n not in REAL_ESTATE_NICHES)

        # «куплю гантели … для занятий дома» — не продажа недвижимости
        if _HOME_PURPOSE_RE.search(text_lower) and not _HOUSING_OBJECT_RE.search(
            text_lower
        ):
            return set(n for n in niches if n not in REAL_ESTATE_NICHES)

        # Убираем недвижимость при явном НЕ-недвижимость контексте, либо при транспорте БЕЗ признаков жилья.
        # Важно: сообщения про жильё могут упоминать "прокат байков" как удобство — это не повод убирать недвижимость.
        if has_negative or has_size_without_land or (has_transport_context and not has_housing_context):
            return set(n for n in niches if n not in REAL_ESTATE_NICHES)

        return niches

    def _apply_demand_only_filter(
        self, result: Dict, message_text: str = ""
    ) -> Dict:
        """Service niches: keep only client demand (ПОИСК), drop seller offers."""
        if not result or result.get("is_spam"):
            return result
        niches = set(result.get("niches") or [])
        if not niches:
            return result

        msg_type = (result.get("message_type") or "").upper()
        text_l = (message_text or "").lower()

        # Explicit client demand — never treat as seller voice.
        # «вам не нужно заниматься» — риторика продавца, не спрос.
        text_for_demand = re.sub(
            r"(?i)\b(?:вам\s+)?не\s+нуж(?:но|ен|на|ны)\b",
            " ",
            text_l,
        )
        has_client_demand = bool(
            re.search(
                r"(?i)(?<![А-Яа-яЁёA-Za-z])(ищу|ищем|ищет|нужен|нужна|нужны|нужно|"
                r"требуется|сниму|снимем|куплю|подскажите|посоветуйте|"
                r"looking\s+for|\bneed\b)"
                r"(?![А-Яа-яЁёA-Za-z])",
                text_for_demand,
            )
        )

        # Explicit seller self-promo even if model says ПОИСК
        # (не используем голое «пишите в лс» — это CTA и у реальных лидов)
        seller_voice = bool(
            re.search(
                r"(?i)\b("
                r"занимаюсь|предлагаю|предлагаем|оказываю|"
                r"делаю\s+сайты|создаю\s+(?:сайты|ботов)|"
                r"прайс\s+в\s+лс|свободные\s+окна|"
                r"наш[аеи]\s+услуг|работаю\s+с\s+разными|"
                r"полный\s+продакшн|продакшн|"
                r"портфолио|партфолио|"
                r"бер[её]м\s+вс[её]\s+на\s+себя|"
                r"photo\s*&\s*film\s+production|"
                r"по\s+деталям\s+и\s+бронирован"
                r")\b",
                text_l,
            )
        ) and not has_client_demand

        # «ищу … в аренду» иногда помечалось ПРЕДЛОЖЕНИЕ из-за маркера «аренду»
        if msg_type == "ПРЕДЛОЖЕНИЕ" and has_client_demand and (
            niches & DEMAND_ONLY_NICHES or "Недвижимость (Спрос)" in niches
        ):
            result["message_type"] = "ПОИСК"
            msg_type = "ПОИСК"

        if msg_type == "ПРЕДЛОЖЕНИЕ" or seller_voice:
            kept = niches & OFFER_ALLOWED_NICHES
            dropped = niches - kept
            if dropped:
                logger.info(
                    f"🔍 Demand-only: убираем seller-оффер ниши {sorted(dropped)} "
                    f"(type={msg_type or 'seller_voice'})"
                )
            niches = kept
            result["niches"] = list(niches)
            if not niches:
                result["message_type"] = "ОБЩЕНИЕ"
                result["confidence"] = 0
                result["reason"] = "Seller offer in demand-only niche — не рассылаем"
                result["context"] = result.get("context") or "Оффер исполнителя, не спрос"
            return result

        # ПОИСК with only demand niches — ok; strip accidental offer-only if any
        return result

    @staticmethod
    def _text_has_phrase_markers(text: str, markers: List[str]) -> bool:
        """True if any marker appears as a phrase/word, not as a random substring."""
        if not text:
            return False
        for raw in markers:
            w = (raw or "").strip().lower()
            if not w:
                continue
            if " " in w:
                if w in text:
                    return True
                continue
            # Cyrillic/Latin letters as word chars; digits stay inside token
            if re.search(
                rf"(?<![0-9A-Za-zА-Яа-яЁё]){re.escape(w)}(?![0-9A-Za-zА-Яа-яЁё])",
                text,
                flags=re.IGNORECASE,
            ):
                return True
        return False

    def _postprocess_niches(self, message_text: str, niches: Set[str]) -> Set[str]:
        """
        Финальная доводка ниш после regex-попаданий.

        Цель: уменьшить ложные категории в "мульти-объявлениях".
        Пример: объявление про жильё, где среди удобств упомянут "прокат байков".
        """
        if not niches:
            return niches

        text_lower = (message_text or "").lower()

        # Барахолка/одежда: «хочу фото» = CTA продавца, не заказ фотографа
        if "Фотограф" in niches or "Видеограф" in niches:
            clothing_sale = bool(
                re.search(
                    r"(?i)(прода[её]тся|продаются|продам|продаю).{0,120}"
                    r"(вещ\w*|гардероб|плать\w*|одежд\w*|размер\w*|дизайнерск)|"
                    r"(гардероб|размер\w*\s*[:\-–]?\s*[smlxs]|"
                    r"уникальн\w*\s+вещ|обновить\s+гардероб)",
                    text_lower,
                )
            )
            seeking_shooter = bool(
                re.search(
                    r"(?i)(ищ(у|ем)|нуж(ен|на)|требуется|заказ).{0,60}"
                    r"(фотограф|видеограф|фотосесс|съ[её]мк)",
                    text_lower,
                )
            )
            if clothing_sale and not seeking_shooter:
                niches.discard("Фотограф")
                niches.discard("Видеограф")
                logger.info("🔍 Барахолка/одежда с CTA «фото»: убираем Фото/Видео")
                if not niches:
                    return set()

        # «съёмка видео / снять рилс / videographer» часто матчит только Фотограф
        # из‑за голого «съёмк» — возвращаем Видеограф.
        video_demand = bool(
            re.search(
                r"(?i)("
                r"видеограф|видеомейкер|videograph|video\s*maker|"
                r"видеосъ[её]мк|видеосъемк|видео\s*монтаж|монтаж\w*\s+видео|"
                r"съ[её]мк\w*\s+видео|видео\s+съ[её]мк|"
                r"снима\w*.{0,40}\bвидео\b|\bвидео\b.{0,40}снима\w*|"
                r"снять\s+видео|снимет\s+видео|снимает\s+видео|video\s*shoot|"
                r"\b(reels|рилс\w*)\b|\bвидео\b|"
                r"видео\s+для\s+(youtube|tiktok|инст)|"
                r"съ[её]мк\w*\s+для\s+(youtube|tiktok)"
                r")",
                text_lower,
            )
        )
        photo_anchor = bool(
            re.search(
                r"(?i)(фотограф|фотосесс|пофотк|фотографир|\bфото\b|pinterest|пинтерест)",
                text_lower,
            )
        )
        if video_demand and "Видеограф" not in niches:
            if "Фотограф" in niches or re.search(
                r"(?i)(ищ(у|ем)|нуж(ен|на|ны|но)|кто|looking\s+for|need)",
                text_lower,
            ):
                niches.add("Видеограф")
                logger.info("🔍 Видео-спрос: добавляем нишу 'Видеограф'")
        if video_demand and not photo_anchor and "Фотограф" in niches:
            niches.discard("Фотограф")
            logger.info("🔍 Чистый видео-спрос: убираем ложный 'Фотограф'")
        
        # --- НОВОЕ: Блокировка криминального контекста для фотографов ---
        if "Фотограф" in niches or "Видеограф" in niches:
            # Если упоминаются "скрытые камеры", "детское" и т.д. - это не фотограф
            bad_photo_context = [
                "скрыты", "скрытая", "детск", "порн", "malvina", "cp", "dp"
            ]
            if any(bad in text_lower for bad in bad_photo_context):
                niches.discard("Фотограф")
                niches.discard("Видеограф")
                # Можно принудительно вернуть пустой список, чтобы не слать никому
                return set()
        # ----------------------------------------------------------------

        # --- НОВОЕ: Adult-контекст в нишах (эскорт/интим/вирт/xxx) ---
        adult_context_keywords = {
            "интим", "эскорт", "проститут", "содержанк", "досуг", "вирт",
            "порно", "porn", "sex", "xxx", "onlyfans", "онлифанс",
            "нюд", "nude", "bdsm", "бдсм", "шлюх", "секс",
            "массаж с окончанием", "релакс", "спонсор", "папик",
            "госпож", "господин", "рабын", "доминант", "mistress", "dominatrix",
        }
        if any(bad in text_lower for bad in adult_context_keywords):
            logger.info("🚫 Найдена Adult-лексика в контексте ниши")
            return set()
        # ----------------------------------------------------------------
        
        has_housing_context = bool(_HOUSING_WORD_RE.search(text_lower)) or any(
            w in text_lower for w in HOUSING_CONTEXT_KEYWORDS
        )
        has_strong_bike_context = any(w in text_lower for w in BIKE_STRONG_KEYWORDS)
        # Крипта/обмен без жилья — убираем ложные realty-ниши
        if _FX_CRYPTO_RE.search(text_lower) and not _HOUSING_WORD_RE.search(text_lower):
            before = set(niches)
            niches = set(n for n in niches if n not in REAL_ESTATE_NICHES)
            if niches != before:
                logger.info("🔍 FX/crypto без жилья: убираем ниши недвижимости")

        # Кофе/стиральная машина ≠ аренда авто
        if "Аренда авто" in niches and _APPLIANCE_MACHINE_RE.search(text_lower):
            if not _VEHICLE_STRONG_RE.search(text_lower):
                niches.discard("Аренда авто")
                logger.info("🔍 Бытовая техника (не авто): убираем 'Аренда авто'")

        # Барахолка / лиры без жилья — AI часто путает с продажей недвижимости
        if (niches & REAL_ESTATE_NICHES) and _FLEA_MARKET_RE.search(text_lower):
            if not _HOUSING_WORD_RE.search(text_lower):
                niches = set(n for n in niches if n not in REAL_ESTATE_NICHES)
                logger.info("🔍 Барахолка/лиры без жилья: убираем ниши недвижимости")

        if (niches & REAL_ESTATE_NICHES) and _HOUSEHOLD_FOR_HOME_RE.search(text_lower):
            niches = set(n for n in niches if n not in REAL_ESTATE_NICHES)
            logger.info("🔍 Бытовая техника «для дома»: убираем ниши недвижимости")

        # «пока он не дома» / «я дома» / «чтобы дома стояли» — наречие, не жильё
        if (
            (niches & REAL_ESTATE_NICHES)
            and _AT_HOME_ADVERB_RE.search(text_lower)
            and not _STRONG_HOUSING_RE.search(text_lower)
        ):
            niches = set(n for n in niches if n not in REAL_ESTATE_NICHES)
            logger.info("🔍 Наречие «(не) дома» без жилья: убираем ниши недвижимости")

        if (
            (niches & REAL_ESTATE_NICHES)
            and _FLOWERS_AT_HOME_RE.search(text_lower)
            and not _STRONG_HOUSING_RE.search(text_lower)
        ):
            niches = set(n for n in niches if n not in REAL_ESTATE_NICHES)
            logger.info("🔍 Цветы «дома стояли»: убираем ниши недвижимости")

        if (
            (niches & REAL_ESTATE_NICHES)
            and _HOME_PURPOSE_RE.search(text_lower)
            and not _HOUSING_OBJECT_RE.search(text_lower)
        ):
            niches = set(n for n in niches if n not in REAL_ESTATE_NICHES)
            logger.info("🔍 «для … дома» без жилья: убираем ниши недвижимости")

        # «Скамеры» ≠ камера; FX + ложный Фотограф
        if "Фотограф" in niches and re.search(r"скамер|scammer", text_lower):
            niches.discard("Фотограф")
            logger.info("🔍 «скамер/scammer»: убираем Фотограф")
        if (
            "Фотограф" in niches
            and _FX_CRYPTO_RE.search(text_lower)
            and not re.search(
                r"фотограф|фотосесс|съ[её]мк|\bфото\b|\bкамер(?:а|ы|е|ой|у|ах)?\b",
                text_lower,
            )
        ):
            niches.discard("Фотограф")
            logger.info("🔍 FX без фото-контекста: убираем Фотограф")

        # «Оплачу такси» / компенсация проезда в шабашке ≠ заказ такси/трансфера
        if "Транспорт" in niches:
            taxi_as_perk = bool(
                re.search(
                    r"(?:оплач\w*|оплат\w*|могу\s+и|компенс\w*|закину)\s+такси|"
                    r"такси\s+(?:оплат|оплачу|компенс|закину)",
                    text_lower,
                )
            )
            seeking_transport = bool(
                re.search(
                    r"(?:ищ(у|ем)|нуж(ен|на|ны)|заказ|заказать|вызов|вызвать|нужно).{0,50}"
                    r"(?:трансфер|такси|airport\s+transfer|водитель)|"
                    r"\bтрансфер\b|\bиз\s+аэропорта\b|\bв\s+аэропорт\b|"
                    r"(?:airport|hotel|taxi|private)\s+transfer",
                    text_lower,
                )
            )
            handyman_context = bool(
                re.search(
                    r"обои|умельц|перекле|ремонт|мастер\s+на\s+час|муж\s+на\s+час|"
                    r"сантехник|электрик|сборк\w*\s+мебел|перевед\w*.{0,40}на\s+карт",
                    text_lower,
                )
            )
            if taxi_as_perk and handyman_context and not seeking_transport:
                niches.discard("Транспорт")
                logger.info("🔍 Такси как бонус/оплата проезда: убираем Транспорт")

        # Курьер «документы по городу» ≠ трансфер/такси
        if "Транспорт" in niches and re.search(
            r"документ\w*|посыл\w*|пакет\w*|достав\w*\s+по\s+городу",
            text_lower,
        ):
            if not re.search(
                r"трансфер|аэропорт|airport|такси|водитель|из\s+аэропорта|в\s+аэропорт",
                text_lower,
            ):
                niches.discard("Транспорт")
                logger.info("🔍 Курьер документов без трансфера: убираем Транспорт")

        # FX/crypto «CASH / TRANSFER» ≠ такси/трансфер
        if "Транспорт" in niches and _FX_CRYPTO_RE.search(text_lower):
            has_real_transport = bool(
                re.search(
                    r"трансфер|такси|аэропорт|airport|водитель|развоз|перевозк|"
                    r"(?:airport|hotel|taxi|private)\s+transfer|"
                    r"transfer\s+(?:from|to|airport|hotel)",
                    text_lower,
                )
            )
            if not has_real_transport:
                niches.discard("Транспорт")
                logger.info("🔍 FX/crypto без такси/аэропорта: убираем Транспорт")

        # Если это явно жильё и одновременно зацепили "Аренда байков" только как услугу/удобство — убираем байки.
        if "Недвижимость (Предложение)" in niches and "Аренда байков" in niches:
            if has_housing_context and not has_strong_bike_context:
                niches = set(n for n in niches if n != "Аренда байков")

        return niches

    @staticmethod
    def _expand_niche_aliases(niches: Set[str]) -> Set[str]:
        """Расширяет ниши legacy-алиасами только для поиска подписчиков."""
        expanded: Set[str] = set()
        for niche in niches or set():
            expanded.add(niche)
            expanded.update(NICHE_ALIASES.get(niche, set()))
        return expanded

    def _beauty_niche_hit(self, text: str) -> bool:
        """Маникюр/реснички по регуляркам: пропускаем гейт намерения и идём в AI."""
        for niche in BEAUTY_AI_ROUTE_NICHES:
            if any(
                re.search(kw, text, re.IGNORECASE)
                for kw in self.patterns.get(niche, [])
            ):
                return True
        return False

    def _resolve_realty_demand_vs_sale(
        self, message_text: str, niches: Set[str]
    ) -> Set[str]:
        """
        Недвижимость (Спрос) и Продажа — разные ниши.
        Если явно арендный спрос (сниму/на месяц), убираем ложную Продажу.
        """
        if not niches:
            return niches
        text_lower = (message_text or "").lower()
        rental_demand = bool(
            re.search(
                r"\b(сниму|снимаю|снимаем|снять|арендую|арендуем|арендовать)\b|"
                r"\bна\s+(месяц|недел|год|сутки|день)\b|"
                r"\bпосуточно\b|"
                r"\bдолгосрочн\w*\s+аренда\b",
                text_lower,
            )
        )
        sale_intent = bool(
            re.search(
                r"\b(куплю|покупаю|покупаем|продам|продаю|продаем|продается|риелтор)\b",
                text_lower,
            )
        )
        if (
            "Недвижимость (Спрос)" in niches
            and "Продажа недвижимости" in niches
            and rental_demand
            and not sale_intent
        ):
            niches = set(n for n in niches if n != "Продажа недвижимости")
            logger.info("🔍 Арендный спрос: убираем ложную нишу 'Продажа недвижимости'")

        # EN offer vs demand: "available for rent" / "renting out" — это предложение
        en_offer = bool(
            re.search(
                r"\b(available\s+for\s+rent|for\s+rent|renting\s+out)\b",
                text_lower,
            )
        )
        en_demand = bool(
            re.search(
                r"\b(looking\s+for|seeking|want\s+to\s+rent|need\s+to\s+rent)\b",
                text_lower,
            )
        )
        if (
            en_offer
            and not en_demand
            and "Недвижимость (Предложение)" in niches
            and "Недвижимость (Спрос)" in niches
        ):
            niches = set(n for n in niches if n != "Недвижимость (Спрос)")
            logger.info("🔍 EN rental offer: убираем ложный 'Недвижимость (Спрос)'")

        # RU: «ищу/сниму квартиру в аренду» ≠ предложение аренды
        ru_rental_demand = bool(
            re.search(
                r"\b(ищу|ищем|нужен|нужна|нужно|нужны|сниму|снимаю|снимаем|снять|"
                r"арендую|арендуем|арендовать)\b",
                text_lower,
            )
        )
        ru_rental_offer = bool(
            re.search(
                r"\b(сдам|сдаю|сдаём|сдаем|сдаётся|сдается|сдаются|сдается|"
                r"свободн\w*|доступн\w*)\b",
                text_lower,
            )
        )
        if (
            "Недвижимость (Спрос)" in niches
            and "Недвижимость (Предложение)" in niches
        ):
            if ru_rental_demand and not ru_rental_offer:
                niches = set(n for n in niches if n != "Недвижимость (Предложение)")
                logger.info(
                    "🔍 Арендный спрос: убираем ложный 'Недвижимость (Предложение)'"
                )
            elif ru_rental_offer and not ru_rental_demand:
                niches = set(n for n in niches if n != "Недвижимость (Спрос)")
                logger.info(
                    "🔍 Арендное предложение: убираем ложный 'Недвижимость (Спрос)'"
                )
        return niches

    def _match_job_bait_spam(self, text: str) -> Optional[str]:
        """
        Эскорт/скам-подработка под видом фото, переездов, участков и т.п.

        Типичный шаблон: короткая «задача» + сумма + «детали в личке» / «на месте объясним».
        Возвращает сработавший паттерн или None.
        """
        if not text:
            return None

        work_spam_patterns = [
            # Старые шабашки
            r"шабашк.*на\s+сейчас",
            r"зп\s+\d+.*р.*день",
            r"закину\s+на\s+такс",
            r"ставь\s*\+\s*менеджер",
            r"без\s+сложност",
            r"шабашк.*зп",
            r"зп.*\d+.*день.*без",
            r"шабашк.*зп.*\d+.*р",
            # Вакансии-спам / смены
            r"за\s*смен[уыа]",
            r"(руб|р\.|₽)\.?\s*за\s*смен",
            r"\d{3,5}\s*(руб|р\.|₽).{0,20}(за\s*смен|по\s+завершен)",
            r"помощ[ьи]\s+бригадир",
            r"укладк\w*\s+паркет",
            r"строительн\w*\s+площадк",
            r"предоставят.{0,40}(перчатк|мешк|тележк|инструмент|оборудован|материал)",
            r"(оборудование|материалы|перчатки|мешки|тележки)\s+предоставят",
            r"основн\w*\s+моменты\s+покажут\s+на\s+месте",
            # Оператор чата / remote scam
            r"оператор\w*\s+чат",
            r"еженедельн\w*\s+выплат",
            r"работа\s+для\s+тех,?\s+кто\s+хочет\s+начать",
            # Нарко/серые «операторы заявок» (не видеограф!)
            r"оператор\w*.{0,60}заявк",
            r"заявк\w*.{0,60}оператор",
            r"работ\w*\s+с\s+заявк",
            r"обработ\w*\s+заявк",
            r"нужн\w*.{0,40}оператор\w*.{0,50}(заявк|₽|руб|idr|rp)",
            r"ищем\w*.{0,40}оператор\w*.{0,50}(заявк|₽|руб)",
            r"\bкладмен\w*\b",
            r"\bзакладк\w*\b",
            r"нарко\s*курьер",
            r"курьер\w*.{0,40}заклад",
            # Кастинг под «клип/съёмку»
            r"нужн\w*.{0,80}(девушк|женщин|типаж).{0,80}(съ[её]мк|клип)",
            r"(съ[её]мк|клип).{0,80}(девушк|женщин|типаж)",
            r"восточн\w*.{0,30}славянск\w*.{0,30}внешност",
            r"любые\s+типажи",
            r"рассмотрим\s+всех\s+желающ",
            # Массовка / кастинг-скам (часто эскорт-bait), не медиа-студия
            r"\bмассовк\w*",
            r"\bкастинг\w*.{0,60}(парн|девушк|людей|человек|типаж|₽|руб|р\b)",
            r"нужн\w*.{0,40}(парн|девушк|людей).{0,60}(массовк|кастинг|\d[\d\s]{2,5}\s*(?:р|руб|₽))",
            r"по\s+\d[\d\s]{2,5}\s*(?:р|руб|₽)\s+кажд",
            r"обедом\s+угоща",
            # «Авто направление» / сделки за день — не аренда авто
            r"авто\s*направл",
            r"(?:ищу|ищем).{0,50}человек\w*.{0,40}авто",
            r"организац\w*\s+сделок.{0,60}\d[\d\s]{2,5}\s*(?:р|руб|₽)",
            r"сопровожден\w*\s+(?:и\s+)?организац\w*\s+сделок",
            r"(?:бенз|проезд).{0,40}компенс",
            r"\d[\d\s]{2,5}\s*(?:р|руб|₽)\s+в\s+день",
            # Перевозчик / дальние рейсы / «не наркотики» — не трансфер
            r"\bперевозчик\w*",
            r"не\s+наркотик",
            r"рейс\w*\s+на\s+дальн",
            r"дальн\w*\s+расстоян",
            r"только\s+граждане\s+росси",
            r"оклад\w*\s+в\s+месяц.{0,40}\d",
            r"(?:требуется|ищем|нужен).{0,40}водител\w*.{0,80}"
            r"(?:рейс|междугород|оклад|за\s+смен|гсм)",
            # Мульти-вакансии «от N в неделю» / набор на бармена/монтажника/фото
            r"ваканси\w*.{0,120}(?:от\s+)?\d[\d\s]{3,6}.{0,30}в\s+неделю",
            r"(?:прибыль|ставк\w*|будешь\s+получать).{0,40}от\s+\d[\d\s]{3,6}.{0,20}в\s+неделю",
            r"(?:открываем\s+)?набор\s+людей\s+на\s+ваканси",
            r"устал\w*\s+от\s+одиночеств",
            r"скоротать\s+(?:твои\s+)?дни",
            r"поможем\s+друг\s+другу\s+и\s+будем\s+счастлив",
            r"фотограф\w*.{0,40}любой\s+пол",
            r"в\s+фото[- ]?студи\w*.{0,80}ставк\w*.{0,40}в\s+неделю",
            r"\bбармен\w*.{0,80}(?:ставк|смен).{0,40}в\s+неделю",
            r"\bмонтажник\w*.{0,80}(?:прибыль|ваканси).{0,40}в\s+неделю",
            # Исполнители / поручения / квесты / от N за день — не фотосъёмка
            r"приглашаем\s+исполнител",
            r"исполнител\w*.{0,80}поручен",
            r"(?:интересн\w*\s+)?поручен\w*.{0,80}(?:квест|съ[её]мк|мероприяти)",
            r"квест\w*.{0,60}съ[её]мк",
            r"съ[её]мк\w*.{0,60}квест",
            r"(?:исполнител|поручен|квест).{0,120}от\s+\d[\d\s]{2,6}\s*(?:р|руб|₽)?\s*за\s+день",
            r"ответственно\s+подходить\s+к\s+поручен",
            r"не\s+во\s+всех\s+направлениях\s+нужен\s+опыт",
            # Дворники / тысячи в день / жильё предоставляем — не недвижимость
            r"(?:нужны|ищем|требуется|приглаша).{0,40}дворник",
            r"\bдворник\w*",
            r"жил[ьеёю]\s+предоставля",
            r"(?:оплат|зп|зарплат)\w*.{0,40}\d[\d\s]{0,6}\s*тысяч\w*.{0,20}в\s+день",
            r"\d[\d\s]{0,6}\s*тысяч\w*\s+в\s+день.{0,40}жил",
            r"жил[ьеёю].{0,40}\d[\d\s]{0,6}\s*тысяч\w*\s+в\s+день",
            # Уборка квартиры / люди на клининг + калик/виски — не спрос на жильё
            # (не трогаем amenity «ежедневная уборка» в арендных офферах)
            r"(?:нужны|ищем|требуется|ищу|нужен|нужна).{0,80}(?:люди|человек\w*|помощник\w*|уборщиц\w*|клинер\w*|клининг\w*).{0,100}уборк",
            r"(?:нужны|ищем|требуется|ищу|нужен|нужна).{0,40}уборк\w*.{0,80}(?:квартир|апартамент|вилл|\bдом\w*|после\s+(?:дня\s+)?рождени|после\s+вечерин)",
            r"уборк\w*.{0,120}(?:калик|кальян|виски|whisky|whiskey|покурить|покормлю|веселух)",
            r"(?:калик|кальян|виски|whisky|whiskey|покурить|покормлю|веселух).{0,120}уборк",
            r"за\s+уборк\w*.{0,40}\d[\d\s\-]{0,6}\s*к\b",
            r"уборк\w*.{0,80}после\s+(?:дня\s+)?рождени|после\s+(?:дня\s+)?рождени.{0,80}уборк",
            r"уборк\w*.{0,80}после\s+вечерин|после\s+вечерин.{0,80}уборк",
            # Грузчики / вещи с квартиры / конец смены — не спрос на жильё / не SMM
            r"грузчик\w*|movers?|loaders?",
            r"(?:нужны|ищем|требуется|ищу|нужен|нужна).{0,100}(?:люди|человек\w*|грузчик\w*).{0,160}(?:квартир|апартамент|вилл)",
            r"(?:погруз|выгруз|перенес|вынес|вывезти|загрузить|разгруз)\w*.{0,100}(?:вещ\w*|мебел\w*).{0,80}(?:квартир|апартамент|грузовик|фуру|фургон)",
            r"вещ\w*.{0,60}с\s+квартир|с\s+квартир\w*.{0,60}вещ",
            r"(?:нужны|ищем|требуется).{0,80}(?:люди|человек\w*).{0,120}(?:погруз|выгруз|грузовик|фуру|фургон|переезд)",
            # Обои / умельцы / перевод на карту / такси оплачу — не Транспорт
            r"перекле\w*\s+обои|обои\w*.{0,40}перекле|\bобои\b.{0,80}(?:умельц|помощ|перевед|на\s+карт|такси)",
            r"\bумельц\w*",
            r"перевед\w*.{0,40}на\s+карт\w*.{0,80}(?:такси|обои|умельц|комнат|помо)|(?:такси|обои|умельц|комнат).{0,80}перевед\w*.{0,40}на\s+карт",
            r"(?:обои|умельц|перекле|ремонт|комнат).{0,120}(?:такси\s+оплат|оплач\w*\s+такси|такси\s+оплачу|могу\s+и\s+такси)|(?:такси\s+оплат|оплач\w*\s+такси|такси\s+оплачу|могу\s+и\s+такси).{0,120}(?:обои|умельц|перекле|ремонт|комнат)",
            # Личный помощник / задачи по дому / жильё предоставляется — не спрос
            r"(?:личн\w*\s+)?помощник\w*.{0,140}(?:жил|ж[ае]ль|дом|оплат|преми|удобств)|(?:жил|ж[ае]ль|оплат|преми|удобств|задач\w*\s+по\s+дому).{0,140}(?:личн\w*\s+)?помощник",
            r"задач\w*\s+по\s+дому|мелкие\s+задач\w*.{0,40}дом",
            r"(?:при)?доставля\w*.{0,20}ж[ае]ль[еёю]|ж[ае]ль[еёю].{0,40}(?:при)?доставля|жил[ьеёю]\s+предоставля|предоставля\w*\s+жил",
            r"обсудим\s+оплат\w*.{0,40}преми|оплат\w*\s+и\s+преми",
            # Помощь по дому / установка машинки — не недвижимость
            r"помощ\w*\s+по\s+дому|нужн\w*\s+помощ\w*.{0,40}по\s+дому",
            r"установк\w*.{0,40}(?:машинк|стиральн|посудомо|холодильн|кондицион)|(?:машинк|стиральн|посудомо|холодильн|кондицион).{0,40}установк",
            r"(?:за\s+)?установк\w*.{0,20}\d[\d\s]{2,5}|\d[\d\s]{2,5}.{0,20}установк",
            # Доставка документов по городу — не Транспорт
            r"достав\w*.{0,60}документ\w*|документ\w*.{0,60}достав",
            r"(?:нужно|нужен|ищу|ищем).{0,40}достав\w*.{0,60}(?:по\s+городу|документ|пакет|посыл)",
            r"достав\w*\s+по\s+городу.{0,40}\d|\d[\d\s]{2,5}\s*(?:₽|руб|р\b).{0,40}достав",
            # Муж на час / мебель / полки — не спрос на дом
            r"муж\s+на\s+час",
            r"(?:нужен|ищу|ищем).{0,40}муж\w*.{0,40}(?:час|мебел|полок|полк)",
            r"(?:подвинуть|перенести).{0,40}мебел",
            r"(?:прикрутить|повесить).{0,40}(?:полк|мебел|шкаф)",
            r"мебел\w*.{0,60}полк",
            r"полк\w*.{0,60}мебел",
            r"по\s+окончани\w*",
            # --- Эскорт-bait: «фото» / декорации / адрес ---



            r"упаковать\s+декорац",
            r"декорац\w*.{0,60}(фотосъ|фото\s*съ|съ[её]мк)",
            r"(фотосъ|фото\s*съ|съ[её]мк).{0,60}декорац",
            r"на\s+месте\s+объясн",
            r"приехать\s+по\s+адресу.{0,80}(фото|съ[её]мк)",
            r"(фото|съ[её]мк).{0,80}приехать\s+по\s+адресу",
            r"сделать\s+фото\s+объект",
            r"фото\s+объект[аеу]?.{0,40}\d+",
            r"пара\s+часов\s+с\s+польз",
            # «детали в лс» только с job-bait (на руки/халтура/интерес?),
            # не с обычным бюджетом «200$» у фотографа
            r"(?:на\s+руки|халтур|подработк|без\s+опыта).{0,80}(все\s+)?детали\s+в\s+личк",
            r"(?:на\s+руки|халтур|подработк|без\s+опыта).{0,80}детали\s+в\s+лс\b",
            r"интересно\?\s*.{0,40}детали\s+в\s+лич",
            # «Халтурка/халтура» + фото/участки/на руки (Зиновий и клоны)
            r"\bхалтурк?[аиуе]\b",
            r"необычн\w*\s+халтур",
            r"фотограф\w*\s+участк",
            r"участк\w*.{0,40}фотограф",
            r"фотограф\w*.{0,80}на\s+руки",
            r"техник[аи]\s+и\s+расход\w*\s+на\s+нас",
            r"расход\w*\s+на\s+нас.{0,40}на\s+руки",
            # UA-клоны
            r"\bхалтур[аи]\b",
            r"п[іi]дроб[іi]ток",
            r"детал[іi]\s+в\s+особист",
            r"пиши\s+в\s+приват",
            r"є\s+халтур",
            # Участки/дома + «на руки» без аренды/продажи жилья
            r"несколько\s+заказов\s+по\s+участк",
            r"заказов\s+по\s+(участк|загородн)",
            r"(участк|загородн\w*\s+дом).{0,120}(на\s+руки|знаком\w*\s+с\s+инструмент)",
            r"привести\s+участок\s+в\s+порядок",
            r"убрать\s+старые\s+конструкц",
            r"\d{4,6}\s+на\s+руки",
            # Перевозка «старых вещей» / человек с машиной + сумма
            r"перевозк\w*\s+старых\s+вещ",
            r"старых\s+вещ\w*.{0,40}(дам|перевез|машин)",
            r"человек\s+с\s+машин\w*.{0,60}(старых\s+вещ|дам\s+\d)",
            r"дам\s+\d+\s*к\b",
            r"от\s+\d{4,6}\s+на\s+руки",
            r"сумма\s+\d{3,6}.{0,40}(личк|лс|интересно|лично)",
        ]

        for pattern in work_spam_patterns:
            if re.search(pattern, text, re.IGNORECASE):
                return pattern
        return None

    def is_spam_message(self, message_text: str) -> bool:
        """Проверяет, является ли сообщение спамом"""
        if not message_text:
            return True

        # Нормализуем для устойчивых проверок (эмодзи-сетки/обфускация)
        text_lower = self._normalize_for_moderation(message_text)

        # 0a) Пользовательский blocklist («Отметить как спам» в боте)
        try:
            if spam_blocklist.is_text_blocked(message_text):
                logger.info("❌ User spam blocklist: text fingerprint match")
                return True
        except Exception as e:
            logger.error(f"❌ spam_blocklist check failed: {e}")

        # 0) Жёсткий бан (запрещённый/опасный контент)
        hard_ban_reason = self._is_hard_banned(message_text)
        if hard_ban_reason:
            logger.warning(f"❌ Жёсткая блокировка: {hard_ban_reason}")
            return True

        self_promo_hit = _match_performer_self_promo(text_lower)
        if self_promo_hit:
            logger.info(f"❌ Самопромо исполнителя (не спрос): {self_promo_hit}")
            return True

        bait_hit = self._match_job_bait_spam(text_lower)
        if bait_hit:
            logger.info(f"❌ Эскорт/job-bait спам: {bait_hit}")
            return True

        # Стоп-фразы (приветствия/сервисные боты)
        if any(phrase in text_lower for phrase in STOP_PHRASES):
            logger.info("❌ Стоп-фраза приветствия/бота")
            return True

        # Рекламная вставка: #реклама. Не режем всё подряд (есть полезные офферы),
        # но отсекаем типичный "спам-формат": промокоды/скидки, много ссылок/упоминаний.
        has_ad_hashtag = bool(re.search(r"#\\s*реклама\\b", text_lower))
        link_count = len(re.findall(r"https?://\\S+|t\\.me/\\S+", message_text))
        mention_count = len(re.findall(r"@\\w+", message_text))
        has_promo_markers = bool(re.search(r"промокод|скидк\\w*|акци\\w*", text_lower))
        if has_ad_hashtag and (has_promo_markers or link_count >= 2 or mention_count >= 3):
            logger.info("❌ Рекламный спам (#реклама + промо/много ссылок/упоминаний)")
            return True
        
        # Проверка на минимальную длину
        if len(message_text) < 10:
            logger.info("❌ Сообщение слишком короткое")
            return True

        # Проверка на максимальную длину
        if len(message_text) > 1000:
            logger.info("❌ Сообщение слишком длинное")
            return True

        # Проверка на количество эмодзи.
        # Ранее было ord(c) > 0x1F600, что НЕ ловит многие символы (например ⚫️⚪️ и т.п.).
        emoji_count = len(_EMOJI_RE.findall(text_lower))
        if emoji_count > 3:
            logger.info(f"❌ Слишком много эмодзи: {emoji_count}")
            return True

        # Проверка на спам-слова
        spam_keywords = [
            # Финансовые схемы
            "криптовалюта", "бинарные опционы", "быстрый заработок", "инвестиции",
            "казино", "ставки", "лотерея", "розыгрыш", "приз", "выигрыш",
            "бесплатно", "акция", "скидка", "распродажа", "купи", "продай",
            "заработок", "деньги", "кредит", "займ", "займы", "займов",
            
            # Реплики и копии брендов
            "реплика", "копии ааа", "копии аа", "1:1 реплика", "lux бренд",
            "реплика lux", "копии бренд", "реплики бренд", "worldwide shipping",
            "прямые поставщики", "поиск по фото", "полное сопровождение", 
            
            # Банковские карты и личные кабинеты
            "личный кабинет", "лк", "sberbank", "сбербанк", "втб", "альфа банк",
            "продам личный кабинет", "куплю личный кабинет", "продам лк", "куплю лк",
            "продам карту", "куплю карту", "пластик карту", "пластиковая карта",
            "продам пушкинскую карту", "куплю пушкинскую карту", "оплата на любую карту",
            "swift", "sepa", "банковская карта", "дебетовая карта", "кредитная карта",

            # Серые финансовые услуги / "банковское сопровождение" (часто спам в Bali-чатах)
            "115фз", "115 фз", "ндс", "зск", "зеленый коридор", "транзит", "ломка",
            "банковское сопровождение", "обнал", "обналич",
            "без aml", "безaml", "no aml", "под залог активов",
            "без верификации",
            
            # Пробив и мошенничество
            "пробив по линии", "пробив по базе", "пробив по фнс", "пробив по мвд",
            "пробив по гибдд", "пробив по загс", "пробив по пфр", "пробив по налоговой",
            "пробив по полиции", "пробив", "база данных", "личные данные",
            
            # Подозрительные предложения работы
            "онлайн-подработка", "без опыта", "личные данные не нужны", 
            "гарант всегда за", "моментальная оплата", "оплата моментальная",
            "оплата на карту", "оплата на любую карту", "работа на дому", 
            "удаленная работа", "фриланс", "млм", "пирамида", "сетевой маркетинг",
            "шабашка", "шабашк", "закину на такси", "закину на такс", 
            "ставь +", "ставь плюс", "менеджеру @", "менеджер @",
            
            # Спам и реклама
            "инвайт", "рассылка", "парсинг", "боты — технические решения", 
            "дизайн — графика", "новые пользователи без накруток", "накрутка",
            # НЕ банить голое «пиши(те) в лс» / «подробности в лс» —
            # так пишут почти все реальные «ищу виллу / квартиру» лиды.
            "пиши: @", "контакты: @", "контакт: @",
            "пишите: @", "по всем вопросам обращаться",
            "халтурка", "халтура",
            
            # Подозрительные символы и паттерны
            "🔤🔤🔤🔤", "🇷🇺", "🇺🇸", "🇪🇺", "💳", "💸", "💰", "🤑",
            
            # Наркотики и подозрительные вещества
            "поника", "вдова головы", "боливия", "первый", "гарантия сьема",
            "недорого с доставкой", "отзывы и гарантия", "пишите😉", "ещё есть",
            "наркотик", "вещество", "трава", "марихуана", "кокаин", "героин",
            "амфетамин", "экстази", "лсд", "мефедрон", "соль", "спайс", "микс",
            "гашиш", "анаша", "дрова", "дурь", "дурман", "шишки",
            "гидропоника", "скунс", "джа", "травка",
            # Не голое «план» — ломает «контент-план» (SMM). Не голое «соль/микс/сорт/зелень».
            "продаю план", "куплю план", "план гашиш", "план трава",
            "продаю соль", "соль мефедрон",
            "спайс микс", "нарко микс",
            "сорт шишек", "сорт травы",
            "зелень грамм", "трава зелень",


            # Sex / Adult / Dating spam
            "вирт", "секс", "интим", "эскорт", "шлюх", "проститут", "сосочк",
            "порно", "porn", "sex", "nudes", "слив", "onlyfans", "онлифанс",
            "вебкам", "webcam", "приват", "private", "сиськи", "попка",
            "оргазм", "мастурб", "минет", "куни", "bdsm", "бдсм", "голые",
            "dating", "знакомства для секса", "свидания", "любовницы",
            "элитный отдых", "досуг", "содержанки",
            # НЕ добавляем голое «апартаменты»/«выезд» — ломает нишу Недвижимость (Предложение)
            "апартаменты для встреч", "выезд в отель", "выезд в апартаменты",
            "массаж с окончанием", "релакс", "tinder", "мамба", "pure",
            "xxx", "18+", "эротик", "нюдс", "папик", "спонсор",
            # «без предоплат» отдельно НЕ баним — бывает у аренды байков/авто
            "приму у себя", "🔞",
            "массовку", "массовка", "на массовку",
            # BDSM seek («ищу госпожу») — иначе sniper → Аренда байков
            "госпожу", "госпожа", "госпожи", "госпожой", "госпоже",
            "господина", "рабыню", "рабыня", "доминант", "доминантку",
            "mistress", "dominatrix",
            # Companionship bait («гиды не пишите / приятная компания»)
            "приятной компанией", "приятная компания", "приятной компании",
            "гиды не пишите", "гиды, пожалуйста, не пишите",
        ]

        for keyword in spam_keywords:
            # Word-boundary для обычных слов: иначе «ставки» ловит «приставки»
            if re.search(r"[^\w\s]", keyword, flags=re.UNICODE):
                hit = keyword in text_lower
            else:
                hit = re.search(
                    rf"(?<!\w){re.escape(keyword)}(?!\w)",
                    text_lower,
                    flags=re.UNICODE,
                ) is not None
            if hit:
                logger.info(f"❌ Найдено спам-слово: {keyword}")
                return True

        # Проверка без пробелов (разрядка/обфускация)
        text_no_spaces = re.sub(r"\s+", "", text_lower)
        if any(word in text_no_spaces for word in ["порно", "интим", "секс", "вирт", "досуг"]):
            logger.info("❌ Найдено спам-слово в тексте без пробелов")
            return True

        # Приватные ссылки t.me/+ с adult-контекстом
        if "t.me/+" in message_text and any(
            w in text_lower for w in ["видео", "video", "pack", "пак", "слив", "nude", "нюд"]
        ):
            logger.info("❌ Приватная ссылка t.me/+ с adult-контекстом")
            return True

        # Массовые невидимые упоминания tg://user?id= (эскорт-рассылки)
        if len(re.findall(r"tg://user\?id=\d+", message_text or "")) >= 3:
            logger.info("❌ Массовый пинг tg://user?id= — эскорт/спам")
            return True

        # Эскорт-формулировки без явного жилья
        if re.search(r"приму\s+у\s+себя", text_lower) and (
            "🔞" in (message_text or "")
            or "предоплат" in text_lower
            or "приятн" in text_lower
        ):
            logger.info("❌ Эскорт: «приму у себя» + adult-маркеры")
            return True

        # Проверка на повторяющиеся символы (после удаления VS16/ZWJ)
        if re.search(r'(.)\1{4,}', text_lower):
            logger.info("❌ Обнаружены повторяющиеся символы")
            return True

        # Проверка на URL (но не блокируем просто @username, только если это спам-паттерн)
        url_patterns = [
            r'https?://\S+',  # HTTP/HTTPS ссылки
            r't\.me/\S+',     # Telegram ссылки
        ]
        has_url = any(re.search(pattern, message_text) for pattern in url_patterns)
        
        # Если есть URL И это похоже на спам (много @username или спам-слова), блокируем
        # Но не блокируем, если это информационное сообщение (может содержать ссылки на правила)
        if has_url:
            username_count = len(re.findall(r'@\w+', message_text))
            # Блокируем только если много @username (спам) И нет признаков информационного сообщения
            if username_count > 2 and not any(word in text_lower for word in ['правила', 'чат', 'участники', 'информация']):
                logger.info(f"❌ Обнаружены URL и много @username ({username_count}), блокируем")
                return True

        # Проверка на подозрительные паттерны
        suspicious_patterns = [
            r'продам.*лк.*sberbank',  # Продам ЛК Sberbank
            r'продам.*карту.*город',   # Продам карту в город
            r'пластик.*карта.*город',  # Пластик карта в город
            r'🔤🔤🔤🔤',              # Повторяющиеся символы
            r'🇷🇺.*продам',           # Флаг + продам
            r'🇺🇸.*продам',           # Флаг + продам
            r'🇪🇺.*продам',           # Флаг + продам
            
            # Наркотики и подозрительные вещества
            r'поника.*вдова.*головы',  # Поника (вдова головы)
            r'боливия.*первый',        # Боливия первый
            r'гарантия.*сьема',        # Гарантия сьема
            r'недорого.*доставка',     # Недорого с доставкой
            r'отзывы.*гарантия',       # Отзывы и гарантия
            r'пишите😉',               # Пишите с эмодзи
            r'ещё.*есть',              # Ещё есть
            r'доставка.*наркотик',     # Доставка наркотиков
            r'продам.*вещество',       # Продам вещество
            r'сорт.*качество',         # Сорт качества
            r'гидропоника',            # Гидропоника
            r'скунс.*сорт',            # Скунс сорт
            
            # Спам о работе (шабашка, зп, такси)
            r'шабашк.*на\s+сейчас',    # Шабашка на сейчас
            r'зп\s+\d+.*р.*день',      # Зп XXXXр день
            r'закину\s+на\s+такс',    # Закину на такси
            r'ставь\s*\+\s*менеджер',  # Ставь + менеджеру
            r'без\s+сложност',         # Без сложности
            r'шабашк.*зп',             # Шабашка + зп
            r'зп.*\d+.*день.*без',     # Зп + день + без опыта

            # Adult / разрядка / обфускация
            r'п\s*о\s*р\s*н\s*о',
            r'с\s*е\s*к\s*с',
            r'и\s*н\s*т\s*и\s*м',
            r'д\s*о\s*с\s*у\s*г',
            r'в\s*и\s*р\s*т',

            # Dating bait под «Туризм»
            r'приятн\w*\s+компани',
            r'гид\w*.{0,60}не\s+пишите',
            r'покажет\w*\s+(?:мне\s+)?остров.{0,80}компани',
            
            # Реплики и копии брендов (спам о товарах)
            r'реплик.*lux.*бренд',     # Реплика LUX брендов
            r'1:1\s*реплик',           # 1:1 РЕПЛИКА
            r'копии\s*ааа',            # Копии ААА
            r'копии\s*аа\b',           # Копии АА
            r'реплик.*бренд',          # Реплика брендов
            r'worldwide\s+shipping',   # WORLDWIDE SHIPPING
            r'прямые\s+поставщики',    # Прямые поставщики
            r'поиск\s+по\s+фото',      # Поиск по фото
            r'полное\s+сопровождени',  # Полное сопровождение
        ]
        
        for pattern in suspicious_patterns:
            if re.search(pattern, text_lower, re.IGNORECASE):
                logger.info(f"❌ Обнаружен подозрительный паттерн: {pattern}")
                return True

        # Проверка на слишком много флагов
        flag_count = text_lower.count('🇷🇺') + text_lower.count('🇺🇸') + text_lower.count('🇪🇺')
        if flag_count > 1:
            logger.info(f"❌ Слишком много флагов: {flag_count}")
            return True

        return False

    async def handle_source_message(self, message_text: str, chat_title: str = None, message_link: str = None):
        """Обработка сообщения из исходного чата"""
        if not message_text:
            return

        logger.info(f"📥 Получено новое сообщение из чата: {chat_title}")
        logger.info(f"📝 Текст сообщения: {message_text[:100]}...")

        # Проверка на спам
        if self.is_spam_message(message_text):
            logger.info(f"🚫 Сообщение отфильтровано как спам: {message_text[:100]}...")
            return

        # Create a unique message identifier
        message_id = f"{chat_title}:{message_text}"
        
        # Check if we've already processed this message
        if message_id in self.message_cache:
            logger.info(f"🔄 Сообщение уже было обработано ранее: {message_id}")
            return
            
        # Initialize cache for this message
        self.message_cache[message_id] = set()
        
        # Keep only last 1000 messages in cache to prevent memory issues
        if len(self.message_cache) > 1000:
            # Remove oldest message
            oldest_key = next(iter(self.message_cache))
            del self.message_cache[oldest_key]
            logger.info(f"🧹 Удалено старое сообщение из кэша: {oldest_key}")

        # For each niche, send to subscribers who haven't received this message yet
        for niche in NICHES_KEYWORDS.keys():
            subscribers = await self.db.get_subscribers_for_niche(niche)
            logger.info(f"🔍 Проверка ниши '{niche}': найдено {len(subscribers)} подписчиков")
            
            safe_chat = self._escape_html(chat_title or "Неизвестный чат")
            safe_text = self._escape_html(message_text)
            notification = (
                f"🔔 Новое сообщение по нише <b>{self._escape_html(niche)}</b>:\n\n"
                f"💬 Чат: {safe_chat}\n\n"
                f"📝 Сообщение:\n{safe_text}\n\n"
            )
            if message_link:
                safe_link = self._escape_html(message_link)
                notification += f"🔗 Ссылка: <a href=\"{safe_link}\">{safe_link}</a>"
                
            # Создаем хеш сообщения для проверки релевантности (sender_id неизвестен, используем 0)
            message_hash = self._create_message_hash(message_text, 0)
            
            # Проверяем глобальную блокировку (если сообщение помечено как спам или нерелевантное несколько раз)
            if self._is_message_globally_blocked(message_hash):
                logger.warning(f"🚫 Сообщение {message_hash} заблокировано глобально, не отправляем никому")
                continue
            
            for subscriber_id in subscribers:
                # Skip if subscriber already received this message
                if subscriber_id in self.message_cache[message_id]:
                    logger.info(f"⏭️ Пропуск отправки подписчику {subscriber_id} (уже получил)")
                    continue
                
                # Проверяем, не был ли этот message_id помечен как нерелевантный для этого пользователя
                if self._is_message_marked_as_not_relevant(message_hash, str(subscriber_id)):
                    logger.info(f"🚫 Пропуск отправки сообщения {message_hash} пользователю {subscriber_id} (помечено как нерелевантное)")
                    continue
                
                # Дополнительная проверка глобальной блокировки (на случай, если блокировка произошла во время рассылки)
                if self._is_message_globally_blocked(message_hash):
                    logger.warning(f"🚫 Сообщение {message_hash} заблокировано глобально во время рассылки, прекращаем отправку")
                    break
                    
                try:
                    sub_status = await self.db.get_subscription_status(subscriber_id)
                    if not await self._allow_lead_for_user(subscriber_id, sub_status):
                        continue
                    await self.bot.send_message(
                        subscriber_id,
                        notification,
                        parse_mode="HTML"
                    )
                    # Mark subscriber as having received this message
                    self.message_cache[message_id].add(subscriber_id)
                    logger.info(f"✅ Сообщение успешно отправлено подписчику {subscriber_id}")
                except Exception as e:
                    logger.error(f"❌ Ошибка отправки сообщения подписчику {subscriber_id}: {e}")

    async def update_user_keywords(self):
        """Обновляет список ключевых слов для всех пользователей"""
        users = await self.db.get_all_users()
        for user in users:
            self.user_keywords[user['user_id']] = await self.db.get_user_keywords(user['user_id'])

    def should_monitor_message(self, message: Message) -> bool:
        """
        Проверяет, нужно ли мониторить сообщение
        """
        # Проверяем, что сообщение из нужного чата
        if not message.chat.username or message.chat.username.lower() not in [chat.lower() for chat in self.listening_chats]:
            return False
            
        # Проверяем, что отправитель не в списке запрещенных
        if message.from_user and message.from_user.username and message.from_user.username.lower() in [user.lower() for user in self.disallowed_users]:
            return False
            
        # Проверяем на запрещенные ключевые слова
        if message.text:
            message_lower = message.text.lower()
            for keyword in self.disallowed_keywords:
                if re.search(keyword, message_lower, re.IGNORECASE):
                    return False
                    
        return True
    
    async def find_matching_users(self, message: Message) -> Set[int]:
        """Находит пользователей, которым нужно отправить уведомление"""
        matching_users = set()
        
        if not message.text:
            return matching_users
            
        text_lower = message.text.lower()
        
        # Проверяем каждое ключевое слово каждого пользователя
        for user_id, keywords in self.user_keywords.items():
            for category, words in keywords.items():
                if any(word.lower() in text_lower for word in words):
                    matching_users.add(user_id)
                    break
        
        return matching_users

    async def send_notification(self, user_id: int, message: Message):
        """Отправляет уведомление пользователю"""
        settings = self.user_settings.get(user_id, {})
        frequency = settings.get("notification_frequency", "instant")
        
        # Получаем подписки пользователя
        user_niches = await self.db.get_user_niches(user_id)
        niches_text = "\n\n🎯 Ваши подписки: " + (", ".join(user_niches) if user_niches else "нет активных подписок")
        
        # Форматируем сообщение
        formatted_message = (
            f"📨 Новое сообщение:\n\n"
            f"{message.text}\n"
            f"{niches_text}\n\n"
            f"💡 Используйте /settings для настройки уведомлений"
        )
        
        if frequency == "instant":
            # Отправляем мгновенно
            await self.bot.send_message(user_id, formatted_message)
        else:
            # Добавляем в очередь
            self.message_queue[user_id].append(formatted_message)
            
            # Если это первое сообщение в очереди, запускаем таймер
            if len(self.message_queue[user_id]) == 1:
                if frequency == "daily":
                    await self.schedule_daily_digest(user_id)
                elif frequency == "weekly":
                    await self.schedule_weekly_digest(user_id)

    async def handle_message(self, message: Message):
        """Обрабатывает входящее сообщение"""
        if not self.should_monitor_message(message):
            return
            
        # Находим пользователей, которым нужно отправить уведомление
        matching_users = await self.find_matching_users(message)
        
        # Отправляем уведомления
        for user_id in matching_users:
            await self.send_notification(user_id, message)

    async def initialize(self):
        """Загрузить подписчиков и их ниши из базы"""
        logger.info("=== Начало инициализации монитора ===")
        logger.info("Загрузка подписчиков и их ниш...")
        users = await self.db.get_all_users()
        for user in users:
            user_id = user['user_id']
            niches = await self.db.get_user_niches(user_id)
            self.subscribers[user_id] = set(niches)
        logger.info(f"Загружено {len(self.subscribers)} подписчиков")
        await self.update_user_data()
        await self.update_user_keywords()
        logger.info("=== Монитор успешно инициализирован ===")

    async def get_status(self) -> dict:
        """Возвращает текущий статус монитора"""
        return {
            "active_subscribers": len(self.subscribers),
            "monitored_topics": list(self.topic_keywords.keys()),
            "active_patterns": len(self.patterns),
            "message_cache_size": len(self.message_cache),
            "is_initialized": bool(self.subscribers)
        }

    async def start(self):
        """Запускает мониторинг"""
        logger.info("=== Запуск мониторинга ===")
        # Обновляем данные пользователей
        await self.update_user_data()
        # Запускаем обновление ключевых слов
        asyncio.create_task(self.update_user_keywords())
        logger.info("=== Мониторинг запущен ===")

    async def update_subscribers(self):
        """Обновить подписчиков и их ниши из базы (можно вызывать периодически)"""
        await self.initialize() 

    async def process_message_from_subscriber(
        self,
        message_text: str,
        chat_title: str = None,
        message_link: str = None,
        chat_username: str = None,
        chat_join_link: str = None,
        sender_username: str = None,
        sender_id: int = None,
        sender_first_name: str = None,
        sender_last_name: str = None,
        sender_is_bot: bool = False,
        chat_id: str = None,
        listener: str = None,
        message_at=None,
    ):
        """Обработка сообщения, полученного от подписчика"""
        if not message_text:
            logger.warning("❌ Пустое сообщение, пропускаем")
            return

        logger.info("=== Начало обработки сообщения ===")
        logger.info(f"📝 Текст сообщения: {message_text[:100]}...")
        logger.info(f"💬 Чат: {chat_title}")
        logger.info(f"👤 Отправитель: {sender_username} (ID: {sender_id})")

        # 0) Проверка is_bot: сообщения от ботов игнорируем сразу (приветствия/админ-боты)
        if sender_is_bot:
            logger.info("🚫 Сообщение от бота (sender_is_bot=True), пропускаем")
            return

        blocked = self._is_blocked_sender(
            sender_id, sender_username, sender_first_name, sender_last_name
        )
        if blocked:
            logger.info(f"🚫 Автор в бан-листе: {blocked} — пропускаем")
            return

        # 0.1) Стоп-фразы приветствий/вступления
        if any(phrase in message_text.lower() for phrase in STOP_PHRASES):
            logger.info("🚫 Сообщение содержит стоп-фразу (приветствие/бот), пропускаем")
            return

        # Проверка на ботов-отправителей (блокируем повторяющиеся сообщения от ботов)
        if sender_username:
            username_lower = sender_username.lower()
            # Проверяем, является ли отправитель ботом
            if 'bot' in username_lower or 'informant' in username_lower or 'keeper' in username_lower or 'hunter' in username_lower:
                # Для ботов используем более строгую дедупликацию (только по тексту, без sender_id)
                bot_message_hash = self._create_message_hash(message_text, 0)
                if bot_message_hash in self.message_hashes:
                    current_time = datetime.now()
                    if (current_time - self.message_hashes[bot_message_hash]).total_seconds() < self.duplicate_window * 24:  # 24 часа для ботов
                        logger.info(f"🔄 Сообщение от бота {sender_username} уже было обработано ранее (дедупликация ботов)")
                        return
                self.message_hashes[bot_message_hash] = datetime.now()

        # Проверяем на дубликаты с улучшенной логикой
        if self._is_duplicate_message(message_text, sender_id):
            logger.info(f"🔄 Сообщение от пользователя {sender_id} уже было обработано ранее")
            return

        # Гибридная классификация сообщения
        classification_result = await self._hybrid_classify_message(message_text, sender_username)

        # Проверка на спам
        if classification_result.get('is_spam', False):
            logger.info(f"🚫 Сообщение отфильтровано как спам: {classification_result.get('reason', 'Неизвестная причина')}")
            return

        # Получаем найденные ниши и дополнительную информацию
        found_niches = set(classification_result.get('niches', []))
        confidence = classification_result.get('confidence', 0)
        reason = classification_result.get('reason', 'Неизвестная причина')
        message_type = classification_result.get('message_type', 'ОБЩЕНИЕ')
        context = classification_result.get('context', '')
        urgency = classification_result.get('urgency', 'не срочно')
        budget = classification_result.get('budget', '')

        # Чат «Барахолка» без явного жилья — AI часто врёт «Продажа недвижимости»
        if (
            chat_title
            and re.search(r"барахол", chat_title, re.IGNORECASE)
            and (found_niches & REAL_ESTATE_NICHES)
            and not _HOUSING_WORD_RE.search(message_text or "")
        ):
            logger.info(
                f"🔍 Чат барахолка '{chat_title}' без жилья: "
                f"убираем {found_niches & REAL_ESTATE_NICHES}"
            )
            found_niches = set(n for n in found_niches if n not in REAL_ESTATE_NICHES)

        # Чаты знакомств / dating — не источник легитимной недвижимости
        if (
            chat_title
            and re.search(r"знакомств|dating|meet\s+people|свидани", chat_title, re.I)
            and (found_niches & REAL_ESTATE_NICHES)
        ):
            logger.info(
                f"🔍 Чат знакомств '{chat_title}': убираем ниши недвижимости {found_niches & REAL_ESTATE_NICHES}"
            )
            found_niches = set(n for n in found_niches if n not in REAL_ESTATE_NICHES)

        # Safety net: service niches = demand only (no seller broadcasts)
        classification_result = self._apply_demand_only_filter(
            {
                **classification_result,
                "niches": list(found_niches),
                "message_type": message_type,
            },
            message_text,
        )
        found_niches = set(classification_result.get("niches") or [])
        message_type = classification_result.get("message_type", message_type)
        reason = classification_result.get("reason", reason)
        context = classification_result.get("context", context)
        confidence = classification_result.get("confidence", confidence)

        if not found_niches:
            logger.info("❌ Категории не найдены, сообщение не будет разослано")
            return

        logger.info(f"📊 Найдено ниш: {found_niches} (тип: {message_type}, уверенность: {confidence}%, причина: {reason})")
        
        # Страна по названию / username / ссылке. Без дефолта «Бали» —
        # иначе РФ и прочие чаты утекали подписчикам Бали.
        chat_country = self._get_country_from_chat_title(chat_title) if chat_title else None
        if not chat_country and chat_username:
            chat_country = self._get_country_from_chat_title(chat_username)
        if not chat_country and message_link:
            chat_country = self._get_country_from_chat_title(message_link)
        if chat_country:
            logger.info(f"🌍 Страна определена по названию чата '{chat_title}': {chat_country}")
        else:
            logger.info(
                f"🌍 Страна не определена для чата '{chat_title}' — "
                "не подставляем Бали; пользователи с фильтром стран не получат"
            )
        
        # Подписчики по найденным нишам + legacy «Сдача»↔«Предложение» (Спрос отдельно)
        all_subscribers = set()
        lookup_niches = self._expand_niche_aliases(found_niches)
        for niche in lookup_niches:
            subscribers = await self.db.get_subscribers_for_niche(niche, country=chat_country)
            logger.info(
                f"👥 Найдено {len(subscribers)} подписчиков для ниши '{niche}'"
                + (f" и страны '{chat_country}'" if chat_country else "")
                + f" (lookup={sorted(lookup_niches)}): {subscribers}"
            )
            all_subscribers.update(subscribers)
        
        lead_event = {
            "chat_id": chat_id,
            "chat_title": chat_title,
            "listener": listener,
            "message_at": message_at,
            "niches": sorted(found_niches),
            "country": chat_country,
            "message_type": message_type,
            "confidence": confidence,
            "subscribers_matched": len(all_subscribers),
            "sender_id": sender_id,
        }

        if not all_subscribers:
            logger.info("❌ Подписчики не найдены, сообщение не будет разослано")
            outcome = "no_subscribers_niche"
            if chat_country:
                for niche in lookup_niches:
                    if await self.db.get_subscribers_for_niche(niche, country=None):
                        outcome = "no_subscribers_country"
                        break
            self._emit_lead_event(lead_event, outcome)
            return

        logger.info(f"👥 Всего найдено {len(all_subscribers)} уникальных подписчиков: {all_subscribers}")
        
        # Формируем информацию об отправителе
        sender_info = ""
        if sender_first_name or sender_last_name:
            full_name = f"{sender_first_name or ''} {sender_last_name or ''}".strip()
            sender_info = f"👤 {full_name}"
            if sender_username:
                sender_info += f" (@{sender_username})"
        elif sender_username:
            sender_info = f"👤 @{sender_username}"
        
        # Создаем уникальный ID для сообщения для кнопок
        message_id = self._create_message_hash(message_text, sender_id or 0)
        lead_event["message_hash"] = message_id

        # Кэш текста для кнопки «Отметить как спам» (bot читает по message_id)
        try:
            full_name = f"{sender_first_name or ''} {sender_last_name or ''}".strip()
            spam_blocklist.remember_lead_payload(
                message_id,
                message_text=message_text,
                sender_username=sender_username,
                sender_name=full_name or None,
            )
        except Exception as e:
            logger.error(f"❌ remember_lead_payload failed: {e}")
        
        # Проверяем глобальную блокировку (если сообщение помечено как спам или нерелевантное несколько раз)
        if self._is_message_globally_blocked(message_id):
            logger.warning(f"🚫 Сообщение {message_id} заблокировано глобально, не отправляем никому")
            self._emit_lead_event(lead_event, "blocked")
            return
        
        delivered = 0
        # Рассылка всем подписчикам найденных ниш
        for user_id in all_subscribers:
            try:
                user = await self.db.get_user(user_id)
                if not user:
                    logger.warning(f"⚠️ Пользователь {user_id} не найден в базе")
                    continue

                # Получаем ниши пользователя для логирования
                user_niches = await self.db.get_user_niches(user_id)
                logger.info(f"📋 Пользователь {user_id} подписан на ниши: {user_niches}")

                # Пересечение с учётом legacy «Сдача»↔«Предложение» (не путать со спросом)
                expanded_found = {
                    n.lower() for n in self._expand_niche_aliases(found_niches)
                }
                common_niches = [
                    n for n in user_niches if n.lower() in expanded_found
                ]
                if not common_niches:
                    logger.info(f"⚠️ У пользователя {user_id} нет общих ниш с найденными")
                    continue

                # Проверяем, не был ли этот message_id помечен как нерелевантный для этого пользователя
                if self._is_message_marked_as_not_relevant(message_id, str(user_id)):
                    logger.info(f"🚫 Пропуск отправки сообщения {message_id} пользователю {user_id} (помечено как нерелевантное)")
                    continue
                
                # Дополнительная проверка глобальной блокировки (на случай, если блокировка произошла во время рассылки)
                if self._is_message_globally_blocked(message_id):
                    logger.warning(f"🚫 Сообщение {message_id} заблокировано глобально во время рассылки, прекращаем отправку")
                    self._emit_lead_event(lead_event, "blocked", delivered)
                    return

                # Формируем улучшенное уведомление с дополнительной информацией (HTML,
                # чтобы не ломались ссылки/@username из-за Markdown)
                notification = "🔔 <b>Новое сообщение</b>\n\n"
                
                # Добавляем тип сообщения
                type_emoji = {
                    "ПОИСК": "🔍",
                    "ПРЕДЛОЖЕНИЕ": "💼", 
                    "ОБЩЕНИЕ": "💬",
                    "СПАМ": "🚫"
                }
                type_emoji_str = type_emoji.get(message_type, "💬")
                notification += (
                    f"{type_emoji_str} <b>Тип:</b> {self._escape_html(message_type)}\n"
                )
                
                # Добавляем ниши
                notification += (
                    f"📂 <b>Категории:</b> {self._escape_html(', '.join(sorted(common_niches)))}\n"
                )
                
                # Добавляем срочность если есть
                if urgency != "не срочно":
                    notification += f"⚡ <b>Срочность:</b> {self._escape_html(urgency)}\n"
                
                # Добавляем бюджет если есть
                if budget:
                    notification += f"💰 <b>Бюджет:</b> {self._escape_html(budget)}\n"
                
                # Добавляем контекст если есть
                if context and context != "Обычное общение":
                    notification += f"📝 <b>Контекст:</b> {self._escape_html(context)}\n"
                
                notification += (
                    f"\n📄 <b>Сообщение:</b>\n{self._escape_html(message_text)}\n\n"
                )
                
                if sender_info:
                    notification += f"{self._escape_html(sender_info)}\n\n"
                
                notification += (
                    f"💬 <b>Чат:</b> {self._escape_html(chat_title or 'Неизвестный чат')}"
                )
                
                if message_link:
                    safe_link = self._escape_html(message_link)
                    notification += f"\n🔗 <b>Ссылка:</b> <a href=\"{safe_link}\">{safe_link}</a>"

                # Если ссылка на чат доступна (для приватных/неочевидных чатов) — добавляем
                if chat_join_link:
                    safe_join = self._escape_html(chat_join_link)
                    notification += (
                        f"\n🔑 <b>Вступить в чат:</b> <a href=\"{safe_join}\">{safe_join}</a>"
                    )
                elif chat_username:
                    safe_chat_un = self._escape_html(chat_username)
                    notification += f"\n👥 <b>Чат:</b> @{safe_chat_un}"

                # Создаем кнопки для оценки релевантности
                keyboard = InlineKeyboardMarkup(row_width=2)
                keyboard.add(
                    InlineKeyboardButton("✅ Релевантно", callback_data=f"relevant_{message_id}_{user_id}"),
                    InlineKeyboardButton("❌ Не релевантно", callback_data=f"not_relevant_{message_id}_{user_id}")
                )
                
                # Добавляем кнопку для отметки как спам
                keyboard.add(
                    InlineKeyboardButton("🚫 Отметить как спам", callback_data=f"spam_{message_id}_{user_id}")
                )
                
                # Добавляем кнопку для исправления классификации
                keyboard.add(
                    InlineKeyboardButton("🔧 Исправить классификацию", callback_data=f"correct_{message_id}_{user_id}")
                )

                sub_status = await self.db.get_subscription_status(user_id)
                if not await self._allow_lead_for_user(user_id, sub_status):
                    continue
                if sub_status.get("trial_active") and sub_status.get("trial_days_left") is not None:
                    days_left = sub_status["trial_days_left"]
                    notification += (
                        f"\n\n⏳ <b>Триал:</b> осталось {days_left} дн."
                    )
                    keyboard.add(
                        InlineKeyboardButton(
                            "💳 Оформить подписку", callback_data="pay_subscribe"
                        )
                    )
                    keyboard.add(
                        InlineKeyboardButton(
                            "💬 Написать менеджеру", url=MANAGER_URL
                        )
                    )

                await self.bot.send_message(
                    user_id, 
                    notification, 
                    parse_mode="HTML",
                    reply_markup=keyboard
                )
                delivered += 1
                if sub_status.get("trial_active"):
                    await self.db.increment_trial_leads_count(user_id)
                logger.info(f"✅ Уведомление с кнопками отправлено пользователю {user_id}")
                
            except Exception as e:
                err = str(e).lower()
                if "403" in err or "blocked" in err or "forbidden" in err:
                    try:
                        await self.db.set_bot_blocked(user_id, True)
                    except Exception:
                        pass
                logger.error(f"❌ Ошибка отправки уведомления пользователю {user_id}: {e}")
        
        self._emit_lead_event(lead_event, "sent" if delivered else "not_delivered", delivered)
        logger.info("=== Обработка сообщения завершена ===")

    def _emit_lead_event(self, event: dict, outcome: str, delivered: int = 0) -> None:
        """Hand a lead outcome to the optional metrics sink (set by user_monitor_bot)."""
        sink = getattr(self, "lead_event_sink", None)
        if sink is None:
            return
        try:
            sink({**event, "outcome": outcome, "delivered": delivered})
        except Exception as e:
            logger.warning(f"lead_event_sink failed: {e}")

    async def cleanup(self):
        """Очищает ресурсы при завершении работы"""
        try:
            # Очищаем все очереди и кэши
            self.message_queue.clear()
            self.message_cache.clear()
            self.message_hashes.clear()  # Очищаем хеши сообщений
            self.user_keywords.clear()
            self.topic_keywords.clear()
            self.user_topics.clear()
            self.user_settings.clear()
            self.subscribers.clear()
            
            # Очищаем AI классификатор
            if self.ai_classifier:
                self.ai_classifier.clear_cache()
            
            logger.info("✅ Ресурсы монитора успешно очищены")
        except Exception as e:
            logger.error(f"❌ Ошибка при очистке ресурсов монитора: {e}")

    # Обработчики для кнопок релевантности
    async def handle_relevant_button(self, callback_query: types.CallbackQuery):
        """Обрабатывает нажатие кнопки 'Релевантно'"""
        try:
            # Парсим данные из callback_data
            parts = callback_query.data.split('_')
            if len(parts) >= 3:
                message_id = parts[1]
                user_id = parts[2]
                
                # Проверяем, что пользователь нажал на свою кнопку
                if str(callback_query.from_user.id) == user_id:
                    # Сохраняем положительную оценку
                    await self.save_relevance_feedback(message_id, user_id, True)
                    
                    # Обновляем сообщение
                    await callback_query.message.edit_reply_markup(
                        InlineKeyboardMarkup(inline_keyboard=[
                            [InlineKeyboardButton("✅ Релевантно (подтверждено)", callback_data="confirmed_relevant")]
                        ])
                    )
                    
                    await callback_query.answer("✅ Спасибо! Ваша оценка учтена")
                    logger.info(f"✅ Пользователь {user_id} подтвердил релевантность сообщения {message_id}")
                else:
                    await callback_query.answer("❌ Это не ваше сообщение")
                    
        except Exception as e:
            logger.error(f"❌ Ошибка обработки кнопки 'Релевантно': {e}")
            await callback_query.answer("❌ Ошибка обработки")

    async def handle_not_relevant_button(self, callback_query: types.CallbackQuery):
        """Обрабатывает нажатие кнопки 'Не релевантно'"""
        try:
            # Парсим данные из callback_data
            parts = callback_query.data.split('_')
            if len(parts) >= 3:
                message_id = parts[1]
                user_id = parts[2]
                
                # Проверяем, что пользователь нажал на свою кнопку
                if str(callback_query.from_user.id) == user_id:
                    # Сохраняем отрицательную оценку
                    await self.save_relevance_feedback(message_id, user_id, False, is_spam=False)
                    
                    # Проверяем, не заблокировано ли сообщение глобально
                    is_blocked = self._is_message_globally_blocked(message_id)
                    blocked_text = "\n\n🚫 Сообщение заблокировано глобально (превышен порог отметок)" if is_blocked else ""
                    
                    # Обновляем сообщение
                    await callback_query.message.edit_reply_markup(
                        InlineKeyboardMarkup(inline_keyboard=[
                            [InlineKeyboardButton("❌ Не релевантно (подтверждено)", callback_data="confirmed_not_relevant")]
                        ])
                    )
                    
                    await callback_query.answer(f"✅ Спасибо! Ваша оценка учтена{blocked_text}")
                    logger.info(f"❌ Пользователь {user_id} отметил сообщение {message_id} как нерелевантное")
                    
                    if is_blocked:
                        logger.warning(f"🚫 Сообщение {message_id} заблокировано глобально после отметки пользователем {user_id}")
                else:
                    await callback_query.answer("❌ Это не ваше сообщение")
                    
        except Exception as e:
            logger.error(f"❌ Ошибка обработки кнопки 'Не релевантно': {e}")
            await callback_query.answer("❌ Ошибка обработки")

    async def handle_spam_button(self, callback_query: types.CallbackQuery):
        """Обрабатывает нажатие кнопки 'Отметить как спам'"""
        try:
            # Парсим данные из callback_data
            parts = callback_query.data.split('_')
            if len(parts) >= 3:
                message_id = parts[1]
                user_id = parts[2]
                
                # Проверяем, что пользователь нажал на свою кнопку
                if str(callback_query.from_user.id) == user_id:
                    # Сохраняем как спам (глобальная блокировка)
                    await self.save_relevance_feedback(message_id, user_id, False, is_spam=True)

                    try:
                        note = (
                            getattr(callback_query.message, "html_text", None)
                            or callback_query.message.text
                            or ""
                        )
                        lead_text = spam_blocklist.extract_lead_text_from_notification(note)
                        sender_meta = spam_blocklist.extract_sender_from_notification(note)
                        if lead_text:
                            spam_blocklist.add_spam_entry(
                                message_text=lead_text,
                                message_id=message_id,
                                marked_by=user_id,
                                sender_username=sender_meta.get("sender_username"),
                                sender_name=sender_meta.get("sender_name"),
                            )
                    except Exception as e:
                        logger.error(f"❌ Не удалось добавить в spam_blocklist: {e}")
                    
                    # Обновляем сообщение
                    await callback_query.message.edit_reply_markup(
                        InlineKeyboardMarkup(inline_keyboard=[
                            [InlineKeyboardButton("🚫 Отмечено как спам (заблокировано)", callback_data="confirmed_spam")]
                        ])
                    )
                    
                    await callback_query.answer("🚫 Спам: заблокировано для поиска (текст+автор)")
                    logger.warning(f"🚫 Пользователь {user_id} отметил сообщение {message_id} как СПАМ (blocklist+global)")
                else:
                    await callback_query.answer("❌ Это не ваше сообщение")
                    
        except Exception as e:
            logger.error(f"❌ Ошибка обработки кнопки 'Отметить как спам': {e}")
            await callback_query.answer("❌ Ошибка обработки")

    async def handle_correct_button(self, callback_query: types.CallbackQuery):
        """Обрабатывает нажатие кнопки 'Исправить классификацию'"""
        try:
            # Парсим данные из callback_data
            parts = callback_query.data.split('_')
            if len(parts) >= 3:
                message_id = parts[1]
                user_id = parts[2]
                
                # Проверяем, что пользователь нажал на свою кнопку
                if str(callback_query.from_user.id) == user_id:
                    # Отправляем инструкцию по исправлению
                    await callback_query.message.answer(
                        "🔧 **Исправление классификации**\n\n"
                        "Отправьте сообщение в формате:\n"
                        "`текст_сообщения | исправленная_классификация`\n\n"
                        "**Пример:**\n"
                        "`Ищу фотографа на свадьбу | ПОИСК:Фотограф:срочно:500$`\n\n"
                        "**Формат исправления:**\n"
                        "`ТИП:НИША:СРОЧНОСТЬ:БЮДЖЕТ`\n\n"
                        "Типы: ПОИСК, ПРЕДЛОЖЕНИЕ, ОБЩЕНИЕ, СПАМ\n"
                        "Ниши: Фотограф, Видеограф, и т.д.\n"
                        "Срочность: срочно/не срочно\n"
                        "Бюджет: сумма или пусто\n\n"
                        "Отправьте /cancel для отмены"
                    )
                    
                    await callback_query.answer("📝 Ожидаю ваше исправление...")
                    logger.info(f"🔧 Пользователь {user_id} запросил исправление классификации для сообщения {message_id}")
                else:
                    await callback_query.answer("❌ Это не ваше сообщение")
                    
        except Exception as e:
            logger.error(f"❌ Ошибка обработки кнопки 'Исправить': {e}")
            await callback_query.answer("❌ Ошибка обработки")

    def _is_message_marked_as_not_relevant(self, message_id: str, user_id: str) -> bool:
        """
        Проверяет, был ли message_id помечен как нерелевантный для конкретного пользователя
        """
        try:
            feedback_file = "relevance_feedback.json"
            try:
                with open(feedback_file, 'r', encoding='utf-8') as f:
                    feedbacks = json.load(f)
            except FileNotFoundError:
                return False
            
            # Проверяем, есть ли запись с этим message_id и user_id, где is_relevant = False
            for feedback in feedbacks:
                if (feedback.get("message_id") == message_id and 
                    feedback.get("user_id") == str(user_id) and 
                    feedback.get("is_relevant") == False):
                    logger.info(f"🚫 Сообщение {message_id} помечено как нерелевантное для пользователя {user_id}")
                    return True
            
            return False
        except Exception as e:
            logger.error(f"❌ Ошибка проверки релевантности сообщения: {e}")
            return False

    def _is_message_globally_blocked(self, message_id: str, spam_threshold: int = 2) -> bool:
        """
        Проверяет, заблокировано ли сообщение глобально (помечено как спам/нерелевантное N раз)
        
        Args:
            message_id: ID сообщения для проверки
            spam_threshold: Количество отметок "не релевантно" для глобальной блокировки (по умолчанию 2)
        
        Returns:
            True если сообщение заблокировано глобально, False иначе
        """
        try:
            feedback_file = "relevance_feedback.json"
            try:
                with open(feedback_file, 'r', encoding='utf-8') as f:
                    feedbacks = json.load(f)
            except FileNotFoundError:
                return False
            
            # Подсчитываем количество отметок "не релевантно" для этого сообщения
            not_relevant_count = 0
            is_spam_marked = False
            
            for feedback in feedbacks:
                if feedback.get("message_id") == message_id:
                    if feedback.get("is_relevant") == False:
                        not_relevant_count += 1
                    # Проверяем, помечено ли как спам
                    if feedback.get("is_spam", False):
                        is_spam_marked = True
            
            # Если помечено как спам или превышен порог, блокируем глобально
            if is_spam_marked:
                logger.info(f"🚫 Сообщение {message_id} заблокировано глобально (помечено как спам)")
                return True
            
            if not_relevant_count >= spam_threshold:
                logger.info(f"🚫 Сообщение {message_id} заблокировано глобально ({not_relevant_count} отметок 'не релевантно')")
                return True
            
            return False
        except Exception as e:
            logger.error(f"❌ Ошибка проверки глобальной блокировки сообщения: {e}")
            return False

    async def save_relevance_feedback(self, message_id: str, user_id: str, is_relevant: bool, is_spam: bool = False):
        """Сохраняет обратную связь о релевантности"""
        try:
            # Здесь можно сохранить в базу данных или файл
            feedback_data = {
                "message_id": message_id,
                "user_id": user_id,
                "is_relevant": is_relevant,
                "is_spam": is_spam,
                "timestamp": datetime.now().isoformat()
            }
            
            # Сохраняем в файл для простоты (можно заменить на базу данных)
            feedback_file = "relevance_feedback.json"
            try:
                with open(feedback_file, 'r', encoding='utf-8') as f:
                    feedbacks = json.load(f)
            except FileNotFoundError:
                feedbacks = []
            
            # Проверяем, нет ли уже такой записи (чтобы не дублировать)
            existing = False
            for i, fb in enumerate(feedbacks):
                if (fb.get("message_id") == message_id and 
                    fb.get("user_id") == str(user_id)):
                    # Обновляем существующую запись
                    feedbacks[i] = feedback_data
                    existing = True
                    break
            
            if not existing:
                feedbacks.append(feedback_data)
            
            with open(feedback_file, 'w', encoding='utf-8') as f:
                json.dump(feedbacks, f, ensure_ascii=False, indent=2)
            
            logger.info(f"💾 Сохранена обратная связь: {feedback_data}")
            
            # Если сообщение помечено как спам, логируем это
            if is_spam:
                logger.warning(f"🚫 Сообщение {message_id} помечено как СПАМ пользователем {user_id}")
            
        except Exception as e:
            logger.error(f"❌ Ошибка сохранения обратной связи: {e}")

    def _get_country_from_chat_title(self, chat_title: str) -> str:
        """
        Определяет страну по названию чата / username / ссылке.
        Возвращает русское имя — database.country_name_mapping мапит в коды UI.
        """
        if not chat_title:
            return None

        chat_title_lower = chat_title.lower()

        country_keywords = {
            "Бали": [
                "бали", "bali", "индонези", "indonesia", "ubud", "убуд",
                "чангу", "canggu", "семеньяк", "seminyak", "кута", "kuta",
                "денпасар", "denpasar", "нусад", "nusa dua", "нусапен",
            ],
            "Таиланд": [
                "таиланд", "thailand", "пхукет", "phuket", "самуи", "samui",
                "паттай", "pattaya", "бангкок", "bangkok", "чианг",
            ],
            "Турция": [
                "турци", "turkey", "турк", "антали", "antalya", "стамбул",
                "istanbul", "аланья", "alanya",
            ],
            "Грузия": [
                "грузи", "georgia", "тбилиси", "tbilisi", "батуми", "batumi",
            ],
            "Вьетнам": [
                "вьетнам", "vietnam", "нячанг", "nhatrang", "nha trang",
                "фукуок", "phu quoc", "дананг", "danang", "хошимин",
            ],
            "Дубай": [
                "дубай", "dubai", "оаэ", "uae", "абу-даби", "abu dhabi",
            ],
            "США": [
                "los angeles", "california", "майами", "miami",
                "нью-йорк", "new york", " usa", "сша",
            ],
            "Индия": [
                "гоа", "goa", "индия", "india", "бомбей", "mumbai",
            ],
            "ЮАР": [
                "кейптаун", "cape town", "cape_town", "юар", "south africa",
            ],
            "Армения": [
                "армени", "armenia", "ереван", "yerevan",
            ],
            "Сербия": [
                "серби", "serbia", "белград", "belgrade", "белград",
            ],
            "Россия": [
                "росси", " russia", "краснодар", "krasnodar", "ростов", "rostov",
                "москва", "moscow", "мск", "питер", "петербург", "spb", "спб",
                "екатеринбург", "новосибирск", "казань", "сочи", "sochi",
                "самара", "воронеж", "пермь", "уфа", "красноярск", "тюмень",
                "челябинск", "нижний новгород", "калининград", "владивосток",
                "ставрополь", "крым", "севастополь", "симферополь",
            ],
        }

        for country, keywords in country_keywords.items():
            if any(keyword in chat_title_lower for keyword in keywords):
                logger.info(
                    f"🌍 Страна '{country}' определена по названию чата '{chat_title}'"
                )
                return country

        return None

async def main():
    # Инициализация Telethon клиента
    client = TelegramClient('monitor_session', API_ID, API_HASH)
    await client.start()
    logger.info("Telethon клиент успешно запущен")

    # Инициализация базы и монитора — токен только из env/config
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN env var is required")
    bot = Bot(token=BOT_TOKEN)
    db = Database(dsn=DB_DSN)
    await db.connect()
    monitor = MessageMonitor(bot, db)
    await monitor.initialize()
    logger.info("База данных и монитор успешно инициализированы") 