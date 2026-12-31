"""批次五 t7：创作总览仪表盘——Novel 完本目标两列 + stats/overview 端点。

语义核实（读码取证，2026-12-31）：
- novels.update（routers/novels.py::update_novel）是**全字段覆盖**：
  ``for key, value in data.model_dump().items(): setattr(novel, key, value)``——
  NovelIn 每个字段都有默认值，PUT 漏发的字段会被重置为该默认值（title 除外，必填）。
  本文件 C 组的 update 用例钉住这个语义：PUT 不带 planned_* 会把它们清成 None——
  这就是前端保存目标必须"先 GET 全量再合并"的原因（见 OverviewCards.saveGoals）。
- 总字数口径沿用 novels.py::_with_stats 的现有口径：``sum(Chapter.word_count)``（coalesce 0），
  不另造第二套。
- 日均字速口径复用 daily 端点（routers/stats.py::daily_stats）的数据源：WritingStat 行、
  北京时间日期。窗口 = 今天-6..今天（北京）；日均 = 窗口内总字数 / 有记录的实际天数
  （"不足 7 天按实际天数算"；0 天 = 0）。
- projection 只在 planned_chapters 与 planned_words 都非 NULL 且日均 > 0 时计算：
  剩余字数 = max(planned_words - total_words, 0)，天数 = ceil(剩余/日均)，
  finish_date = 北京今天 + 天数。绝不编造日期：缺目标 → "数据积累中"，
  有目标但日均 0 → "日均字速不足"。

分组：
A 组（迁移幂等）：临时文件 sqlite 建旧版 novels 表，直调 db._ensure_column 补
   planned_chapters/planned_words（裸 INTEGER 可空，仿 t1 foreshadowings 口径），
   仿 test_b1/test_b6 B 组。
B 组（ORM）：内存 SQLite，planned 字段缺省 None / 带值读写精确，仿 test_b1 A 组。
C 组（API）：内存 SQLite + dependency_overrides 走真实路由栈，仿 test_b2/test_b6 C 组；
   覆盖 In/Out 缺省、全量覆盖语义、overview 精确断言、projection 六路径（双目标有字速 /
   未填目标 / 日均 0 / 剩余归零 / 只填字数 / 只填章数——后两条是变异自证补的绊马索，
   防"双目标"条件被改松成单目标后单目标中间态被误判为可预测）、归属守卫。
"""

from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db import _ensure_column
from app.deps import get_current_user, get_db
from app.main import app
from app.models import Base, Chapter, Novel, User, WritingStat

_BJ = timezone(timedelta(hours=8))


def _bj_today():
    return datetime.now(_BJ).date()


def _bj_date(offset_days: int) -> str:
    return (_bj_today() + timedelta(days=offset_days)).isoformat()


# ---------- A 组：迁移幂等（仿 test_b1/test_b6 B 组） ----------


@pytest.mark.asyncio
async def test_ensure_column_planned_adds_and_is_idempotent(tmp_path):
    """旧版 novels 表补 planned 两列：加列成功 + 重复调用不炸 + 旧列一个不少。

    definition 照 db.py 现有 t1/t6 条目风格：可空目标列用裸 INTEGER
    （ALTER TABLE ADD COLUMN 不支持外键子句，可空列无需 DEFAULT，与
    foreshadowings.planted_chapter_id 同口径）；存量行读 NULL = 未填目标。
    """
    db_path = tmp_path / "legacy-novels.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "CREATE TABLE novels ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "user_id INTEGER NOT NULL, "
                "title VARCHAR(200) NOT NULL, "
                "author VARCHAR(100), "
                "description TEXT, "
                "genre VARCHAR(50), "
                "status VARCHAR(20), "
                "cover_color VARCHAR(20), "
                "created_at DATETIME NOT NULL, "
                "updated_at DATETIME NOT NULL"
                ")"
            )
        )
    async with engine.begin() as conn:
        await _ensure_column(conn, "novels", "planned_chapters", "INTEGER")
        await _ensure_column(conn, "novels", "planned_words", "INTEGER")
        # 幂等：重复调用必须安静通过（PRAGMA 探测到列已存在即跳过）
        await _ensure_column(conn, "novels", "planned_chapters", "INTEGER")
        await _ensure_column(conn, "novels", "planned_words", "INTEGER")
        rows = (await conn.execute(text("PRAGMA table_info(novels)"))).fetchall()
        await conn.execute(
            text(
                "INSERT INTO novels (user_id, title, author, description, genre, status, "
                "cover_color, created_at, updated_at) "
                "VALUES (1, '旧书', '', '', '', '连载中', '#004EFF', '2026-01-01', '2026-01-01')"
            )
        )
        legacy = (
            await conn.execute(text("SELECT planned_chapters, planned_words FROM novels WHERE title = '旧书'"))
        ).fetchall()
    await engine.dispose()

    names = [r[1] for r in rows]
    assert "planned_chapters" in names
    assert "planned_words" in names
    for legacy_col in ("id", "user_id", "title", "author", "description", "genre", "status", "cover_color", "created_at", "updated_at"):
        assert legacy_col in names
    # 存量行补列后两列读 NULL（NULL = 未填目标）
    assert legacy[0][0] is None
    assert legacy[0][1] is None


# ---------- B 组：ORM（仿 test_b1/test_b6 A 组） ----------


@pytest_asyncio.fixture
async def sl():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.mark.asyncio
async def test_planned_fields_default_to_none(sl):
    """不传 planned 建书 → 两字段缺省 None（存量/缺省形状）。"""
    async with sl() as db:
        owner = User(username="b7-orm-owner", password_hash="x")
        db.add(owner)
        await db.flush()
        novel = Novel(user_id=owner.id, title="B7缺省书")
        db.add(novel)
        await db.commit()
        novel_id = novel.id

    async with sl() as db:
        novel = await db.get(Novel, novel_id)
        assert novel is not None
        assert novel.planned_chapters is None
        assert novel.planned_words is None


@pytest.mark.asyncio
async def test_planned_fields_roundtrip(sl):
    """带值创建/更新 → 读回精确一致。"""
    async with sl() as db:
        owner = User(username="b7-orm-owner2", password_hash="x")
        db.add(owner)
        await db.flush()
        novel = Novel(user_id=owner.id, title="B7目标书", planned_chapters=120, planned_words=600_000)
        db.add(novel)
        await db.commit()
        novel_id = novel.id

    async with sl() as db:
        novel = await db.get(Novel, novel_id)
        assert novel is not None
        assert novel.planned_chapters == 120
        assert novel.planned_words == 600_000
        # 更新改值，读回精确
        novel.planned_chapters = 200
        novel.planned_words = 1_000_000
        await db.commit()

    async with sl() as db:
        novel = await db.get(Novel, novel_id)
        assert novel is not None
        assert novel.planned_chapters == 200
        assert novel.planned_words == 1_000_000


# ---------- C 组：API（仿 test_b2/test_b6 的依赖覆盖模式） ----------


class _AnonUser:
    """E2E 依赖覆盖用的轻量用户替身：与 test_settings_recycle / test_b2 / test_b6 同款。"""

    def __init__(self, user_id: int, role: str = "author"):
        self.id = user_id
        self.role = role


async def _make_world(title: str = "B7API书"):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    SL = async_sessionmaker(engine, expire_on_commit=False)
    async with SL() as s:
        owner = User(username="b7-api-owner", password_hash="x", role="author")
        s.add(owner)
        await s.flush()
        novel = Novel(user_id=owner.id, title=title)
        s.add(novel)
        await s.commit()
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
    yield novel_id, SL
    app.dependency_overrides.pop(get_db, None)
    app.dependency_overrides.pop(get_current_user, None)
    await engine.dispose()


def _novel_payload(**overrides):
    """与 NovelIn 字段一一对应的完整载荷（update 是全字段覆盖，漏发即重置——故发全量）。"""
    payload = {
        "title": "B7API书",
        "author": "作者甲",
        "description": "简介",
        "genre": "玄幻",
        "status": "连载中",
        "cover_color": "#004EFF",
        "daily_goal": 100,
    }
    payload.update(overrides)
    return payload


@pytest.mark.asyncio
async def test_api_novel_out_carries_planned_defaults(api_world):
    """Out 模型带 planned 两字段且缺省 null（老客户端/老数据形状）。"""
    novel_id, _SL = api_world
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        resp = await client.get(f"/api/novels/{novel_id}")
        assert resp.status_code == 200, resp.text
        body = resp.json()
    assert body["planned_chapters"] is None
    assert body["planned_words"] is None


@pytest.mark.asyncio
async def test_api_update_planned_roundtrip_and_overwrite_semantics(api_world):
    """PUT 带 planned → 精确读回；PUT 不带 planned → 清成 None（钉住全字段覆盖语义）。

    第二段不是缺陷展示，是**语义存证**：novels.update 的现有风格就是全字段覆盖
    （model_dump 后逐键 setattr），planned 跟随该语义。前端保存目标必须
    GET 全量再合并（见 OverviewCards.saveGoals），否则会把没显示的字段清掉。
    """
    novel_id, _SL = api_world
    url = f"/api/novels/{novel_id}"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        resp = await client.put(url, json=_novel_payload(planned_chapters=150, planned_words=750_000))
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["planned_chapters"] == 150
        assert body["planned_words"] == 750_000
        # 不带 planned 的更新：两字段被覆盖为 None（现有全字段覆盖语义的跟随）
        resp2 = await client.put(url, json=_novel_payload())
        assert resp2.status_code == 200, resp2.text
        body2 = resp2.json()
    assert body2["planned_chapters"] is None
    assert body2["planned_words"] is None
    # 其他字段不受这两轮影响（覆盖语义下发全量即保全）
    assert body2["title"] == "B7API书"
    assert body2["daily_goal"] == 100


async def _seed_overview_world(SL, novel_id: int):
    """造 3 章（不同 status/word_count）+ 近 3 天各 3000 字的 WritingStat。"""
    async with SL() as s:
        s.add(Chapter(novel_id=novel_id, title="章一", content="<p>一</p>", word_count=1000, status="draft", sort_order=0))
        s.add(Chapter(novel_id=novel_id, title="章二", content="<p>二</p>", word_count=2000, status="writing", sort_order=1))
        s.add(Chapter(novel_id=novel_id, title="章三", content="<p>三</p>", word_count=3000, status="done", sort_order=2))
        for offset in (0, -1, -2):
            s.add(WritingStat(novel_id=novel_id, date=_bj_date(offset), words=3000))
        await s.commit()


@pytest.mark.asyncio
async def test_api_overview_status_groups_and_total_words(api_world):
    """overview：3 章分组计数精确 + 总字数 = Chapter.word_count 求和（6000）。"""
    novel_id, SL = api_world
    await _seed_overview_world(SL, novel_id)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        resp = await client.get(f"/api/novels/{novel_id}/stats/overview")
        assert resp.status_code == 200, resp.text
        body = resp.json()
    assert body["status_groups"] == {"draft": 1, "writing": 1, "done": 1}
    assert body["total_words"] == 6000
    assert body["daily_avg_7d"] == 3000.0  # 近 3 天 ×3000，按实际 3 天算日均


@pytest.mark.asyncio
async def test_api_overview_projection_with_goal_and_rate(api_world):
    """填了目标 + 有字速 → 精确 projection：剩余/日均 ceil 天，finish = 北京今天 + N 天。

    remaining = 100000 - 6000 = 94000；avg = 3000.0；days = ceil(94000/3000) = 32。
    """
    novel_id, SL = api_world
    async with SL() as s:
        novel = await s.get(Novel, novel_id)
        novel.planned_chapters = 100
        novel.planned_words = 100_000
        await s.commit()
    await _seed_overview_world(SL, novel_id)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        resp = await client.get(f"/api/novels/{novel_id}/stats/overview")
        assert resp.status_code == 200, resp.text
        body = resp.json()
    proj = body["projection"]
    assert proj is not None
    assert proj["remaining_words"] == 94_000
    assert proj["days"] == 32
    assert proj["finish_date"] == (_bj_today() + timedelta(days=32)).isoformat()
    assert body["projection_hint"] is None


@pytest.mark.asyncio
async def test_api_overview_projection_remaining_clamped_at_zero(api_world):
    """已写超目标（total > planned）→ 剩余按 0 → days=0 → finish_date = 今天。绝不回吐负数。"""
    novel_id, SL = api_world
    async with SL() as s:
        novel = await s.get(Novel, novel_id)
        novel.planned_chapters = 10
        novel.planned_words = 1_000
        await s.commit()
        s.add(Chapter(novel_id=novel_id, title="章一", content="<p>x</p>", word_count=5000, status="done", sort_order=0))
        s.add(WritingStat(novel_id=novel_id, date=_bj_date(0), words=3000))
        await s.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        resp = await client.get(f"/api/novels/{novel_id}/stats/overview")
        assert resp.status_code == 200, resp.text
        body = resp.json()
    proj = body["projection"]
    assert proj is not None
    assert proj["remaining_words"] == 0
    assert proj["days"] == 0
    assert proj["finish_date"] == _bj_today().isoformat()


@pytest.mark.asyncio
async def test_api_overview_projection_no_goal_hint(api_world):
    """未填目标（哪怕有字速）→ projection null + "数据积累中"。诚实边界：不编造日期。"""
    novel_id, SL = api_world
    await _seed_overview_world(SL, novel_id)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        resp = await client.get(f"/api/novels/{novel_id}/stats/overview")
        assert resp.status_code == 200, resp.text
        body = resp.json()
    assert body["projection"] is None
    assert body["projection_hint"] == "数据积累中"


@pytest.mark.asyncio
async def test_api_overview_projection_only_words_filled_hint(api_world):
    """只填 planned_words（planned_chapters=None）→ 单目标中间态不算预测：null + "数据积累中"。

    绊马索（为何故意如此）：当前正确性由 ``and`` 的左腿保证。评审变异实验实证——把
    stats.py 的双目标条件改松成只查 planned_words 时，原有 4 条 projection 用例全部
    存活，本用例必须红。别把输入换成"双目标齐全"让这条静默通过。
    """
    novel_id, SL = api_world
    async with SL() as s:
        novel = await s.get(Novel, novel_id)
        novel.planned_words = 100_000
        await s.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        resp = await client.get(f"/api/novels/{novel_id}/stats/overview")
        assert resp.status_code == 200, resp.text
        body = resp.json()
    assert body["projection"] is None
    assert body["projection_hint"] == "数据积累中"


@pytest.mark.asyncio
async def test_api_overview_projection_only_chapters_filled_hint(api_world):
    """只填 planned_chapters（planned_words=None）→ 同上：null + "数据积累中"。

    绊马索（对称腿）：守 ``and`` 的右腿——把条件改松成只查 planned_chapters 的对称
    变异同样会让本用例红（hint 从"数据积累中"变成"日均字速不足"）。两腿各有一条，
    任何一条被拆都立刻变红。
    """
    novel_id, SL = api_world
    async with SL() as s:
        novel = await s.get(Novel, novel_id)
        novel.planned_chapters = 100
        await s.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        resp = await client.get(f"/api/novels/{novel_id}/stats/overview")
        assert resp.status_code == 200, resp.text
        body = resp.json()
    assert body["projection"] is None
    assert body["projection_hint"] == "数据积累中"


@pytest.mark.asyncio
async def test_api_overview_projection_goal_but_zero_rate_hint(api_world):
    """填了目标但窗口内 0 天记录 → 日均 0 → projection null + "日均字速不足"。"""
    novel_id, SL = api_world
    async with SL() as s:
        novel = await s.get(Novel, novel_id)
        novel.planned_chapters = 100
        novel.planned_words = 100_000
        await s.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        resp = await client.get(f"/api/novels/{novel_id}/stats/overview")
        assert resp.status_code == 200, resp.text
        body = resp.json()
    assert body["daily_avg_7d"] == 0
    assert body["projection"] is None
    assert body["projection_hint"] == "日均字速不足"


@pytest.mark.asyncio
async def test_api_overview_daily_avg_uses_actual_days_not_seven(api_world):
    """不足 7 天按实际天数算：窗口内仅 2 天有记录（各 1000）→ 日均 1000.0，不是 2000/7。"""
    novel_id, SL = api_world
    async with SL() as s:
        s.add(Chapter(novel_id=novel_id, title="章一", content="<p>x</p>", word_count=500, status="draft", sort_order=0))
        s.add(WritingStat(novel_id=novel_id, date=_bj_date(0), words=1000))
        s.add(WritingStat(novel_id=novel_id, date=_bj_date(-1), words=1000))
        await s.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        resp = await client.get(f"/api/novels/{novel_id}/stats/overview")
        assert resp.status_code == 200, resp.text
        body = resp.json()
    assert body["daily_avg_7d"] == 1000.0
    assert body["status_groups"] == {"draft": 1}
    assert body["total_words"] == 500


@pytest.mark.asyncio
async def test_api_overview_empty_novel(api_world):
    """无章节无记录的新书：分组空、总字 0、日均 0；没目标 → "数据积累中"。"""
    novel_id, _SL = api_world
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        resp = await client.get(f"/api/novels/{novel_id}/stats/overview")
        assert resp.status_code == 200, resp.text
        body = resp.json()
    assert body["status_groups"] == {}
    assert body["total_words"] == 0
    assert body["daily_avg_7d"] == 0
    assert body["projection"] is None
    assert body["projection_hint"] == "数据积累中"


@pytest.mark.asyncio
async def test_api_overview_guard_other_user_404(api_world):
    """归属守卫：别的用户访问 overview → 404 "作品不存在"（同款 get_owned_novel 语义）。"""
    novel_id, SL = api_world
    async with SL() as s:
        stranger = User(username="b7-stranger", password_hash="x", role="author")
        s.add(stranger)
        await s.commit()

    async def _override_db():
        async with SL() as ss:
            yield ss

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = lambda: _AnonUser(user_id=stranger.id, role="author")
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
            resp = await client.get(f"/api/novels/{novel_id}/stats/overview")
            assert resp.status_code == 404, resp.text
            assert resp.json()["detail"] == "作品不存在"
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_user, None)
