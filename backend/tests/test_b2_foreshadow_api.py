"""批次五 t2：伏笔 CRUD API 升级——4 新字段读写 + 归属校验 422 + 列表排序 + 局部更新语义。

对应 settings.py 伏笔段升级：
- In/Out 模型增 planted_chapter_id / planted_chapter_no / resolution_note / linked_character_id；
- 埋设章节/关联人物归属校验（别书或不存在 → 422）；
- GET 列表按 (status 优先级, planted_chapter_no(None 排组末), id) 排序；
- PUT 对 4 个新字段实行"未显式传入则保留原值"（显式传 null 才置空）。

范式沿用 tests/test_settings_recycle.py：临时内存 SQLite + dependency_overrides[get_db]
+ dependency_overrides[get_current_user] 注入 _AnonUser 替身，走真实路由栈，不经 JWT。
"""

from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.routers.settings as st_mod
from app.deps import get_current_user, get_db
from app.main import app
from app.models import Base, Chapter, Character, Foreshadowing, Novel, User

_FS_URL = "/api/novels/{nid}/settings/foreshadowings"


class _AnonUser:
    """E2E 依赖覆盖用的轻量用户替身：与 test_settings_recycle 同款。"""

    def __init__(self, user_id: int, role: str = "author"):
        self.id = user_id
        self.role = role


async def _make_world():
    """建双用户双书世界：owner 拥有 novel_a，stranger 拥有 novel_b。

    返回 (engine, SL, owner_id, stranger_id, novel_a_id, novel_b_id)。
    """
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    SL = async_sessionmaker(engine, expire_on_commit=False)
    async with SL() as s:
        owner = User(username="b2-owner", password_hash="x", role="author")
        stranger = User(username="b2-stranger", password_hash="x", role="author")
        s.add_all([owner, stranger])
        await s.flush()
        novel_a = Novel(user_id=owner.id, title="B2本书")
        novel_b = Novel(user_id=stranger.id, title="B2别家的书")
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


# ---------- 用例 1：创建带全部新字段 → GET 读回精确相等 ----------


@pytest.mark.asyncio
async def test_create_with_all_new_fields_roundtrip():
    engine, SL, owner_id, _, novel_a, _ = await _make_world()
    async with SL() as s:
        ch = Chapter(novel_id=novel_a, title="埋伏笔的章", content="", word_count=0)
        person = Character(novel_id=novel_a, name="林惊澜", role="主角")
        s.add_all([ch, person])
        await s.commit()
        await s.refresh(ch)
        await s.refresh(person)
        ch_id, person_id = ch.id, person.id

    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.post(
                _FS_URL.format(nid=novel_a),
                json={
                    "title": "祖传玉佩",
                    "content": "玉佩内侧刻着半个字",
                    "status": "进行中",
                    "planted_chapter_id": ch_id,
                    "planted_chapter_no": 7,
                    "resolution_note": "第20章揭底：玉佩藏身世",
                    "linked_character_id": person_id,
                },
            )
            assert r.status_code == 200, f"创建应 200，实际 {r.status_code}: {r.text}"
            body = r.json()
            assert body["planted_chapter_id"] == ch_id
            assert body["planted_chapter_no"] == 7
            assert body["resolution_note"] == "第20章揭底：玉佩藏身世"
            assert body["linked_character_id"] == person_id

            # GET 列表读回：字段值精确相等（端到端落库再读）
            r = await c.get(_FS_URL.format(nid=novel_a))
            assert r.status_code == 200, r.text
            rows = r.json()
            assert len(rows) == 1, f"列表应有 1 条，实际 {len(rows)}"
            row = rows[0]
            assert row["planted_chapter_id"] == ch_id
            assert row["planted_chapter_no"] == 7
            assert row["resolution_note"] == "第20章揭底：玉佩藏身世"
            assert row["linked_character_id"] == person_id
    finally:
        _clear_overrides()
    await engine.dispose()


# ---------- 用例 2：创建不传新字段 → 向后兼容（None / ""） ----------


@pytest.mark.asyncio
async def test_create_without_new_fields_backward_compatible():
    engine, SL, owner_id, _, novel_a, _ = await _make_world()
    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.post(
                _FS_URL.format(nid=novel_a),
                json={"title": "旧伏笔", "content": "内容", "status": "未回收"},
            )
            assert r.status_code == 200, f"创建应 200，实际 {r.status_code}: {r.text}"
            body = r.json()
            assert body["planted_chapter_id"] is None
            assert body["planted_chapter_no"] is None
            assert body["resolution_note"] == ""
            assert body["linked_character_id"] is None
    finally:
        _clear_overrides()
    await engine.dispose()


# ---------- 用例 3：planted_chapter_id 越界 → 422（别书 / 不存在） ----------


@pytest.mark.asyncio
async def test_create_rejects_chapter_of_other_novel():
    engine, SL, owner_id, _, novel_a, novel_b = await _make_world()
    async with SL() as s:
        foreign_ch = Chapter(novel_id=novel_b, title="别家的章", content="", word_count=0)
        s.add(foreign_ch)
        await s.commit()
        await s.refresh(foreign_ch)
        foreign_ch_id = foreign_ch.id

    _install_overrides(SL, owner_id)  # owner 把锚点指向 stranger 书的章
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.post(
                _FS_URL.format(nid=novel_a),
                json={"title": "越界伏笔", "planted_chapter_id": foreign_ch_id},
            )
            assert r.status_code == 422, f"应 422，实际 {r.status_code}: {r.text}"
            assert "埋设章节不属于本书" in r.json()["detail"]
    finally:
        _clear_overrides()
    await engine.dispose()


@pytest.mark.asyncio
async def test_create_rejects_missing_chapter():
    engine, SL, owner_id, _, novel_a, _ = await _make_world()
    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.post(
                _FS_URL.format(nid=novel_a),
                json={"title": "悬空伏笔", "planted_chapter_id": 99999},
            )
            assert r.status_code == 422, f"应 422，实际 {r.status_code}: {r.text}"
            assert "埋设章节不属于本书" in r.json()["detail"]
    finally:
        _clear_overrides()
    await engine.dispose()


# ---------- 用例 4：linked_character_id 越界 → 422 ----------


@pytest.mark.asyncio
async def test_create_rejects_character_of_other_novel():
    engine, SL, owner_id, _, novel_a, novel_b = await _make_world()
    async with SL() as s:
        foreign_person = Character(novel_id=novel_b, name="别家人物", role="主角")
        s.add(foreign_person)
        await s.commit()
        await s.refresh(foreign_person)
        foreign_person_id = foreign_person.id

    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.post(
                _FS_URL.format(nid=novel_a),
                json={"title": "越界伏笔", "linked_character_id": foreign_person_id},
            )
            assert r.status_code == 422, f"应 422，实际 {r.status_code}: {r.text}"
            assert "关联人物不属于本书" in r.json()["detail"]
    finally:
        _clear_overrides()
    await engine.dispose()


@pytest.mark.asyncio
async def test_update_rejects_foreign_chapter():
    """PUT 换锚点指向别书章节同样 422（归属校验须覆盖创建与更新两条路）。"""
    engine, SL, owner_id, _, novel_a, novel_b = await _make_world()
    async with SL() as s:
        foreign_ch = Chapter(novel_id=novel_b, title="别家的章", content="", word_count=0)
        s.add(foreign_ch)
        await s.commit()
        await s.refresh(foreign_ch)
        foreign_ch_id = foreign_ch.id

    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.post(_FS_URL.format(nid=novel_a), json={"title": "普通伏笔"})
            assert r.status_code == 200, r.text
            fs_id = r.json()["id"]

            r = await c.put(
                f"{_FS_URL.format(nid=novel_a)}/{fs_id}",
                json={"title": "普通伏笔", "planted_chapter_id": foreign_ch_id},
            )
            assert r.status_code == 422, f"PUT 越界锚点应 422，实际 {r.status_code}: {r.text}"
            assert "埋设章节不属于本书" in r.json()["detail"]
    finally:
        _clear_overrides()
    await engine.dispose()


# ---------- 用例 5：列表排序 (status 优先级, 章号, id) ----------


@pytest.mark.asyncio
async def test_list_sorted_by_status_then_chapter_no():
    engine, SL, owner_id, _, novel_a, _ = await _make_world()
    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            # POST 顺序即 id 升序 A<B<C<D；GET 必须重排
            r = await c.post(
                _FS_URL.format(nid=novel_a),
                json={"title": "A-已回收章5", "status": "已回收", "planted_chapter_no": 5},
            )
            assert r.status_code == 200, r.text
            r = await c.post(
                _FS_URL.format(nid=novel_a),
                json={"title": "B-未回收章9", "status": "未回收", "planted_chapter_no": 9},
            )
            assert r.status_code == 200, r.text
            r = await c.post(
                _FS_URL.format(nid=novel_a),
                json={"title": "E-进行中章6", "status": "进行中", "planted_chapter_no": 6},
            )
            assert r.status_code == 200, r.text
            r = await c.post(
                _FS_URL.format(nid=novel_a),
                json={"title": "C-未回收无章号", "status": "未回收"},
            )
            assert r.status_code == 200, r.text
            r = await c.post(
                _FS_URL.format(nid=novel_a),
                json={"title": "D-怪状态", "status": "谜之状态"},
            )
            assert r.status_code == 200, r.text

            r = await c.get(_FS_URL.format(nid=novel_a))
            assert r.status_code == 200, r.text
            titles = [row["title"] for row in r.json()]
            # 三档全序：未回收在前（章号升序、None 排组末）→ 进行中 → 已回收 → 其他状态沉底
            assert titles == [
                "B-未回收章9",
                "C-未回收无章号",
                "E-进行中章6",
                "A-已回收章5",
                "D-怪状态",
            ], f"排序不符预期，实际 {titles}"
    finally:
        _clear_overrides()
    await engine.dispose()


def test_sort_key_pure_logic():
    """foreshadowing_sort_key 纯逻辑边界：None 章号排组末、未知 status 沉底、章号 0 不被 falsy 陷阱吞掉。"""
    key = st_mod.foreshadowing_sort_key
    rows = [
        SimpleNamespace(id=1, status="已回收", planted_chapter_no=5),
        SimpleNamespace(id=2, status="未回收", planted_chapter_no=9),
        SimpleNamespace(id=3, status="未回收", planted_chapter_no=None),
        SimpleNamespace(id=4, status="谜之状态", planted_chapter_no=1),
        SimpleNamespace(id=5, status="未回收", planted_chapter_no=0),
        SimpleNamespace(id=6, status="进行中", planted_chapter_no=9),
    ]
    ordered = sorted(rows, key=key)
    # 三档全序 + 未知沉底：未回收(章号0<9,None 排组末) → 进行中 → 已回收 → 谜之状态
    assert [r.id for r in ordered] == [5, 2, 3, 6, 1, 4], (
        f"纯排序键不符预期：{[r.id for r in ordered]}"
    )


# ---------- 用例 6：PUT 局部更新——未传新字段保留原值 ----------


@pytest.mark.asyncio
async def test_update_partial_keeps_unset_new_fields():
    engine, SL, owner_id, _, novel_a, _ = await _make_world()
    async with SL() as s:
        ch = Chapter(novel_id=novel_a, title="锚点章", content="", word_count=0)
        s.add(ch)
        await s.commit()
        await s.refresh(ch)
        ch_id = ch.id

    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            # 造数走 API：带锚点 + 章号 3
            r = await c.post(
                _FS_URL.format(nid=novel_a),
                json={
                    "title": "带锚点的伏笔",
                    "planted_chapter_id": ch_id,
                    "planted_chapter_no": 3,
                },
            )
            assert r.status_code == 200, r.text
            fs_id = r.json()["id"]

            # PUT 只改 resolution_note（title 为 In 模型必填，须随行）
            r = await c.put(
                f"{_FS_URL.format(nid=novel_a)}/{fs_id}",
                json={"title": "带锚点的伏笔", "resolution_note": "推进到第12章"},
            )
            assert r.status_code == 200, r.text
            body = r.json()
            # 未传的新字段保留原值：planted_chapter_no 不被覆盖成 None
            assert body["planted_chapter_no"] == 3, (
                f"未传字段应保留原值 3，实际 {body['planted_chapter_no']}"
            )
            assert body["planted_chapter_id"] == ch_id
            assert body["resolution_note"] == "推进到第12章"

            # 显式传 null 才允许置空（未传 ≠ 显式清空）
            r = await c.put(
                f"{_FS_URL.format(nid=novel_a)}/{fs_id}",
                json={"title": "带锚点的伏笔", "planted_chapter_no": None},
            )
            assert r.status_code == 200, r.text
            assert r.json()["planted_chapter_no"] is None
    finally:
        _clear_overrides()
    await engine.dispose()


# ---------- 用例 7：归属守卫回归——别的用户访问本书伏笔端点 → 404 ----------


@pytest.mark.asyncio
async def test_cross_user_access_is_404():
    engine, SL, owner_id, stranger_id, novel_a, _ = await _make_world()
    async with SL() as s:
        fs = Foreshadowing(novel_id=novel_a, title="主人家的伏笔")
        s.add(fs)
        await s.commit()

    # stranger 访问 owner 的书 → 404（get_owned_novel 守卫，不暴露资源存在性）
    _install_overrides(SL, stranger_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.get(_FS_URL.format(nid=novel_a))
            assert r.status_code == 404, f"越权 GET 应 404，实际 {r.status_code}"
            r = await c.post(_FS_URL.format(nid=novel_a), json={"title": "偷种伏笔"})
            assert r.status_code == 404, f"越权 POST 应 404，实际 {r.status_code}"
    finally:
        _clear_overrides()
    await engine.dispose()
