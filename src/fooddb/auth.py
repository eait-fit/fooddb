"""API keys, scopes and rate limits. REST routes, the MCP route and the admin login all check
callers here. A key is stored only as a PBKDF2-HMAC-SHA256 under FOODDB__BACKEND__SECRET_KEY: the token is
shown once, at creation, and a new secret retires every key."""

import hashlib
import hmac
import os
import secrets
from dataclasses import dataclass
from datetime import datetime

from fastapi import Depends, HTTPException, Request
from sqlalchemy import text

from fooddb.db import engine

IMPLIES = {
    "read": {"read"},
    "contribute": {"read", "contribute"},
    "review": {"read", "contribute", "review"},
    "admin": {"read", "contribute", "review", "admin"},
}


@dataclass(frozen=True)
class Caller:
    name: str
    scopes: frozenset[str]
    bucket: str | None  # rate-limit counter; None: not limited here
    limit: int
    key_id: int | None = None
    account_id: int | None = None  # set: a read costs one credit, unless the account is unlimited
    unlimited: bool = False
    day_limit: int | None = None  # requests per day the key may make; set: reads are free


ANONYMOUS_NAME = "anonymous"


class OutOfCredits(HTTPException):
    def __init__(self):
        super().__init__(402, "out of credits")


def _default_limit() -> int:
    return int(os.environ.get("FOODDB__BACKEND__RATE_LIMIT_PER_MINUTE", "60"))


def _secret() -> bytes | None:
    s = os.environ.get("FOODDB__BACKEND__SECRET_KEY")
    return s.encode() if s else None


def _hash(token: str, secret: bytes) -> str:
    # PBKDF2 keyed by the secret; deterministic, so a presented token is found by its hash. Tokens are
    # 256 random bits, so the iteration count only has to be cheap per request.
    return hashlib.pbkdf2_hmac("sha256", token.encode(), secret, 1000).hex()


def token_hash(token: str) -> str:
    secret = _secret()
    if secret is None:
        raise RuntimeError("set FOODDB__BACKEND__SECRET_KEY")
    return _hash(token, secret)


def _caller(row) -> Caller:
    scopes = frozenset().union(*(IMPLIES[s] for s in row["scopes"]))
    return Caller(row["name"], scopes, f"key:{row['id']}", row["rate_limit"] or _default_limit(), row["id"],
                  row["account_id"], bool(row["unlimited"]), row["day_limit"])


def create(name: str, scopes: list[str], rate_limit: int | None = None, account_id: int | None = None,
           day_limit: int | None = None, conn=None) -> str:
    """Mint a key and return its token once. `conn` shares a caller's transaction and connection."""
    if not scopes or not set(scopes) <= IMPLIES.keys():
        raise ValueError(f"scopes must be some of {', '.join(IMPLIES)}")
    secret = _secret()
    if secret is None:
        raise RuntimeError("set FOODDB__BACKEND__SECRET_KEY before creating API keys")
    token = "fdb_" + secrets.token_urlsafe(32)
    insert = text("insert into api_key (name, token_hash, scopes, rate_limit, account_id, day_limit) "
                  "values (:n, :h, :s, :r, :a, :d)")
    params = {"n": name, "h": _hash(token, secret), "s": sorted(set(scopes)), "r": rate_limit,
              "a": account_id, "d": day_limit}
    if conn is not None:
        conn.execute(insert, params)
    else:
        with engine().begin() as own:
            own.execute(insert, params)
    return token


def keys() -> list[dict]:
    with engine().connect() as conn:
        return [dict(r) for r in conn.execute(text(
            "select id, name, scopes, rate_limit, day_limit, created_at, last_used_at, revoked_at from api_key order by id"
        )).mappings()]


def revoke(name: str) -> bool:
    with engine().begin() as conn:
        return conn.execute(text("update api_key set revoked_at = now() where name = :n and revoked_at is null"),
                            {"n": name}).rowcount > 0


def lookup(token: str) -> Caller | None:
    """The active key for this token, marked as used now. None without a server secret."""
    secret = _secret()
    if secret is None:
        return None
    with engine().begin() as conn:
        row = conn.execute(text("""
            with k as (update api_key set last_used_at = now() where token_hash = :h and revoked_at is null
                       returning id, name, scopes, rate_limit, account_id, day_limit)
            select k.*, a.unlimited from k left join account a on a.id = k.account_id
        """), {"h": _hash(token, secret)}).mappings().first()
    return _caller(row) if row else None


def by_id(key_id: int) -> Caller | None:
    with engine().connect() as conn:
        row = conn.execute(text("""select k.id, k.name, k.scopes, k.rate_limit, k.account_id, k.day_limit, a.unlimited
                                   from api_key k left join account a on a.id = k.account_id
                                   where k.id = :id and k.revoked_at is null"""), {"id": key_id}).mappings().first()
    return _caller(row) if row else None


def authenticate(request: Request) -> Caller:
    """The caller of this request, also left in the request state for the request log."""
    request.state.caller = caller = _authenticate(request)
    return caller


def _authenticate(request: Request) -> Caller:
    """A presented key must be valid; without one, a matching RapidAPI proxy secret reads, else anonymous."""
    h = request.headers
    token = h.get("x-api-key") or (h.get("authorization", "").removeprefix("Bearer ").strip() or None)
    if token:
        if (caller := lookup(token)) is None:
            raise HTTPException(401, "invalid or revoked API key", {"WWW-Authenticate": "Bearer"})
        return caller
    proxy = os.environ.get("FOODDB__BACKEND__RAPIDAPI_PROXY_SECRET")
    sent = h.get("x-rapidapi-proxy-secret")
    if proxy and sent and hmac.compare_digest(sent.encode(), proxy.encode()):
        return Caller("rapidapi", frozenset({"read"}), None, 0)  # RapidAPI meters its own customers
    ip = request.client.host if request.client else "unknown"
    return Caller(ANONYMOUS_NAME, frozenset(), f"ip:{ip}", _default_limit())


def authorize(caller: Caller, scope: str) -> None:
    anonymous_read = (scope == "read" and caller.name == ANONYMOUS_NAME and
                      os.environ.get("FOODDB__BACKEND__REQUIRE_KEY_FOR_READS", "").lower() not in ("1", "true", "yes"))
    if scope not in caller.scopes and not anonymous_read:
        if caller.name == ANONYMOUS_NAME:
            raise HTTPException(401, f"an API key with the {scope} scope is required", {"WWW-Authenticate": "Bearer"})
        raise HTTPException(403, f"this API key lacks the {scope} scope")
    if caller.bucket is not None:
        _count(caller, charge=scope == "read")


def hit(bucket: str, unit: str = "minute") -> tuple[int, int, datetime]:
    """Count one hit in a fixed minute, hour or day window, shared by every API replica: (hits, seconds left, window)."""
    with engine().begin() as conn:
        return _hit(conn, bucket, unit)


def unhit(bucket: str, window: datetime) -> None:
    """Take back one hit of the window `hit` answered: what it counted did not happen. A later window is not touched."""
    with engine().begin() as conn:
        conn.execute(text("update rate_limit set hits = hits - 1 where bucket = :b and hits > 0 and window_start = :w"),
                     {"b": bucket, "w": window})


def _hit(conn, bucket: str, unit: str = "minute") -> tuple[int, int, datetime]:
    assert unit in ("minute", "hour", "day")
    return conn.execute(text(f"""
        insert into rate_limit (bucket, window_start, hits) values (:b, date_trunc('{unit}', now(), 'UTC'), 1)
        on conflict (bucket) do update set
            hits = case when excluded.window_start <= rate_limit.window_start then rate_limit.hits + 1 else 1 end,
            window_start = greatest(rate_limit.window_start, excluded.window_start)
        returning hits, ceil(extract(epoch from window_start + interval '1 {unit}' - now()))::int, window_start
    """), {"b": bucket}).one()


# One statement: the credit leaves only if one is left, and the month's counter moves with it.
_CHARGE = text("""
    with paid as (update account set credits = credits - 1 where id = :a and credits > 0 returning id)
    insert into usage_month (account_id, month, requests)
    select id, date_trunc('month', now() at time zone 'utc')::date, 1 from paid
    on conflict (account_id, month) do update set requests = usage_month.requests + 1
    returning requests
""")
_USED = text("""
    insert into usage_month (account_id, month, requests)
    values (:a, date_trunc('month', now() at time zone 'utc')::date, 1)
    on conflict (account_id, month) do update set requests = usage_month.requests + 1
    returning requests
""")


def _count(caller: Caller, charge: bool = False) -> None:
    """The rate limits and, for a keyed read of an account, its credit, in one transaction. A day-limited key
    also counts a day window, and its reads are free — they count the month but draw no credit. A refused
    request (429 or 402) costs no credit."""
    paid, day_hits, day_retry = True, 0, 0
    with engine().begin() as conn:
        hits, retry_after, _ = _hit(conn, caller.bucket)
        if caller.day_limit is not None and hits <= caller.limit:
            # Account-scoped: a revoked day-limited key keeps its share of the account's day.
            bucket = f"day:account:{caller.account_id}" if caller.account_id is not None else f"day:{caller.bucket}"
            day_hits, day_retry, _ = _hit(conn, bucket, "day")
        within = hits <= caller.limit and (caller.day_limit is None or day_hits <= caller.day_limit)
        if charge and caller.account_id is not None and within:
            paid = conn.execute(_USED if caller.unlimited or caller.day_limit is not None else _CHARGE,
                                {"a": caller.account_id}).first() is not None
    if hits > caller.limit:
        raise HTTPException(429, f"rate limit: {caller.limit} requests per minute",
                            {"Retry-After": str(max(retry_after, 1))})
    if caller.day_limit is not None and day_hits > caller.day_limit:
        raise HTTPException(429, f"rate limit: {caller.day_limit} requests per day",
                            {"Retry-After": str(max(day_retry, 1))})
    if not paid:
        raise OutOfCredits()


def check(request: Request, scope: str) -> Caller:
    caller = authenticate(request)
    authorize(caller, scope)
    return caller


def counted(request: Request) -> Caller:
    """Open to anyone, with a key or without, but each request counts against the caller's rate limit."""
    caller = authenticate(request)
    if caller.bucket is not None:
        _count(caller)
    return caller


def require(scope: str):
    def dependency(request: Request) -> Caller:
        return check(request, scope)

    return Depends(dependency)
