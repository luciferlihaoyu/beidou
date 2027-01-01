"""批次六 c2：创作存证链——本地 hash 链 + 验链 + 篡改检测（tier-1）。

对应实现：
- models.py 新增 EvidenceChain：novel_id FK CASCADE；chapter_id **故意不建外键**
  （链行必须在章节删除后仍存活——删章即销毁证据与存证目的相悖；照 library_items
  xj_owner_user_id 的"故意不建 FK"先例）；新表由 db.init_db 的 create_all 自动建
  （t8/t9/t10 同口径，无需 _ensure_column）。
- evidence_service.py：hash 拼接格式写死常量（GENESIS_PREV_HASH / HASH_FIELD_SEP /
  created_at 归一化），verify 重算整条链逐环比对。
- routers/evidence.py：GET /api/novels/{nid}/evidence-chain（升序全量）+
  GET /api/novels/{nid}/evidence-chain/verify → {ok, broken_at, total}。
- 挂接点：chapters.py update_chapter 的**内容实际变化**路径（data.content 非 None 且
  与旧值不同才追加；只改标题/状态/标签不追加，同内容重复保存也不追加）。

诚实边界（tier-1）：只防"单行篡改/误改"，不防"整库替换"（攻击者整库重写可造新链）；
tier-2 外部可信时间戳在批次六 c4。

范式沿用 tests/test_b9_publish_plan.py：内存 SQLite + dependency_overrides[get_db]
+ dependency_overrides[get_current_user] 注入 _AnonUser 替身，走真实路由栈，不经 JWT。
"""

import hashlib
from datetime import datetime, timezone

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import evidence_service
from app.deps import get_current_user, get_db
from app.evidence_service import (
    GENESIS_PREV_HASH,
    compute_hash,
    content_sha256_of,
    created_at_str,
)
from app.main import app
from app.models import Base, Chapter, Novel, User

_CHAIN_URL = "/api/novels/{nid}/evidence-chain"


class _AnonUser:
    """E2E 依赖覆盖用的轻量用户替身：与 test_b9 同款。"""

    def __init__(self, user_id: int, role: str = "author"):
        self.id = user_id
        self.role = role


def _sqlite_dt(s) -> datetime:
    """SQLite DATETIME 存储格式（空格分隔、无时区）→ naive datetime。

    raw SQL 读回的 created_at 是字符串；ORM 读回是 naive datetime。
    两者同一时刻，strptime 后交给 created_at_str 归一化即等价（生产形状对拍，
    见 app/evidence_service.created_at_str 的 round-trip 注释）。
    """
    return datetime.strptime(s, "%Y-%m-%d %H:%M:%S.%f")


async def _make_world():
    """建双用户双书世界：owner 拥有 novel_a（含一章），stranger 拥有 novel_b。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    SL = async_sessionmaker(engine, expire_on_commit=False)
    async with SL() as s:
        owner = User(username="c2-owner", password_hash="x", role="author")
        stranger = User(username="c2-stranger", password_hash="x", role="author")
        s.add_all([owner, stranger])
        await s.flush()
        novel_a = Novel(user_id=owner.id, title="C2本书")
        novel_b = Novel(user_id=stranger.id, title="C2别家的书")
        s.add_all([novel_a, novel_b])
        await s.flush()
        chapter = Chapter(novel_id=novel_a.id, title="第一章", content="<p>旧稿</p>", word_count=2, sort_order=1)
        s.add(chapter)
        await s.commit()
        await s.refresh(chapter)
        return engine, SL, owner.id, stranger.id, novel_a.id, novel_b.id, chapter.id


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


@pytest_asyncio.fixture
async def world():
    """每用例一份独立世界；结束清理 overrides 并释放引擎。"""
    engine, SL, owner_id, stranger_id, novel_a, novel_b, chapter_id = await _make_world()
    _install_overrides(SL, owner_id)
    yield SL, owner_id, stranger_id, novel_a, novel_b, chapter_id
    _clear_overrides()
    await engine.dispose()


async def _put_content(nid: int, cid: int, content: str, **extra) -> AsyncClient:
    """以 owner 身份 PUT 章节内容；返回该次响应的 AsyncClient（caller 负责 aclose）。"""
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    body = {"content": content, **extra}
    resp = await client.put(f"/api/novels/{nid}/chapters/{cid}", json=body)
    return resp, client


# ---------- A. 纯函数层：拼接格式写死并被测试钉住 ----------


def test_genesis_prev_hash_is_64_zeros():
    """链起点 prev_hash 固定为 64 个 0（写死常量）。"""
    assert GENESIS_PREV_HASH == "0" * 64
    assert len(GENESIS_PREV_HASH) == 64


def test_compute_hash_matches_documented_format():
    """hash = sha256( prev_hash | chapter_id | content_sha256 | created_at )，分隔符 |，
    字节串 UTF-8。此用例手工按文档格式拼 payload 对拍，实现换分隔符/漏字段立刻红。"""
    prev = "a" * 64
    csha = hashlib.sha256("正文".encode("utf-8")).hexdigest()
    dt = datetime(2026, 1, 7, 12, 30, 45, 123456, tzinfo=timezone.utc)
    manual_payload = f"{prev}|42|{csha}|2026-01-07T12:30:45.123456+00:00"
    expected = hashlib.sha256(manual_payload.encode("utf-8")).hexdigest()
    got = compute_hash(prev, 42, csha, dt)
    assert got == expected
    assert len(got) == 64


def test_compute_hash_changes_on_any_field_change():
    """四要素任一变化 → hash 变（链式敏感性）。"""
    prev = "a" * 64
    csha = "b" * 64
    dt = datetime(2026, 1, 7, tzinfo=timezone.utc)
    base = compute_hash(prev, 1, csha, dt)
    assert compute_hash("c" * 64, 1, csha, dt) != base, "prev_hash 变必须变 hash"
    assert compute_hash(prev, 2, csha, dt) != base, "chapter_id 变必须变 hash"
    assert compute_hash(prev, 1, "d" * 64, dt) != base, "content_sha256 变必须变 hash"
    assert compute_hash(prev, 1, csha, datetime(2026, 1, 8, tzinfo=timezone.utc)) != base, (
        "created_at 变必须变 hash"
    )


def test_created_at_str_normalizes_naive_as_utc():
    """DB 读出的 naive datetime 按 UTC 归一化后，与写入时的 aware UTC 同串
    （round-trip 一致性是 verify 重算成立的前提）。"""
    aware = datetime(2026, 1, 7, 12, 30, 45, 123456, tzinfo=timezone.utc)
    naive = datetime(2026, 1, 7, 12, 30, 45, 123456)  # 同时刻，无 tzinfo
    assert created_at_str(naive) == created_at_str(aware)
    assert created_at_str(aware) == "2026-01-07T12:30:45.123456+00:00"


def test_content_sha256_is_utf8_hex():
    assert content_sha256_of("正文") == hashlib.sha256("正文".encode("utf-8")).hexdigest()
    assert len(content_sha256_of("")) == 64


# ---------- B. 端点 E2E：保存入链 / 衔接 / verify / 篡改 / 越权 ----------


@pytest.mark.asyncio
async def test_save_chapter_appends_link_with_recomputable_hash(world):
    """保存章节 → 链上多一条：seq=1、prev=genesis、content_sha256 对拍、hash 可复现。"""
    SL, _, _, novel_a, _, chapter_id = world
    resp, client = await _put_content(novel_a, chapter_id, "<p>第一版正文</p>")
    assert resp.status_code == 200, resp.text
    await client.aclose()

    async with SL() as s:
        rows = (
            await s.execute(
                text(
                    "SELECT seq, chapter_id, content_sha256, prev_hash, hash, created_at"
                    " FROM evidence_chain WHERE novel_id=:nid ORDER BY seq"
                ),
                {"nid": novel_a},
            )
        ).fetchall()
        assert len(rows) == 1, "保存一次正文应恰好追加一环"
        seq, cid, csha, prev, h, cat = rows[0]
        assert seq == 1
        assert cid == chapter_id
        assert csha == content_sha256_of("<p>第一版正文</p>")
        assert prev == GENESIS_PREV_HASH, "首环 prev_hash 必须是 genesis"
        assert h == compute_hash(prev, chapter_id, csha, _sqlite_dt(cat)), "hash 必须能用链上字段重算复现"


@pytest.mark.asyncio
async def test_multi_chapter_save_seq_increases_and_links(world):
    """多章保存顺序入链：seq 递增，第 n 环 prev_hash == 第 n-1 环 hash。"""
    SL, _, _, novel_a, _, chapter_id = world
    async with SL() as s:
        ch2 = Chapter(novel_id=novel_a, title="第二章", content="", word_count=0, sort_order=2)
        s.add(ch2)
        await s.commit()
        await s.refresh(ch2)
        ch2_id = ch2.id

    for content in ("<p>甲</p>", "<p>乙</p>", "<p>丙</p>"):
        resp, client = await _put_content(novel_a, chapter_id, content)
        assert resp.status_code == 200
        await client.aclose()

    async with SL() as s:
        rows = (
            await s.execute(
                text("SELECT seq, hash, prev_hash FROM evidence_chain WHERE novel_id=:nid ORDER BY seq"),
                {"nid": novel_a},
            )
        ).fetchall()
        assert [r[0] for r in rows] == [1, 2, 3], "seq 应从 1 连续递增"
        assert rows[0][2] == GENESIS_PREV_HASH
        assert rows[1][2] == rows[0][1], "第 2 环 prev_hash 应衔接第 1 环 hash"
        assert rows[2][2] == rows[1][1], "第 3 环 prev_hash 应衔接第 2 环 hash"

    # 第二章也保存一次 → 链上第 4 环，chapter_id 是第二章
    resp, client = await _put_content(novel_a, ch2_id, "<p>第二章正文</p>")
    assert resp.status_code == 200
    await client.aclose()
    async with SL() as s:
        rows = (
            await s.execute(
                text("SELECT seq, chapter_id, prev_hash, hash FROM evidence_chain WHERE novel_id=:nid ORDER BY seq"),
                {"nid": novel_a},
            )
        ).fetchall()
        assert rows[-1][0] == 4 and rows[-1][1] == ch2_id
        assert rows[-1][2] == rows[-2][3], "第 4 环 prev_hash 应衔接第 3 环 hash（跨章同链）"


@pytest.mark.asyncio
async def test_list_chain_ascending_with_all_fields(world):
    """GET 列表：升序全量，每条含 seq/chapter_id/content_sha256/hash/created_at/prev_hash。"""
    SL, _, _, novel_a, _, chapter_id = world
    resp, client = await _put_content(novel_a, chapter_id, "<p>一</p>")
    await client.aclose()
    resp, client = await _put_content(novel_a, chapter_id, "<p>二</p>")
    await client.aclose()

    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    resp = await client.get(_CHAIN_URL.format(nid=novel_a))
    assert resp.status_code == 200
    data = resp.json()
    assert isinstance(data, list) and len(data) == 2
    assert data[0]["seq"] == 1 and data[1]["seq"] == 2, "升序"
    for row in data:
        for field in ("seq", "chapter_id", "content_sha256", "prev_hash", "hash", "created_at"):
            assert field in row, f"列表缺字段 {field}"
    assert data[0]["hash"] != data[1]["hash"]
    await client.aclose()


@pytest.mark.asyncio
async def test_verify_empty_chain_ok_total_zero(world):
    """空链 verify → {ok: true, broken_at: null, total: 0}。"""
    _, _, _, novel_a, _, _ = world
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    resp = await client.get(_CHAIN_URL.format(nid=novel_a) + "/verify")
    assert resp.status_code == 200
    body = resp.json()
    assert body == {"ok": True, "broken_at": None, "total": 0}
    await client.aclose()


@pytest.mark.asyncio
async def test_verify_ok_on_untampered_chain(world):
    """正常链 verify → ok=true, total=n, broken_at=null。"""
    _, _, _, novel_a, _, chapter_id = world
    for i in range(3):
        resp, client = await _put_content(novel_a, chapter_id, f"<p>版本{i}</p>")
        await client.aclose()
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    resp = await client.get(_CHAIN_URL.format(nid=novel_a) + "/verify")
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "broken_at": None, "total": 3}
    await client.aclose()


@pytest.mark.asyncio
async def test_tamper_first_link_detected(world):
    """篡改检测（核心）：直接 UPDATE 首环 content_sha256 → verify 红且 broken_at=1。"""
    SL, _, _, novel_a, _, chapter_id = world
    for i in range(3):
        resp, client = await _put_content(novel_a, chapter_id, f"<p>第{i}版</p>")
        await client.aclose()

    async with SL() as s:
        await s.execute(
            text("UPDATE evidence_chain SET content_sha256=:c WHERE novel_id=:nid AND seq=1"),
            {"c": "f" * 64, "nid": novel_a},
        )
        await s.commit()
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    resp = await client.get(_CHAIN_URL.format(nid=novel_a) + "/verify")
    assert resp.status_code == 200
    assert resp.json() == {"ok": False, "broken_at": 1, "total": 3}, (
        "content_sha256 被改 → hash 重算不一致 → broken_at 必须指向被改环"
    )
    await client.aclose()


@pytest.mark.asyncio
async def test_tamper_middle_and_last_links_detected(world):
    """篡改中间环 / 末环 hash → broken_at 精确指向被改的那一环。"""
    SL, _, _, novel_a, _, chapter_id = world
    for i in range(4):
        resp, client = await _put_content(novel_a, chapter_id, f"<p>v{i}</p>")
        await client.aclose()

    async def _verify():
        client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
        r = await client.get(_CHAIN_URL.format(nid=novel_a) + "/verify")
        await client.aclose()
        return r.json()

    # 篡改第 2 环的 hash（中间环）→ broken_at=2
    async with SL() as s:
        await s.execute(
            text("UPDATE evidence_chain SET hash=:h WHERE novel_id=:nid AND seq=2"),
            {"h": "e" * 64, "nid": novel_a},
        )
        await s.commit()
    assert await _verify() == {"ok": False, "broken_at": 2, "total": 4}, "中间环被改必须指向 seq=2"

    # 复原第 2 环（从 chapter 内容重算不可能，此处直接重建正确的 hash 以便测末环）
    async with SL() as s:
        row = (
            await s.execute(
                text("SELECT prev_hash, chapter_id, content_sha256, created_at FROM evidence_chain WHERE seq=2 AND novel_id=:nid"),
                {"nid": novel_a},
            )
        ).fetchone()
        fixed = compute_hash(row[0], row[1], row[2], _sqlite_dt(row[3]))
        await s.execute(
            text("UPDATE evidence_chain SET hash=:h WHERE novel_id=:nid AND seq=2"),
            {"h": fixed, "nid": novel_a},
        )
        # 再篡改末环 content_sha256 → broken_at=4
        await s.execute(
            text("UPDATE evidence_chain SET content_sha256=:c WHERE novel_id=:nid AND seq=4"),
            {"c": "9" * 64, "nid": novel_a},
        )
        await s.commit()
    assert await _verify() == {"ok": False, "broken_at": 4, "total": 4}, "末环 content_sha256 被改必须指向 seq=4"

    # 只改 prev_hash（衔接断裂）→ broken_at 指向被改环
    async with SL() as s:
        await s.execute(
            text("UPDATE evidence_chain SET content_sha256=:c WHERE novel_id=:nid AND seq=4"),
            {"c": content_sha256_of("<p>v3</p>"), "nid": novel_a},  # 先复原末环
        )
        await s.execute(
            text("UPDATE evidence_chain SET prev_hash=:p WHERE novel_id=:nid AND seq=3"),
            {"p": "7" * 64, "nid": novel_a},
        )
        await s.commit()
    assert await _verify() == {"ok": False, "broken_at": 3, "total": 4}, "prev_hash 衔接被改必须指向 seq=3"


@pytest.mark.asyncio
async def test_title_only_save_no_new_link(world):
    """只改标题（content 不传）→ 不追加新环（挂接点只在内容变化时）。"""
    SL, _, _, novel_a, _, chapter_id = world
    resp, client = await _put_content(novel_a, chapter_id, "<p>初稿</p>")
    await client.aclose()
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    resp = await client.put(f"/api/novels/{novel_a}/chapters/{chapter_id}", json={"title": "新标题"})
    assert resp.status_code == 200
    await client.aclose()
    async with SL() as s:
        n = (
            await s.execute(
                text("SELECT COUNT(*) FROM evidence_chain WHERE novel_id=:nid"), {"nid": novel_a}
            )
        ).scalar_one()
    assert n == 1, "仅标题变化不得入链"


@pytest.mark.asyncio
async def test_same_content_resave_no_new_link(world):
    """同内容重复保存 → 内容未变，不追加新环（避免自动保存灌链）。"""
    SL, _, _, novel_a, _, chapter_id = world
    for _ in range(2):
        resp, client = await _put_content(novel_a, chapter_id, "<p>同一版</p>")
        assert resp.status_code == 200
        await client.aclose()
    async with SL() as s:
        n = (
            await s.execute(
                text("SELECT COUNT(*) FROM evidence_chain WHERE novel_id=:nid"), {"nid": novel_a}
            )
        ).scalar_one()
    assert n == 1, "同内容重复保存不得重复入链"


@pytest.mark.asyncio
async def test_create_chapter_without_content_no_link(world):
    """创建空章节（POST 不含 content）→ 不入链。"""
    SL, _, _, novel_a, _, _ = world
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    resp = await client.post(f"/api/novels/{novel_a}/chapters", json={"title": "空章"})
    assert resp.status_code == 200
    await client.aclose()
    async with SL() as s:
        n = (
            await s.execute(
                text("SELECT COUNT(*) FROM evidence_chain"), {}
            )
        ).scalar_one()
    assert n == 0, "创建空章节不入链"


@pytest.mark.asyncio
async def test_cross_user_access_is_404(world):
    """越权：stranger 访问 owner 的链列表 / 验链 → 404（随 get_owned_novel 惯例）。"""
    SL, _, stranger_id, novel_a, _, _ = world
    _install_overrides(SL, stranger_id)
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    r1 = await client.get(_CHAIN_URL.format(nid=novel_a))
    r2 = await client.get(_CHAIN_URL.format(nid=novel_a) + "/verify")
    assert r1.status_code == 404, r1.text
    assert r2.status_code == 404, r2.text
    await client.aclose()


@pytest.mark.asyncio
async def test_unauthenticated_access_is_401(world):
    """未登录（无 Authorization 头，get_current_user 走真实路径）→ 401。"""
    SL, _, _, novel_a, _, _ = world
    app.dependency_overrides.pop(get_current_user, None)  # 只留 get_db 覆盖
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    r1 = await client.get(_CHAIN_URL.format(nid=novel_a))
    r2 = await client.get(_CHAIN_URL.format(nid=novel_a) + "/verify")
    assert r1.status_code == 401
    assert r2.status_code == 401
    await client.aclose()


@pytest.mark.asyncio
async def test_verify_recomputes_with_db_roundtrip_created_at(world):
    """DB round-trip 一致性实证：链行 created_at 经 SQLite 写读（aware→naive）后，
    verify 用归一化字符串重算的 hash 与写入时一致（test_created_at_str 的端到端版）。"""
    SL, _, _, novel_a, _, chapter_id = world
    resp, client = await _put_content(novel_a, chapter_id, "<p>往返</p>")
    await client.aclose()
    async with SL() as s:
        row = (
            await s.execute(
                text("SELECT created_at FROM evidence_chain WHERE novel_id=:nid"), {"nid": novel_a}
            )
        ).fetchone()
    assert isinstance(row[0], str), "raw SQL 读回 created_at 是 SQLite 存储字符串"
    stored = _sqlite_dt(row[0])
    assert stored.tzinfo is None, "存储字符串无时区（naive）——verify 端经 created_at_str 归一化"
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    resp = await client.get(_CHAIN_URL.format(nid=novel_a) + "/verify")
    assert resp.json() == {"ok": True, "broken_at": None, "total": 1}, (
        "round-trip 后必须仍能重算复现（created_at 归一化是关键）"
    )
    await client.aclose()


# ---------- F. 返工补强（2027-01-01 独立评审 rv-c2-evidence-b 返工项） ----------


@pytest.mark.asyncio
async def test_verify_detects_seq_not_starting_at_one(world):
    """seq 连续性检查必须有牙：首环 seq=2（prev_hash=genesis、hash 重算正确）。

    这是唯一只有「seq 连续」那道检查能抓住的形状——prev_hash 衔接与 hash 重算都过。
    把 evidence_service.verify_chain 的 `link.seq != expected_seq` 拿掉，本用例必红。
    """
    SL, _, _, novel_a, _, _ = world
    now = datetime(2027, 1, 1, 12, 0, 0)
    csha = content_sha256_of("<p>只有seq不对</p>")
    h = compute_hash(GENESIS_PREV_HASH, 1, csha, now)
    async with SL() as s:
        await s.execute(
            text(
                "INSERT INTO evidence_chain (novel_id, chapter_id, seq, content_sha256, prev_hash, hash, created_at)"
                " VALUES (:nid, 1, 2, :c, :p, :h, :t)"
            ),
            {"nid": novel_a, "c": csha, "p": GENESIS_PREV_HASH, "h": h, "t": now.strftime("%Y-%m-%d %H:%M:%S.%f")},
        )
        await s.commit()
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    resp = await client.get(_CHAIN_URL.format(nid=novel_a) + "/verify")
    assert resp.json() == {"ok": False, "broken_at": 2, "total": 1}, (
        "seq 不从 1 起（断号/被挪动）必须被 seq 连续性检查抓住"
    )
    await client.aclose()


@pytest.mark.asyncio
async def test_verify_detects_deleted_middle_link(world):
    """删掉中间一环（链尾未动）→ verify 红，broken_at 指向缺口后的第一环。"""
    SL, _, _, novel_a, _, chapter_id = world
    for i in range(3):
        resp, client = await _put_content(novel_a, chapter_id, f"<p>删中{i}</p>")
        await client.aclose()
    async with SL() as s:
        await s.execute(
            text("DELETE FROM evidence_chain WHERE novel_id=:nid AND seq=2"), {"nid": novel_a}
        )
        await s.commit()
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    resp = await client.get(_CHAIN_URL.format(nid=novel_a) + "/verify")
    assert resp.json() == {"ok": False, "broken_at": 3, "total": 2}, (
        "删中间环 → 剩余 1,3 → 第 3 环处 seq 断号+prev 不接，broken_at=3"
    )
    await client.aclose()


@pytest.mark.asyncio
async def test_duplicate_seq_rejected_by_unique_constraint(world):
    """(novel_id, seq) 唯一约束存在：并发抢同一 seq 只能失败（fail-closed），不会写出重复环。"""
    from sqlalchemy.exc import IntegrityError

    SL, _, _, novel_a, _, chapter_id = world
    resp, client = await _put_content(novel_a, chapter_id, "<p>一环</p>")
    await client.aclose()
    async with SL() as s:
        with pytest.raises(IntegrityError):
            await s.execute(
                text(
                    "INSERT INTO evidence_chain (novel_id, chapter_id, seq, content_sha256, prev_hash, hash, created_at)"
                    " VALUES (:nid, 1, 1, :c, :p, :h, '2027-01-01 12:00:00.000000')"
                ),
                {"nid": novel_a, "c": "a" * 64, "p": GENESIS_PREV_HASH, "h": "b" * 64},
            )
            await s.commit()
        await s.rollback()
    # 约束拦下后链仍自洽（原来那环没被弄坏）
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    resp = await client.get(_CHAIN_URL.format(nid=novel_a) + "/verify")
    assert resp.json() == {"ok": True, "broken_at": None, "total": 1}
    await client.aclose()


@pytest.mark.asyncio
async def test_list_created_at_is_utc_with_z(world):
    """接口 created_at 必须带时区（UTC 的 Z）——否则前端按本地时区解析会早 8 小时。"""
    SL, _, _, novel_a, _, chapter_id = world
    resp, client = await _put_content(novel_a, chapter_id, "<p>时区</p>")
    await client.aclose()
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    resp = await client.get(_CHAIN_URL.format(nid=novel_a))
    await client.aclose()
    iso = resp.json()[0]["created_at"]
    assert iso.endswith("Z"), f"created_at 应为带 Z 的 UTC ISO，实际 {iso!r}"
    assert datetime.fromisoformat(iso.replace("Z", "+00:00")).tzinfo is not None


@pytest.mark.asyncio
async def test_append_link_rollback_does_not_break_put(world, monkeypatch):
    """并发碰撞回归（C-1）：append_link 撞 (novel_id, seq) 唯一约束时会 rollback 重试，
    rollback 令本 session 的 ORM 对象全部 expire（连主键）。若路由不刷新就返回，
    _ordered_with_numbers 访问 novel.id 触发同步 lazy load → MissingGreenlet → PUT 500。
    这里用"append_link 先 rollback 再正常追加"模拟该路径：PUT 必须 200 且链自洽。"""
    SL, _, _, novel_a, _, chapter_id = world
    resp, client = await _put_content(novel_a, chapter_id, "<p>撞车前一版</p>")
    await client.aclose()
    assert resp.status_code == 200

    real_append = evidence_service.append_link

    async def colliding_append(db, novel_id, chapter_id_, content):
        # 模拟撞约束重试路径的副作用：rollback 使 session 内对象全部 expire
        await db.rollback()
        return await real_append(db, novel_id, chapter_id_, content)

    monkeypatch.setattr(evidence_service, "append_link", colliding_append)

    resp, client = await _put_content(novel_a, chapter_id, "<p>撞车这一版</p>")
    await client.aclose()
    assert resp.status_code == 200, "rollback 后必须刷新 ORM 对象，否则 PUT 会 500（MissingGreenlet）"
    assert resp.json()["content"] == "<p>撞车这一版</p>"

    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    r = await client.get(_CHAIN_URL.format(nid=novel_a) + "/verify")
    await client.aclose()
    assert r.json() == {"ok": True, "broken_at": None, "total": 2}, "链必须自洽（2 环）"


@pytest.mark.asyncio
async def test_migrate_skips_unique_index_when_legacy_duplicates_exist(tmp_path, monkeypatch):
    """老库已有重复 (novel_id, seq) 时，迁移必须跳过建唯一索引并告警，而不是让应用起不来。

    终验 rv-c2-final 注 B 实测：`CREATE UNIQUE INDEX` 在有重复行的老库上抛 IntegrityError
    冒泡到 init_db → 启动失败。修复=建索引前预检，重复则跳过（不自动删数据），人工去重后
    重启自动补建。
    """
    import app.db as app_db
    from sqlalchemy import text

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'c2dup.db'}")
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "CREATE TABLE evidence_chain ("
                "id INTEGER PRIMARY KEY, novel_id INTEGER NOT NULL, seq INTEGER NOT NULL, "
                "hash TEXT, prev_hash TEXT, content_hash TEXT, title TEXT, created_at DATETIME)"
            )
        )
        await conn.execute(
            text("INSERT INTO evidence_chain (novel_id, seq, hash) VALUES (1, 1, 'a'), (1, 1, 'b')")
        )
    monkeypatch.setattr(app_db, "engine", engine)
    monkeypatch.setattr(app_db, "SessionLocal", async_sessionmaker(engine, expire_on_commit=False))
    try:
        await app_db.init_db()  # 不得抛
        async with engine.connect() as conn:
            rows = (
                await conn.execute(
                    text("SELECT name FROM sqlite_master WHERE type='index' AND name='uq_evidence_chain_novel_seq'")
                )
            ).all()
        assert rows == [], "有重复行时应跳过建唯一索引（且不自动删数据）"

        # 人工去重后重启 → 自动补建唯一索引
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM evidence_chain WHERE id = 2"))
        await app_db.init_db()
        async with engine.connect() as conn:
            rows = (
                await conn.execute(
                    text("SELECT name FROM sqlite_master WHERE type='index' AND name='uq_evidence_chain_novel_seq'")
                )
            ).all()
        assert len(rows) == 1, "去重后重启应自动补建唯一索引"
    finally:
        await engine.dispose()
