"""Access matrix over EVERY route of the app (generated from app.routes, so new endpoints are covered
automatically):

1. Every non-public route rejects: no token, a token signed with another key, an `alg: none` token,
   and a logged-out (revoked) token -> 401.
2. Outsiders (another elder E2, an unlinked family member F2, an unlinked doctor D2) can never get a
   2xx from any route when pointed at elder E1's data (E1's id in the path / `elder_id`, E1's resource
   ids for every `{..._id}` path parameter).

Public routes are listed explicitly; adding a public route means adding it here on purpose."""

import base64
import json
import re

import jwt
from fastapi.routing import APIRoute

from app.ratelimit import limiter
from tests.conftest import auth, register
from tests.test_care import MED, circle

PUBLIC = {
    ("GET", "/health"),
    ("GET", "/app/version"),
    ("POST", "/auth/register"),
    ("POST", "/auth/register/start"),
    ("GET", "/auth/register/status"),
    ("POST", "/auth/register/verify"),
    ("POST", "/auth/login"),
    ("GET", "/auth/email-config"),
    ("POST", "/auth/password/forgot"),
    ("POST", "/auth/password/reset"),
    ("GET", "/push/config"),
    ("POST", "/vapi/tools"),  # protected by the Vapi webhook secret instead (tested in test_vapi)
}


def _routes(app):
    out = []
    for r in app.routes:
        if not isinstance(r, APIRoute):
            continue
        for m in r.methods - {"HEAD", "OPTIONS"}:
            out.append((m, r.path))
    return sorted(set(out))


def _fill(path: str, ids: dict) -> str:
    def rep(m):
        name = m.group(1)
        if name == "action":
            return "taken"
        return ids.get(name, ids["elder_id"])

    return re.sub(r"\{(\w+)\}", rep, path)


def _none_token(sub: str) -> str:
    def b64(d):
        return base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()

    head = b64({"alg": "none", "typ": "JWT"})
    claims = b64({"sub": sub, "role": "elder", "iat": 1, "exp": 4102444800})
    return f"{head}.{claims}."


async def _call(client, method, url, token, elder_id):
    headers = auth(token) if token else {}
    params = {"elder_id": elder_id}
    body = {"elder_id": elder_id, "text": "x", "doses": 1}
    if method in ("GET", "DELETE"):
        return await client.request(method, url, headers=headers, params=params)
    return await client.request(method, url, headers=headers, params=params, json=body)


async def test_every_private_route_rejects_bad_tokens(client, app):
    limiter.reset()
    e = await register(client, "elder", name="Token Tester")
    revoked = e["token"]
    assert (await client.post("/auth/logout", headers=auth(revoked))).status_code == 204
    forged = jwt.encode(
        {"sub": e["user"]["id"], "role": "elder", "iat": 1, "exp": 4102444800}, "x" * 64, algorithm="HS256"
    )
    bad = {"none": None, "forged": forged, "alg_none": _none_token(e["user"]["id"]), "revoked": revoked}
    ids = {"elder_id": e["user"]["id"]}
    failures = []
    for method, path in _routes(app):
        if (method, path) in PUBLIC:
            continue
        url = _fill(
            path,
            {
                **ids,
                **{
                    k: "0" * 24
                    for k in ("medicine_id", "reminder_id", "alert_id", "meeting_id", "message_id")
                },
            },
        )
        for label, tok in bad.items():
            limiter.reset()
            r = await _call(client, method, url, tok, ids["elder_id"])
            if r.status_code != 401:
                failures.append(f"{method} {path} [{label}] -> {r.status_code}")
    assert not failures, "\n".join(failures)


async def test_outsiders_never_reach_another_elders_data(client, app, db):
    elder, fam, doc, stranger = await circle(client)
    limiter.reset()
    e2 = await register(client, "elder", name="Other Elder")
    limiter.reset()
    d2 = await register(client, "doctor", name="Other Doctor")
    e1 = (await client.get("/me", headers=auth(elder["token"]))).json()["id"]

    # E1's data: medicines (one under review), a concern alert, a message, a meeting, a reminder.
    meds = (
        await client.post(
            "/medicines/confirm",
            json={"medicines": [MED, {**MED, "name": "Amlodipine"}], "ask_family": True},
            headers=auth(elder["token"]),
        )
    ).json()
    await client.post("/checkins/text", json={"message": "seene mein dard"}, headers=auth(elder["token"]))
    await client.post("/messages", json={"elder_id": e1, "text": "hello"}, headers=auth(doc["token"]))
    alerts = (await client.get("/alerts", headers=auth(fam["token"]))).json()
    msgs = (await client.get("/messages", headers=auth(elder["token"]))).json()
    rem = await db.reminders.find_one({})
    meeting = await db.meetings.find_one({})
    ids = {
        "elder_id": e1,
        "medicine_id": meds[0]["id"],
        "alert_id": alerts[0]["id"] if alerts else "0" * 24,
        "message_id": msgs[0]["id"] if msgs else "0" * 24,
        "reminder_id": str(rem["_id"]) if rem else "0" * 24,
        "meeting_id": str(meeting["_id"]) if meeting else "0" * 24,
    }

    # Routes that only ever act on the caller's own account (no other elder can be named).
    SELF_ONLY = {
        ("GET", "/me"),
        ("POST", "/auth/logout"),
        ("POST", "/me/delete"),
        ("GET", "/me/export"),
        ("GET", "/me/views"),
        ("POST", "/me/verify-email"),
        ("POST", "/me/verify-email/send"),
        ("POST", "/invites"),
        ("POST", "/invites/revoke-all"),
        ("POST", "/invites/redeem"),
        ("GET", "/carer/elders"),
        ("GET", "/alerts"),
        ("GET", "/meetings"),
        ("POST", "/push/subscribe"),
        ("POST", "/push/unsubscribe"),
        ("POST", "/prescriptions/extract"),
        ("POST", "/vapi/bind-call"),
        ("GET", "/medicines/schedule-options"),
        ("POST", "/checkins/ok"),
        ("POST", "/alerts/fall"),
        ("POST", "/medicines/confirm"),
        ("PUT", "/emergency-contact"),
        ("DELETE", "/emergency-contact"),
    }
    failures = []
    for who, tok in (("E2", e2["token"]), ("F2", stranger["token"]), ("D2", d2["token"])):
        for method, path in _routes(app):
            if (method, path) in PUBLIC or (method, path) in SELF_ONLY:
                continue
            limiter.reset()
            r = await _call(client, method, _fill(path, ids), tok, e1)
            if 200 <= r.status_code < 300:
                failures.append(f"{who} {method} {path} -> {r.status_code} {r.text[:120]}")
    assert not failures, "\n".join(failures)

    # Self-only routes really are self-only: nothing of E1 comes back to an outsider.
    for tok in (e2["token"], stranger["token"], d2["token"]):
        limiter.reset()
        for url in ("/me/export", "/alerts", "/meetings", "/carer/elders"):
            r = await client.get(url, headers=auth(tok))
            assert e1 not in r.text and "Nana Ji" not in r.text, url
