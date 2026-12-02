#!/usr/bin/env python3
"""Глубокий recall по digital-нишам: SMM, техспецы и соседние.

Минимум несколько разговорных формулировок на нишу + seller negatives.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from collections import defaultdict
from typing import Dict, List, Set, Tuple

logging.basicConfig(level=logging.WARNING)
logging.getLogger("monitor").setLevel(logging.ERROR)
logging.getLogger("ai_classifier").setLevel(logging.ERROR)
logging.getLogger("ai_sniper").setLevel(logging.ERROR)

from monitor import MessageMonitor  # noqa: E402

DIGITAL_NICHES = [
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
]

# (text, required_niche, forbidden)
DEMAND: List[Tuple[str, str, Set[str]]] = [
    # SMM
    ("Нужен SMM-менеджер для ведения инстаграма", "SMM", set()),
    ("Ищу сммщика, ведение соцсетей под ключ", "SMM", set()),
    ("Кто ведёт инсту? Нужен человек на SMM", "SMM", set()),
    ("Ищем человека на ведение сторис и инстаграма", "SMM", set()),
    ("Нужно вести телеграм канал, ищу смм", "SMM", set()),
    ("Looking for an SMM manager for Instagram", "SMM", set()),
    ("Кто делает контент-план и ведение соцсетей?", "SMM", set()),
    ("Нужен человек который ведёт инсту на постоянке", "SMM", set()),
    # Тех. специалисты
    ("Нужен разработчик, сделать телеграм бота", "Тех. специалисты", set()),
    ("Ищу программиста на доработку сайта", "Тех. специалисты", set()),
    ("Кто может сделать сайт на Tilda / no-code?", "Тех. специалисты", set()),
    ("Нужно сделать телеграм-бота под заявки", "Тех. специалисты", set()),
    ("Ищу веб-разработчика, доработать лендинг", "Тех. специалисты", set()),
    ("Looking for a developer to build a bot", "Тех. специалисты", set()),
    ("Нужен техспециалист, настроить интеграции", "Тех. специалисты", set()),
    ("Кто делает ботов? Ищу программиста", "Тех. специалисты", set()),
    ("Сделать интернет-магазин, нужен разработчик", "Тех. специалисты", set()),
    # SEO
    ("Нужен SEO специалист, продвижение сайта", "SEO", set()),
    ("Ищу сео для аудита сайта", "SEO", set()),
    ("Кто занимается SEO / продвижением сайта?", "SEO", set()),
    ("Нужен аудит SEO интернет-магазина", "SEO", set()),
    # UGC
    ("Ищу UGC креатора для отзывов о продукте", "UGC", set()),
    ("Нужен ugc creator на заказ", "UGC", set()),
    ("Looking for UGC creator for product reviews", "UGC", set()),
    ("Кто снимает UGC отзывы для бренда?", "UGC", set()),
    # PR
    ("Нужен PR-менеджер, пиарщик в команду", "PR-менеджеры", set()),
    ("Ищу пиар-менеджера для бренда", "PR-менеджеры", set()),
    ("Кто пишет пресс-релизы? Нужен PR", "PR-менеджеры", set()),
    # Ads
    ("Нужна реклама в телеграм и инстаграм, закуп посевов", "Реклама TG/INST", set()),
    ("Ищу таргетолога под рекламу в инстаграм", "Реклама TG/INST", set()),
    ("Кто делает таргет в Instagram?", "Реклама TG/INST", set()),
    ("Нужен закуп рекламы в тг каналах", "Реклама TG/INST", set()),
    # Media buyers
    ("Ищу медиабайера, арбитраж трафика, CPA", "Медиабайеры", set()),
    ("Нужен media buyer в команду", "Медиабайеры", set()),
    ("Looking for a media buyer", "Медиабайеры", set()),
    # Producer
    ("Ищу продюсера онлайн-курса, продюсирование запуска", "Продюсирование", set()),
    ("Нужен продюсер под запуск курса", "Продюсирование", set()),
    ("Кто продюсирует запуски курсов?", "Продюсирование", set()),
    # AI
    ("Заказ по нейросетям: нужен ChatGPT специалист", "Заказы по AI", set()),
    ("Нужен midjourney для генерации картинок на заказ", "Заказы по AI", set()),
    ("Ищу специалиста по нейросетям, автоматизация", "Заказы по AI", set()),
    ("Кто делает автоматизацию на ChatGPT?", "Заказы по AI", set()),
    # Mobile
    ("Ищу мобилографа на завтра, бюджет 100$", "Мобилографы", set()),
    ("Нужен мобилограф для съёмки на айфон", "Мобилографы", set()),
    ("Кто умеет снимать на телефон? Ищу мобилографа", "Мобилографы", set()),
    # Remote hiring (не «ищу работу»)
    ("Нужен удалённый сотрудник в команду", "Удаленная работа", set()),
    ("Ищем remote employee, remote work, full-time", "Удаленная работа", set()),
    ("Требуется сотрудник на удалёнку", "Удаленная работа", set()),
    ("Требуется сотрудник на удалённую работу", "Удаленная работа", set()),
]

SELLERS: List[Tuple[str, Set[str]]] = [
    ("Я SMM-менеджер, веду инстаграм, прайс в лс", {"SMM"}),
    ("Я программист, делаю ботов и сайты", {"Тех. специалисты"}),
    ("Предлагаю услуги SEO продвижения сайта", {"SEO"}),
    ("UGC креатор, снимаю отзывы, портфолио в шапке", {"UGC"}),
    ("Мобилограф, снимаю на айфон, свободные окна", {"Мобилографы"}),
    ("Медиабайер, арбитраж трафика, CPA, ROI", {"Медиабайеры"}),
    ("Генерирую картинки в midjourney на заказ, пишите", {"Заказы по AI"}),
    ("Просто болтаем про chatgpt и нейросети", {"Заказы по AI"}),
]


class _Dummy:
    pass


def niches_of(result: dict) -> Set[str]:
    if result.get("is_spam"):
        return set()
    return set(result.get("niches") or [])


async def main() -> int:
    mon = MessageMonitor(_Dummy(), _Dummy(), None)
    failed = 0
    ok_by: Dict[str, int] = defaultdict(int)
    fail_by: Dict[str, List[str]] = defaultdict(list)

    print("=== DIGITAL DEMAND ===")
    for text, need, forbid in DEMAND:
        result = await mon._hybrid_classify_message(text)
        got = niches_of(result)
        msg_type = (result.get("message_type") or "").upper()
        ok = need in got and not (got & forbid) and msg_type == "ПОИСК"
        if ok:
            ok_by[need] += 1
        else:
            failed += 1
            fail_by[need].append(
                f"got={sorted(got)} type={msg_type} spam={result.get('is_spam')} "
                f"reason={result.get('reason')} | {text}"
            )
        print(
            f"[{'OK' if ok else 'FAIL'}] {need!r} type={msg_type} "
            f"got={sorted(got)} | {text[:72]}"
        )

    print("\n=== SELLERS / NOISE ===")
    for text, forbid in SELLERS:
        result = await mon._hybrid_classify_message(text)
        got = niches_of(result)
        bad = got & forbid
        ok = not bad
        if not ok:
            failed += 1
            fail_by["SELLER"].append(f"got={sorted(got)} | {text}")
        print(
            f"[{'OK' if ok else 'FAIL'}] forbid={sorted(forbid)} "
            f"got={sorted(got)} type={result.get('message_type')} | {text[:72]}"
        )

    print("\n=== DIGITAL COVERAGE ===")
    for niche in DIGITAL_NICHES:
        n_ok = ok_by[niche]
        n_fail = len(fail_by.get(niche, []))
        mark = "OK" if n_ok >= 3 and n_fail == 0 else "FAIL"
        print(f"[{mark}] {niche}: {n_ok} pass, {n_fail} fail")
        for line in fail_by.get(niche, []):
            print(f"       • {line}")
        if n_ok < 3:
            failed += 1

    total = len(DEMAND) + len(SELLERS)
    print(f"\nTOTAL failed_events={failed} (cases={total})")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
