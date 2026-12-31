"""批次五 t6：世界观年代字段 + 大事时间轴——WorldviewEntry 新增 era 列 + 列表排序。

排序现状核实（settings.py::list_worldview）：原排序 = ``order_by(WorldviewEntry.id)``
纯 id 升序，后端**没有** category 分组（分组是前端 NovelSettings.tsx 用
WORLDVIEW_CATEGORIES.map(...filter) 做的，filter 保持数组顺序，组内顺序 = 后端返回顺序）。

最终排序规则：``ORDER BY (era == ""), era, id`` —— era 非空按字符串升序在前、
空 era 排最后、同 era 内按 id 升序稳定（保留原 id 稳定语义）；前端分组照旧由
filter 保序承接，组内即此顺序。

A 组（ORM 字段可读写）：内存 SQLite + async session fixture，仿 test_b1。
B 组（迁移幂等）：临时文件 sqlite 建旧版 worldview_entries 表，直调 db._ensure_column
补 era，断言 PRAGMA 出列且重复调用不炸，仿 test_b1 B 组。
C 组（API）：内存 SQLite + dependency_overrides 走真实路由栈，仿 test_b2；
覆盖带 era 精确回读 / 不传 era 向后兼容落 "" / 排序（升序 + 空最后 + 同 era 内 id 稳定）。
"""

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.routers.settings as st_mod
from app.db import _ensure_column
from app.deps import get_current_user, get_db
from app.main import app
from app.models import Base, Novel, User, WorldviewEntry

_WV_URL = "/api/novels/{nid}/settings/worldview"


# ---------- A 组：ORM ----------


@pytest_asyncio.fixture
async def sl():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.mark.asyncio
async def test_era_roundtrip(sl):
    """era 写入读回精确一致。"""
    async with sl() as db:
        owner = User(username="b6-owner", password_hash="x")
        db.add(owner)
        await db.flush()
        novel = Novel(user_id=owner.id, title="[AI]B6年代测试书")
        db.add(novel)
        await db.flush()
        wv = WorldviewEntry(novel_id=novel.id, category="历史", title="龙脉断流", era="太古三年", content="龙门山脉一夜断裂")
        db.add(wv)
        await db.commit()
        wv_id = wv.id

    async with sl() as db:
        wv = await db.get(WorldviewEntry, wv_id)
        assert wv is not None
        assert wv.era == "太古三年"


@pytest.mark.asyncio
async def test_era_defaults_to_empty(sl):
    """不传 era 建条目 → 模型 default 落 ""（存量/缺省形状）。"""
    async with sl() as db:
        owner = User(username="b6-owner2", password_hash="x")
        db.add(owner)
        await db.flush()
        novel = Novel(user_id=owner.id, title="[AI]B6书二")
        db.add(novel)
        await db.flush()
        wv = WorldviewEntry(novel_id=novel.id, category="地理", title="雾隐泽")
        db.add(wv)
        await db.commit()
        wv_id = wv.id

    async with sl() as db:
        wv = await db.get(WorldviewEntry, wv_id)
        assert wv is not None
        assert wv.era == ""


# ---------- B 组：迁移幂等（仿 test_b1 B 组） ----------


@pytest.mark.asyncio
async def test_ensure_column_era_adds_and_is_idempotent(tmp_path):
    """旧版 worldview_entries 表补 era：加列成功 + 重复调用不炸 + 旧列一个不少。

    definition 照 db.py 现有条目风格（TEXT NOT NULL DEFAULT ''），与模型
    ``era: Mapped[str] = mapped_column(String(50), default="")`` 的存量行降级口径一致。
    """
    db_path = tmp_path / "legacy-worldview.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "CREATE TABLE worldview_entries ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "novel_id INTEGER NOT NULL, "
                "category VARCHAR(50) NOT NULL, "
                "title VARCHAR(200) NOT NULL, "
                "content TEXT, "
                "created_at DATETIME NOT NULL"
                ")"
            )
        )
    async with engine.begin() as conn:
        await _ensure_column(conn, "worldview_entries", "era", "TEXT NOT NULL DEFAULT ''")
        # 幂等：第二次调用必须安静通过（PRAGMA 探测到列已存在即跳过）
        await _ensure_column(conn, "worldview_entries", "era", "TEXT NOT NULL DEFAULT ''")
        rows = (await conn.execute(text("PRAGMA table_info(worldview_entries)"))).fetchall()
        # 存量行补列后读到默认值 ""
        await conn.execute(
            text("INSERT INTO worldview_entries (novel_id, category, title, content, created_at) VALUES (1, '历史', '旧条目', '', '2026-01-01')")
        )
        legacy = (await conn.execute(text("SELECT era FROM worldview_entries WHERE title = '旧条目'"))).fetchall()
    await engine.dispose()

    names = [r[1] for r in rows]
    assert "era" in names
    for legacy_col in ("id", "novel_id", "category", "title", "content", "created_at"):
        assert legacy_col in names
    assert legacy[0][0] == ""


# ---------- C 组：API（仿 test_b2 的依赖覆盖模式） ----------


class _AnonUser:
    """E2E 依赖覆盖用的轻量用户替身：与 test_settings_recycle / test_b2 同款。"""

    def __init__(self, user_id: int, role: str = "author"):
        self.id = user_id
        self.role = role


async def _make_world():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    SL = async_sessionmaker(engine, expire_on_commit=False)
    async with SL() as s:
        owner = User(username="b6-api-owner", password_hash="x", role="author")
        s.add(owner)
        await s.flush()
        novel = Novel(user_id=owner.id, title="B6API书")
        s.add(novel)
        await s.commit()
        await s.refresh(novel)
        return engine, SL, owner.id, novel.id


@pytest_asyncio.fixture
async def api_world():
    engine, SL, owner_id, novel_id = await _make_world()

    async def _override_db():
        async with SL() as ss:
            yield ss

    def _override_user():
        return _AnonUser(user_id=owner_id, role="author")

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = _override_user
    yield novel_id
    app.dependency_overrides.pop(get_db, None)
    app.dependency_overrides.pop(get_current_user, None)
    await engine.dispose()


@pytest.mark.asyncio
async def test_api_create_with_era_roundtrip(api_world):
    """POST 带 era → GET 返回精确值。"""
    novel_id = api_world
    url = _WV_URL.format(nid=novel_id)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        resp = await client.post(url, json={"category": "历史", "title": "开国大典", "content": "新朝立", "era": "开朝300年"})
        assert resp.status_code == 200, resp.text
        assert resp.json()["era"] == "开朝300年"
        listing = (await client.get(url)).json()
    assert listing[0]["era"] == "开朝300年"


@pytest.mark.asyncio
async def test_api_create_without_era_backward_compatible(api_world):
    """不传 era 的创建/更新与旧行为一致：era 落 ""（Out 必有值）。"""
    novel_id = api_world
    url = _WV_URL.format(nid=novel_id)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        resp = await client.post(url, json={"category": "规则", "title": "灵气潮汐"})
        assert resp.status_code == 200, resp.text
        assert resp.json()["era"] == ""
        item_id = resp.json()["id"]
        # 更新不带 era：era 维持 ""（向后兼容）
        upd = await client.put(f"{url}/{item_id}", json={"category": "规则", "title": "灵气潮汐·修订"})
        assert upd.status_code == 200, upd.text
        assert upd.json()["era"] == ""
        listing = (await client.get(url)).json()
    assert listing[0]["era"] == ""


@pytest.mark.asyncio
async def test_api_list_sorts_era_asc_empty_last_stable(api_world):
    """列表排序：era 字符串升序在前、空 era 排最后、同 era 内按 id 升序稳定。

    造 4 条（id 递增）：era = 开朝 / 太古 / "" / 太古。
    字符串升序 "太古" < "开朝"（unicode 码点 592A < 5F00），故预期顺序：
    [太古·甲(id2), 太古·乙(id4), 开朝(id1), 空(id3)]。
    """
    novel_id = api_world
    url = _WV_URL.format(nid=novel_id)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        for payload in (
            {"category": "历史", "title": "开朝·奠基", "era": "开朝"},
            {"category": "历史", "title": "太古·甲", "era": "太古"},
            {"category": "地理", "title": "无年代·山", "era": ""},
            {"category": "规则", "title": "太古·乙", "era": "太古"},
        ):
            resp = await client.post(url, json=payload)
            assert resp.status_code == 200, resp.text
        listing = (await client.get(url)).json()
    assert [item["era"] for item in listing] == ["太古", "太古", "开朝", ""]
    assert [item["title"] for item in listing] == ["太古·甲", "太古·乙", "开朝·奠基", "无年代·山"]
