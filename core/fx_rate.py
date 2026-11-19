"""Korea Eximbank exchange rates used as CRM reference values."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import os
import re

import httpx

from .utils import read_secret_file


KOREAEXIM_API_URL = "https://oapi.koreaexim.go.kr/site/program/financial/exchangeJSON"
KOREAEXIM_API_KEY_FILE = "/app/key/fx.key"
KOREAEXIM_SOURCE_NAME = "한국수출입은행"
KOREAEXIM_SOURCE_URL = "https://www.data.go.kr/data/3068846/openapi.do"
RATE_QUANTUM = Decimal("0.000001")
CURRENCY_UNIT_PATTERN = re.compile(r"^([A-Z]{3})(?:\((\d+)\))?$")
KST = timezone(timedelta(hours=9), "KST")


class ExchangeRateError(RuntimeError):
    def __init__(self, message: str, *, status_code: int = 502, retryable: bool = True) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retryable = retryable


def complete_exchange_rate(payload: Mapping[str, object]) -> dict[str, object]:
    base_currency, quote_currency, as_of_date = _validated_request(payload)
    api_key_path = os.getenv("KOREAEXIM_API_KEY_FILE", KOREAEXIM_API_KEY_FILE).strip()
    try:
        api_key = read_secret_file(api_key_path)
    except OSError:
        api_key = None
    if not api_key:
        raise ExchangeRateError(
            "Korea Eximbank API key is not configured",
            status_code=503,
            retryable=False,
        )

    rows = _fetch_daily_rows(api_key, as_of_date)
    row = _find_currency_row(rows, base_currency)
    if row is None:
        raise ExchangeRateError(
            "exchange rate is unavailable for the requested date or currency",
            status_code=404,
            retryable=False,
        )

    rate = _normalized_rate(row)
    observed_at = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    return {
        "schema_version": "exchange_rate/v1",
        "purpose": "exchange-rate",
        "base_currency": base_currency,
        "quote_currency": quote_currency,
        "rate_date": as_of_date.isoformat(),
        "rate": format(rate, "f"),
        "observed_at": observed_at,
        "source_name": KOREAEXIM_SOURCE_NAME,
        "source_url": KOREAEXIM_SOURCE_URL,
    }


def _validated_request(payload: Mapping[str, object]) -> tuple[str, str, date]:
    base_currency = str(payload.get("base_currency") or "").strip().upper()
    quote_currency = str(payload.get("quote_currency") or "").strip().upper()
    if not re.fullmatch(r"[A-Z]{3}", base_currency) or base_currency == "KRW":
        raise ValueError("base_currency must be a supported three-letter currency code")
    if quote_currency != "KRW":
        raise ValueError("quote_currency must be KRW")

    raw_date = payload.get("as_of_date")
    if not isinstance(raw_date, str):
        raise ValueError("as_of_date must use YYYY-MM-DD format")
    try:
        as_of_date = date.fromisoformat(raw_date)
    except ValueError:
        raise ValueError("as_of_date must use YYYY-MM-DD format") from None
    if as_of_date.isoformat() != raw_date:
        raise ValueError("as_of_date must use YYYY-MM-DD format")
    if as_of_date > datetime.now(KST).date():
        raise ValueError("as_of_date cannot be in the future")
    return base_currency, quote_currency, as_of_date


def _fetch_daily_rows(api_key: str, search_date: date) -> list[Mapping[str, object]]:
    params = {
        "authkey": api_key,
        "searchdate": search_date.strftime("%Y%m%d"),
        "data": "AP01",
    }
    try:
        with httpx.Client(timeout=httpx.Timeout(8.0, connect=3.0), trust_env=False, follow_redirects=False) as client:
            response = client.get(
                KOREAEXIM_API_URL,
                params=params,
                headers={"Accept": "application/json"},
            )
    except httpx.HTTPError:
        raise ExchangeRateError("Korea Eximbank exchange rate request failed") from None
    if response.status_code != 200 or len(response.content) > 1_000_000:
        raise ExchangeRateError("Korea Eximbank exchange rate request failed")
    try:
        body = response.json()
    except ValueError:
        raise ExchangeRateError("Korea Eximbank returned an invalid exchange rate response") from None

    if isinstance(body, list):
        rows = body
    elif isinstance(body, dict):
        result_code = body.get("result")
        if result_code not in (None, 1, "1"):
            _raise_provider_result_error(result_code)
        rows = body.get("data")
        if rows is None and body.get("cur_unit"):
            rows = [body]
    else:
        rows = None
    if not isinstance(rows, list):
        raise ExchangeRateError("Korea Eximbank returned an invalid exchange rate response")

    normalized: list[Mapping[str, object]] = []
    for item in rows:
        if not isinstance(item, Mapping):
            continue
        result_code = item.get("result")
        if result_code not in (None, 1, "1"):
            _raise_provider_result_error(result_code)
        normalized.append(item)
    return normalized


def _raise_provider_result_error(result_code: object) -> None:
    code = str(result_code).strip()
    if code == "3":
        raise ExchangeRateError(
            "Korea Eximbank API key may be expired or revoked",
            status_code=503,
            retryable=False,
        )
    if code == "4":
        raise ExchangeRateError(
            "Korea Eximbank daily request quota is exhausted",
            status_code=429,
            retryable=False,
        )
    raise ExchangeRateError("Korea Eximbank rejected the exchange rate request")


def _find_currency_row(rows: list[Mapping[str, object]], base_currency: str) -> Mapping[str, object] | None:
    for row in rows:
        unit = str(row.get("cur_unit") or "").strip().upper()
        match = CURRENCY_UNIT_PATTERN.fullmatch(unit)
        if match and match.group(1) == base_currency:
            return row
    return None


def _normalized_rate(row: Mapping[str, object]) -> Decimal:
    unit = str(row.get("cur_unit") or "").strip().upper()
    match = CURRENCY_UNIT_PATTERN.fullmatch(unit)
    raw_rate = str(row.get("deal_bas_r") or "").strip().replace(",", "")
    if not match or not raw_rate:
        raise ExchangeRateError("Korea Eximbank returned invalid exchange rate data")
    try:
        unit_count = Decimal(match.group(2) or "1")
        rate = Decimal(raw_rate) / unit_count
        if rate <= 0:
            raise InvalidOperation
        return rate.quantize(RATE_QUANTUM)
    except (InvalidOperation, ZeroDivisionError):
        raise ExchangeRateError("Korea Eximbank returned invalid exchange rate data") from None
