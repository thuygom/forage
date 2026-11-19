"""Reserve shared credits before every Firecrawl request; unavailable storage denies spend."""
from __future__ import annotations

from datetime import datetime, timezone
import os
import uuid

import httpx

from . import postgres_cache
from .credentials import secret_for_env
from .search import SearchAgentError

API = "https://api.firecrawl.dev/v2"


class BudgetUnavailable(SearchAgentError):
    pass


def connect():
    import psycopg
    dsn = postgres_cache.database_url()
    if not dsn:
        raise BudgetUnavailable("Firecrawl shared budget database is not configured")
    return psycopg.connect(dsn, connect_timeout=3, options="-c statement_timeout=5000", autocommit=True)


def ceiling():
    value = int(os.getenv("WEB_SEARCH_FIRECRAWL_MONTHLY_CREDITS", "5000"))
    if not 0 <= value <= 5000:
        raise BudgetUnavailable("Firecrawl credit ceiling must be between 0 and 5000")
    return value


def account_usage():
    key = secret_for_env("FIRECRAWL_API_KEY")
    if not key:
        raise BudgetUnavailable("Firecrawl credentials are unavailable")
    try:
        with httpx.Client(timeout=5, trust_env=False, follow_redirects=False) as client:
            response = client.get(API + "/team/credit-usage", headers={"Authorization": "Bearer " + key})
            response.raise_for_status()
            body = response.json()
        data = body["data"]
        start, end = (datetime.fromisoformat(data[k].replace("Z", "+00:00"))
                      for k in ("billingPeriodStart", "billingPeriodEnd"))
        remaining, plan = data["remainingCredits"], data["planCredits"]
        if (body.get("success") is not True or start.tzinfo is None or end.tzinfo is None
                or not start <= datetime.now(timezone.utc) < end
                or any(type(n) is not int or n < 0 for n in (remaining, plan))):
            raise ValueError("Invalid credit usage")
        return {"start": start, "end": end, "remaining": remaining, "used": max(0, plan - remaining)}
    except Exception:
        raise BudgetUnavailable("Firecrawl credit usage could not be verified") from None


def _initialize(conn, usage):
    conn.execute("""INSERT INTO websearchagent.firecrawl_budget(period_start,period_end,committed)
        VALUES (%s,%s,%s) ON CONFLICT DO NOTHING""", (usage["start"], usage["end"], usage["used"]))


def status():
    usage = account_usage()
    with connect() as conn:
        _initialize(conn, usage)
        committed, decisions = conn.execute("""SELECT committed,decisions FROM websearchagent.firecrawl_budget
            WHERE period_start=%s""", (usage["start"],)).fetchone()
    return {"limit": ceiling(), "committed": committed,
            "remaining": max(0, min(ceiling() - committed, usage["remaining"])),
            "period_start": usage["start"].isoformat(), "period_end": usage["end"].isoformat(),
            "decisions": decisions}


def reserve_credits(amount, operation):
    if type(amount) is not int or not 1 <= amount <= 5000:
        raise ValueError("Invalid Firecrawl reservation")
    usage, token = account_usage(), str(uuid.uuid4())
    if usage["remaining"] < amount:
        raise BudgetUnavailable("Firecrawl account has insufficient credits")
    with connect() as conn, conn.transaction():
        _initialize(conn, usage)
        row = conn.execute("""UPDATE websearchagent.firecrawl_budget
            SET committed=committed+%s,updated_at=now()
            WHERE period_start=%s AND committed+%s<=%s RETURNING committed""",
            (amount, usage["start"], amount, ceiling())).fetchone()
        if not row:
            raise BudgetUnavailable("Firecrawl monthly budget exhausted")
        conn.execute("""INSERT INTO websearchagent.firecrawl_reservations
            (reservation_id,period_start,operation,amount) VALUES (%s,%s,%s,%s)""",
            (token, usage["start"], operation, amount))
    return token


def settle(token, charged):
    """Release only a provider-confirmed unused balance. Unknown outcomes stay reserved."""
    if type(charged) is not int or charged < 0:
        raise ValueError("Invalid confirmed Firecrawl charge")
    with connect() as conn, conn.transaction():
        row = conn.execute("""SELECT period_start,amount,charged FROM websearchagent.firecrawl_reservations
            WHERE reservation_id=%s FOR UPDATE""", (token,)).fetchone()
        if not row or charged > row[1]:
            raise BudgetUnavailable("Firecrawl charge exceeds its reservation")
        if row[2] is not None:
            if row[2] != charged:
                raise ValueError("Reservation already settled with a different charge")
            return
        conn.execute("UPDATE websearchagent.firecrawl_reservations SET charged=%s WHERE reservation_id=%s",
                     (charged, token))
        conn.execute("""UPDATE websearchagent.firecrawl_budget SET committed=committed-%s,updated_at=now()
            WHERE period_start=%s""", (row[1] - charged, row[0]))


def reserve_decision(period):
    # One counter shared by workers; 500 judgments per billing period, independent of crawl credits.
    with connect() as conn:
        return bool(conn.execute("""UPDATE websearchagent.firecrawl_budget SET decisions=decisions+1
            WHERE period_start=%s AND decisions<500 RETURNING decisions""", (period,)).fetchone())


def local_status():
    """Observability only: no provider/model calls and no budget initialization."""
    try:
        with connect() as conn:
            row = conn.execute("""SELECT committed,decisions,period_start,period_end
                FROM websearchagent.firecrawl_budget WHERE period_start<=now() AND period_end>now()
                ORDER BY period_start DESC LIMIT 1""").fetchone()
        from .tool_runtime import recent_execution
        return {"status": "ok" if row else "not_initialized", "limit": ceiling(),
                "committed": row[0] if row else 0, "decisions": row[1] if row else 0,
                "remaining": max(0, ceiling() - row[0]) if row else None,
                "model": "gpt-6-luna", "harness": "bounded_typed_tools", "last_execution": recent_execution()}
    except Exception as exc:
        return {"status": "unavailable", "reason": type(exc).__name__, "limit": 5000}
