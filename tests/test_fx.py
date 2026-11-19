from datetime import date
from zoneinfo import ZoneInfoNotFoundError

from core import fx_rate


def test_exchange_rate_date_validation_does_not_require_iana_timezone(monkeypatch):
    def unavailable_timezone(key):
        raise ZoneInfoNotFoundError(key)

    monkeypatch.setattr(fx_rate, "ZoneInfo", unavailable_timezone, raising=False)

    assert fx_rate._validated_request(
        {
            "base_currency": "USD",
            "quote_currency": "KRW",
            "as_of_date": "2026-11-16",
        }
    ) == ("USD", "KRW", date(2026, 11, 16))
