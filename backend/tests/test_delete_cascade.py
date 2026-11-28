"""Deleting an account leaves nothing that points at that person, in ANY collection (incl. the Nov 28
care features), for an elder and for a carer."""

from bson import ObjectId

from app.ratelimit import limiter
from tests.conftest import auth
from tests.test_care import MED, circle


def _mentions(doc, uid: ObjectId) -> bool:
    if isinstance(doc, dict):
        return any(_mentions(v, uid) or k == str(uid) for k, v in doc.items())
    if isinstance(doc, list):
        return any(_mentions(v, uid) for v in doc)
    return doc == uid or doc == str(uid)


async def _leftovers(db, uid):
    found = []
    for name in await db.list_collection_names():
        async for d in db[name].find({}):
            if _mentions(d, uid):
                found.append(f"{name}:{d.get('_id')}")
    return found


async def _fill_everything(client, elder, fam, doc):
    e = (await client.get("/me", headers=auth(elder["token"]))).json()["id"]
    meds = (
        await client.post(
            "/medicines/confirm",
            json={"medicines": [MED], "diagnosis_text": "HTN"},
            headers=auth(elder["token"]),
        )
    ).json()
    m = meds[0]["id"]
    await client.post(f"/medicines/{m}/ask", json={}, headers=auth(elder["token"]))
    await client.post(
        f"/medicines/{m}/notes", json={"text": "fam note", "elder_id": e}, headers=auth(fam["token"])
    )
    await client.post(
        f"/medicines/{m}/notes", json={"text": "doc note", "elder_id": e}, headers=auth(doc["token"])
    )
    await client.post(f"/medicines/{m}/stock", json={"doses": 3, "elder_id": e}, headers=auth(fam["token"]))
    await client.post("/checkins/text", json={"message": "seene mein dard"}, headers=auth(elder["token"]))
    await client.post("/checkins/ok", headers=auth(elder["token"]))
    await client.post(
        "/vitals", json={"type": "bp", "systolic": 175, "diastolic": 105}, headers=auth(elder["token"])
    )
    await client.post("/messages", json={"elder_id": e, "text": "walk daily"}, headers=auth(doc["token"]))
    await client.get(f"/dashboard/{e}", headers=auth(fam["token"]))
    await client.put(
        "/emergency-contact", json={"name": "Ali", "phone": "+92 300 1234567"}, headers=auth(elder["token"])
    )
    from datetime import UTC, datetime, timedelta

    when = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    people = (await client.get(f"/meetings/people?elder_id={e}", headers=auth(doc["token"]))).json()
    ids = [
        p["id"]
        for p in people
        if p["id"] != (await client.get("/me", headers=auth(doc["token"]))).json()["id"]
    ]
    await client.post(
        "/meetings",
        json={"elder_id": e, "participant_ids": ids, "starts_at": when, "duration_min": 30, "mode": "video"},
        headers=auth(doc["token"]),
    )
    alerts = (await client.get("/alerts", headers=auth(fam["token"]))).json()
    if alerts:
        await client.post(f"/alerts/{alerts[0]['id']}/read", headers=auth(fam["token"]))
    return e


async def test_elder_delete_leaves_nothing(client, db):
    elder, fam, doc, _ = await circle(client)
    limiter.reset()
    e = await _fill_everything(client, elder, fam, doc)
    before = await _leftovers(db, ObjectId(e))
    kinds = {x.split(":")[0] for x in before}
    assert {"medicines", "alerts", "messages", "views", "meetings", "prescriptions"} <= kinds, kinds
    limiter.reset()
    r = await client.post("/me/delete", json={"password": elder["password"]}, headers=auth(elder["token"]))
    assert r.status_code == 204, r.text
    assert await _leftovers(db, ObjectId(e)) == []


async def test_carer_delete_leaves_nothing(client, db):
    elder, fam, doc, _ = await circle(client)
    limiter.reset()
    await _fill_everything(client, elder, fam, doc)
    for carer in (doc, fam):
        uid = (await client.get("/me", headers=auth(carer["token"]))).json()["id"]
        assert await _leftovers(db, ObjectId(uid)), "carer left no trace to delete?"
        limiter.reset()
        r = await client.post(
            "/me/delete", json={"password": carer["password"]}, headers=auth(carer["token"])
        )
        assert r.status_code == 204, r.text
        assert await _leftovers(db, ObjectId(uid)) == [], uid
