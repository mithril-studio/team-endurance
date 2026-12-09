import logging

from test_guards import web  # noqa: F401

from coach.auth import Auth, hash_password, verify_password
from coach.config import Settings

ORIGIN = {"Origin": "https://coach.test"}
CODE = "let-me-in-please"


def signup(client, **kwargs):
    body = {
        "email": "Runner@Example.com",
        "password": "a-long-password",
        "invite_code": CODE,
        **kwargs,
    }
    return client.post("/api/signup", json=body, headers=ORIGIN)


async def test_signup_creates_user_and_session(web, store):  # noqa: F811
    client, _ = web
    response = await signup(client)
    assert response.status_code == 201
    row = (await store.query("SELECT * FROM users WHERE email='runner@example.com'"))[0]
    assert not row["is_admin"] and row["password_hash"].startswith("argon2id$")
    assert "a-long-password" not in row["password_hash"]
    session = (await client.get("/api/session")).json()
    assert session["authenticated"] and session["cookie_received"]
    assert session["user"] == {"id": row["id"], "email": "runner@example.com", "is_admin": False}
    assert (await client.post("/api/logout", headers=ORIGIN)).status_code == 200
    login = await client.post(
        "/api/login",
        json={"email": "RUNNER@example.com", "password": "a-long-password"},
        headers=ORIGIN,
    )
    assert login.status_code == 200


async def test_signup_rejects_wrong_code_short_password_and_missing_origin(web):  # noqa: F811
    client, _ = web
    assert (await signup(client, invite_code="nope")).status_code == 403
    assert (await signup(client, password="short")).status_code == 422
    assert (await signup(client, email="not-an-email")).status_code == 422
    body = {"email": "a@b.co", "password": "a-long-password", "invite_code": CODE}
    assert (await client.post("/api/signup", json=body)).status_code == 403


async def test_signup_is_closed_without_an_invite_code(store):
    import asyncio

    import httpx
    from test_guards import WritableSource

    from coach.app import create_app

    cfg = Settings(
        _env_file=None,
        app_password="correct-password",
        admin_email="admin@coach.test",
        app_origin="https://coach.test",
        background_enabled=False,
    )
    app = create_app(cfg, store=store, source=WritableSource())
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://coach.test"
        ) as client:
            assert (await signup(client, invite_code="")).status_code == 422
            for code in (CODE, "anything"):
                assert (await signup(client, invite_code=code)).status_code == 403
    assert not await store.query("SELECT 1 FROM users WHERE email='runner@example.com'")
    del asyncio


async def test_duplicate_email_conflicts(web):  # noqa: F811
    client, _ = web
    assert (await signup(client)).status_code == 201
    assert (await signup(client, email="runner@example.com")).status_code == 409
    assert (await signup(client, email="admin@coach.test")).status_code == 409


async def test_login_with_wrong_password_or_unknown_email(web):  # noqa: F811
    client, _ = web
    for body in [
        {"email": "admin@coach.test", "password": "wrong"},
        {"email": "nobody@coach.test", "password": "correct-password"},
    ]:
        assert (await client.post("/api/login", json=body, headers=ORIGIN)).status_code == 401
    assert (await client.get("/api/session")).json()["authenticated"] is False
    # The old password-only body is no longer accepted.
    assert (
        await client.post("/api/login", json={"password": "correct-password"}, headers=ORIGIN)
    ).status_code == 422


async def test_admin_bootstrap_from_env(web, store):  # noqa: F811
    client, _ = web
    rows = await store.query("SELECT * FROM users")
    assert [(r["email"], r["is_admin"]) for r in rows] == [("admin@coach.test", True)]
    assert "correct-password" not in rows[0]["password_hash"]
    response = await client.post(
        "/api/login",
        json={"email": "admin@coach.test", "password": "correct-password"},
        headers=ORIGIN,
    )
    assert response.status_code == 200
    assert (await client.get("/api/session")).json()["user"]["is_admin"] is True
    # A restart with existing users does not create or change anything.
    await Auth(
        Settings(_env_file=None, admin_email="other@coach.test", app_password="x"), store
    ).bootstrap_admin()
    assert len(await store.query("SELECT 1 FROM users")) == 1


async def test_bootstrap_without_admin_email_warns_once(store, caplog):
    auth = Auth(Settings(_env_file=None, app_password="correct-password"), store)
    with caplog.at_level(logging.WARNING, logger="uvicorn.error"):
        await auth.bootstrap_admin()
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and "ADMIN_EMAIL" in warnings[0].getMessage()
    assert "correct-password" not in caplog.text
    assert not await store.query("SELECT 1 FROM users")


def test_password_hash_roundtrip():
    stored = hash_password("correct horse")
    assert stored != hash_password("correct horse")
    assert verify_password("correct horse", stored)
    assert not verify_password("wrong", stored)
    assert not verify_password("x", "garbage")
