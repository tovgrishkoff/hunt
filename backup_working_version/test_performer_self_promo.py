"""Regression: performer self-promo («ищу проекты/клиентов/работу») is not client demand."""

from __future__ import annotations

import asyncio
import logging
import sys
from typing import List

logging.basicConfig(level=logging.WARNING)
logging.getLogger("monitor").setLevel(logging.ERROR)

from monitor import MessageMonitor, _match_performer_self_promo  # noqa: E402

SELF_PROMO: List[str] = [
    "#SMM #Монтаж #бренд #Упаковка\n\nПриветствую! Меня зовут Яна✨ Ищу 2-3 проекта на упаковку.\n"
    "Сейчас активно ищу клиентов на наставничество и консультации.",
    "Ищу работу SMM-маркетолога. Как опытный SMM-маркетолог, могу продвинуть ваш бизнес.",
    "#смм #ищупроект \nВсем привет!\nСейчас я в поиске новых проектов",
    "Здравствуйте! Я начинающий SMM-специалист и ищу проекты для сотрудничества в сфере онлайн-образования.",
    "Ищу подработку по вечерам, могу монтировать reels",
    "Ищу клиентов на консультации по личному бренду",
    "Беру проект за отзыв, пополню портфолио",
    "Открыта для новых клиентов, пишите в личку",
    "Готов взять 2 заказа в месяц по дизайну",
]

CLIENT_DEMAND: List[str] = [
    "Ищу SMM-специалиста для ведения Instagram",
    "Ищем SMM-менеджера, вакансия в Убуде",
    "Всем добрый день, нужен SMM, мобилограф, для съемок мебели в Дубае",
    "Ищу фотографа на свадьбу в Чангу, бюджет 300$",
    "Ищу квартиру в Чангу на месяц в аренду",
    "Ищем работников на стройку, оплата 5 млн в месяц",
    "Ищу проектировщика для ремонта дома",
    "Ищу проект под ключ, нужен дизайнер интерьера",
    "Нужен парикмахер, стрижка и окрашивание волос",
    "В поиске подрядчика по ремонту крыши, пишите",
]


def test_performer_self_promo_is_matched() -> None:
    for text in SELF_PROMO:
        assert _match_performer_self_promo(text.lower()), f"performer ad got through: {text[:60]}"


def test_client_demand_is_not_matched() -> None:
    for text in CLIENT_DEMAND:
        hit = _match_performer_self_promo(text.lower())
        assert hit is None, f"client demand wrongly dropped ({hit}): {text[:60]}"


def test_yana_message_is_spam_before_niche_match() -> None:
    monitor = MessageMonitor(object(), object(), None)
    result = asyncio.run(monitor._hybrid_classify_message(SELF_PROMO[0]))
    assert result.get("is_spam") is True, result
    assert not result.get("niches"), result


if __name__ == "__main__":
    failed = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"[OK] {name}")
            except AssertionError as exc:
                failed += 1
                print(f"[FAIL] {name}: {exc}")
    sys.exit(1 if failed else 0)
