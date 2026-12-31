"""批次五 t9：连载排期器——PublishPlan 新表（一书一份 unique）+ 三端点 + check-date。

对应实现：
- models.py 新增 PublishPlan：novel_id FK CASCADE 且列级 unique=True（一书一份计划，
  照 IntegrationConfig.user_id「每用户一行」的 unique 先例）；next_chapter_title 1~200 /
  target_words 可空（填了须 ≥1）/ weekdays 规范化逗号串 / next_date Date。
  新表由 db.init_db 的 create_all 自动建（与 t8 RevisionItem 同口径，无需 _ensure_column）。
- settings.py 三端点（/api/novels/{novel_id}/settings/publish-plan*）：
  - GET：没设置过返回 null（前端要区分「未设置」与「出错」，不是 404）；
  - PUT：upsert（没有就建、有就更新），weekdays 经模块级 parse/serialize 纯函数
    校验+规范化（"3, 6"→"3,6" 去重升序；去重后至少 1 个；越界/非整数/空串 422）；
  - GET /check-date?date=YYYY-MM-DD：纯函数式判定 (date.weekday()+1) ∈ 该书计划
    weekdays；date 参数格式非法 → 422；计划未设置时 weekdays 为空 → ok 恒 False
    如实返回（不报错）。

范式沿用 tests/test_b8_revision_items.py：内存 SQLite + dependency_overrides[get_db]
+ dependency_overrides[get_current_user] 注入 _AnonUser 替身，走真实路由栈，不经 JWT。

日期断言的 weekday 值已经 `python -c` 实测（2026-01-07 weekday()=2 → no=3 周三；
2026-01-05 weekday()=0 → no=1 周一；2026-01-10 weekday()=5 → no=6 周六），不是想当然。
"""

from datetime import date

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.deps import get_current_user, get_db
from app.main import app
from app.models import Base, Novel, PublishPlan, User
from app.routers.settings import parse_weekdays, serialize_weekdays

#: 归属守卫用例直接 ORM 插入用的日期对象（Date 列收 date 实例，不收字符串）
_PLAN_DATE = date(2026, 1, 7)

_PP_URL = "/api/novels/{nid}/settings/publish-plan"


class _AnonUser:
    """E2E 依赖覆盖用的轻量用户替身：与 test_b8 同款。"""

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
        owner = User(username="b9-owner", password_hash="x", role="author")
        stranger = User(username="b9-stranger", password_hash="x", role="author")
        s.add_all([owner, stranger])
        await s.flush()
        novel_a = Novel(user_id=owner.id, title="B9本书")
        novel_b = Novel(user_id=stranger.id, title="B9别家的书")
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


def _pp_body(**over):
    """一份合法排期请求体；用例按需覆盖个别字段。"""
    body = {
        "next_chapter_title": "第九章 暗流",
        "target_words": 3000,
        "weekdays": "3, 6",
        "next_date": "2026-01-07",
    }
    body.update(over)
    return body


# ---------- 用例 1：weekdays parse/serialize 纯逻辑 ----------


def test_parse_weekdays_normalizes_and_dedupes():
    assert parse_weekdays("3, 6") == [3, 6], "逗号+空格应解析为 [3,6]"
    assert parse_weekdays("3,3") == [3], "重复项去重后剩 [3]"
    assert parse_weekdays("6,3") == [3, 6], "乱序输入规范化为升序"
    assert parse_weekdays("7") == [7], "周日=7（weekday()+1 口径）"


def test_serialize_weekdays_sorted_unique_and_roundtrip():
    assert serialize_weekdays([6, 3, 3]) == "3,6", "序列化应去重升序"
    assert parse_weekdays(serialize_weekdays([7, 3, 3])) == [3, 7], "parse∘serialize 应幂等"


@pytest.mark.parametrize("bad", ["", "   ", "0,8", "abc", "3,,6", "3,6,", "3.5", "3,六"])
def test_parse_weekdays_rejects_illegal(bad: str):
    """空串/纯空白/越界/非整数/空项/全角汉字 一律 ValueError（端点层转 422）。"""
    with pytest.raises(ValueError):
        parse_weekdays(bad)


# ---------- 用例 2：GET 未设置 → 200 + null ----------


@pytest.mark.asyncio
async def test_get_returns_null_when_not_set():
    engine, SL, owner_id, _, novel_a, _ = await _make_world()
    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.get(_PP_URL.format(nid=novel_a))
            assert r.status_code == 200, f"未设置应 200，实际 {r.status_code}: {r.text}"
            assert r.json() is None, f"未设置应返回 null，实际 {r.json()!r}"
    finally:
        _clear_overrides()
    await engine.dispose()


# ---------- 用例 3：PUT upsert——首次创建 + 再改不新建，精确回读 ----------


@pytest.mark.asyncio
async def test_put_upsert_creates_then_updates_exactly_one_row():
    engine, SL, owner_id, _, novel_a, _ = await _make_world()
    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            # 首次 PUT：创建（weekdays 带空格，落库应规范化为 "3,6"）
            r = await c.put(_PP_URL.format(nid=novel_a), json=_pp_body())
            assert r.status_code == 200, f"首次 PUT 应 200，实际 {r.status_code}: {r.text}"

            r = await c.get(_PP_URL.format(nid=novel_a))
            assert r.status_code == 200, r.text
            b = r.json()
            assert b["next_chapter_title"] == "第九章 暗流"
            assert b["weekdays"] == "3,6", f'"3, 6" 应规范化为 "3,6"，实际 {b["weekdays"]!r}'
            assert b["target_words"] == 3000
            assert b["next_date"] == "2026-01-07"

            # 再 PUT 改字段：必须更新原行，不得新建
            r = await c.put(
                _PP_URL.format(nid=novel_a),
                json=_pp_body(
                    next_chapter_title="第十章 破阵",
                    target_words=None,
                    weekdays="1",
                    next_date="2026-01-05",
                ),
            )
            assert r.status_code == 200, r.text

            async with SL() as s:
                rows = (await s.execute(select(PublishPlan))).scalars().all()
                assert len(rows) == 1, f"upsert 后应仍只有一行，实际 {len(rows)} 行"

            r = await c.get(_PP_URL.format(nid=novel_a))
            b2 = r.json()
            assert b2["id"] == b["id"], "upsert 不应换行（id 应不变）"
            assert b2["next_chapter_title"] == "第十章 破阵"
            assert b2["weekdays"] == "1"
            assert b2["target_words"] is None, "显式传 null 应清空 target_words"
            assert b2["next_date"] == "2026-01-05"
    finally:
        _clear_overrides()
    await engine.dispose()


# ---------- 用例 4：校验 422 ----------


@pytest.mark.asyncio
async def test_put_illegal_weekdays_is_422_and_persists_nothing():
    engine, SL, owner_id, _, novel_a, _ = await _make_world()
    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            for bad_weekdays in ("0,8", "", "   ", "abc"):
                r = await c.put(_PP_URL.format(nid=novel_a), json=_pp_body(weekdays=bad_weekdays))
                assert r.status_code == 422, (
                    f"weekdays={bad_weekdays!r} 应 422，实际 {r.status_code}: {r.text}"
                )
            r = await c.get(_PP_URL.format(nid=novel_a))
            assert r.json() is None, "全部 422 后不应残留任何计划行"
    finally:
        _clear_overrides()
    await engine.dispose()


@pytest.mark.asyncio
async def test_put_empty_title_and_bad_target_words_are_422():
    engine, SL, owner_id, _, novel_a, _ = await _make_world()
    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.put(_PP_URL.format(nid=novel_a), json=_pp_body(next_chapter_title=""))
            assert r.status_code == 422, f"空标题应 422，实际 {r.status_code}: {r.text}"

            for tw in (0, -3):
                r = await c.put(_PP_URL.format(nid=novel_a), json=_pp_body(target_words=tw))
                assert r.status_code == 422, (
                    f"target_words={tw} 应 422（填了须 ≥1），实际 {r.status_code}: {r.text}"
                )

            r = await c.put(_PP_URL.format(nid=novel_a), json=_pp_body(next_date="2026-13-99"))
            assert r.status_code == 422, f"非法日期应 422，实际 {r.status_code}: {r.text}"
    finally:
        _clear_overrides()
    await engine.dispose()


# ---------- 用例 5：check-date——命中/不命中/参数非法 ----------


@pytest.mark.asyncio
async def test_check_date_hit_and_miss_and_names():
    engine, SL, owner_id, _, novel_a, _ = await _make_world()
    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.put(_PP_URL.format(nid=novel_a), json=_pp_body(weekdays="3,6"))
            assert r.status_code == 200, r.text

            # 2026-01-07 实测 weekday()=2 → no=3（周三）∈ {3,6}
            r = await c.get(f"{_PP_URL.format(nid=novel_a)}/check-date?date=2026-01-07")
            assert r.status_code == 200, r.text
            assert r.json() == {"ok": True, "weekday_no": 3, "weekday_name": "周三"}

            # 2026-01-05 实测 weekday()=0 → no=1（周一）∉ {3,6}
            r = await c.get(f"{_PP_URL.format(nid=novel_a)}/check-date?date=2026-01-05")
            assert r.json() == {"ok": False, "weekday_no": 1, "weekday_name": "周一"}

            # 2026-01-10 实测 weekday()=5 → no=6（周六）∈ {3,6}
            r = await c.get(f"{_PP_URL.format(nid=novel_a)}/check-date?date=2026-01-10")
            assert r.json() == {"ok": True, "weekday_no": 6, "weekday_name": "周六"}
    finally:
        _clear_overrides()
    await engine.dispose()


@pytest.mark.asyncio
async def test_check_date_illegal_date_param_is_422():
    engine, SL, owner_id, _, novel_a, _ = await _make_world()
    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            for bad in ("2026-13-99", "notadate"):
                r = await c.get(f"{_PP_URL.format(nid=novel_a)}/check-date?date={bad}")
                assert r.status_code == 422, (
                    f"date={bad!r} 应 422，实际 {r.status_code}: {r.text}"
                )
    finally:
        _clear_overrides()
    await engine.dispose()


# ---------- 用例 6：未设置计划时 check-date → ok=False 不报错 ----------


@pytest.mark.asyncio
async def test_check_date_without_plan_returns_ok_false():
    engine, SL, owner_id, _, novel_a, _ = await _make_world()
    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.get(f"{_PP_URL.format(nid=novel_a)}/check-date?date=2026-01-07")
            assert r.status_code == 200, f"无计划也应 200 如实返回，实际 {r.status_code}: {r.text}"
            assert r.json() == {"ok": False, "weekday_no": 3, "weekday_name": "周三"}
    finally:
        _clear_overrides()
    await engine.dispose()


# ---------- 用例 7：归属守卫——别的用户 GET/PUT/check-date → 404 ----------


@pytest.mark.asyncio
async def test_cross_user_access_is_404():
    engine, SL, owner_id, stranger_id, novel_a, _ = await _make_world()
    async with SL() as s:
        s.add(
            PublishPlan(
                novel_id=novel_a,
                next_chapter_title="主人家的排期",
                target_words=3000,
                weekdays="3,6",
                next_date=_PLAN_DATE,
            )
        )
        await s.commit()

    _install_overrides(SL, stranger_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.get(_PP_URL.format(nid=novel_a))
            assert r.status_code == 404, f"越权 GET 应 404，实际 {r.status_code}"
            r = await c.put(_PP_URL.format(nid=novel_a), json=_pp_body())
            assert r.status_code == 404, f"越权 PUT 应 404，实际 {r.status_code}: {r.text}"
            r = await c.get(f"{_PP_URL.format(nid=novel_a)}/check-date?date=2026-01-07")
            assert r.status_code == 404, f"越权 check-date 应 404，实际 {r.status_code}"
    finally:
        _clear_overrides()
    await engine.dispose()
