import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.trust import effective_trust  # noqa: E402


def test_owner_and_permission_defaults():
    assert effective_trust({"known": True, "is_owner": True, "loaded": True})["score"] == 1.0
    assert effective_trust({"known": True, "permission": "admin", "loaded": True})["score"] == 1.0
    assert round(effective_trust({"known": True, "permission": "trusted", "loaded": True})["score"], 3) == 0.8
    assert round(effective_trust({"known": True, "permission": "none", "loaded": True})["score"], 3) == 0.3


def test_adjustment_is_clamped_and_activity_bonus_is_bounded():
    assert round(effective_trust({"known": True, "loaded": True, "adjustment_sum": 9, "activity_count_sum": 999})["score"], 3) == 0.82
    assert effective_trust({"known": True, "loaded": True, "adjustment_sum": -9, "activity_count_sum": 0})["score"] < 0.25
    assert round(effective_trust({"known": True, "loaded": True, "adjustment_sum": 0, "activity_count_sum": 999})["score"], 3) == 0.52


def test_barrier_abstains_to_default():
    row = effective_trust({"known": False, "barrier_pending": True, "loaded": True})
    assert row["score"] == 0.5
    assert row["source"] == "default"


if __name__ == "__main__":
    test_owner_and_permission_defaults()
    test_adjustment_is_clamped_and_activity_bonus_is_bounded()
    test_barrier_abstains_to_default()
    print("trust policy tests passed")
