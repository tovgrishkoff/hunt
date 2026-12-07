#!/usr/bin/env python3
"""Smoke tests for per-account speaker gender in DM outreach."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from leadhunter_dialog_ai import (  # noqa: E402
    build_system_prompt,
    gender_copy_tokens,
    resolve_speaker_gender,
)
from leadhunter_outreach import render_dm  # noqa: E402


def main() -> int:
    cfg = {
        "bot_url": "https://t.me/Lead_Hunbot",
        "bot_username": "Lead_Hunbot",
        "dialog": {
            "default_speaker_gender": "male",
            "speaker_gender_by_account": {
                "promotion_jessica_oconnor": "female",
            },
        },
        "copy": {
            "first_touch_search": [
                {
                    "id": "search_still_open",
                    "text": "Привет{name_part}! {saw} в чате, что ищете {topic}. Ещё актуально?",
                }
            ]
        },
    }
    lead = {
        "message_type": "ПОИСК",
        "message_text": "Ищу квартиру на Пхукете на месяц",
        "niches": ["жилье"],
        "sender_name": "Марат",
    }

    assert resolve_speaker_gender(cfg, session_name="promotion_jessica_oconnor") == "female"
    assert resolve_speaker_gender(cfg, session_name="promotion_tony_mack") == "male"
    assert (
        resolve_speaker_gender(
            cfg,
            account={"session_name": "x", "nickname": "Angelina", "gender": "female"},
        )
        == "female"
    )
    assert gender_copy_tokens("female")["saw"] == "Увидела"
    assert gender_copy_tokens("male")["saw"] == "Увидел"

    _, female_dm = render_dm(cfg, lead, speaker_gender="female")
    _, male_dm = render_dm(cfg, lead, speaker_gender="male")
    assert "Увидела" in female_dm, female_dm
    assert male_dm.startswith("Привет") and "Увидел в чате" in male_dm, male_dm
    assert "Увидела" not in male_dm
    assert "Увидел в чате" not in female_dm

    prompt_f = build_system_prompt(
        cfg,
        {"track": "leadhunter", "label": "Lead Hunter", "url": "https://t.me/Lead_Hunbot"},
        speaker_gender="female",
    )
    assert "по-женски" in prompt_f or "ОТ ЖЕНСКОГО" in prompt_f
    assert "сама" in prompt_f
    assert "увидела" in prompt_f
    assert "Мужской род запрещён" in prompt_f

    prompt_m = build_system_prompt(
        cfg,
        {"track": "leadhunter", "label": "Lead Hunter", "url": "https://t.me/Lead_Hunbot"},
        speaker_gender="male",
    )
    assert "по-мужски" in prompt_m
    assert "сам" in prompt_m

    print("ok: speaker gender male/female prompts and first-touch copy")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
