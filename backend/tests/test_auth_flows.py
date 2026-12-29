"""Offline tests for password reset + Sign in with Apple using an in-memory fake DB."""
import asyncio, os, sys, time
from pathlib import Path
from datetime import datetime, timedelta, timezone

os.environ.setdefault("MONGO_URL", "mongodb://localhost:27017")
os.environ.setdefault("DB_NAME", "test")
os.environ["JWT_SECRET"] = "x" * 40
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
import server


class Coll:
    def __init__(self): self.docs = []
    def _m(self, d, q):
        return all(d.get(k) == v for k, v in q.items() if not isinstance(v, dict))
    async def find_one(self, q, proj=None): return next((dict(d) for d in self.docs if self._m(d, q)), None)
    async def insert_one(self, d): self.docs.append(dict(d))
    async def delete_many(self, q): self.docs[:] = [d for d in self.docs if not self._m(d, q)]
    async def update_one(self, q, u):
        for d in self.docs:
            if self._m(d, q):
                d.update(u.get("$set", {}))
                for k, v in u.get("$inc", {}).items(): d[k] = d.get(k, 0) + v
                return


class FakeDB:
    def __init__(self): self.users, self.password_resets = Coll(), Coll()


@pytest.fixture()
def env(monkeypatch):
    fake = FakeDB()
    monkeypatch.setattr(server, "db", fake)
    server._RATE.clear()
    sent = []
    async def fake_send(to, subject, body): sent.append((to, body)); return True
    monkeypatch.setattr(server, "send_email", fake_send)
    return TestClient(server.app), fake, sent


def add_user(fake, email="a@b.com", pw="oldpassword1", role="renter"):
    u = {"id": "u1", "name": "A", "email": email, "password_hash": server.pwd_context.hash(pw), "role": role,
         "active": True}
    fake.users.docs.append(u)
    return u


def test_forgot_reset_flow(env):
    c, fake, sent = env
    add_user(fake)
    assert c.post("/api/auth/forgot-password", json={"email": "a@b.com"}).status_code == 200
    code = sent[0][1].split("code is ")[1][:6]
    assert c.post("/api/auth/reset-password", json={"email": "a@b.com", "code": "000000", "password": "newpassword1"}).status_code == 400
    r = c.post("/api/auth/reset-password", json={"email": "a@b.com", "code": code, "password": "newpassword1"})
    assert r.status_code == 200
    assert c.post("/api/auth/login", json={"email": "a@b.com", "password": "newpassword1"}).status_code == 200
    assert c.post("/api/auth/login", json={"email": "a@b.com", "password": "oldpassword1"}).status_code == 401
    # a code works only once
    assert c.post("/api/auth/reset-password", json={"email": "a@b.com", "code": code, "password": "another-pass1"}).status_code == 400


def test_forgot_does_not_reveal_unknown_email(env):
    c, fake, sent = env
    r = c.post("/api/auth/forgot-password", json={"email": "nobody@b.com"})
    assert r.status_code == 200 and not sent


def test_reset_locks_after_5_wrong_codes(env):
    c, fake, sent = env
    add_user(fake)
    c.post("/api/auth/forgot-password", json={"email": "a@b.com"})
    code = sent[0][1].split("code is ")[1][:6]
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(5):
        c.post("/api/auth/reset-password", json={"email": "a@b.com", "code": wrong, "password": "newpassword1"})
    r = c.post("/api/auth/reset-password", json={"email": "a@b.com", "code": code, "password": "newpassword1"})
    assert r.status_code == 400


def test_expired_code_rejected(env):
    c, fake, sent = env
    add_user(fake)
    c.post("/api/auth/forgot-password", json={"email": "a@b.com"})
    code = sent[0][1].split("code is ")[1][:6]
    fake.password_resets.docs[0]["expires_at"] = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    assert c.post("/api/auth/reset-password", json={"email": "a@b.com", "code": code, "password": "newpassword1"}).status_code == 400


# ---- Apple ----
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def apple_token(sub="apple-sub-1", email="rider@privaterelay.appleid.com", aud="com.rigrent.app", iss="https://appleid.apple.com", verified="true"):
    return jwt.encode({"iss": iss, "aud": aud, "sub": sub, "email": email, "email_verified": verified,
                       "exp": int(time.time()) + 600}, KEY, algorithm="RS256")


@pytest.fixture()
def apple(env, monkeypatch):
    def verify(tok):
        return jwt.decode(tok, KEY.public_key(), algorithms=["RS256"], audience=server.APPLE_BUNDLE_ID, issuer="https://appleid.apple.com")
    monkeypatch.setattr(server, "_verify_apple_token", verify)
    return env


def test_apple_new_user_needs_role_then_signs_up(apple):
    c, fake, _ = apple
    r = c.post("/api/auth/apple", json={"identity_token": apple_token()})
    assert r.status_code == 409 and r.json()["detail"] == "role_required"
    r = c.post("/api/auth/apple", json={"identity_token": apple_token(), "role": "owner", "full_name": "Rider One"})
    assert r.status_code == 200 and r.json()["user"]["role"] == "owner" and r.json()["user"]["name"] == "Rider One"
    # second sign-in finds the same account, no role needed
    r2 = c.post("/api/auth/apple", json={"identity_token": apple_token()})
    assert r2.status_code == 200 and r2.json()["user"]["id"] == r.json()["user"]["id"]
    assert len(fake.users.docs) == 1


def test_apple_links_existing_email_but_never_admin(apple):
    c, fake, _ = apple
    add_user(fake, email="a@b.com")
    r = c.post("/api/auth/apple", json={"identity_token": apple_token(sub="s2", email="a@b.com")})
    assert r.status_code == 200 and r.json()["user"]["id"] == "u1"
    fake.users.docs.clear()
    add_user(fake, email="boss@b.com", role="admin")
    r = c.post("/api/auth/apple", json={"identity_token": apple_token(sub="s3", email="boss@b.com")})
    assert r.status_code == 403


def test_apple_rejects_wrong_audience_and_garbage(apple):
    c, _, _ = apple
    assert c.post("/api/auth/apple", json={"identity_token": apple_token(aud="com.evil.app"), "role": "renter"}).status_code == 401
    assert c.post("/api/auth/apple", json={"identity_token": "not-a-token", "role": "renter"}).status_code == 401
    forged = jwt.encode({"iss": "https://appleid.apple.com", "aud": "com.rigrent.app", "sub": "x", "exp": int(time.time()) + 60},
                        rsa.generate_private_key(public_exponent=65537, key_size=2048), algorithm="RS256")
    assert c.post("/api/auth/apple", json={"identity_token": forged, "role": "renter"}).status_code == 401


def test_email_uses_brevo_api_when_key_set(monkeypatch):
    calls = []
    class R:
        status_code = 201
        text = "ok"
    monkeypatch.setattr(server, "BREVO_API_KEY", "k")
    monkeypatch.setattr(server, "MAIL_FROM", "me@gmail.com")
    monkeypatch.setattr(server.requests, "post", lambda url, **kw: calls.append((url, kw)) or R())
    assert asyncio.run(server.send_email("a@b.com", "Subj", "Body")) is True
    url, kw = calls[0]
    assert url == "https://api.brevo.com/v3/smtp/email" and kw["json"]["to"] == [{"email": "a@b.com"}]
    assert kw["headers"]["api-key"] == "k"


def test_email_api_error_is_reported_not_raised(monkeypatch):
    class R:
        status_code = 401
        text = "unauthorized"
    monkeypatch.setattr(server, "BREVO_API_KEY", "bad")
    monkeypatch.setattr(server, "MAIL_FROM", "me@gmail.com")
    monkeypatch.setattr(server.requests, "post", lambda *a, **k: R())
    assert asyncio.run(server.send_email("a@b.com", "S", "B")) is False
