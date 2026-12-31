"""批次五 t8：修订校勘清单——RevisionItem 新表 + settings.py CRUD + 排序 + 归属守卫。

对应实现：
- models.py 新增 RevisionItem（novel_id FK CASCADE / title 1~200 / done 默认 False /
  created_at 照仓内 utcnow 写法）；新表由 db.init_db 的 Base.metadata.create_all 自动建
  （create_all 对 metadata 中每张表做存在性检查，缺才 CREATE TABLE，存量库下次启动即自动
  多出这张表），故 db.py 无需 _ensure_column；
- settings.py 新增 /api/novels/{novel_id}/settings/revision-items CRUD 四端点（GET/POST/PUT/DELETE）：
  GET 列表未完成在前（id 升序）、已完成沉底（id 升序）；POST title 必填 1~200、
  done 忽略入参恒 False；PUT 局部更新（只改传入字段）；DELETE 直删（校勘清单非
  废纸篓四类实体，照 terms/outline 口径不归档）；
- 进度统计（total / done_count）由前端本地从列表算出——响应保持纯列表，
  与伏笔/世界观等既有 settings 端点形状一致（list[T]），且进度随增删改即时更新
  无需额外请求。

范式沿用 tests/test_b2_foreshadow_api.py：内存 SQLite + dependency_overrides[get_db]
+ dependency_overrides[get_current_user] 注入 _AnonUser 替身，走真实路由栈，不经 JWT。
"""

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.deps import get_current_user, get_db
from app.main import app
from app.models import Base, Novel, RevisionItem, User

_RI_URL = "/api/novels/{nid}/settings/revision-items"


class _AnonUser:
    """E2E 依赖覆盖用的轻量用户替身：与 test_b2 同款。"""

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
        owner = User(username="b8-owner", password_hash="x", role="author")
        stranger = User(username="b8-stranger", password_hash="x", role="author")
        s.add_all([owner, stranger])
        await s.flush()
        novel_a = Novel(user_id=owner.id, title="B8本书")
        novel_b = Novel(user_id=stranger.id, title="B8别家的书")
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


# ---------- 用例 1：建表存在（ORM 可建可读回；created_at 有值） ----------


@pytest.mark.asyncio
async def test_table_exists_and_created_at_filled():
    engine, SL, _, _, novel_a, _ = await _make_world()
    async with SL() as s:
        item = RevisionItem(novel_id=novel_a, title="修正主角姓名前后不一致")
        s.add(item)
        await s.commit()
        await s.refresh(item)
        rows = (await s.execute(select(RevisionItem).where(RevisionItem.novel_id == novel_a))).scalars().all()
        assert len(rows) == 1
        row = rows[0]
        assert row.title == "修正主角姓名前后不一致"
        assert row.done is False, "done 默认应为 False"
        assert row.created_at is not None, "created_at 应由 utcnow 默认值填充"
    await engine.dispose()


# ---------- 用例 2：CRUD 全流程 ----------


@pytest.mark.asyncio
async def test_post_roundtrip_done_forced_false():
    """POST 精确回读；故意传 done=true 也被忽略，落库恒 False。"""
    engine, SL, owner_id, _, novel_a, _ = await _make_world()
    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.post(
                _RI_URL.format(nid=novel_a),
                json={"title": "核对第三章时间线", "done": True},
            )
            assert r.status_code == 200, f"创建应 200，实际 {r.status_code}: {r.text}"
            body = r.json()
            assert body["title"] == "核对第三章时间线"
            assert body["done"] is False, f"POST 的 done 应被忽略恒 False，实际 {body['done']}"
            assert body["id"] > 0
    finally:
        _clear_overrides()
    await engine.dispose()


@pytest.mark.asyncio
async def test_list_sorts_undone_first_by_id():
    """造 3 条（id 1/2/3）后把 id=1 切成已完成 → 顺序 [2,3,1]（未完成在前按 id 升序）。"""
    engine, SL, owner_id, _, novel_a, _ = await _make_world()
    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            for title in ("条目一", "条目二", "条目三"):
                r = await c.post(_RI_URL.format(nid=novel_a), json={"title": title})
                assert r.status_code == 200, r.text

            # id=1 切成已完成
            r = await c.put(f"{_RI_URL.format(nid=novel_a)}/1", json={"done": True})
            assert r.status_code == 200, r.text

            r = await c.get(_RI_URL.format(nid=novel_a))
            assert r.status_code == 200, r.text
            ids = [row["id"] for row in r.json()]
            assert ids == [2, 3, 1], f"排序应为 [2,3,1]（未完成在前按 id 升序），实际 {ids}"
    finally:
        _clear_overrides()
    await engine.dispose()


@pytest.mark.asyncio
async def test_put_toggle_done_exact():
    """PUT 只传 done → 精确切换 done 且 title 保留原值。"""
    engine, SL, owner_id, _, novel_a, _ = await _make_world()
    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.post(_RI_URL.format(nid=novel_a), json={"title": "统一称呼口径"})
            assert r.status_code == 200, r.text
            item_id = r.json()["id"]

            r = await c.put(f"{_RI_URL.format(nid=novel_a)}/{item_id}", json={"done": True})
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["done"] is True, f"切换后 done 应为 True，实际 {body['done']}"
            assert body["title"] == "统一称呼口径", "只传 done 时 title 应保留原值"

            r = await c.put(f"{_RI_URL.format(nid=novel_a)}/{item_id}", json={"done": False})
            assert r.status_code == 200, r.text
            assert r.json()["done"] is False, "再切回应为 False"
    finally:
        _clear_overrides()
    await engine.dispose()


@pytest.mark.asyncio
async def test_put_rename_title_exact():
    """PUT 只传 title → 标题精确更新且 done 保留原值。"""
    engine, SL, owner_id, _, novel_a, _ = await _make_world()
    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.post(_RI_URL.format(nid=novel_a), json={"title": "旧标题"})
            assert r.status_code == 200, r.text
            item_id = r.json()["id"]
            await c.put(f"{_RI_URL.format(nid=novel_a)}/{item_id}", json={"done": True})

            r = await c.put(f"{_RI_URL.format(nid=novel_a)}/{item_id}", json={"title": "改后的标题"})
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["title"] == "改后的标题"
            assert body["done"] is True, "只传 title 时 done 应保留原值 True"
    finally:
        _clear_overrides()
    await engine.dispose()


@pytest.mark.asyncio
async def test_delete_removes_exactly_one():
    """DELETE 后列表恰好少一条、目标项消失。"""
    engine, SL, owner_id, _, novel_a, _ = await _make_world()
    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            ids = []
            for title in ("待删项", "留下项"):
                r = await c.post(_RI_URL.format(nid=novel_a), json={"title": title})
                assert r.status_code == 200, r.text
                ids.append(r.json()["id"])

            r = await c.delete(f"{_RI_URL.format(nid=novel_a)}/{ids[0]}")
            assert r.status_code == 200, r.text
            assert r.json() == {"ok": True}

            r = await c.get(_RI_URL.format(nid=novel_a))
            assert r.status_code == 200, r.text
            rows = r.json()
            assert len(rows) == 1, f"删除后列表应只剩 1 条，实际 {len(rows)}"
            assert rows[0]["id"] == ids[1]
    finally:
        _clear_overrides()
    await engine.dispose()


# ---------- 用例 3：越界——别书的 item PUT/DELETE → 404 ----------


@pytest.mark.asyncio
async def test_put_foreign_novel_item_is_404():
    engine, SL, owner_id, stranger_id, novel_a, novel_b = await _make_world()
    async with SL() as s:
        foreign = RevisionItem(novel_id=novel_b, title="别家的修订项")
        s.add(foreign)
        await s.commit()
        await s.refresh(foreign)
        foreign_id = foreign.id

    _install_overrides(SL, owner_id)  # owner 拿 stranger 书的 item id 来改
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.put(f"{_RI_URL.format(nid=novel_a)}/{foreign_id}", json={"done": True})
            assert r.status_code == 404, f"越界 PUT 应 404，实际 {r.status_code}: {r.text}"
    finally:
        _clear_overrides()
    await engine.dispose()


@pytest.mark.asyncio
async def test_delete_foreign_novel_item_is_404():
    engine, SL, owner_id, stranger_id, novel_a, novel_b = await _make_world()
    async with SL() as s:
        foreign = RevisionItem(novel_id=novel_b, title="别家的修订项")
        s.add(foreign)
        await s.commit()
        await s.refresh(foreign)
        foreign_id = foreign.id

    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.delete(f"{_RI_URL.format(nid=novel_a)}/{foreign_id}")
            assert r.status_code == 404, f"越界 DELETE 应 404，实际 {r.status_code}: {r.text}"
    finally:
        _clear_overrides()
    await engine.dispose()


# ---------- 用例 4：title 校验——空串 / 超长 → 422 ----------


@pytest.mark.asyncio
async def test_post_empty_title_is_422():
    engine, SL, owner_id, _, novel_a, _ = await _make_world()
    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.post(_RI_URL.format(nid=novel_a), json={"title": ""})
            assert r.status_code == 422, f"空串应 422，实际 {r.status_code}: {r.text}"
    finally:
        _clear_overrides()
    await engine.dispose()


@pytest.mark.asyncio
async def test_post_overlong_title_is_422():
    engine, SL, owner_id, _, novel_a, _ = await _make_world()
    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.post(_RI_URL.format(nid=novel_a), json={"title": "长" * 201})
            assert r.status_code == 422, f"201 字超长应 422，实际 {r.status_code}: {r.text}"
    finally:
        _clear_overrides()
    await engine.dispose()


# ---------- 用例 5：归属守卫——别的用户访问列表 → 404 ----------


@pytest.mark.asyncio
async def test_cross_user_access_is_404():
    engine, SL, owner_id, stranger_id, novel_a, _ = await _make_world()
    async with SL() as s:
        s.add(RevisionItem(novel_id=novel_a, title="主人家的修订项"))
        await s.commit()

    _install_overrides(SL, stranger_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.get(_RI_URL.format(nid=novel_a))
            assert r.status_code == 404, f"越权 GET 应 404，实际 {r.status_code}"
            r = await c.post(_RI_URL.format(nid=novel_a), json={"title": "偷种修订项"})
            assert r.status_code == 404, f"越权 POST 应 404，实际 {r.status_code}"
    finally:
        _clear_overrides()
    await engine.dispose()
