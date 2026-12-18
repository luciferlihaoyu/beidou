"""t3-jwks-async：/sso/launch JWKS 同步阻塞修复（审计 F-d62c4146b3）。

判据（形状事实，锚定 backend/app/routers/sso.py::sso_launch / _verify_v2）：
- (a) 未知 kid 负缓存：第一次未知 kid 触发 _fetch_jwks_sync，60s TTL 内同一
  kid 不再触发（外部请求被打住）；TTL 到期后允许再刷新。
- (b) 限流：按来源的固定窗口计数，连续超过阈值后返回 429；默认阈值
  _LAUNCH_RATE_MAX=60 次 / _LAUNCH_RATE_WINDOW=60s，本用例把阈值压到 3
  验证行为（阈值可配），并确认超限后连合法票也先被 429 拦下。
- (c) 正常路径：合法 EdDSA 票 + JWKS 命中 kid → 仍 302 /?sso_token=...。
- (d) 走线程：在被打桩的 _fetch_jwks_sync 内取 asyncio.get_running_loop()——
  能取到说明仍在事件循环线程上（阻塞未修）；取不到（RuntimeError）说明在
  worker 线程。断言实现把验签/拉取丢出了事件循环（不依赖墙钟时间，
  变异判据：把 sso_launch 改回直接 `_verify_v2(token)` → 本用例变红）。

夹具风格照 test_sso_disarm.py：不用 pytest_asyncio（asyncio.run 包裹），
TestClient 不进 with 块故自行建表清表。零网络：_fetch_jwks_sync 全打桩。

⚠️ 本容器（dsh-lingxiao）无 fastapi/jwt/pytest/cryptography：本文件**留待
beidou 镜像内验证**（`pytest backend/tests/test_sso_launch_async.py`）。
"""

import asyncio
import base64
import threading
import time
import uuid

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from app.config import settings
from app.main import app
from app.routers import sso

# 期望值硬编码在本文件（本项目铁律：不从实现 import 常量当基准）
_INVALID_MSG = "凭证无效或已过期"
_RATE_LIMIT_MSG = "请求过于频繁，请稍后再试"
_V1_SECRET = "test-sso-launch-async-v1-secret-0123456789"
# 用例把限流阈值压到 3 次 / 60s 窗口，验证「第 4 次起 429」
_TEST_RATE_MAX = 3


@pytest.fixture(autouse=True)
def _isolate_sso_state():
    """隔离模块级 jti/JWKS/负缓存/限流状态 + 每用例建表/清表。"""
    from app.db import Base, SessionLocal, engine

    async def _prepare():
        from sqlalchemy import delete

        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with SessionLocal() as db:
            for table in reversed(Base.metadata.sorted_tables):
                await db.execute(delete(table))
            await db.commit()

    asyncio.run(_prepare())
    sso._USED_JTIS.clear()
    sso._JWK_CACHE.clear()
    sso._UNKNOWN_KIDS.clear()
    sso._LAUNCH_HITS.clear()
    yield
    sso._USED_JTIS.clear()
    sso._JWK_CACHE.clear()
    sso._UNKNOWN_KIDS.clear()
    sso._LAUNCH_HITS.clear()


def _keypair() -> tuple[Ed25519PrivateKey, str]:
    """生成 Ed25519 密钥对 + JWKS 的 x 字段（base64url 无填充）。"""
    priv = Ed25519PrivateKey.generate()
    raw = priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return priv, base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _jwk(kid: str, x: str) -> dict:
    return {"kty": "OKP", "crv": "Ed25519", "x": x, "kid": kid, "alg": "EdDSA", "use": "sig"}


def _eddsa_ticket(priv: Ed25519PrivateKey, kid: str, jti: str) -> str:
    """EdDSA 票（claims 合法；kid 由用例控制，可为未知/已知）。"""
    now = int(time.time())
    pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    return jwt.encode(
        {
            "typ": "sso-launch",
            "sub": f"t3-jwks-{jti}",
            "username": f"t3-jwks-{jti}"[:64],
            "role": "author",
            "app": "beidou",
            "iat": now,
            "exp": now + 120,
            "jti": jti,
        },
        pem,
        algorithm="EdDSA",
        headers={"kid": kid},
    )


def _v1_ticket() -> str:
    """claims 合法的 v1 HS256 票（用于验证限流先于验票生效）。"""
    now = int(time.time())
    return jwt.encode(
        {
            "typ": "sso-launch",
            "sub": f"sso-ratelimit-{uuid.uuid4().hex}",
            "username": "sso-ratelimit-probe",
            "role": "author",
            "app": "beidou",
            "iat": now,
            "exp": now + 120,
            "jti": f"rl-{uuid.uuid4().hex}",
        },
        _V1_SECRET,
        algorithm="HS256",
    )


def _jwks_mode(monkeypatch, fetch):
    """JWKS 模式 + 拉取打桩（零网络）；打桩函数必须仍被 _verify_v2 用上。"""
    monkeypatch.setattr(settings, "tiangong_jwks_url", "http://tiangong.invalid/jwks")
    monkeypatch.setattr(settings, "tiangong_sso_secret", "")
    monkeypatch.setattr(sso, "_fetch_jwks_sync", fetch)


def test_unknown_kid_second_request_does_not_refetch(monkeypatch):
    """未知 kid 负缓存生效：同一未知 kid 第二次起不再触发 _fetch_jwks_sync。"""
    rogue_priv, _ = _keypair()
    known_priv, known_x = _keypair()
    calls: list[str] = []

    def fake_fetch(url):
        calls.append(url)
        return {"keys": [_jwk("known-kid", known_x)]}

    _jwks_mode(monkeypatch, fake_fetch)
    client = TestClient(app, raise_server_exceptions=False)

    first = client.get(
        f"/sso/launch?token={_eddsa_ticket(rogue_priv, 'rogue-kid', 'jti-neg-1')}",
        follow_redirects=False,
    )
    assert first.status_code == 401, f"未知 kid 必须 401，实得 {first.status_code}"
    assert first.json() == {"detail": _INVALID_MSG}
    assert len(calls) == 1, f"首次未知 kid 应刷新一次 JWKS，实得 {len(calls)} 次"

    # 第二个请求：同 kid（换 jti，仍是未知 kid）→ 负缓存命中，不得再拉 JWKS
    second = client.get(
        f"/sso/launch?token={_eddsa_ticket(rogue_priv, 'rogue-kid', 'jti-neg-2')}",
        follow_redirects=False,
    )
    assert second.status_code == 401
    assert second.json() == {"detail": _INVALID_MSG}
    assert len(calls) == 1, f"负缓存 TTL 内不得再次触发 JWKS 拉取，实得 {len(calls)} 次"

    # 已知 kid 的合法票不受负缓存影响，仍能验签通过（302）
    ok = client.get(
        f"/sso/launch?token={_eddsa_ticket(known_priv, 'known-kid', 'jti-neg-3')}",
        follow_redirects=False,
    )
    assert ok.status_code == 302, f"已知 kid 合法票应 302，实得 {ok.status_code}"
    assert ok.headers["location"].startswith("/?sso_token=")
    assert len(calls) == 1, "已知 kid 命中公钥缓存，不应再拉 JWKS"


def test_unknown_kid_cache_expires_and_allows_refetch(monkeypatch):
    """负缓存是短 TTL 的（60s）：拨回过期时间戳后允许重新刷新 JWKS。"""
    rogue_priv, _ = _keypair()
    _, known_x = _keypair()
    calls: list[str] = []

    def fake_fetch(url):
        calls.append(url)
        return {"keys": [_jwk("known-kid", known_x)]}

    _jwks_mode(monkeypatch, fake_fetch)
    client = TestClient(app, raise_server_exceptions=False)

    token = _eddsa_ticket(rogue_priv, "rogue-kid", "jti-ttl-1")
    assert client.get(f"/sso/launch?token={token}", follow_redirects=False).status_code == 401
    assert len(calls) == 1

    # 模拟 TTL 到期（把该 kid 的负缓存到期时间拨到过去）
    sso._UNKNOWN_KIDS["rogue-kid"] = time.time() - 1

    token2 = _eddsa_ticket(rogue_priv, "rogue-kid", "jti-ttl-2")
    assert client.get(f"/sso/launch?token={token2}", follow_redirects=False).status_code == 401
    assert len(calls) == 2, f"负缓存过期后应允许再刷新 JWKS，实得 {len(calls)} 次"


def test_launch_rate_limit_429_after_threshold(monkeypatch):
    """连续 N 次后 429：阈值 monkeypatch 为 3 次/60s，第 4 次起被拒。

    默认阈值 _LAUNCH_RATE_MAX=60 次 / _LAUNCH_RATE_WINDOW=60s，按来源
    （request.client.host；测试环境为 "testclient"）。超限后连合法票也
    先被限流拦下（限流在验票之前，不泄露票是否有效）。
    """
    monkeypatch.setattr(settings, "tiangong_jwks_url", "")
    monkeypatch.setattr(settings, "tiangong_sso_secret", _V1_SECRET)
    monkeypatch.setattr(sso, "_LAUNCH_RATE_MAX", _TEST_RATE_MAX)
    sso._LAUNCH_HITS.clear()
    client = TestClient(app, raise_server_exceptions=False)

    statuses = []
    for _ in range(_TEST_RATE_MAX):
        resp = client.get("/sso/launch?token=not-a-jwt", follow_redirects=False)
        statuses.append(resp.status_code)
    assert statuses == [401] * _TEST_RATE_MAX, f"阈值内应正常回 401，实得 {statuses}"

    blocked = client.get("/sso/launch?token=not-a-jwt", follow_redirects=False)
    assert blocked.status_code == 429, f"第 {_TEST_RATE_MAX + 1} 次应 429，实得 {blocked.status_code}"
    assert blocked.json() == {"detail": _RATE_LIMIT_MSG}

    # 限流先于验票：即使票合法，同来源窗口内仍 429
    blocked_valid = client.get(
        f"/sso/launch?token={_v1_ticket()}", follow_redirects=False
    )
    assert blocked_valid.status_code == 429, f"超限后合法票也应 429，实得 {blocked_valid.status_code}"


def test_jwks_fetch_runs_off_event_loop(monkeypatch):
    """实现断言：JWKS 拉取发生在 worker 线程（该线程没有运行中的事件循环）。

    变异判据：把 sso_launch 里的 `await anyio.to_thread.run_sync(_verify_v2, token)`
    改回直接 `_verify_v2(token)`（跑在事件循环线程上）→ get_running_loop()
    成功 → 本用例变红，同时 _fetch_jwks_sync 的打桩仍会被调用。
    """
    priv, x = _keypair()
    observations: list[str] = []

    def fake_fetch(url):
        try:
            asyncio.get_running_loop()
            observations.append("event_loop")
        except RuntimeError:
            observations.append(f"worker_thread:{threading.current_thread().name}")
        return {"keys": [_jwk("thread-kid", x)]}

    _jwks_mode(monkeypatch, fake_fetch)
    resp = TestClient(app, raise_server_exceptions=False).get(
        f"/sso/launch?token={_eddsa_ticket(priv, 'thread-kid', 'jti-thread-1')}",
        follow_redirects=False,
    )
    assert resp.status_code == 302, f"正常票应 302，实得 {resp.status_code}"
    assert len(observations) == 1, f"应恰好拉取一次 JWKS，实得 {observations}"
    assert observations[0].startswith("worker_thread"), (
        f"JWKS 拉取必须在 worker 线程（事件循环之外），实得 {observations[0]}"
    )


def test_valid_eddsa_ticket_still_redirects(monkeypatch):
    """正常路径：JWKS 命中 kid → 验签通过 → 302 建本地登录态（语义未变）。"""
    priv, x = _keypair()
    jwks = {"keys": [_jwk("kid-ok", x)]}
    monkeypatch.setattr(settings, "tiangong_jwks_url", "http://tiangong.invalid/jwks")
    monkeypatch.setattr(settings, "tiangong_sso_secret", "")
    monkeypatch.setattr(sso, "_fetch_jwks_sync", lambda url: jwks)

    resp = TestClient(app, raise_server_exceptions=False).get(
        f"/sso/launch?token={_eddsa_ticket(priv, 'kid-ok', 'jti-ok-1')}",
        follow_redirects=False,
    )
    assert resp.status_code == 302, f"合法 EdDSA 票应 302，实得 {resp.status_code}"
    assert resp.headers["location"].startswith("/?sso_token=")
