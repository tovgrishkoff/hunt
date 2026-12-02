#!/usr/bin/env python3
"""Smoke-test classification for the new digital niches."""

from __future__ import annotations

import asyncio
import sys
from typing import List, Set, Tuple

from monitor import MessageMonitor  # noqa: E402


class _Dummy:
    pass


CASES: List[Tuple[str, str, Set[str]]] = [
    ("Ищу мобилографа на завтра, бюджет 100$", "Мобилографы", set()),
    ("Нужен мобилограф для съёмки на айфон", "Мобилографы", set()),
    ("Нужен SMM-менеджер для ведения инстаграма", "SMM", set()),
    ("Ищу сммщика, ведение соцсетей", "SMM", set()),
    ("Ищу UGC креатора для отзывов о продукте", "UGC", set()),
    ("Нужен SEO специалист, продвижение сайта", "SEO", set()),
    ("Ищу сео для аудита сайта", "SEO", set()),
    ("Ищу продюсера онлайн-курса, продюсирование запуска", "Продюсирование", set()),
    ("Нужен PR-менеджер, пиарщик в команду", "PR-менеджеры", set()),
    ("Нужна реклама в телеграм и инстаграм, закуп посевов", "Реклама TG/INST", set()),
    ("Ищу медиабайера, арбитраж трафика, CPA", "Медиабайеры", set()),
    ("Нужен разработчик, сделать телеграм бота", "Тех. специалисты", set()),
    ("Ищу программиста на доработку сайта", "Тех. специалисты", set()),
    ("Заказ по нейросетям: нужен ChatGPT специалист", "Заказы по AI", set()),
    ("Нужен midjourney для генерации картинок на заказ", "Заказы по AI", set()),
    ("Нужен удалённый сотрудник в команду", "Удаленная работа", set()),
    ("Требуется сотрудник на удалённую работу", "Удаленная работа", set()),
    ("Требуется сотрудник на удалёнку", "Удаленная работа", set()),
    ("Нужен человек который ведёт инсту на постоянке", "SMM", set()),
    ("Looking for a developer to build a bot", "Тех. специалисты", set()),
    ("Кто делает контент-план и ведение соцсетей?", "SMM", set()),
    ("Сниму виллу в Убуде на месяц", "Недвижимость (Спрос)", {"Недвижимость (Предложение)"}),
    ("Сдам квартиру в Чангу 1200$/мес", "Недвижимость (Предложение)", {"Недвижимость (Спрос)"}),
    ("Куплю виллу на Бали", "Продажа недвижимости", set()),
]

NEGATIVES: List[Tuple[str, Set[str]]] = [
    ("Привет, как дела?", set()),
    (
        "Куплю USDT за наличные",
        {"SMM", "SEO", "Удаленная работа", "Тех. специалисты", "Транспорт"},
    ),
    ("Хочу заказать кальян на дом", {"Мобилографы", "SMM", "Заказы по AI"}),
    ("Сдаётся PS5 в аренду", {"Мобилографы", "Тех. специалисты"}),
    ("Просто болтаем про chatgpt", {"Заказы по AI"}),
]


async def main() -> int:
    mon = MessageMonitor(_Dummy(), _Dummy(), None)
    ok = fail = 0

    print("=== POSITIVE ===")
    for text, need, forbid in CASES:
        result = await mon._hybrid_classify_message(text)
        niches = set() if result.get("is_spam") else set(result.get("niches") or [])
        hit = need in niches
        bad = niches & forbid
        status = "OK" if hit and not bad else "FAIL"
        ok += status == "OK"
        fail += status == "FAIL"
        print(f"[{status}] need={need!r} got={sorted(niches)} | {text[:72]}")
        if status == "FAIL":
            print(
                f"       spam={result.get('is_spam')} "
                f"type={result.get('message_type')} reason={result.get('reason')}"
            )

    print("\n=== NEGATIVE ===")
    for text, forbid in NEGATIVES:
        result = await mon._hybrid_classify_message(text)
        niches = set() if result.get("is_spam") else set(result.get("niches") or [])
        if not forbid:
            status = "OK" if not niches else "FAIL"
            bad = niches
        else:
            bad = niches & forbid
            status = "OK" if not bad else "FAIL"
        ok += status == "OK"
        fail += status == "FAIL"
        print(
            f"[{status}] forbid={sorted(forbid) or ['<any>']} "
            f"got={sorted(niches)} | {text[:72]}"
        )
        if status == "FAIL":
            print(f"       bad={sorted(bad)} reason={result.get('reason')}")

    print(f"\nTOTAL {ok}/{ok + fail} passed, {fail} failed")
    return fail


if __name__ == "__main__":
    sys.exit(asyncio.get_event_loop().run_until_complete(main()))
