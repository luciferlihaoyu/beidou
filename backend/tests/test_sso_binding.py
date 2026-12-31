"""t2-sso-sub-binding：外部身份按 sub 稳定绑定（审计：用户名绑定可撞名串户）。

判据（形状事实，锚定 backend/app/routers/sso.py::_resolve_or_create_user）：
- 先按 sso_sub == sub 查：命中即用（同外部身份复登，不建新号）。
- 未命中按 username 查：
  - 已有账号且 sso_sub 非空且 ≠ 本次 sub → 401 {"detail":"凭证无效或已过期"}
    （username 撞名但属另一外部身份，绝不共享本地账号——修复前两个不同
    外部用户报同一 username 会共享同一本地账号，审计定级 high）；
  - 已有账号且 sso_sub 为空（存量老用户首登）→ 回填 sso_sub 后使用；
- 两者皆无 → 建新号：sso_sub=sub，role 仅建号时采信 payload（v1 不做角色同步）。

payload 直接按函数入参契约构造（路由层已保证 sub 非空），经真实
AsyncSession 内存库调用 `_resolve_or_create_user`——与 HTTP 层同一逻辑路径。

异步执行循仓库既有惯例（test_a1_sqlite_concurrency.py 同款）：测试函数保持
同步、协程经 ``asyncio.run()`` 包裹——**不依赖 pytest_asyncio**（beidou 运行
镜像未装该包，收集即 ModuleNotFoundError；pytest+fastapi+sqlalchemy+aiosqlite
镜像内已实证可用）。

⚠️ 本容器（dsh-lingxiao）无 fastapi/sqlalchemy：本文件**留待 beidou 镜像内
验证**（conftest.py 环境准备已就绪，
`pytest backend/tests/test_sso_binding.py` 单文件即可跑）。
"""

import asyncio

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models import Base, User
from app.routers.sso import _resolve_or_create_user

# 期望值硬编码在本文件（本项目铁律：不从实现 import 常量当基准）
_INVALID_MSG = "凭证无效或已过期"


def _run(coro):
    return asyncio.run(coro)


def _fresh_db() -> tuple[async_sessionmaker, object]:
    """独立内存库（create_all 直接带新列，覆盖新库迁移口径）。

    返回 (sessionmaker, engine)；用例结束须 ``_run(engine.dispose())``。
    """
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")

    async def _create():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    _run(_create())
    return async_sessionmaker(engine, expire_on_commit=False), engine


async def _make_local_user(sl: async_sessionmaker, username: str, role: str = "author") -> User:
    """造一个本地密码账号（模拟存量用户，sso_sub 为 NULL）。"""
    async with sl() as db:
        user = User(username=username, password_hash="pw-hash", role=role)
        db.add(user)
        await db.commit()
        await db.refresh(user)
        return user


async def _get_user_by_username(sl: async_sessionmaker, username: str) -> User | None:
    """新 session 重查：走真查库，不读调用方内存对象。"""
    async with sl() as db:
        result = await db.execute(select(User).where(User.username == username))
        return result.scalar_one_or_none()


def _payload(sub: str, username: str | None = None, role: str = "author") -> dict:
    """SSO 票 payload（路由校验后的形状：sub 必非空）。"""
    return {"sub": sub, "username": username, "role": role}


async def _resolve(sl: async_sessionmaker, payload: dict) -> User:
    """经真实 AsyncSession 调被测函数（与 HTTP 层同一逻辑路径）。"""
    async with sl() as db:
        return await _resolve_or_create_user(db, payload)


def test_username_collision_different_sub_must_401():
    """核心判据：username 已被另一外部身份绑定 → 不同 sub 必须 401，不共享账号。

    修复前的洞形状：两个不同外部用户（不同 sub）报同一 username 会共享
    同一本地账号（串户）。修复后第二个 sub 一律 401。
    """
    sl, engine = _fresh_db()

    async def go():
        await _make_local_user(sl, "alice")
        # 外部身份 sub-A 首登回填绑定
        user_a = await _resolve(sl, _payload("sub-A", "alice", "author"))
        assert user_a.sso_sub == "sub-A"
        # 另一外部身份 sub-B 报同一 username → 401（防撞名接管/串户）
        with pytest.raises(HTTPException) as exc:
            await _resolve(sl, _payload("sub-B", "alice", "author"))
        assert exc.value.status_code == 401, f"期望 401，实得 {exc.value.status_code}"
        assert exc.value.detail == _INVALID_MSG
        # 账号绑定未被 second sub 改动
        row = await _get_user_by_username(sl, "alice")
        assert row.sso_sub == "sub-A", "撞名 401 后原账号绑定不得被改动"

    try:
        _run(go())
    finally:
        _run(engine.dispose())


def test_legacy_user_backfills_sso_sub():
    """存量老用户（sso_sub 为空）首次 SSO 登录 → 回填绑定后使用，不建新号。"""
    sl, engine = _fresh_db()

    async def go():
        legacy = await _make_local_user(sl, "bob", role="author")
        assert legacy.sso_sub is None
        user = await _resolve(sl, _payload("sub-bob", "bob", "author"))
        assert user.id == legacy.id, "老用户首登必须复用原账号，不得另建"
        assert user.sso_sub == "sub-bob", "首登必须回填 sso_sub 完成绑定"
        # 绑定持久化到库
        row = await _get_user_by_username(sl, "bob")
        assert row.sso_sub == "sub-bob"
        # 角色保持原值（不因 SSO 登录同步角色）
        assert row.role == "author"

    try:
        _run(go())
    finally:
        _run(engine.dispose())


def test_same_sub_relogin_binds_same_account():
    """同 sub 复登 → 稳定命中同一账号，不建新号、不回退按 username 另立门户。"""
    sl, engine = _fresh_db()

    async def go():
        first = await _resolve(sl, _payload("sub-carol", "carol", "author"))
        # 复登：即使报不同 username，sub 命中仍返回同一账号
        second = await _resolve(sl, _payload("sub-carol", "carol-renamed", "author"))
        assert second.id == first.id, "同 sub 必须命中同一本地账号"
        assert second.sso_sub == "sub-carol"
        async with sl() as db:
            rows = (await db.execute(select(User))).scalars().all()
        assert len(rows) == 1, f"复登不得建新号，实得 {len(rows)} 个账号"

    try:
        _run(go())
    finally:
        _run(engine.dispose())


def test_new_account_trusts_role_from_payload():
    """两者皆无 → 建新号：sso_sub=sub，role 仅建号时采信 payload（admin 映射保留）。"""
    sl, engine = _fresh_db()

    async def go():
        admin = await _resolve(sl, _payload("sub-chief", "chief", "admin"))
        assert admin.role == "admin", "建号时 role=admin 应采信 payload"
        assert admin.sso_sub == "sub-chief"
        assert admin.password_hash == "!", "SSO 建号仍置不可验证占位符（不能走密码登录）"
        author = await _resolve(sl, _payload("sub-peer", "peer", "author"))
        assert author.role == "author", "非 admin 一律 author"
        # 复登改报 role=admin 不得提权（role 只在建号时采信）
        again = await _resolve(sl, _payload("sub-peer", "peer", "admin"))
        assert again.id == author.id
        assert again.role == "author", "已存在用户不得因复登 payload 更新角色"

    try:
        _run(go())
    finally:
        _run(engine.dispose())
