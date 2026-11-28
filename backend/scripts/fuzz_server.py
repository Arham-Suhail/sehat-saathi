"""Local fuzzing target (security testing only): the real app on an in-memory mock database with the
fake LLM, rate limits off, demo users created, and their tokens written to fuzz_tokens.json.

    .venv/Scripts/python -m scripts.fuzz_server          # serves http://127.0.0.1:8765
    st run http://127.0.0.1:8765/openapi.json -H "Authorization: Bearer <token>" --checks not_a_server_error

Never point this at a real database."""

import asyncio
import json
import threading
import time

import httpx
import uvicorn
from mongomock_motor import AsyncMongoMockClient

from app.config import Settings
from app.main import create_app
from app.ratelimit import limiter

PORT = 8765


def main() -> None:
    settings = Settings(
        _env_file=None,
        env="test",
        jwt_secret="fuzz-" + "x" * 60,
        provider="fake",
        allowed_origins="https://app.example",
    )
    db = AsyncMongoMockClient(tz_aware=True)["fuzz"]
    app = create_app(settings, db=db)
    limiter.enabled = False
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=PORT, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.1)

    base = f"http://127.0.0.1:{PORT}"
    tokens = {}
    with httpx.Client(base_url=base, timeout=30) as c:
        for role in ("elder", "family", "doctor"):
            r = c.post(
                "/auth/register",
                json={
                    "name": f"Fuzz {role}",
                    "email": f"{role}@fuzz.example",
                    "password": "fuzz-pass-1234",
                    "role": role,
                },
            )
            tokens[role] = r.json()["access_token"]
        h = {"Authorization": f"Bearer {tokens['elder']}"}
        for role in ("family", "doctor"):
            code = c.post("/invites", headers=h).json()["code"]
            c.post(
                "/invites/redeem", json={"code": code}, headers={"Authorization": f"Bearer {tokens[role]}"}
            )
        c.post(
            "/medicines/confirm",
            json={"medicines": [{"name": "Panadol", "dose_text": "1 tab", "timings": ["08:00", "20:00"]}]},
            headers=h,
        )
        c.post("/checkins/text", json={"message": "seene mein dard"}, headers=h)
        tokens["elder_id"] = c.get("/me", headers=h).json()["id"]
    with open("fuzz_tokens.json", "w") as f:
        json.dump(tokens, f)
    print("fuzz server ready on", base, flush=True)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        asyncio.run(asyncio.sleep(0))


if __name__ == "__main__":
    main()
