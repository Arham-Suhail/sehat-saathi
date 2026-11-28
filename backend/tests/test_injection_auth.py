"""SQL- and NoSQL-injection sweep over every auth endpoint and over path / query parameters.

The database is MongoDB, so classic SQL injection cannot change a query, but the payloads are sent
anyway to prove they are harmless. NoSQL operator payloads ({"$ne": null}, {"$regex": ".*"}, arrays,
"$where" strings) must be rejected by the strict schemas (422) or treated as plain text (401) —
never a token, never a 500 — and the real account must still work afterwards."""

import pytest

from app.ratelimit import limiter
from tests.conftest import auth, register

EMAIL = "victim@example.com"
PASSWORD = "pass-1234"

SQL_STRINGS = [
    "' OR '1'='1",
    "' OR 1=1 --",
    "admin'--",
    '" OR ""="',
    "'; DROP TABLE users; --",
    "1' UNION SELECT password FROM users --",
    "' OR SLEEP(5) --",
    "\\' OR 1=1 #",
]
NOSQL_STRINGS = [
    '{"$ne": null}',
    '{"$gt": ""}',
    "'; return true; var x='",
    "this.password.length > 0",
    "$where: '1 == 1'",
    "[$ne]=1",
    "\x00",
    "a" * 5000,
]
OPERATOR_VALUES = [
    {"$ne": None},
    {"$gt": ""},
    {"$regex": ".*"},
    {"$where": "1 == 1"},
    {"$in": [EMAIL]},
    [EMAIL],
    None,
    True,
    12345,
]


def _bodies():
    """(endpoint, body) pairs covering every auth input field with every payload."""
    out = []
    for v in SQL_STRINGS + NOSQL_STRINGS + OPERATOR_VALUES:
        out += [
            ("/auth/login", {"email": EMAIL, "password": v}),
            ("/auth/login", {"email": v, "password": PASSWORD}),
            ("/auth/login", {"email": v, "password": v}),
            ("/auth/register/verify", {"email": EMAIL, "code": v}),
            ("/auth/password/forgot", {"email": v}),
            ("/auth/password/reset", {"email": EMAIL, "code": v, "new_password": "new-pass-1234"}),
            ("/auth/password/reset", {"email": v, "code": "123456", "new_password": "new-pass-1234"}),
            ("/auth/register", {"name": "X", "email": v, "password": PASSWORD, "role": "elder"}),
            ("/auth/register", {"name": "X", "email": "x@example.com", "password": PASSWORD, "role": v}),
        ]
    return out


@pytest.mark.parametrize("path,body", _bodies())
async def test_auth_endpoints_reject_injection(client, path, body):
    limiter.reset()
    await register(client, "elder", email=EMAIL, password=PASSWORD)
    limiter.reset()
    r = await client.post(path, json=body)
    assert r.status_code < 500, r.text
    assert "access_token" not in r.text, f"{path} {body} -> token!"
    if path in ("/auth/login", "/auth/register/verify"):
        assert r.status_code in (400, 401, 403, 404, 422, 429), r.status_code
    if path == "/auth/register" and r.status_code == 201:
        # a "SQL-looking" name / role must never create a privileged or odd account
        assert r.json()["user"]["role"] in ("elder", "family", "doctor")
    # the real account still logs in with the real password, and only with it
    limiter.reset()
    ok = await client.post("/auth/login", json={"email": EMAIL, "password": PASSWORD})
    assert ok.status_code == 200, ok.text


@pytest.mark.parametrize("v", SQL_STRINGS + NOSQL_STRINGS[:6])
async def test_invite_code_rejects_injection(client, v):
    limiter.reset()
    fam = await register(client, "family")
    limiter.reset()
    r = await client.post("/invites/redeem", json={"code": v}, headers=auth(fam["token"]))
    assert r.status_code in (400, 404, 409, 422, 429), r.status_code
    r2 = await client.post("/invites/redeem", json={"code": {"$ne": None}}, headers=auth(fam["token"]))
    assert r2.status_code in (422, 429)


PARAM_ROUTES = [
    "/medicines?elder_id={v}",
    "/vitals?elder_id={v}",
    "/checkins?elder_id={v}",
    "/messages?elder_id={v}",
    "/prescriptions?elder_id={v}",
    "/emergency-contact?elder_id={v}",
    "/dashboard/{v}",
    "/meetings/people?elder_id={v}",
]


@pytest.mark.parametrize("route", PARAM_ROUTES)
@pytest.mark.parametrize(
    "v",
    [
        '{"$ne":null}',
        "' OR 1=1 --",
        "[$ne]=1",
        "6b0a8535aa5dbb5259800c3f' || '1'=='1",
        "..%2F..%2Fetc%2Fpasswd",
        "0" * 25,
    ],
)
async def test_query_and_path_params_reject_injection(client, route, v):
    limiter.reset()
    fam = await register(client, "family")
    r = await client.get(route.format(v=v), headers=auth(fam["token"]))
    assert r.status_code in (400, 403, 404, 422), (route, v, r.status_code, r.text[:200])


async def test_bracket_style_operator_query_is_plain_text(client):
    """PHP/Express-style `elder_id[$ne]=x` must not turn into an operator object."""
    limiter.reset()
    fam = await register(client, "family")
    r = await client.get("/medicines?elder_id[$ne]=x", headers=auth(fam["token"]))
    # the bracket key is just an unknown param -> treated as "no elder_id" -> family has no own data
    assert r.status_code in (400, 403, 404, 422)
