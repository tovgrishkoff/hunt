#!/usr/bin/env python3
"""After the first reply, qualify the person before recommending the service."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from leadhunter_dialog_ai import (  # noqa: E402
    dialog_next_action,
    resolve_offer,
    scripted_dialog_reply,
    text_contains_offer_link,
)


CFG = {
    "bot_url": "https://t.me/Lead_Hunbot",
    "bot_username": "Lead_Hunbot",
    "dialog": {"jayshambo_for_tourism_search": False},
}


def _history(*user_lines: str) -> list:
    rows = [{"role": "assistant", "content": "Привет, Вера! В чате спрашивали про визаран. Ещё нужно?"}]
    for line in user_lines:
        rows.append({"role": "user", "content": line})
    return rows


def main() -> int:
    lead = {
        "message_type": "ПОИСК",
        "message_text": "Подскажите, получится ли визаран Фукуок - Бангкок - Фукуок.",
        "sender_name": "Вера",
    }
    offer = resolve_offer(CFG, lead)

    first = _history("Да, ещё актуально, на январь")
    assert dialog_next_action(lead=lead, history=first, offer=offer, offer_link_sent=False) == "qualify"
    qualify = scripted_dialog_reply(
        CFG, lead=lead, history=first, offer=offer, action="qualify", speaker_gender="male"
    )
    assert "регулярно" in qualify or "разовый" in qualify, qualify
    assert not text_contains_offer_link(qualify, offer, CFG), qualify

    closed = _history("Уже нашла сама, спасибо")
    assert dialog_next_action(lead=lead, history=closed, offer=offer, offer_link_sent=False) == "close"
    close_text = scripted_dialog_reply(
        CFG, lead=lead, history=closed, offer=offer, action="close", speaker_gender="female"
    )
    assert "Lead Hunter" not in close_text
    assert "Поняла" in close_text

    second = _history("Да, ещё актуально", "Да, такие заявки смотрю регулярно")
    assert dialog_next_action(lead=lead, history=second, offer=offer, offer_link_sent=False) == "recommend"
    pitch = scripted_dialog_reply(
        CFG, lead=lead, history=second, offer=offer, action="recommend", speaker_gender="male"
    )
    assert text_contains_offer_link(pitch, offer, CFG), pitch

    provider = _history("Я сдаю байки, клиентов из чатов ищу регулярно")
    assert (
        dialog_next_action(lead=lead, history=provider, offer=offer, offer_link_sent=False)
        == "recommend"
    )

    one_off = _history("Да, ещё нужно", "Это разовый вопрос, для себя")
    assert dialog_next_action(lead=lead, history=one_off, offer=offer, offer_link_sent=False) == "close"

    print("ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
