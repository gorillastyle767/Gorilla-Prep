"""Offline checks of weather.py's bucket math and betting rules. Run: python3 tests/test_weather.py"""
import math
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import weather as w  # noqa: E402

B = ["78-", "79-80", "81-82", "83-84", "85-86", "87+"]


def test_parse():
    assert w.parse_bucket("81-82") == (81, 82)
    assert w.parse_bucket("78 or below") == (-math.inf, 78)
    assert w.parse_bucket("87+") == (87, math.inf)


def test_probs_sum_and_center():
    p = w.bucket_probs(83.0, 1.6, None, B)
    assert abs(sum(p.values()) - 1) < 1e-9
    assert max(p, key=p.get) == "83-84"


def test_floor_kills_lower_buckets():
    # Dec 21 lesson: 71.6F already observed after midnight -> "71 or below" is dead.
    p = w.bucket_probs(74.8, 2.0, 71.6, ["71-", "72-73", "74-75", "76-77", "78+"])
    assert p["71-"] == 0.0


def test_kelly_caps():
    assert w.kelly_stake(0.5, 0.6) == 0.0
    assert w.kelly_stake(0.9, 0.1) == w.MAX_STAKE


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
