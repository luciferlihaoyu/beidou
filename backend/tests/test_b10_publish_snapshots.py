"""批次五 t10：发布数据快照——PublishSnapshot 新表（同书同日唯一）+ 四端点。

对应实现：
- models.py 新增 PublishSnapshot：(novel_id, recorded_date) 联合唯一用
  UniqueConstraint（models.py 复合唯一既有先例：WritingStat / WritingHourlyStat /
  AIConfig 的 __table_args__ 写法；PublishPlan 的列级 unique=True 只适用单列场景）。
  端点层在 add 之前查重给 422（友好文案），约束本身作最后防线兜底。
  新表由 db.init_db 的 create_all 自动建（t8/t9 同口径，无需 _ensure_column）。
- settings.py 四端点（/api/novels/{novel_id}/settings/publish-snapshots）：
  - GET 列表：recorded_date 升序（旧→新，前端环比增量直接相邻相减）；
  - POST：reads/comments/favorites ≥0、score 可空（填了须 0~10，浮点也拦）、
    recorded_date 合法日期；同书同日已有 → 422"当日已有记录，请在原记录上修改"
    （校验在 add 之前，失败不落行）；
  - PUT /{item_id}：局部更新（model_fields_set，照 t8/t9 先例），显式传 score=null
    清空评分；改 recorded_date 撞同书另一条 → 422；别书 item → 404；
  - DELETE /{item_id}：别书 item → 404。

范式沿用 tests/test_b9_publish_plan.py：内存 SQLite + dependency_overrides[get_db]
+ dependency_overrides[get_current_user] 注入 _AnonUser 替身，走真实路由栈，不经 JWT。
"""

from datetime import date

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.deps import get_current_user, get_db
from app.main import app
from app.models import Base, Novel, PublishSnapshot, User

_PS_URL = "/api/novels/{nid}/settings/publish-snapshots"


class _AnonUser:
    """E2E 依赖覆盖用的轻量用户替身：与 test_b8/test_b9 同款。"""

    def __init__(self, user_id: int, role: str = "author"):
        self.id = user_id
        self.role = role


async def _make_world():
    """建双用户双书世界：owner 拥有 novel_a，stranger 拥有 novel_b。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    SL = async_sessionmaker(engine, expire_on_commit=False)
    async with SL() as s:
        owner = User(username="b10-owner", password_hash="x", role="author")
        stranger = User(username="b10-stranger", password_hash="x", role="author")
        s.add_all([owner, stranger])
        await s.flush()
        novel_a = Novel(user_id=owner.id, title="B10本书")
        novel_b = Novel(user_id=stranger.id, title="B10别家的书")
        s.add_all([novel_a, novel_b])
        await s.commit()
        await s.refresh(novel_a)
        await s.refresh(novel_b)
        return engine, SL, owner.id, stranger.id, novel_a.id, novel_b.id


def _install_overrides(SL, user_id: int) -> None:
    async def _override_db():
        async with SL() as ss:
            yield ss

    def _override_user():
        return _AnonUser(user_id=user_id, role="author")

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = _override_user


def _clear_overrides() -> None:
    app.dependency_overrides.pop(get_db, None)
    app.dependency_overrides.pop(get_current_user, None)


def _body(day: str, **over):
    """一份合法快照请求体；用例按需覆盖个别字段。score 缺省 None（可空口径）。"""
    body = {
        "recorded_date": day,
        "reads": 100,
        "comments": 10,
        "favorites": 20,
        "score": None,
    }
    body.update(over)
    return body


# ---------- 用例 1：POST 精确回读（含 score）+ GET 升序完整日期序列 ----------


@pytest.mark.asyncio
async def test_post_roundtrip_and_get_ascending():
    engine, SL, owner_id, _, novel_a, _ = await _make_world()
    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            # 故意乱序录入：01-10 → 01-05 → 01-07，GET 必须按日期升序（旧→新）吐回
            r1 = await c.post(
                _PS_URL.format(nid=novel_a),
                json=_body("2026-01-10", reads=900, comments=41, favorites=120),
            )
            assert r1.status_code == 200, f"POST 应 200，实际 {r1.status_code}: {r1.text}"
            r2 = await c.post(
                _PS_URL.format(nid=novel_a),
                json=_body("2026-01-05", reads=520, comments=23, favorites=66, score=8.9),
            )
            assert r2.status_code == 200, r2.text
            r3 = await c.post(
                _PS_URL.format(nid=novel_a),
                json=_body("2026-01-07", reads=730, comments=35, favorites=90),
            )
            assert r3.status_code == 200, r3.text

            # POST 精确回读：响应体逐字段等于请求值（含 score 浮点与 None）
            b2 = r2.json()
            assert b2["recorded_date"] == "2026-01-05"
            assert b2["reads"] == 520
            assert b2["comments"] == 23
            assert b2["favorites"] == 66
            assert b2["score"] == 8.9, f"score=8.9 应原样回读，实际 {b2['score']!r}"
            assert isinstance(b2["id"], int)
            b3 = r3.json()
            assert b3["score"] is None, f"未传 score 应落 None，实际 {b3['score']!r}"

            # GET 升序：完整日期序列断言（前端环比增量靠这个序直接相邻相减）
            r = await c.get(_PS_URL.format(nid=novel_a))
            assert r.status_code == 200, r.text
            rows = r.json()
            assert [row["recorded_date"] for row in rows] == [
                "2026-01-05",
                "2026-01-07",
                "2026-01-10",
            ], f"应按日期升序，实际 {[row['recorded_date'] for row in rows]}"
            by_date = {row["recorded_date"]: row for row in rows}
            assert by_date["2026-01-05"]["reads"] == 520
            assert by_date["2026-01-05"]["score"] == 8.9
            assert by_date["2026-01-07"]["reads"] == 730
            assert by_date["2026-01-10"]["favorites"] == 120
    finally:
        _clear_overrides()
    await engine.dispose()


# ---------- 用例 2：同日唯一——POST 撞日 422 + 不落行；不同日正常 ----------


@pytest.mark.asyncio
async def test_same_day_post_is_422_with_detail_and_no_extra_row():
    engine, SL, owner_id, _, novel_a, _ = await _make_world()
    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r1 = await c.post(
                _PS_URL.format(nid=novel_a), json=_body("2026-02-01", reads=100)
            )
            assert r1.status_code == 200, r1.text

            # 同日再 POST：422 + 约定文案
            r2 = await c.post(
                _PS_URL.format(nid=novel_a),
                json=_body("2026-02-01", reads=200, comments=9, favorites=20),
            )
            assert r2.status_code == 422, f"同日重复应 422，实际 {r2.status_code}: {r2.text}"
            assert r2.json()["detail"] == "当日已有记录，请在原记录上修改", (
                f"422 文案应为约定话术，实际 {r2.json().get('detail')!r}"
            )

            # 库里仍只有一行，且原行数据未被第二次请求污染
            async with SL() as s:
                rows = (await s.execute(select(PublishSnapshot))).scalars().all()
                assert len(rows) == 1, f"撞日 422 后应仍只有一行，实际 {len(rows)} 行"
                assert rows[0].reads == 100, "第二次 POST 被拒，原行数据不得被改"

            # 不同日正常入库
            r3 = await c.post(_PS_URL.format(nid=novel_a), json=_body("2026-02-02"))
            assert r3.status_code == 200, r3.text
            async with SL() as s:
                rows = (await s.execute(select(PublishSnapshot))).scalars().all()
                assert len(rows) == 2, f"不同日应正常新增，实际 {len(rows)} 行"
    finally:
        _clear_overrides()
    await engine.dispose()


# ---------- 用例 3：PUT 局部更新——精确回读 + 显式 null 清 score ----------


@pytest.mark.asyncio
async def test_put_updates_fields_exactly_and_null_clears_score():
    engine, SL, owner_id, _, novel_a, _ = await _make_world()
    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.post(
                _PS_URL.format(nid=novel_a),
                json=_body("2026-03-01", reads=100, comments=5, favorites=8),
            )
            assert r.status_code == 200, r.text
            item_id = r.json()["id"]

            # 改各字段：精确回读；未传 recorded_date 保持原日期
            r = await c.put(
                _PS_URL.format(nid=novel_a) + f"/{item_id}",
                json={"reads": 350, "comments": 18, "favorites": 40, "score": 9.2},
            )
            assert r.status_code == 200, r.text
            b = r.json()
            assert b["id"] == item_id, "PUT 不应换行"
            assert b["recorded_date"] == "2026-03-01", "未传日期应保留原值"
            assert b["reads"] == 350
            assert b["comments"] == 18
            assert b["favorites"] == 40
            assert b["score"] == 9.2

            # 局部更新：只传 score=null 清评分，其余字段不动（照 t9 显式 null 清空口径）
            r = await c.put(
                _PS_URL.format(nid=novel_a) + f"/{item_id}", json={"score": None}
            )
            assert r.status_code == 200, r.text
            b = r.json()
            assert b["score"] is None, "显式 score=null 应清空评分"
            assert b["reads"] == 350, "只传 score 时其余字段不得被动"

            # 传与自身相同的日期（非撞车）→ 正常 200
            r = await c.put(
                _PS_URL.format(nid=novel_a) + f"/{item_id}",
                json={"recorded_date": "2026-03-01"},
            )
            assert r.status_code == 200, f"改回自身日期不应判撞车，实际 {r.status_code}: {r.text}"
    finally:
        _clear_overrides()
    await engine.dispose()


# ---------- 用例 4：PUT 改日期撞同书另一条 → 422 且不落任何改动 ----------


@pytest.mark.asyncio
async def test_put_date_collision_is_422_and_unchanged():
    engine, SL, owner_id, _, novel_a, _ = await _make_world()
    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            ra = await c.post(_PS_URL.format(nid=novel_a), json=_body("2026-03-01", reads=111))
            rb = await c.post(_PS_URL.format(nid=novel_a), json=_body("2026-03-03", reads=222))
            assert ra.status_code == 200 and rb.status_code == 200
            item_a = ra.json()["id"]

            # 把 A 的日期改成 B 的日期 → 422 + 约定文案
            r = await c.put(
                _PS_URL.format(nid=novel_a) + f"/{item_a}",
                json={"recorded_date": "2026-03-03"},
            )
            assert r.status_code == 422, f"改日期撞别条应 422，实际 {r.status_code}: {r.text}"
            assert r.json()["detail"] == "当日已有记录，请在原记录上修改"

            # 422 不落任何改动：A 的日期与数值都原样
            async with SL() as s:
                row = await s.get(PublishSnapshot, item_a)
                assert row is not None and row.recorded_date == date(2026, 3, 1)
                assert row.reads == 111

            # 改成全新空闲日期 → 正常
            r = await c.put(
                _PS_URL.format(nid=novel_a) + f"/{item_a}",
                json={"recorded_date": "2026-03-05"},
            )
            assert r.status_code == 200, r.text
            assert r.json()["recorded_date"] == "2026-03-05"
    finally:
        _clear_overrides()
    await engine.dispose()


# ---------- 用例 5：别书 item——PUT / DELETE 一律 404 ----------


@pytest.mark.asyncio
async def test_cross_novel_item_put_and_delete_are_404():
    engine, SL, owner_id, stranger_id, novel_a, novel_b = await _make_world()
    async with SL() as s:
        item = PublishSnapshot(
            novel_id=novel_a,
            recorded_date=date(2026, 3, 1),
            reads=100,
            comments=10,
            favorites=20,
        )
        s.add(item)
        await s.commit()
        await s.refresh(item)

    # stranger 对自己的 novel_b 路径下操作 owner 的 item → 404（不暴露存在性）
    _install_overrides(SL, stranger_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.put(
                _PS_URL.format(nid=novel_b) + f"/{item.id}", json={"reads": 999}
            )
            assert r.status_code == 404, f"别书 PUT 应 404，实际 {r.status_code}"
            r = await c.delete(_PS_URL.format(nid=novel_b) + f"/{item.id}")
            assert r.status_code == 404, f"别书 DELETE 应 404，实际 {r.status_code}"
    finally:
        _clear_overrides()

    # item 仍在且未被改
    async with SL() as s:
        row = await s.get(PublishSnapshot, item.id)
        assert row is not None, "别书越权操作不得删掉原行"
        assert row.reads == 100
    await engine.dispose()


# ---------- 用例 6：校验 422——负数 / score 越界（浮点边界）/ 非法日期，且不落行 ----------


@pytest.mark.asyncio
async def test_validation_422_and_persists_nothing():
    engine, SL, owner_id, _, novel_a, _ = await _make_world()
    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            bad_cases = [
                {"reads": -1},
                {"comments": -1},
                {"favorites": -1},
                {"score": 11},  # 上界之外
                {"score": -0.5},  # 浮点负边界也拦
                {"recorded_date": "2026-13-99"},  # 非法日期
                {"recorded_date": "notadate"},
            ]
            for bad in bad_cases:
                r = await c.post(
                    _PS_URL.format(nid=novel_a), json=_body("2026-04-01", **bad)
                )
                assert r.status_code == 422, (
                    f"{bad} 应 422，实际 {r.status_code}: {r.text}"
                )

            # PUT 同样拦负数与越界（改字段路径的校验口径一致）
            ra = await c.post(_PS_URL.format(nid=novel_a), json=_body("2026-04-01"))
            assert ra.status_code == 200, ra.text
            item_id = ra.json()["id"]
            for bad in ({"reads": -1}, {"score": 11}, {"score": -0.5}):
                r = await c.put(
                    _PS_URL.format(nid=novel_a) + f"/{item_id}", json=bad
                )
                assert r.status_code == 422, f"PUT {bad} 应 422，实际 {r.status_code}: {r.text}"

            # 全部 422 后：库里只有最初那一行（校验失败不落行）
            async with SL() as s:
                rows = (await s.execute(select(PublishSnapshot))).scalars().all()
                assert len(rows) == 1, f"校验失败不应落行，实际 {len(rows)} 行"

            # 边界合法值放行：score=0 / 10（含小数 0.5）应 200
            for day, sc in (("2026-04-02", 0), ("2026-04-03", 10), ("2026-04-04", 0.5)):
                r = await c.post(_PS_URL.format(nid=novel_a), json=_body(day, score=sc))
                assert r.status_code == 200, f"score={sc} 是合法边界，应 200: {r.text}"
                assert r.json()["score"] == sc
    finally:
        _clear_overrides()
    await engine.dispose()


# ---------- 用例 7：归属守卫——别的用户 GET/POST → 404 且不落行 ----------


@pytest.mark.asyncio
async def test_cross_user_access_is_404():
    engine, SL, owner_id, stranger_id, novel_a, _ = await _make_world()
    async with SL() as s:
        s.add(
            PublishSnapshot(
                novel_id=novel_a,
                recorded_date=date(2026, 3, 1),
                reads=100,
                comments=10,
                favorites=20,
            )
        )
        await s.commit()

    _install_overrides(SL, stranger_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.get(_PS_URL.format(nid=novel_a))
            assert r.status_code == 404, f"越权 GET 应 404，实际 {r.status_code}"
            r = await c.post(_PS_URL.format(nid=novel_a), json=_body("2026-03-02"))
            assert r.status_code == 404, f"越权 POST 应 404，实际 {r.status_code}"
    finally:
        _clear_overrides()

    # stranger 的 POST 被守卫拦下，库里仍只有 owner 那一行
    async with SL() as s:
        rows = (await s.execute(select(PublishSnapshot))).scalars().all()
        assert len(rows) == 1, f"越权 POST 不应落行，实际 {len(rows)} 行"
        assert rows[0].novel_id == novel_a
    await engine.dispose()
