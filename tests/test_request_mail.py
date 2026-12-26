"""The notice of a new key request: who asks, and links that open it in the admin but decide nothing. Database suite."""

import html
import re

import pytest

from tests.test_db import clean, client, key, pytestmark  # noqa: F401
from tests.test_ops import admin, csrf
from tests.test_portal import db, post, sign_in, web
from tests.test_selfhost import configured, requests  # noqa: F401

PUBLIC = "https://api.test"
PAGE = "/admin/key-requests"


@pytest.fixture
def mails(monkeypatch):
    from fooddb import mail

    sent = []
    monkeypatch.setenv("FOODDB__BACKEND__MAIL", "log")
    monkeypatch.setattr(mail, "send", lambda to, subject, body, html=None: sent.append((to, body, subject, html)))
    return sent


def ask(email: str, mails) -> tuple[str, str, str]:
    """Sign in and press the button: subject, text and HTML of the notice."""
    c = web()
    sign_in(c, email, mails)
    assert post(c, "/portal/request-key").status_code == 303
    to, body, subject, page = mails[-1]
    assert to == "admin@example.com"
    return subject, body, page


def words(page: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", page)))


def test_a_first_request_says_who_asks_and_links_to_it(mails):
    subject, body, page = ask("first@example.com", mails)
    [row] = requests()
    link = f"{PUBLIC}{PAGE}?request={row['id']}"
    assert subject == "fooddb: self-host key request"
    for part in (body, words(page)):
        assert "first@example.com" in part and "none, this is the first" in part
        assert row["created_at"].strftime("%d %b %Y") in part and "Account made" in part
        assert "Nothing is decided until you confirm it there" in part
    assert re.findall(r"https?://\S+", body) == [f"{link}&choice=approve", f"{link}&choice=decline", link]
    assert [html.unescape(h) for h in re.findall(r'href="([^"]+)"', page)] == [f"{link}&choice=approve", f"{link}&choice=decline", link]


def test_a_repeat_says_what_was_decided_and_which_keys_there_are(mails):
    from fooddb import accounts, auth, ops

    ask("again@example.com", mails)
    first = requests()[0]["id"]
    accounts.create_key(accounts.ensure("again@example.com"))
    assert ("Active keys", "1, none of them free") in accounts.request_facts(first)["facts"]
    ops.decide_key_request(requests()[0]["id"], False, "ops")
    account_id = accounts.ensure("again@example.com")
    auth.create("free-1", ["read"], account_id=account_id, day_limit=10)
    accounts.revoke_key(account_id, auth.lookup(auth.create("old", ["read"], account_id=account_id)).key_id)
    _, body, page = ask("again@example.com", mails)
    day = requests()[0]["decided_at"].strftime("%d %b %Y")
    for part in (body, words(page)):
        assert f"1, the last one declined on {day}" in part and "2, 1 of them free" in part


def test_an_address_is_shown_as_text_and_short(mails):
    evil = '<b>"x"</b>https://evil.test/\u202e' + "a" * 200 + "@example.com"
    _, body, page = ask(evil, mails)
    card = admin().get(f"{PAGE}?request={requests()[0]['id']}").text
    for shown in (page, card):
        assert "<b>" not in shown and '"x"' not in shown
    assert "&lt;b&gt;" in card and "&lt;b&gt;" not in page
    for part in (body, words(page)):
        assert "https://evil" not in part and "\u202e" not in part and "a" * 101 not in part and "\u2026" in part


@pytest.mark.parametrize("typed, shown", [
    ("www.evil.example/login@x.test", "www_evil.example_login@x.test"),
    ("WWW.evil.example@x.test", "WWW_evil.example@x.test"),
    ("https://evil.example/?a=1#b@x.test", "https___evil.example__a_1_b@x.test"),
    ("evil.example!a@x.test", "evil.example_a@x.test"),
    ("www\uff0eevil.example'a@x.test", "www_evil_example_a@x.test"),
    ("evil.example+" + "a" * 100 + "@x.test", "evil_example+" + "a" * 86 + "\u2026"),
    ("j\u00fcrgen_b@x.test", "j\u00fcrgen_b@x.test"),
    ("\u00e9.evil.example@x.test", "\u00e9_evil_example@x.test"),
    ("anna.b+food@mail.example.com", "anna.b+food@mail.example.com"),
])
def test_an_address_holds_nothing_a_mail_client_would_link(typed, shown):
    from fooddb import portal

    assert portal._shown(typed) == shown


def test_without_a_public_url_the_mail_names_the_path(monkeypatch, mails):
    from fooddb import accounts, portal

    request_id = accounts.request_key(accounts.ensure("nourl@example.com"))
    monkeypatch.delenv("FOODDB__BACKEND__PUBLIC_URL")
    body, page = portal._request_mail(request_id)
    assert page is None and "://" not in body and "nourl@example.com" in body and f"Decide at {PAGE}." in body


@pytest.mark.parametrize("choice, first", [("approve", "Confirm: approve"), ("decline", "Confirm: decline"), ("", "Approve"), ("evil", "Approve")])
def test_a_link_opens_the_request_with_the_choice_and_decides_nothing(mails, choice, first):
    ask("open@example.com", mails)
    [row] = requests()
    a = admin()
    page = a.get(f"{PAGE}?request={row['id']}&choice={choice}").text
    card = page[page.index('id="opened"'):page.index('id="key-requests"')]
    assert "open@example.com asks" in card and "none, this is the first" in card
    assert re.findall(r'<button[^>]*>([^<]+)<', card)[0] == first
    assert requests()[0]["status"] == "pending"
    # The first button does what it says.
    url = re.search(r'action="([^"]+)"', card).group(1)
    assert a.post(url, data={"csrf": csrf(a)}, follow_redirects=False).status_code == 303
    assert requests()[0]["status"] == ("rejected" if choice == "decline" else "approved")
    # And the same link says so afterwards, with no button.
    page = a.get(f"{PAGE}?request={row['id']}&choice={choice}").text
    card = page[page.index('id="opened"'):page.index('id="key-requests"')]
    assert "Already" in card and "Nothing to decide" in card and "<button" not in card


def test_an_unknown_request_says_so_and_nonsense_opens_nothing():
    a = admin()
    assert "There is no key request 999." in a.get(f"{PAGE}?request=999&choice=approve").text
    for bad in ("", "x", "-1", "1e3", "9" * 40, "\u0661"):
        r = a.get(PAGE, params={"request": bad})
        assert r.status_code == 200 and 'id="opened"' not in r.text


def test_sign_in_goes_on_to_the_request_and_nowhere_else(mails):
    ask("signin@example.com", mails)
    asked = f"?request={requests()[0]['id']}&choice=decline"
    c = client()
    r = c.get(PAGE + asked, follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"].endswith("/admin/login" + asked)
    form = c.get("/admin/login" + asked).text
    action = html.unescape(re.search(r'action="([^"]+)"', form).group(1))
    assert action.endswith("/admin/login" + asked)
    wrong = c.post(action, data={"username": "", "password": "fdb_wrong"}, follow_redirects=False)
    assert wrong.status_code == 400 and html.escape(asked) in wrong.text  # a typo does not lose the request
    secret = key("admin", name="ops")
    r = c.post(action, data={"username": "", "password": secret}, follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"].endswith(PAGE + asked)
    assert "Confirm: decline" in c.get(r.headers["location"]).text
    assert requests()[0]["status"] == "pending"
    # An address to go to is never read from the link: some admin actions are GET links.
    for bad in ("?next=https://evil.test", "?next=/admin/observation/action/accept?pks=1", "?request=//evil.test", "?request=1%26next%3Dx"):
        r = client().post("/admin/login" + bad, data={"username": "", "password": secret}, follow_redirects=False)
        assert r.status_code == 302 and r.headers["location"].endswith("/admin/"), bad


def test_a_link_from_a_webmail_goes_through_a_page_of_ours(mails):
    """The strict session cookie does not come with a click on another site: our own page repeats the
    request, and that one carries it. Only for this page, once, and only for a GET."""
    cross = {"Sec-Fetch-Site": "cross-site"}
    r = client().get(f"{PAGE}?request=7&choice=approve", headers=cross, follow_redirects=False)
    assert r.status_code == 200 and 'content="0;url=/admin/key-requests?request=7&amp;choice=approve"' in r.text
    assert "key requests" not in r.text.lower().replace("key-requests", "")
    r = client().get(f"{PAGE}?request=7&choice=approve", headers={"Sec-Fetch-Site": "same-origin"}, follow_redirects=False)
    assert r.status_code == 302 and "/admin/login?request=7" in r.headers["location"]
    for path in ("/admin/users?request=7", PAGE):
        r = client().get(path, headers=cross, follow_redirects=False)
        assert r.status_code == 302 and r.headers["location"].endswith("/admin/login")
    assert client().post(f"{PAGE}/7/approve?request=7", headers=cross, follow_redirects=False).status_code == 302


def test_resend_gets_both_parts(monkeypatch):
    import httpx

    from fooddb import mail

    sent = []
    monkeypatch.setenv("FOODDB__BACKEND__RESEND_API_KEY", "fake-resend-key")
    monkeypatch.setenv("FOODDB__BACKEND__MAIL_FROM", "fooddb <login@mail.test>")
    monkeypatch.setattr("fooddb.mail.httpx.post", lambda url, **kw: sent.append(kw["json"]) or httpx.Response(
        200, json={}, request=httpx.Request("POST", url)))
    mail.send("to@example.com", "s", "text", html="<p>html</p>")
    assert sent[0]["text"] == "text" and sent[0]["html"] == "<p>html</p>"
