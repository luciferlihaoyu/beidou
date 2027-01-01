"""批次六 c1：编辑器历史版本——保存自动快照 / 封顶清理 / 行级对比摘要 / 回滚。

前置勘查结论（复用而非重建，详见实现注释）：
- ``ChapterSnapshot`` 表（models.py）与快照 5 端点（routers/snapshots.py）已在，
  ``get_owned_chapter`` 归属校验已在，``chapters.py`` PUT 已在 content 变更后挂
  ``create_snapshot(auto)``——以上全部复用，本文件用例同时把既有行为钉死防回退。
- 本批次新增缺口只有两处后端行为：
  ① 每章 auto 快照封顶 50 条，超限删最旧 auto；manual / pre_rollback / ai_rewrite
     永不自动清理（含「manual 插入不触发清理」）；
  ② diff 端点输出行级差异摘要（增/删/改行数与片段）；html 键保持向后兼容。
- 前端缺口（两版对比 + 摘要展示）在 SnapshotPanel.tsx，无前端单测设施，
  以 ``tsc -b`` 编译检查作为可运行验证（报告里注明）。

范式沿用：service 层 = tests/test_snapshots.py 的内存 SQLite 夹具；
E2E = tests/test_b9_publish_plan.py 的 dependency_overrides + _AnonUser 替身。
"""

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.deps import get_current_user, get_db
from app.main import app
from app.models import Base, Chapter, ChapterSnapshot, Novel, User
from app.snapshot_service import (
    MAX_AUTO_SNAPSHOTS,
    create_snapshot,
    diff_summary,
    try_snapshot_before_ai,
)
from app.utils import strip_html

# ==========================================================================
# service 层：封顶清理 + diff_summary（真实内存 SQLite）
# ==========================================================================


@pytest_asyncio.fixture
async def db_chapter():
    """返回 (session, chapter)；每个测试独立引擎与表，测试结束自动释放。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    SessionLocal = async_sessionmaker(engine, expire_on_commit=False)
    async with SessionLocal() as s:
        user = User(username="u", password_hash="x", role="author")
        s.add(user)
        await s.flush()
        novel = Novel(user_id=user.id, title="N", author="a", description="", genre="")
        s.add(novel)
        await s.flush()
        chapter = Chapter(novel_id=novel.id, title="ch1", content="<p>hi</p>", word_count=2, sort_order=0)
        s.add(chapter)
        await s.commit()
        await s.refresh(chapter)
        yield s, chapter


async def _auto_ids(db, chapter_id: int) -> list[int]:
    """查询某章全部 auto 快照 id，按插入序（id 升序）。"""
    rows = await db.execute(
        select(ChapterSnapshot.id)
        .where(ChapterSnapshot.chapter_id == chapter_id, ChapterSnapshot.trigger == "auto")
        .order_by(ChapterSnapshot.id)
    )
    return [rid for (rid,) in rows.all()]


@pytest.mark.asyncio
async def test_auto_snapshots_capped_at_50_oldest_pruned(db_chapter):
    """auto 快照封顶：第 51~55 条进来后，最旧的 5 条 auto 被删，保留最新 50 条。"""
    db, ch = db_chapter
    for i in range(55):
        ch.content = f"<p>第{i}版</p>"
        ch.word_count = i + 1
        await db.commit()
        snap = await create_snapshot(db, ch, "auto", interval_seconds=0)  # 0 = 关节流
        assert snap is not None, f"第 {i} 条 auto 快照不应被去重/节流吞掉"

    ids = await _auto_ids(db, ch.id)
    assert len(ids) == MAX_AUTO_SNAPSHOTS, "auto 快照应恰好封顶 50 条"
    assert ids == list(range(6, 56)), "被删的应是最旧 5 条（id 1-5），保留 id 6-55"


@pytest.mark.asyncio
async def test_cap_prune_never_touches_manual_or_pre_rollback(db_chapter):
    """封顶清理只删 auto：manual 与 pre_rollback 条数在清理后原样保留。"""
    db, ch = db_chapter
    manual_ids = []
    for i in range(5):
        ch.content = f"<p>手动存稿{i}</p>"
        await db.commit()
        manual_ids.append((await create_snapshot(db, ch, "manual", label=f"手动{i}")).id)
    ch.content = "<p>回滚前保险</p>"
    await db.commit()
    pre_id = (await create_snapshot(db, ch, "pre_rollback")).id

    for i in range(55):
        ch.content = f"<p>第{i}版</p>"
        await db.commit()
        await create_snapshot(db, ch, "auto", interval_seconds=0)

    ids = await _auto_ids(db, ch.id)
    assert len(ids) == MAX_AUTO_SNAPSHOTS, "auto 应封顶 50"
    rows = await db.execute(select(ChapterSnapshot.id, ChapterSnapshot.trigger))
    all_rows = rows.all()
    manual_left = [rid for rid, trg in all_rows if trg == "manual"]
    pre_left = [rid for rid, trg in all_rows if trg == "pre_rollback"]
    assert sorted(manual_left) == sorted(manual_ids), "5 条 manual 一条不能少"
    assert pre_left == [pre_id], "pre_rollback 保险不能被清理"


@pytest.mark.asyncio
async def test_ai_rewrite_snapshot_created_and_never_pruned(db_chapter):
    """AI 改写前备份：try_snapshot_before_ai 落 trigger=ai_rewrite，封顶清理永不动它。

    这是"改写前保险"的唯一入口（ai_factory.py / batch.py 各一处调用），此前没有用例
    钉住它的 trigger 与不被清理，改坏 trigger 名或把它算进 prune 都不会有测试报警。
    """
    db, ch = db_chapter
    ch.content = "<p>改写前正文</p>"
    await db.commit()
    snap = await try_snapshot_before_ai(db, ch, "AI重写前自动备份")
    assert snap is not None and snap.trigger == "ai_rewrite"
    assert snap.label == "AI重写前自动备份"
    ai_id = snap.id

    for i in range(55):
        ch.content = f"<p>第{i}版</p>"
        await db.commit()
        await create_snapshot(db, ch, "auto", interval_seconds=0)

    rows = (await db.execute(select(ChapterSnapshot.id, ChapterSnapshot.trigger))).all()
    assert ai_id in [rid for rid, trg in rows if trg == "ai_rewrite"], (
        "ai_rewrite 是改写前保险，封顶清理只删 auto，绝不能把它清掉"
    )


@pytest.mark.asyncio
async def test_manual_insert_does_not_trigger_prune(db_chapter):
    """manual 快照创建不触发封顶清理：封顶状态下再存 manual，auto 条数不变。"""
    db, ch = db_chapter
    for i in range(55):
        ch.content = f"<p>第{i}版</p>"
        await db.commit()
        await create_snapshot(db, ch, "auto", interval_seconds=0)
    before = await _auto_ids(db, ch.id)
    assert len(before) == MAX_AUTO_SNAPSHOTS

    ch.content = "<p>手动存稿不触发清理</p>"
    await db.commit()
    snap = await create_snapshot(db, ch, "manual", label="封顶后的手动存稿")
    assert snap is not None
    after = await _auto_ids(db, ch.id)
    assert after == before, "manual 插入不得改动任何 auto 快照"


def test_diff_summary_counts_and_fragments():
    """行级摘要计数：改=替换行对数，增=纯新增行，删=纯删除行；片段给出原文。

    每种 opcode 单独实测（difflib.SequenceMatcher 按行，autojunk=False）：
    - ("a\\nc" → "a\\nx\\nc")        → equal/insert/equal：纯插入
    - ("a\\nx\\nc" → "a\\nc")        → equal/delete/equal：纯删除
    - ("a\\nb" → "a\\nB2")           → equal/replace：1→1 替换
    - ("a\\nb\\nc" → "a\\nB2\\nd\\ne") → equal/replace(b,c → B2,d,e)：
      ⚠️ SequenceMatcher 是**贪心大 replace 块**（实测不会拆成 replace+delete+insert），
      2→3 按 min 记 2 对 changed（b→B2、c→d），多出的新行 e 记 added=1，
      removed=0——三计数不重不漏。
    """
    # 纯插入
    out = diff_summary("a\nc", "a\nx\nc")
    assert out["added"] == 1
    assert out["removed"] == 0
    assert out["changed"] == 0
    assert out["added_lines"] == ["x"]
    assert out["removed_lines"] == []
    assert out["changed_pairs"] == []
    # 纯删除
    out = diff_summary("a\nx\nc", "a\nc")
    assert out["removed"] == 1
    assert out["added"] == 0
    assert out["changed"] == 0
    assert out["removed_lines"] == ["x"]
    # 1→1 替换
    out = diff_summary("a\nb", "a\nB2")
    assert out["changed"] == 1
    assert out["changed_pairs"] == [{"old": "b", "new": "B2"}]
    # 贪心大 replace 块：2→3
    out = diff_summary("a\nb\nc", "a\nB2\nd\ne")
    assert out["added"] == 1
    assert out["removed"] == 0
    assert out["changed"] == 2
    assert out["added_lines"] == ["e"]
    assert out["removed_lines"] == []
    assert out["changed_pairs"] == [{"old": "b", "new": "B2"}, {"old": "c", "new": "d"}]


def test_diff_summary_identical_text_all_zero():
    """文本相同 → 三计数全 0 且无片段。"""
    out = diff_summary("第一行\n第二行", "第一行\n第二行")
    assert out == {
        "added": 0,
        "removed": 0,
        "changed": 0,
        "added_lines": [],
        "removed_lines": [],
        "changed_pairs": [],
    }


def test_diff_summary_long_lines_truncated():
    """片段单行截断到 120 字，列表封顶 20 条——防止大段正文把响应撑爆。

    截断只作用于片段展示，计数仍是真实行数（实测：单超长行 → 空 = 单条 delete）。
    """
    long_line = "字" * 500
    out = diff_summary(long_line, "")
    assert out["removed"] == 1
    assert out["removed_lines"] == ["字" * 120]

    many_new = "\n".join(f"新{i}" for i in range(30))
    out2 = diff_summary("", many_new)
    assert len(out2["added_lines"]) == 20
    assert out2["added"] == 30  # 计数是真实行数，截断只作用于片段展示


# ==========================================================================
# E2E：真实路由栈（dependency_overrides + _AnonUser，范式 = test_b9）
# ==========================================================================

_SNAP_URL = "/api/novels/{nid}/chapters/{cid}/snapshots"


class _AnonUser:
    """E2E 依赖覆盖用的轻量用户替身（与 test_b8/test_b9 同款）。"""

    def __init__(self, user_id: int, role: str = "author"):
        self.id = user_id
        self.role = role


async def _make_world():
    """双用户双书：owner 拥有 novel_a（含 chapter_a），stranger 拥有 novel_b（含 chapter_b）。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    SL = async_sessionmaker(engine, expire_on_commit=False)
    async with SL() as s:
        owner = User(username="c1-owner", password_hash="x", role="author")
        stranger = User(username="c1-stranger", password_hash="x", role="author")
        s.add_all([owner, stranger])
        await s.flush()
        novel_a = Novel(user_id=owner.id, title="C1本书")
        novel_b = Novel(user_id=stranger.id, title="C1别家的书")
        s.add_all([novel_a, novel_b])
        await s.flush()
        chapter_a = Chapter(novel_id=novel_a.id, title="章A", content="", sort_order=1)
        chapter_b = Chapter(novel_id=novel_b.id, title="章B", content="", sort_order=1)
        s.add_all([chapter_a, chapter_b])
        await s.commit()
        await s.refresh(novel_a)
        await s.refresh(novel_b)
        await s.refresh(chapter_a)
        await s.refresh(chapter_b)
        return engine, SL, owner.id, stranger.id, novel_a.id, novel_b.id, chapter_a.id, chapter_b.id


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


def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest.mark.asyncio
async def test_put_chapter_save_creates_auto_snapshot():
    """保存钩子：PUT 正文 → 产生一条 auto 快照，内容/字数/来源正确。"""
    engine, SL, owner, _stranger, nid, _nbid, cid, _cbid = await _make_world()
    _install_overrides(SL, owner)
    try:
        async with _client() as client:
            put = await client.put(
                f"/api/novels/{nid}/chapters/{cid}", json={"content": "<p>正文第一版</p>"}
            )
            assert put.status_code == 200, put.text
            word_count = put.json()["word_count"]

            listed = await client.get(_SNAP_URL.format(nid=nid, cid=cid) + "?trigger=auto")
            assert listed.status_code == 200, listed.text
            rows = listed.json()
            assert len(rows) == 1, "一次保存应恰好产生一条 auto 快照"
            snap = rows[0]
            assert snap["trigger"] == "auto"
            assert snap["word_count"] == word_count
            detail = await client.get(_SNAP_URL.format(nid=nid, cid=cid) + f"/{snap['id']}")
            assert detail.status_code == 200
            body = detail.json()
            assert body["content"] == "<p>正文第一版</p>"
            assert body["content_text"] == strip_html("<p>正文第一版</p>")
    finally:
        _clear_overrides()
        await engine.dispose()


@pytest.mark.asyncio
async def test_rollback_creates_pre_rollback_and_restores_content():
    """回滚：POST restore → 章节正文/字数写回目标快照；回滚前内容自动存为 pre_rollback。"""
    engine, SL, owner, _stranger, nid, _nbid, cid, _cbid = await _make_world()
    _install_overrides(SL, owner)
    try:
        async with _client() as client:
            v1_html = "<p>回滚目标版</p>"
            await client.put(f"/api/novels/{nid}/chapters/{cid}", json={"content": v1_html})
            auto_rows = (await client.get(_SNAP_URL.format(nid=nid, cid=cid))).json()
            assert len(auto_rows) == 1
            target_id = auto_rows[0]["id"]

            v2_html = "<p>回滚前的 latest 版</p>"
            put2 = await client.put(f"/api/novels/{nid}/chapters/{cid}", json={"content": v2_html})
            word_count_v2 = put2.json()["word_count"]

            restored = await client.post(
                _SNAP_URL.format(nid=nid, cid=cid) + f"/{target_id}/restore"
            )
            assert restored.status_code == 200, restored.text
            rbody = restored.json()
            assert rbody["ok"] is True
            assert rbody["restored_snapshot"]["id"] == target_id

            chapter = await client.get(f"/api/novels/{nid}/chapters/{cid}")
            assert chapter.json()["content"] == v1_html, "正文应写回目标快照内容"

            pre_rows = await client.get(_SNAP_URL.format(nid=nid, cid=cid) + "?trigger=pre_rollback")
            pre_list = pre_rows.json()
            assert len(pre_list) == 1, "回滚应生成恰好一条 pre_rollback 快照"
            pre_detail = await client.get(_SNAP_URL.format(nid=nid, cid=cid) + f"/{pre_list[0]['id']}")
            pre = pre_detail.json()
            assert pre["content"] == v2_html, "pre_rollback 应保存回滚前的当前内容"
            assert pre["word_count"] == word_count_v2
    finally:
        _clear_overrides()
        await engine.dispose()


@pytest.mark.asyncio
async def test_diff_between_two_versions_returns_summary():
    """两版对比：GET /{a}/diff/{b} 返回行级摘要 + html（html 键向后兼容）。"""
    engine, SL, owner, _stranger, nid, _nbid, cid, _cbid = await _make_world()
    _install_overrides(SL, owner)
    try:
        async with _client() as client:
            v1_html = "<p>第一行</p><p>第二行</p>"
            await client.put(f"/api/novels/{nid}/chapters/{cid}", json={"content": v1_html})
            snaps = (await client.get(_SNAP_URL.format(nid=nid, cid=cid))).json()
            assert len(snaps) == 1
            sid_v1 = snaps[0]["id"]

            v2_html = "<p>第一行</p><p>第二行改</p><p>新加的行</p>"
            await client.put(f"/api/novels/{nid}/chapters/{cid}", json={"content": v2_html})
            manual = await client.post(_SNAP_URL.format(nid=nid, cid=cid), json={"label": "v2"})
            assert manual.status_code == 200, manual.text
            sid_v2 = manual.json()["id"]
            assert sid_v2 != sid_v1, "内容不同时 manual 快照必须新建（不得去重命中 v1）"

            diff = await client.get(
                _SNAP_URL.format(nid=nid, cid=cid) + f"/{sid_v1}/diff/{sid_v2}"
            )
            assert diff.status_code == 200, diff.text
            body = diff.json()
            assert "html" in body, "html 键必须保留（既有前端依赖）"
            assert "summary" in body, "本批次新增：行级差异摘要"
            s = body["summary"]
            # strip_html 实测：v1="第一行\n第二行"，v2="第一行\n第二行改\n新加的行"
            # opcodes：equal(第一行) + replace(第二行→[第二行改, 新加的行])
            assert s["added"] == 1
            assert s["removed"] == 0
            assert s["changed"] == 1
            assert s["added_lines"] == ["新加的行"]
            assert s["removed_lines"] == []
            assert s["changed_pairs"] == [{"old": "第二行", "new": "第二行改"}]
    finally:
        _clear_overrides()
        await engine.dispose()


@pytest.mark.asyncio
async def test_diff_current_keyword_summary():
    """与当前对比：b=current 的摘要基于当前章节正文（不建临时快照）。"""
    engine, SL, owner, _stranger, nid, _nbid, cid, _cbid = await _make_world()
    _install_overrides(SL, owner)
    try:
        async with _client() as client:
            await client.put(f"/api/novels/{nid}/chapters/{cid}", json={"content": "<p>旧</p>"})
            snaps = (await client.get(_SNAP_URL.format(nid=nid, cid=cid))).json()
            sid_v1 = snaps[0]["id"]

            current_html = "<p>旧</p><p>新加段落</p>"
            await client.put(f"/api/novels/{nid}/chapters/{cid}", json={"content": current_html})
            diff = await client.get(
                _SNAP_URL.format(nid=nid, cid=cid) + f"/{sid_v1}/diff/current"
            )
            assert diff.status_code == 200, diff.text
            s = diff.json()["summary"]
            # strip_html("旧") = "旧"；strip_html(current) = "旧\n新加段落" → 纯插入一行
            assert s["added"] == 1
            assert s["removed"] == 0
            assert s["changed"] == 0
            assert s["added_lines"] == ["新加段落"]
    finally:
        _clear_overrides()
        await engine.dispose()


@pytest.mark.asyncio
async def test_foreign_chapter_snapshot_access_denied():
    """越权双闸：别人书（novel 归属闸）与跨书章节（chapter 归属闸）一律 404。"""
    engine, SL, owner, stranger, nid_a, nid_b, cid_a, cid_b = await _make_world()
    try:
        # 先以 owner 身份造两版快照，供越权读/回滚/对比用
        _install_overrides(SL, owner)
        async with _client() as client:
            await client.put(f"/api/novels/{nid_a}/chapters/{cid_a}", json={"content": "<p>机密正文</p>"})
            snaps = (await client.get(_SNAP_URL.format(nid=nid_a, cid=cid_a))).json()
            assert len(snaps) == 1
            snap_id = snaps[0]["id"]
        _clear_overrides()

        # 闸 1：stranger 访问 owner 的书 → novel 归属闸 404
        _install_overrides(SL, stranger)
        async with _client() as client:
            r1 = await client.get(_SNAP_URL.format(nid=nid_a, cid=cid_a))
            assert r1.status_code == 404
            # 闸 2：owner 的 novel_id + stranger 的 chapter_id（跨书章不属此小说）→ 404
            # （快照虽挂在 cid_b 上，但路由先判 chapter.novel_id == novel.id，必不过）
            r2 = await client.get(_SNAP_URL.format(nid=nid_a, cid=cid_b))
            assert r2.status_code == 404
            r3 = await client.post(_SNAP_URL.format(nid=nid_a, cid=cid_b) + f"/{snap_id}/restore")
            assert r3.status_code == 404
            r4 = await client.get(_SNAP_URL.format(nid=nid_a, cid=cid_b) + f"/{snap_id}/diff/current")
            assert r4.status_code == 404
        _clear_overrides()
    finally:
        _clear_overrides()
        await engine.dispose()
