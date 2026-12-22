#!/usr/bin/env python3
"""First-touch DM must name the person's actual request."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from leadhunter_outreach import (  # noqa: E402
    _questions_for_lead,
    _strip_lead_greetings,
    _topic_from_lead,
    render_dm,
)


def _lead(text: str, name: str = "Вера", **extra: object) -> dict:
    row = {
        "sender_name": name,
        "message_text": text,
        "message_type": "ПОИСК",
    }
    row.update(extra)
    return row


def main() -> int:
    vera = (
        "Здравствуйте, подскажите, получится ли с этой фирмой сделать "
        "визаран по маршруту Фукуок - Бангкок - Фукуок."
    )
    assert "визаран" in _strip_lead_greetings(vera).lower()
    assert "фукуок" in _topic_from_lead(_lead(vera)).lower()
    assert "бангкок" in _topic_from_lead(_lead(vera)).lower()
    assert _questions_for_lead(_lead(vera))[0] == "на какие даты"

    apartment = "Добрый день нужна квартира на юге на месяц"
    assert "квартира" in _strip_lead_greetings(apartment).lower()
    topic_flat = _topic_from_lead(_lead(apartment, "Анна")).lower()
    assert topic_flat.startswith("квартиру") and "месяц" in topic_flat, topic_flat

    dated = "Ищу на 2 недели жильё в Мандреме, желательно подальше от пляжа. С 29.12 на 2 недели"
    topic_dated = _topic_from_lead(_lead(dated, "Valentina"))
    assert "29.12" in topic_dated or "мандрем" in topic_dated.lower(), topic_dated
    assert not topic_dated.endswith("или")

    editor = (
        "Всем привет! Ищу видеомонтажёра для монтажа видеоролика. "
        "Исходные материалы уже есть.\n\n"
        "Кто занимается подобной работой или может порекомендовать специалиста."
    )
    assert "видеомонтаж" in _strip_lead_greetings(editor).lower()
    assert _topic_from_lead(_lead(editor, "Alex")) == "видеомонтажёра"

    storage = (
        "Подскажите пожалуйста, есть в нячанге камеры хранения или что то типа того, "
        "где можно вещи на неделю оставить?"
    )
    topic_storage = _topic_from_lead(_lead(storage, "Elena")).lower()
    assert "камер" in topic_storage and "нячанг" in topic_storage, topic_storage

    stay = (
        "Ребят, всем привет! Подскажите, пожалуйста, где лучше остановиться "
        "на 2-3 ночи в районе Ката Ной или Раваи?"
    )
    topic_stay = _topic_from_lead(_lead(stay, "Дарья")).lower()
    assert "жиль" in topic_stay and "ноч" in topic_stay, topic_stay

    manicure = "Доброе утро) подскажите мастера маникюра пожалуйста."
    assert "маникюр" in _topic_from_lead(_lead(manicure, "Оля")).lower()

    bike = _lead("need xmax tech for monthly rent", "Михайлов")
    assert _topic_from_lead(bike) == "аренду байка"

    room = _lead("Всем привет! Ищу комнату на вилле с 23 декабря, район Чангу", "Yana")
    topic_room = _topic_from_lead(room).lower()
    assert "комнат" in topic_room and "чанг" in topic_room, topic_room

    cfg = json.loads((ROOT / "config" / "leadhunter_outreach.json").read_text())
    for variant in (
        "search_still_open",
        "search_asked_short",
        "search_looking_short",
        "search_one_q",
    ):
        _, body = render_dm(cfg, _lead(vera), variant, speaker_gender="male")
        low = body.lower()
        assert "ваш запрос" not in low, body
        assert "что важнее всего" not in low, body
        assert "визаран" in low and "фукуок" in low, body
        assert "вера" in low, body

    _, one_q = render_dm(cfg, _lead(vera), "search_one_q", speaker_gender="male")
    assert "на какие даты" in one_q.lower(), one_q

    print("ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
