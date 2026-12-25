"""Free keys for self-hosted Calodex: a request in the portal, a decision in /admin, a key that is
day-limited and never charges, and a cap on snapshot exports. Database suite."""

import logging
import re

import pytest

from tests.test_db import build_on, clean, client, ingest_typo, key, pytestmark, rec  # noqa: F401
from tests.test_ops import admin, csrf
from tests.test_portal import account, csrf_of, dash, db, post, sign_in, web  # noqa: F401

PUBLIC = "https://api.test"


@pytest.fixture(autouse=True)
def configured(monkeypatch):
    monkeypatch.setenv("FOODDB__BACKEND__PUBLIC_URL", PUBLIC)
    monkeypatch.setenv("FOODDB__BACKEND__REQUIRE_KEY_FOR_READS", "true")
    monkeypatch.setenv("FOODDB__BACKEND__ADMIN_EMAIL", "admin@example.com")


@pytest.fixture
def outbox(monkeypatch):
    from fooddb import mail

    sent: list[tuple[str, str]] = []
    monkeypatch.setenv("FOODDB__BACKEND__MAIL", "log")
    monkeypatch.setattr(mail, "send", lambda to, subject, body, html=None: sent.append((to, body)))
    return sent


def request_key(c, email: str, outbox) -> None:
    sign_in(c, email, outbox)
    assert post(c, "/portal/request-key").status_code == 303


def requests() -> list[dict]:
    return db("select * from key_request order by id")


def new_key(c) -> str:
    return re.search(r"fdb_[\w-]+", dash(c).replace("&#45;", "-")).group()


def approve_pending(account_id: int) -> None:
    db("insert into key_request (account_id, status) values (:a, 'approved')", a=account_id)


def selfhost(email: str) -> int:
    from fooddb import accounts

    aid = accounts.ensure(email)
    db("update account set selfhost = true where id = :a", a=aid)
    return aid


def test_request_approve_claim_mints_a_day_limited_read_key(outbox):
    from fooddb import accounts, auth, ops

    c = web()
    page = dash(sign_in(c, "self@example.com", outbox))
    assert "self-hosted Calodex" in page and "Request a free key" in page
    assert post(c, "/portal/request-key").status_code == 303
    assert outbox[-1][0] == "admin@example.com" and "self@example.com" in outbox[-1][1]
    assert "hand" in dash(c)  # the pending state is on the dashboard
    assert post(c, "/portal/request-key").status_code == 303
    assert len(requests()) == 1 and len(outbox) == 2  # sign-in mail + one admin mail, no duplicates

    ops.decide_key_request(requests()[0]["id"], True, "kirill")
    assert account("self@example.com")["selfhost"]
    assert account("self@example.com")["credits"] == 0
    assert "claim" in dash(c).lower()
    assert post(c, "/portal/keys/claim").status_code == 303

    caller = auth.lookup(new_key(c))
    assert caller.scopes == frozenset({"read"})
    assert caller.day_limit == accounts.SELFHOST_REQUESTS_PER_DAY
    assert requests()[0]["delivered_key_id"] == caller.key_id
    # one spare free key is still under the limit; the next claim hits it
    assert post(c, "/portal/keys/claim").status_code == 303
    assert auth.lookup(new_key(c)).day_limit == accounts.SELFHOST_REQUESTS_PER_DAY
    assert post(c, "/portal/keys/claim").status_code == 409
    # an approved account cannot ask again
    assert post(c, "/portal/request-key").status_code == 303
    assert len(requests()) == 1 and len(outbox) == 2


def test_a_request_with_failed_admin_mail_still_reaches_the_admin_page(monkeypatch, caplog):
    from fooddb import mail

    sent: list[tuple[str, str]] = []

    def fail_admin(to, subject, body, html=None):
        if to == "admin@example.com":
            raise RuntimeError("smtp down")
        sent.append((to, body))

    monkeypatch.setenv("FOODDB__BACKEND__MAIL", "log")
    monkeypatch.setattr(mail, "send", fail_admin)
    c = web()
    sign_in(c, "nomail@example.com", sent)
    with caplog.at_level(logging.ERROR):
        assert post(c, "/portal/request-key").status_code == 303
    assert len(requests()) == 1
    assert "nomail@example.com" in admin().get("/admin/key-requests").text
    assert "nomail@example.com" not in caplog.text  # ids in the log, not mail addresses


def test_admin_approves_and_rejects_from_the_key_requests_page(outbox):
    c = web()
    request_key(c, "ask@example.com", outbox)
    a = admin()
    page = a.get("/admin/key-requests").text
    assert "ask@example.com" in page and "--fd-accent" in page
    request_id = requests()[0]["id"]
    r = a.post(f"/admin/key-requests/{request_id}/approve", data={"csrf": csrf(a)},
               follow_redirects=False)
    assert r.status_code == 303
    [row] = requests()
    assert row["status"] == "approved" and row["decided_by"] == "ops"
    assert account("ask@example.com")["selfhost"]
    assert db("select action from admin_action where action = 'key-request-approve'")
    assert outbox[-1][0] == "ask@example.com"  # the requester is told

    request_key(c, "no@example.com", outbox)
    rid = requests()[1]["id"]
    r = a.post(f"/admin/key-requests/{rid}/reject", data={"csrf": csrf(a)}, follow_redirects=False)
    assert r.status_code == 303
    assert requests()[1]["status"] == "rejected"
    assert db("select action from admin_action where action = 'key-request-reject'")
    # a decided request cannot be decided again
    r = a.post(f"/admin/key-requests/{rid}/approve", data={"csrf": csrf(a)}, follow_redirects=False)
    assert r.status_code == 303
    assert requests()[1]["status"] == "rejected"


def test_a_rejected_request_can_be_asked_again(outbox):
    from fooddb import ops

    c = web()
    sign_in(c, "again@example.com", outbox)
    post(c, "/portal/request-key")
    ops.decide_key_request(requests()[0]["id"], False, "ops")
    assert "declined" in dash(c)
    assert post(c, "/portal/request-key").status_code == 303
    assert [r["status"] for r in requests()] == ["rejected", "pending"]


def test_a_day_limited_key_gets_a_daily_429_and_never_pays():
    from fooddb import accounts

    aid = accounts.ensure("free@example.com")
    k = key("read", name="sh", day_limit=2, account_id=aid)
    ingest_typo()
    statuses = [client(k).get("/v1/foods", params={"q": "hummus"}).status_code for _ in range(3)]
    assert statuses == [200, 200, 429]
    r = client(k).get("/v1/foods", params={"q": "hummus"})
    assert r.status_code == 429 and "per day" in r.json()["detail"] and "Retry-After" in r.headers
    assert accounts.requests_this_month(aid) == 2  # counted, and never charged: 0 credits, no 402


def test_minute_refusals_do_not_spend_the_day():
    from fooddb import accounts

    aid = accounts.ensure("burst@example.com")
    k = key("read", name="burst", rate_limit=1, day_limit=5, account_id=aid)
    ingest_typo()
    [client(k).get("/v1/foods", params={"q": "hummus"}) for _ in range(5)]
    [row] = db("select hits from rate_limit where bucket = :b", b=f"day:account:{aid}")
    assert row["hits"] == 1  # only the request the minute limit let through counted


def test_free_keys_stop_at_two_and_share_the_accounts_day():
    from fooddb import accounts, auth

    aid = selfhost("two@example.com")
    approve_pending(aid)
    first = accounts.claim_key(aid)
    approve_pending(aid)
    second = accounts.claim_key(aid)
    assert accounts.claim_key(aid) is None  # the account holds two free keys already
    assert auth.lookup(first).day_limit == accounts.SELFHOST_REQUESTS_PER_DAY
    assert auth.lookup(second).day_limit == accounts.SELFHOST_REQUESTS_PER_DAY

    # revoking frees a slot: the card can mint a replacement with no new request. But the day
    # counter belongs to the account, so the replacement starts where the revoked one left off.
    accounts.revoke_key(aid, auth.lookup(first).key_id)
    fresh = accounts.claim_key(aid)
    assert fresh is not None and auth.lookup(fresh).day_limit == accounts.SELFHOST_REQUESTS_PER_DAY
    assert accounts.claim_key(aid) is None  # back at two
    db("insert into rate_limit (bucket, window_start, hits) values (:b, date_trunc('day', now(), 'UTC'), :h)",
       b=f"day:account:{aid}", h=accounts.SELFHOST_REQUESTS_PER_DAY)
    ingest_typo()
    r = client(fresh).get("/v1/foods", params={"q": "hummus"})
    assert r.status_code == 429 and "per day" in r.json()["detail"]


def test_a_revoked_free_key_can_be_replaced_from_the_card(outbox):
    from fooddb import accounts, auth, ops

    c = web()
    request_key(c, "lost@example.com", outbox)
    ops.decide_key_request(requests()[0]["id"], True, "ops")
    post(c, "/portal/keys/claim")
    kid = auth.lookup(new_key(c)).key_id
    post(c, f"/portal/keys/{kid}/revoke")
    assert "Get a free key" in dash(c)
    assert post(c, "/portal/keys/claim").status_code == 303
    assert auth.lookup(new_key(c)).day_limit == accounts.SELFHOST_REQUESTS_PER_DAY
    assert accounts.free_key_count(account("lost@example.com")["id"]) == 1


def test_parallel_key_creation_stops_at_the_cap():
    from concurrent.futures import ThreadPoolExecutor

    from fooddb import accounts

    aid = accounts.ensure("many@example.com")
    with ThreadPoolExecutor(12) as pool:
        tokens = [t for t in pool.map(lambda _: accounts.create_key(aid), range(15)) if t]
    assert len(tokens) == accounts.MAX_ACTIVE_KEYS
    assert accounts.create_key(aid) is None


def test_a_paying_accounts_keys_stay_paid_after_approval():
    from fooddb import accounts, auth

    aid = selfhost("mixed@example.com")
    token = accounts.create_key(aid)  # self-serve keys are untouched by the approval
    assert auth.lookup(token).day_limit is None
    ingest_typo()
    assert client(token).get("/v1/foods", params={"q": "hummus"}).status_code == 402  # still a paid key


def test_the_admin_can_switch_selfhost_off(outbox):
    c = web()
    request_key(c, "pause@example.com", outbox)
    a = admin()
    rid = requests()[0]["id"]
    a.post(f"/admin/key-requests/{rid}/approve", data={"csrf": csrf(a)}, follow_redirects=False)
    aid = account("pause@example.com")["id"]
    r = a.post(f"/admin/users/{aid}/selfhost", data={"csrf": csrf(a), "on": "0"}, follow_redirects=False)
    assert r.status_code == 303
    assert account("pause@example.com")["selfhost"] is False
    assert db("select action from admin_action where action = 'set-selfhost'")
    # a paused account cannot claim the approved key, and it can ask anew
    assert post(c, "/portal/keys/claim").status_code == 409
    assert post(c, "/portal/request-key").status_code == 303
    assert requests()[-1]["status"] == "pending"


def test_new_requests_mail_the_admin_at_most_five_a_day(outbox):
    c = web()
    for i in range(6):
        request_key(c, f"m{i}@example.com", outbox)
    assert len(requests()) == 6
    assert len([m for m in outbox if m[0] == "admin@example.com"]) == 5


def test_existing_accounts_and_their_keys_change_in_nothing():
    from fooddb import accounts, auth

    aid = accounts.ensure("pay@example.com")
    token = accounts.create_key(aid)
    caller = auth.lookup(token)
    assert caller.day_limit is None
    ingest_typo()
    r = client(token).get("/v1/foods", params={"q": "hummus"})
    assert r.status_code == 402  # still pays: out of credits, not a free key
    accounts.grant("pay@example.com", 5)
    assert client(token).get("/v1/foods", params={"q": "hummus"}).status_code == 200
    assert account("pay@example.com")["selfhost"] is False


def test_snapshot_export_is_capped_per_day_and_shared_across_an_accounts_keys(monkeypatch):
    from fooddb import accounts, auth, ingest

    aid = selfhost("exp@example.com")
    ingest.run("t", "r1", [rec()])
    build_on(monkeypatch, "2026-10-01")
    free = key("read", name="free", day_limit=100, account_id=aid)
    paid = key("read", name="paid")
    assert [client(free).get("/v1/snapshots/2026-10-01/export").status_code
            for _ in range(accounts.SELFHOST_EXPORTS_PER_DAY + 1)] == [200] * 5 + [429]
    # a replacement key spends the same account counter
    accounts.revoke_key(aid, auth.lookup(free).key_id)
    free2 = key("read", name="free2", day_limit=100, account_id=aid)
    assert client(free2).get("/v1/snapshots/2026-10-01/export").status_code == 429
    # a 304 does not spend an export
    etag = client(paid).get("/v1/snapshots/2026-10-01/export").headers["etag"]
    r = client(free2).get("/v1/snapshots/2026-10-01/export", headers={"If-None-Match": etag})
    assert r.status_code == 304
    # a key without a day limit has no export cap
    assert all(client(paid).get("/v1/snapshots/2026-10-01/export").status_code == 200 for _ in range(6))
