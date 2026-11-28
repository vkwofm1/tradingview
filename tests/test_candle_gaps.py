import pytest

from app.collectors.candle_gaps import gap_ranges, halt_notices


def test_halt_requires_whole_minute_and_matching_market():
    notices = [
        ("upbit", "ETH/KRW", 0, 240000, "other"),
        ("upbit", "*", 1000, 180000, "official"),
    ]
    actual = list(gap_ranges("upbit", "BTC/KRW", 0, 250000, [[120000]], 60000, notices))
    assert [(s["start_ms"], s["end_ms"], s["reason"]) for s in actual] == [
        (0, 60000, "source_empty_cause_unknown"),
        (60000, 120000, "confirmed_trading_halt"),
        (180000, 240000, "unverified"),
    ]


def test_foreign_notice_domain_rejected(monkeypatch):
    monkeypatch.setenv("KRW_CONFIRMED_TRADING_HALTS", '''[{"exchange":"upbit","symbol":"*",
    "start":"2026-01-01T00:00:00Z","end":"2026-01-01T01:00:00Z",
    "source":"https://upbit.com.example.org/notice"}]''')
    with pytest.raises(ValueError):
        halt_notices()


@pytest.mark.parametrize("second_page", [[[0, 1, 1, 1, 1, 1]], [[120000, 1, 1, 1, 1, 1]] * 2, [[]], TimeoutError()])
def test_failed_second_page_retains_only_first_window(second_page):
    from app.collectors.exchange_1m import _fetch_1m_paginated

    class Exchange:
        def fetch_ohlcv(self, symbol, *, timeframe, since, limit):
            if since == 0:
                return [[0, 1, 1, 1, 1, 1]]
            if isinstance(second_page, Exception):
                raise second_page
            return second_page

    observation = {"read_until": 0}
    rows = _fetch_1m_paginated(Exchange(), "BTC/KRW", 0, limit=2, until_ms=240000,
                               windowed_since=True, observation=observation)
    assert rows == [[0, 1, 1, 1, 1, 1]]
    assert observation["read_until"] == 120000
    assert observation["error"]
