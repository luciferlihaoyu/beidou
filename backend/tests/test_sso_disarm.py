"""t1-sso-disarm：JWKS 模式熄灭 v1 回退（审计 X-2a3e02b82b）。

判据（形状事实，锚定 backend/app/routers/sso.py::sso_launch 步骤 3）：
- 配置了 TIANGONG_JWKS_URL（settings.tiangong_jwks_url）→ /sso/launch 只认
  v2（EdDSA/JWKS）验签；v2 失败——含票本身无效（jwt.PyJWTError）与 JWKS
  拉取/解析网络故障（httpx 异常等）——一律 401 fail-closed。
- v1（HS256 共享密钥）通道只在「未配置 JWKS 且配置了 TIANGONG_SSO_SECRET」
  时允许；v1 票线格式与 401 文案不变。
- 攻击面（修复前）：持 v1 密钥的攻击者伪造 HS256 票 → v2 处
  InvalidAlgorithmError 被吞 → 落 v1 验签通过 → 冒充任意本地用户（含 admin）。

判据票的构造：用 tiangong_sso_secret 签一张 **claims 完全合法** 的 v1 票
（typ/app/sub/iat/exp/jti 全对）。修复前它会经 v1 回退拿到 302；修复后必须
401。这就是「熄灭回退」的变异靶点：任何人把回退加回来，本文件必红。反向
对照（未配 JWKS 时 v1 票仍 302）证明只改「何时允许 v1」，没有打死纯 v1 部署。

⏱ 零网络：_fetch_jwks_sync 打桩——一张回空 keys（→ kid 未命中 → PyJWTError），
一张抛 httpx.ConnectError（→ 网络故障路径）。绝不真打外网。

⚠️ 本容器（dsh-lingxiao）无 fastapi/jwt/pytest：本文件**留待 beidou 镜像内
验证**（conftest.py 环境准备已就绪，`pytest backend/tests/test_sso_disarm.py`
单文件即可跑）。
"""

import asyncio
import logging
import time
import uuid

import httpx
import jwt
import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.main import app
from app.routers import sso

# 期望值硬编码在本文件（本项目铁律：不从实现 import 常量当基准）
_INVALID_MSG = "凭证无效或已过期"
_V1_SECRET = "test-sso-disarm-v1-secret-0123456789abcdef"


@pytest.fixture(autouse=True)
def _isolate_sso_state():
    """隔离模块级 jti/JWKS 缓存 + 每用例建表/清表（照抄 test_u0a 夹具惯例）。

    🔴 TestClient 不进 with 块 → lifespan 不跑 → 无人 create_all；反向对照的
    302 路径会真走 _resolve_or_create_user 建号，表不存在即 500（镜像复验实证）。
    401 用例在验签段就被拒碰不到 DB，但统一建表/清表让三用例世界一致。
    """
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
    yield
    sso._USED_JTIS.clear()
    sso._JWK_CACHE.clear()


def _v1_ticket() -> str:
    """claims 完全合法的 v1 票：任何一步校验都挑不出错，唯一「错」是不该被咨询。"""
    now = int(time.time())
    return jwt.encode(
        {
            "typ": "sso-launch",
            "sub": "sso-disarm-probe",
            "username": "sso-disarm-probe",
            "role": "admin",
            "app": "beidou",
            "iat": now,
            "exp": now + 120,
            "jti": f"disarm-{uuid.uuid4().hex}",
        },
        _V1_SECRET,
        algorithm="HS256",
    )


def _jwks_mode(monkeypatch, *, jwks):
    """攻击面场景：JWKS 与 v1 secret **同时**在配置里；JWKS 拉取打桩（零网络）。"""
    monkeypatch.setattr(settings, "tiangong_jwks_url", "http://tiangong.invalid/jwks")
    monkeypatch.setattr(settings, "tiangong_sso_secret", _V1_SECRET)
    monkeypatch.setattr(sso, "_fetch_jwks_sync", lambda url: jwks())


def test_jwks_mode_valid_v1_ticket_must_401(monkeypatch, caplog):
    """核心判据：JWKS 模式下 v2 失败（kid 未命中 → PyJWTError）→ 401，绝不落 v1。"""
    _jwks_mode(monkeypatch, jwks=lambda: {"keys": []})
    with caplog.at_level(logging.WARNING, logger="beidou.sso"):
        resp = TestClient(app, raise_server_exceptions=False).get(
            f"/sso/launch?token={_v1_ticket()}", follow_redirects=False
        )
    assert resp.status_code == 401, f"期望 401 fail-closed，实得 {resp.status_code}"
    assert resp.json() == {"detail": _INVALID_MSG}
    assert any("无效票" in r.getMessage() for r in caplog.records), "日志应注明无效票原因"


def test_jwks_network_failure_must_401_not_v1(monkeypatch, caplog):
    """JWKS 拉取网络故障 → 同样 401 fail-closed，绝不落 v1（原洞形状之一）。"""

    def _boom(url):
        raise httpx.ConnectError("jwks unreachable")

    _jwks_mode(monkeypatch, jwks=_boom)
    with caplog.at_level(logging.WARNING, logger="beidou.sso"):
        resp = TestClient(app, raise_server_exceptions=False).get(
            f"/sso/launch?token={_v1_ticket()}", follow_redirects=False
        )
    assert resp.status_code == 401, f"网络故障也必须 401，实得 {resp.status_code}"
    assert resp.json() == {"detail": _INVALID_MSG}
    assert any("JWKS" in r.getMessage() for r in caplog.records), "日志应注明 JWKS 故障原因"


def test_no_jwks_v1_still_works(monkeypatch):
    """反向对照：未配 JWKS 时 v1 通道保持原样（合法 v1 票 → 302）。

    证明本修复只改「何时允许 v1」，未动 v1 线格式、未打死纯 v1 部署。
    """
    monkeypatch.setattr(settings, "tiangong_jwks_url", "")
    monkeypatch.setattr(settings, "tiangong_sso_secret", _V1_SECRET)
    resp = TestClient(app, raise_server_exceptions=False).get(
        f"/sso/launch?token={_v1_ticket()}", follow_redirects=False
    )
    assert resp.status_code == 302, f"纯 v1 部署不应受影响，实得 {resp.status_code}"
    assert resp.headers["location"].startswith("/?sso_token=")
