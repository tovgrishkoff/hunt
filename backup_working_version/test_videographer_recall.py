#!/usr/bin/env python3
"""Recall for Videographer / video demand phrases that previously missed."""

from __future__ import annotations

import asyncio
import logging
import sys
from typing import List, Optional, Set, Tuple

logging.basicConfig(level=logging.WARNING)
logging.getLogger("monitor").setLevel(logging.ERROR)
logging.getLogger("ai_classifier").setLevel(logging.ERROR)
logging.getLogger("ai_sniper").setLevel(logging.ERROR)

from monitor import MessageMonitor  # noqa: E402


class _Dummy:
    pass


# (text, required niches, forbidden niches)
CASES: List[Tuple[str, Set[str], Set[str]]] = [
    ("Нужен видеограф на свадьбу", {"Видеограф"}, {"Макияж"}),
    ("Кто снимает рилсы на заказ?", {"Видеограф"}, {"Макияж", "Фотограф"}),
    ("Нужно снять рилс для бренда", {"Видеограф"}, set()),
    ("Ищу кто снимет видео на свадьбу", {"Видеограф"}, {"Макияж"}),
    ("Кто делает монтаж видео?", {"Видеограф"}, {"Макияж"}),
    ("Кто снимет reels завтра?", {"Видеограф"}, {"Макияж"}),
    ("Нужна съёмка видео для youtube", {"Видеограф"}, set()),
    ("Looking for a videographer in Canggu", {"Видеограф"}, set()),
    ("Need video shooting for wedding", {"Видеограф"}, set()),
    ("Ищу фотографа и видеографа на свадьбу", {"Видеограф", "Фотограф"}, set()),
    # Negatives: still not video
    ("Нужны операторы для работы с заявками, до 8 000 ₽", set(), {"Видеограф"}),
    ("Ищу фотографа на свадьбу в Чангу, бюджет 300$", {"Фотограф"}, {"Видеограф"}),
]


async def _classify(text: str) -> dict:
    m = MessageMonitor(_Dummy(), _Dummy())
    return await m._hybrid_classify_message(text)


async def main() -> int:
    failed = 0
    for text, need, forbid in CASES:
        result = await _classify(text)
        got = set(result.get("niches") or [])
        spam = bool(result.get("is_spam"))
        ok = True
        if need and not (need <= got):
            ok = False
        if forbid & got:
            ok = False
        if need and spam:
            ok = False
        if not need and got & {"Видеограф"}:
            ok = False
        status = "OK" if ok else "FAIL"
        if not ok:
            failed += 1
        print(
            f"[{status}] need={sorted(need)} forbid_hit={sorted(forbid & got)} "
            f"got={sorted(got)} spam={spam} type={result.get('message_type')} | {text}"
        )
    total = len(CASES)
    print(f"\nTOTAL {total - failed}/{total} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
