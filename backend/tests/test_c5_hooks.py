"""批次六 c5：开头/结尾钩子库——hooks_library 新表 + 种子幂等灌库 + GET 列表/分类/搜索。

对应实现：
- app/data/hooks_seed.json：≥30 条种子，三类（opening 开场钩 / cliffhanger 断章钩 /
  ending 结尾留扣）均衡，字段 {category, title, technique, example, adaptation_tips}。
- app/hook_seed.py：load_hooks_seed() 读种子；seed_hooks(session) 空表才全量灌
  （与 FTS 首次导入同款语义）——重复启动不重复灌，非空表零覆盖；
  format_hook_insert() 纯函数生成插入文本（【钩子·分类中文名】提示行 + example，
  纯文本两行）。
- app/models.py HookEntry：hooks_library 表，create_all 自动建（与 t8/t9/t10 同口径，
  无需 _ensure_column）。
- app/routers/hooks.py：GET /api/hooks?category=&q=——登录即可（get_current_user）；
  category 精确过滤（非法值 400，与 snapshots.py trigger 校验同款）；q 模糊搜
  title/technique/example；每条附 insert_text（后端单一来源生成，前端直接插入光标处）。

范式沿用 tests/test_b9_publish_plan.py：内存 SQLite + dependency_overrides[get_db]
+ dependency_overrides[get_current_user] 注入替身，走真实路由栈。init_db 启动灌库
的端到端用例沿用 test_wire_observe.py::test_init_db_repairs_legacy_db 的 monkeypatch
engine/SessionLocal 换库手法（tmp_path 文件库，跑真实 init_db）。
"""

import json
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import db as app_db
from app.deps import get_current_user, get_db
from app.hook_seed import (
    CATEGORY_LABELS,
    format_hook_insert,
    load_hooks_seed,
    seed_hooks,
)
from app.main import app
from app.models import Base, HookEntry, User

SEED_PATH = Path(__file__).resolve().parent.parent / "app" / "data" / "hooks_seed.json"

REQUIRED_FIELDS = {"category", "title", "technique", "example", "adaptation_tips"}


class _AnonUser:
    """E2E 依赖覆盖用的轻量用户替身：与 test_b9 同款。"""

    def __init__(self, user_id: int = 1, role: str = "author"):
        self.id = user_id
        self.role = role


async def _make_world(seed: bool = False):
    """内存库 + create_all；seed=True 时先灌钩子种子。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    SL = async_sessionmaker(engine, expire_on_commit=False)
    async with SL() as s:
        s.add(User(username="c5-user", password_hash="x", role="author"))
        await s.commit()
        if seed:
            await seed_hooks(s)
    return engine, SL


def _install_overrides(SL, user: bool = True) -> None:
    async def _override_db():
        async with SL() as ss:
            yield ss

    app.dependency_overrides[get_db] = _override_db
    if user:
        app.dependency_overrides[get_current_user] = lambda: _AnonUser()


def _clear_overrides() -> None:
    app.dependency_overrides.pop(get_db, None)
    app.dependency_overrides.pop(get_current_user, None)


# ---------- 用例 1：种子文件——条数与分类均衡、字段齐全非空 ----------


def test_seed_json_exists_and_balanced():
    """种子 ≥30 条；三类每类 ≥10；四要素字段齐全且非空。"""
    assert SEED_PATH.is_file(), f"种子文件不存在：{SEED_PATH}"
    data = load_hooks_seed()
    assert len(data) >= 30, f"种子应 ≥30 条，实际 {len(data)} 条"
    per_cat = {c: sum(1 for d in data if d["category"] == c) for c in CATEGORY_LABELS}
    for cat, n in per_cat.items():
        assert n >= 10, f"分类 {cat} 应 ≥10 条，实际 {n} 条"
    assert sum(per_cat.values()) == len(data), "存在未知 category 的条目"
    for d in data:
        assert REQUIRED_FIELDS <= set(d.keys()), f"条目缺字段：{d.get('title')}"
        for k in REQUIRED_FIELDS:
            assert isinstance(d[k], str) and d[k].strip(), f"条目 {d['title']} 的 {k} 为空"
    # example 要写得像网文：短示例（1-3 句的体量），不是长段落
    for d in data:
        assert len(d["example"]) <= 200, f"条目 {d['title']} 的 example 过长（{len(d['example'])} 字）"


def test_seed_json_raw_file_valid():
    """原始 JSON 文件本身可解析（不经 load_hooks_seed 的容错路径）。"""
    raw = json.loads(SEED_PATH.read_text(encoding="utf-8"))
    assert isinstance(raw, list) and len(raw) >= 30


# ---------- 用例 2：format_hook_insert 纯函数（插入格式单一来源） ----------


def test_format_hook_insert_two_plain_lines():
    """格式：第一行【钩子·分类中文名】technique，第二行 example；纯文本无 HTML。"""
    out = format_hook_insert("opening", "危机开场的手法说明", "示例正文一句话。")
    assert out == "【钩子·开场钩】危机开场的手法说明\n示例正文一句话。"
    assert "<" not in out and ">" not in out, "插入文本必须是纯文本，不得夹带 HTML"
    assert out.count("\n") == 1, "应为两行结构（提示行 + 示例行），仅一个换行"


@pytest.mark.parametrize(
    "category,label",
    [("opening", "开场钩"), ("cliffhanger", "断章钩"), ("ending", "结尾留扣")],
)
def test_format_hook_insert_category_labels(category: str, label: str):
    out = format_hook_insert(category, "t", "e")
    assert out.startswith(f"【钩子·{label}】"), f"分类 {category} 应映射为「{label}」，实际：{out!r}"


def test_format_hook_insert_multiline_example_kept_verbatim():
    """example 自带换行时原样保留（前端 insertAtCursor 按换行分段，每段可编辑）。"""
    out = format_hook_insert("ending", "手法", "第一句。\n第二句。")
    assert out.endswith("第一句。\n第二句。"), "example 内容必须原样保留"


def test_category_labels_cover_seed_categories():
    """三分类中文映射完备——前端 tab 与 insert_text 的分类名都从这里来。"""
    assert set(CATEGORY_LABELS) == {"opening", "cliffhanger", "ending"}


# ---------- 用例 3：seed_hooks 幂等——重复启动不重复灌、非空表不覆盖 ----------


@pytest.mark.asyncio
async def test_seed_hooks_inserts_all_and_is_idempotent():
    """空表灌一次 = 种子全量；再灌两次行数不变（模拟重启两轮）。"""
    engine, SL = await _make_world()
    try:
        async with SL() as s:
            n_seed = len(load_hooks_seed())
            added1 = await seed_hooks(s)
            assert added1 == n_seed, f"首次灌库应新增 {n_seed} 条，实际 {added1}"
            added2 = await seed_hooks(s)
            added3 = await seed_hooks(s)
            assert added2 == 0 and added3 == 0, f"重复启动不得重复灌，实际 +{added2}/+{added3}"
            total = (
                await s.execute(select(func.count()).select_from(HookEntry))
            ).scalar_one()
            assert total == n_seed, f"灌三次后应仍 {n_seed} 行，实际 {total} 行"
            # 无重复：按 (category, title) 数一遍
            pairs = (
                (
                    await s.execute(
                        select(HookEntry.category, HookEntry.title).distinct()
                    )
                )
                .all()
            )
            assert len(pairs) == total, "(category,title) 组合数应等于行数（无重复）"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_seed_hooks_skips_non_empty_table():
    """非空表一律不灌、零覆盖——幂等语义与 FTS 首次导入同款（空表才全量灌）。

    场景：表里已有数据（手工插入模拟将来可能出现的作者数据）→ seed 是 no-op。
    防两种变异：①无条件全量灌——会叠加 36 条种子形成重复；
    ②覆盖式灌——会改掉既有行的内容。
    """
    engine, SL = await _make_world()
    try:
        async with SL() as s:
            s.add(
                HookEntry(
                    category="opening",
                    title="作者自己的钩子",
                    technique="作者版本",
                    example="作者示例。",
                    adaptation_tips="作者要点。",
                )
            )
            await s.commit()
        async with SL() as s:
            added = await seed_hooks(s)
            assert added == 0, f"非空表应不灌，实际新增 {added}"
            total = (
                await s.execute(select(func.count()).select_from(HookEntry))
            ).scalar_one()
            assert total == 1, f"非空表应保持原样 1 行，实际 {total} 行"
            row = (await s.execute(select(HookEntry))).scalars().one()
            assert row.technique == "作者版本", "已有行内容不得被种子覆盖"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_seed_hooks_rejects_unknown_category():
    """category 不在三分类中的条目 → ValueError（灌库 fail-fast，不静默入库）。

    空表 + extra 注入坏条目：坏条目在插前校验被拦，绝不静默入库。
    """
    engine, SL = await _make_world()
    try:
        async with SL() as s:
            bad = dict(
                category="bogus",
                title="坏分类条目",
                technique="t",
                example="e",
                adaptation_tips="a",
            )
            with pytest.raises(ValueError):
                await seed_hooks(s, extra=[bad])
            total = (
                await s.execute(select(func.count()).select_from(HookEntry))
            ).scalar_one()
            assert total == 0, "fail-fast 后不得有半截数据入库"
    finally:
        await engine.dispose()


# ---------- 用例 4：init_db 启动灌库端到端（真实 init_db + 文件库） ----------


@pytest.mark.asyncio
async def test_init_db_seeds_hooks_and_reboot_is_idempotent(tmp_path, monkeypatch):
    """真实 init_db 跑两轮（模拟两次启动）：首轮灌满，次轮行数不变。"""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'c5hooks.db'}")
    monkeypatch.setattr(app_db, "engine", engine)
    monkeypatch.setattr(app_db, "SessionLocal", async_sessionmaker(engine, expire_on_commit=False))
    try:
        await app_db.init_db()
        async with app_db.SessionLocal() as s:
            first = (
                await s.execute(select(func.count()).select_from(HookEntry))
            ).scalar_one()
        assert first == len(load_hooks_seed()), f"启动灌库应 {len(load_hooks_seed())} 条，实际 {first}"

        await app_db.init_db()  # 第二次启动
        async with app_db.SessionLocal() as s:
            second = (
                await s.execute(select(func.count()).select_from(HookEntry))
            ).scalar_one()
        assert second == first, f"重复启动不得重复灌：首轮 {first}，次轮 {second}"
    finally:
        await engine.dispose()


# ---------- 用例 5：GET /api/hooks——鉴权、全量、insert_text ----------


@pytest.mark.asyncio
async def test_api_requires_login():
    """不注入用户 → 401（鉴权随现有惯例：get_current_user）。"""
    engine, SL = await _make_world(seed=True)
    _install_overrides(SL, user=False)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.get("/api/hooks")
            assert r.status_code == 401, f"未登录应 401，实际 {r.status_code}"
    finally:
        _clear_overrides()
        await engine.dispose()


@pytest.mark.asyncio
async def test_api_lists_all_with_insert_text():
    """全量列表：36 条齐全，字段完整，insert_text 与纯函数输出一致。"""
    engine, SL = await _make_world(seed=True)
    _install_overrides(SL)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.get("/api/hooks")
            assert r.status_code == 200, f"应 200，实际 {r.status_code}: {r.text}"
            rows = r.json()
            assert len(rows) == len(load_hooks_seed())
            first = rows[0]
            for field in ("id", "category", "category_label", "title", "technique", "example", "adaptation_tips", "insert_text"):
                assert field in first, f"响应缺字段 {field}"
            sample = next(x for x in rows if x["title"] == "危机开场")
            assert sample["category_label"] == "开场钩"
            assert sample["insert_text"] == format_hook_insert(
                sample["category"], sample["technique"], sample["example"]
            ), "insert_text 必须由 format_hook_insert 生成（单一来源）"
    finally:
        _clear_overrides()
        await engine.dispose()


# ---------- 用例 6：category 过滤与非法值 400 ----------


@pytest.mark.asyncio
async def test_api_category_filter():
    engine, SL = await _make_world(seed=True)
    _install_overrides(SL)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            for cat, label in CATEGORY_LABELS.items():
                r = await c.get("/api/hooks", params={"category": cat})
                assert r.status_code == 200, r.text
                rows = r.json()
                assert len(rows) >= 10, f"{cat} 应 ≥10 条，实际 {len(rows)}"
                assert all(x["category"] == cat for x in rows), f"{cat} 过滤漏进了其他分类"

            r = await c.get("/api/hooks")  # 不带 category = 全量
            assert len(r.json()) == len(load_hooks_seed())
    finally:
        _clear_overrides()
        await engine.dispose()


@pytest.mark.asyncio
async def test_api_unknown_category_is_400():
    engine, SL = await _make_world(seed=True)
    _install_overrides(SL)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.get("/api/hooks", params={"category": "bogus"})
            assert r.status_code == 400, f"未知分类应 400，实际 {r.status_code}"
    finally:
        _clear_overrides()
        await engine.dispose()


# ---------- 用例 7：q 模糊搜索 title/technique/example ----------


@pytest.mark.asyncio
async def test_api_q_searches_title_technique_example():
    """三个字段各自命中：q 关键词按种子数据实测唯一，断言命中且不串场。"""
    engine, SL = await _make_world(seed=True)
    _install_overrides(SL)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            # title 命中：「故人归来」
            r = await c.get("/api/hooks", params={"q": "故人"})
            assert r.status_code == 200, r.text
            rows = r.json()
            assert any(x["title"] == "故人归来" for x in rows), "q 应搜到 title 命中的条目"
            assert len(rows) == 1, f"「故人」在种子里应唯一命中，实际 {len(rows)} 条"

            # technique 命中：危机开场的 technique 含「生死关头」
            r = await c.get("/api/hooks", params={"q": "生死关头"})
            rows = r.json()
            assert any(x["title"] == "危机开场" for x in rows), "q 应搜到 technique 命中的条目"

            # example 命中：「豆浆」只在「反常场景」的示例里
            r = await c.get("/api/hooks", params={"q": "豆浆"})
            rows = r.json()
            assert len(rows) == 1 and rows[0]["title"] == "反常场景", (
                f"q 应搜到 example 命中的条目，实际 {[x['title'] for x in rows]}"
            )

            # q + category 叠加
            r = await c.get("/api/hooks", params={"q": "豆浆", "category": "ending"})
            assert r.json() == [], "category 过滤与 q 应叠加生效"

            # 无命中 → 空列表（不是 404/500）
            r = await c.get("/api/hooks", params={"q": "不存在的词xyz"})
            assert r.status_code == 200 and r.json() == []
    finally:
        _clear_overrides()
        await engine.dispose()


@pytest.mark.asyncio
async def test_api_q_matches_seed_data_exact():
    """搜索关键词的唯一性由种子数据本身保证（防种子改动后断言漂移）。"""
    data = load_hooks_seed()
    for kw, field, title in [("故人", "title", "故人归来"), ("生死关头", "technique", "危机开场"), ("豆浆", "example", "反常场景")]:
        hits = [d for d in data if kw in d[field]]
        assert [d["title"] for d in hits] == [title], f"关键词 {kw!r} 应只命中 {field} 的 {title}，实际 {[d['title'] for d in hits]}"


@pytest.mark.asyncio
async def test_seed_hooks_mixed_batch_fails_fast_without_pending_objects():
    """混合批次（合法条目在前、坏条目在后）：校验须先全部过完再 add。

    单遍"边校验边 add"会在坏条目抛出前留下已 pending 的 HookEntry——调用方若
    接着 commit，半截数据就进库了（fail-fast 变半截入库）。这里抛错后继续 commit
    一次，断言库里仍是 0 条。
    """
    engine, SL = await _make_world()
    try:
        async with SL() as s:
            good = dict(
                category="opening",
                title="合法的开场钩",
                technique="t",
                example="e",
                adaptation_tips="a",
            )
            bad = dict(category="bogus", title="坏分类条目", technique="t", example="e", adaptation_tips="a")
            with pytest.raises(ValueError):
                await seed_hooks(s, extra=[good, bad])
            await s.commit()  # 若校验前已 add，这里就会把 good 写进库
            total = (await s.execute(select(func.count()).select_from(HookEntry))).scalar_one()
            assert total == 0, "混合批次 fail-fast 后不得留下 pending 对象（commit 也不能带进库）"
    finally:
        await engine.dispose()
