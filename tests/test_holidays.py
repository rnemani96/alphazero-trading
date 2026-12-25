from datetime import date, datetime

from src.data import holidays


def test_is_market_holiday_uses_loaded_calendar(monkeypatch):
    monkeypatch.setattr(
        holidays,
        "_get_annual_holidays",
        lambda: {"2026-12-25": "Christmas"},
    )

    assert holidays.is_market_holiday(date(2026, 12, 25))
    assert not holidays.is_market_holiday(date(2026, 12, 24))


def test_unavailable_calendar_is_cached_for_process_lifetime(monkeypatch, tmp_path):
    class FixedDatetime:
        @staticmethod
        def now():
            return datetime(2027, 1, 1)

    calls = []

    def fetch(year):
        calls.append(year)
        return {}

    monkeypatch.setattr(holidays, "_HOLIDAY_CACHE", {})
    monkeypatch.setattr(holidays, "datetime", FixedDatetime)
    monkeypatch.setattr(holidays, "CACHE_FILE", str(tmp_path / "cache" / "holidays.json"))
    monkeypatch.setattr(holidays, "fetch_nse_holidays", fetch)

    assert holidays._get_annual_holidays() == {}
    assert holidays._get_annual_holidays() == {}
    assert calls == [2027]
