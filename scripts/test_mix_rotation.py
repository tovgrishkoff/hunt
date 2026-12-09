#!/usr/bin/env python3
"""Smoke tests for writer mix-rotation: sent → join+stories → restore."""

from __future__ import annotations

import json
import sys
import tempfile
from datetime import timedelta
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import leadhunter_outreach as lo  # noqa: E402


def _cfg(tmp: Path) -> dict:
    bali = tmp / "bali_accounts_config.json"
    bali.write_text(
        json.dumps(
            {
                "join_accounts": [],
                "excluded_accounts": [],
                "allowed_accounts": ["promotion_jessica_oconnor"],
            }
        ),
        encoding="utf-8",
    )
    (tmp / "config").mkdir(exist_ok=True)
    (tmp / "config" / "bali_accounts_config.json").write_text(
        bali.read_text(encoding="utf-8"), encoding="utf-8"
    )
    return {
        "writers": ["promotion_jessica_oconnor", "promotion_tony_mack"],
        "recovery": {
            "auto_resume_hours": 6,
            "halt_hours_on_complaint": 6,
            "demote_to_join_on_complaint": True,
            "restart_account_manager_on_demote": False,
            "bali_accounts_config_path": str(bali),
        },
        "mix_rotation": {
            "enabled": True,
            "rest_hours_after_sent": 24,
            "jitter_hours_min": 0,
            "jitter_hours_max": 0,
            "allow_followup_while_resting": True,
            "put_in_join_accounts": True,
            "touch_excluded_accounts": False,
        },
        "limits": {"pause_hours_on_peer_flood": 48, "pause_hours_on_peer_flood_max": 168},
    }


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        cfg = _cfg(tmp)
        state: dict = {
            "paused_accounts": {},
            "demoted_to_join": {},
            "peer_flood_strikes": {"promotion_jessica_oconnor": 2},
            "consecutive_complaints": 1,
        }

        # After sent: park into mix rest, clear flood strikes.
        stop = lo._note_send_result(state, cfg, "sent", writer="promotion_jessica_oconnor")
        assert stop is False
        assert state["consecutive_complaints"] == 0
        assert "promotion_jessica_oconnor" not in (state.get("peer_flood_strikes") or {})
        assert lo._is_account_paused(state, "promotion_jessica_oconnor")
        assert lo._is_mix_resting(state, "promotion_jessica_oconnor")
        assert lo._blocks_followup(cfg, state, "promotion_jessica_oconnor") is False
        demoted = state["demoted_to_join"]["promotion_jessica_oconnor"]
        assert demoted["reason"] == "mix_rotation"
        assert demoted["pause_hours"] == 24.0

        bali = json.loads((tmp / "bali_accounts_config.json").read_text(encoding="utf-8"))
        assert "promotion_jessica_oconnor" in bali["join_accounts"]
        assert "promotion_jessica_oconnor" not in bali["allowed_accounts"]
        assert "promotion_jessica_oconnor" not in bali["excluded_accounts"]

        # New DMs blocked while mix-resting (plan_batch gate).
        assert lo._is_account_paused(state, "promotion_jessica_oconnor")

        # PeerFlood still blocks followup.
        lo._demote_writer_to_join(cfg, state, "promotion_tony_mack", "peer_flood")
        assert lo._blocks_followup(cfg, state, "promotion_tony_mack") is True

        # Expire mix rest and restore.
        past = (lo._now() - timedelta(hours=1)).isoformat()
        state["paused_accounts"]["promotion_jessica_oconnor"]["until"] = past
        state["demoted_to_join"]["promotion_jessica_oconnor"]["until"] = past
        # Keep tony paused so restore does not pull him yet.
        restored = lo._maybe_restore_expired_demotions(cfg, state)
        assert "promotion_jessica_oconnor" in restored
        assert "promotion_jessica_oconnor" not in (state.get("demoted_to_join") or {})
        assert not lo._is_account_paused(state, "promotion_jessica_oconnor")
        bali2 = json.loads((tmp / "bali_accounts_config.json").read_text(encoding="utf-8"))
        assert "promotion_jessica_oconnor" not in bali2["join_accounts"]

        # Disabled mix_rotation: sent does not park.
        cfg2 = json.loads(json.dumps(cfg))
        cfg2["mix_rotation"]["enabled"] = False
        state2: dict = {"paused_accounts": {}, "demoted_to_join": {}, "peer_flood_strikes": {}}
        lo._note_send_result(state2, cfg2, "sent", writer="promotion_jessica_oconnor")
        assert not lo._is_account_paused(state2, "promotion_jessica_oconnor")

    print("test_mix_rotation: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
