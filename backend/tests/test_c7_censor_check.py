"""批次六 c7：敏感词检测（发布前自检工作流）单测。

对应实现：
- ``app/censor.py``（**既有**分级检测引擎，本单只做两处向后兼容的扩展）：
  ``check(..., exclude_words=)`` 支持按词停用；issue 增加 ``match`` 字段（命中词/命中片段）。
- ``app/censor_check.py``（新增，发布前检查层）：把 censor.check 的结果转成
  「位置 + 长度 + 上下文片段 + 类别 + 改写建议」，并叠加词库/白名单/停用。
- ``app/censor_seed.py`` + ``app/data/censor_seed.json``（新增）：50–100 条种子词。
- ``app/routers/censor.py``（新增）：词库/白名单 CRUD（前缀
  ``/api/novels/{nid}/settings/censor``，随 settings 路由惯例）。
- ``app/routers/chapters.py``：新增 ``POST .../chapters/{cid}/censor-check``。

诚实边界（测试即边界清单）：
- pos/length 是**纯文本**（``utils.strip_html`` 去标签后的正文）偏移，不是 HTML 偏移；
  前端点击定位按同一纯文本口径换算（TiptapEditor.selectPlainText）。
- 本检测**不是任何平台的确切词库**，词库需长期维护；首轮只给种子词，误报靠
  白名单 + 人工复核。白名单是**整词豁免**（不做上下文/子串豁免），上下文误报由
  censor.SAFE_COMPOUNDS 内置处理。
- 改写建议（suggestion）只对**非 block 档**给：红线词一律 null——本模块不提供
  红线词的替代写法（对齐 censor.py「不提供绕过审核的写法」的模块边界）。
- 无位置的问题（如「重复填充」这类没有 index 的项）pos 为 null，前端不做定位。

范式沿用 tests/test_c3_formatter.py：内存 SQLite + dependency_overrides 注入替身，
走真实路由栈，不经 JWT。
"""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import censor
from app.censor_check import NOTE, SAFE_REPLACEMENTS, SNIPPET_CONTEXT, build_hits
from app.censor_seed import load_censor_seed
from app.deps import get_current_user, get_db
from app.main import app
from app.models import Base, Chapter, CensorWhitelist, CensorWord, Novel, User

_CHECK = "/api/novels/{nid}/chapters/{cid}/censor-check"
_WORDS = "/api/novels/{nid}/settings/censor/words"
_WORD = "/api/novels/{nid}/settings/censor/words/{wid}"
_SEED = "/api/novels/{nid}/settings/censor/words/seed"
_WL = "/api/novels/{nid}/settings/censor/whitelist"
_WL_ID = "/api/novels/{nid}/settings/censor/whitelist/{wid}"


class _AnonUser:
    """E2E 依赖覆盖用的轻量用户替身：与 test_c3/test_b9 同款。"""

    def __init__(self, user_id: int, role: str = "author"):
        self.id = user_id
        self.role = role


async def _make_world(content: str = ""):
    """建双用户世界：owner 拥有 novel（含一章 content），stranger 拥有另一本。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    SL = async_sessionmaker(engine, expire_on_commit=False)
    async with SL() as s:
        owner = User(username="c7-owner", password_hash="x", role="author")
        stranger = User(username="c7-stranger", password_hash="x", role="author")
        s.add_all([owner, stranger])
        await s.flush()
        novel_a = Novel(user_id=owner.id, title="C7本书")
        novel_b = Novel(user_id=stranger.id, title="C7别家的书")
        s.add_all([novel_a, novel_b])
        await s.flush()
        chapter = Chapter(novel_id=novel_a.id, title="c7章", content=content, sort_order=1)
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


def _plain(html: str) -> str:
    from app.utils import strip_html

    return strip_html(html)


# ======================= 纯函数层：位置/片段/建议 =======================


class TestBuildHits:
    """censor_check.build_hits：censor.check 结果 → 带位置与片段的命中列表。"""

    def test_pos_and_length_point_at_the_word(self):
        plain = "他学会了制毒配方。"
        hits = build_hits(plain, censor.check(plain))
        assert hits, "应当命中"
        for h in hits:
            if h["word"]:
                assert plain[h["pos"] : h["pos"] + h["length"]] == h["word"], h
                assert h["length"] == len(h["word"]), h

    def test_snippet_is_context_window(self):
        plain = "一二三四五六七八九十甲乙丙丁戊己庚辛壬癸制毒配方子丑寅卯辰巳午未申酉"
        hits = build_hits(plain, censor.check(plain))
        hit = next(h for h in hits if h["word"] == "制毒配方")
        pos = hit["pos"]
        assert hit["snippet"] == plain[max(0, pos - SNIPPET_CONTEXT) : pos + len("制毒配方") + SNIPPET_CONTEXT]

    def test_snippet_truncates_at_text_edges(self):
        plain = "制毒配方"
        hits = build_hits(plain, censor.check(plain))
        hit = next(h for h in hits if h["word"] == "制毒配方")
        assert hit["pos"] == 0
        assert hit["snippet"] == plain

    def test_length_is_word_length_not_context_length(self):
        plain = "他学会了制毒配方。"
        hits = build_hits(plain, censor.check(plain))
        for h in hits:
            if h["word"]:
                assert h["length"] == len(h["word"])

    def test_suggestion_given_for_non_redline(self):
        plain = "他喝了一瓶可口可乐。"
        hits = build_hits(plain, censor.check(plain))
        hit = next(h for h in hits if h["word"] == "可口可乐")
        assert hit["suggestion"] and hit["suggestion"] in SAFE_REPLACEMENTS.values()

    def test_suggestion_null_for_hard_redline(self):
        """红线词不给替代写法——本模块不提供绕审写法。"""
        plain = "他学会了制毒配方。"
        hits = build_hits(plain, censor.check(plain))
        assert all(h["level"] == "block" for h in hits if h["word"] == "制毒配方")
        for h in hits:
            if h["level"] == "block":
                assert h["suggestion"] is None, f"红线词不得给改写建议：{h}"

    def test_redline_never_gets_suggestion_even_if_word_is_in_table(self):
        """绊马索（故意用合成 issue，别"顺手"改写成真词）：
        红线档的 suggestion 必须恒为 null，哪怕那个词恰好在替换表里。
        真实红线词都不在 SAFE_REPLACEMENTS 里，所以上面那条真词用例证不到这道闸——
        一旦有人删掉 `if issue["level"] == "block": return None`，这条立刻红。
        """
        plain = "他喝了一瓶可口可乐。"
        issues = [
            {
                "level": "block",
                "category": "毒品违禁",
                "index": 5,
                "match": "可口可乐",
                "suggestion": "",
            }
        ]
        hits = build_hits(plain, issues)
        assert hits[0]["suggestion"] is None, "红线档一律不给替代写法（即便词在替换表里）"

    def test_suggestion_null_when_no_known_rewrite(self):
        plain = "他吃了两粒布洛芬。"
        hits = build_hits(plain, censor.check(plain))
        hit = next(h for h in hits if h["word"] == "布洛芬")
        assert hit["suggestion"] is None

    def test_every_suggestion_key_is_a_real_word(self):
        """建议表不许引用词库里不存在的词（与 censor.SAFE_COMPOUNDS 同款闸）。"""
        known = {w for words in censor.RULES.values() for w in words}
        unknown = [w for w in SAFE_REPLACEMENTS if w not in known]
        assert unknown == [], f"建议表引用了不存在的词：{unknown}"

    def test_whitelist_suppresses_exact_word(self):
        plain = "他抽着大麻，桌上还有海洛因。"
        issues = censor.check(plain)
        hits = build_hits(plain, issues, whitelist={"大麻"})
        words = {h["word"] for h in hits}
        assert "大麻" not in words
        assert "海洛因" in words, "白名单只豁免命中的那个词"

    def test_no_whitelist_keeps_hit(self):
        plain = "他抽着大麻。"
        hits = build_hits(plain, censor.check(plain), whitelist={"大麻"})
        assert not [h for h in hits if h["word"] == "大麻"]

    def test_issue_without_position_has_null_pos(self):
        """「重复填充」这类无 index 的问题：pos=null，不编造位置。"""
        line = "他走进屋子，看见桌上放着一封信，信封上写着他的名字。"
        plain = f"{line}\n{line}"
        issues = censor.check(plain)
        hits = build_hits(plain, issues)
        no_pos = [h for h in hits if h["pos"] is None]
        assert no_pos, f"应当有 pos=null 的项：{hits}"
        for h in no_pos:
            assert h["length"] == 0

    def test_empty_text_no_hits(self):
        assert build_hits("", censor.check("")) == []

    def test_hits_keep_censor_check_order(self):
        plain = "他抽着大麻，还加我微信 abc12345。"
        issues = censor.check(plain)
        hits = build_hits(plain, issues)
        assert [h["category"] for h in hits] == [i["category"] for i in issues]


# ======================= censor.check 扩展 =======================


class TestCensorCheckExtensions:
    """既有引擎只做两处扩展：exclude_words 停用、issue.match 命中词。"""

    def test_match_field_present_on_word_hits(self):
        issues = censor.check("他抽着大麻。")
        hit = next(i for i in issues if i["category"] == "毒品违禁")
        assert hit["match"] == "大麻"

    def test_match_field_present_on_pattern_hits(self):
        issues = censor.check("有问题加我微信 abc12345")
        hit = next(i for i in issues if i["category"] == "引流联系方式")
        assert hit["match"] and isinstance(hit["match"], str)

    def test_exclude_words_removes_only_that_word(self):
        plain = "他抽着大麻，桌上还有海洛因。"
        issues = censor.check(plain, exclude_words={"大麻"})
        assert not [i for i in issues if i.get("match") == "大麻"]
        assert [i for i in issues if i.get("match") == "海洛因"], "同类别其他词照常报"

    def test_exclude_words_default_keeps_existing_behavior(self):
        plain = "他抽着大麻。"
        assert [i for i in censor.check(plain) if i.get("match") == "大麻"]

    def test_exclude_words_empty_set_is_noop(self):
        plain = "他抽着大麻。"
        assert censor.check(plain, exclude_words=set()) == censor.check(plain)


# ======================= 种子词 =======================


class TestCensorSeed:
    def test_seed_count_in_range(self):
        seed = load_censor_seed()
        assert 50 <= len(seed) <= 100, f"种子词数量应为 50–100，实际 {len(seed)}"

    def test_seed_words_are_builtin_words_with_matching_category(self):
        """种子必须是内置词库里的真词，且类别一致——否则「启停」控制不到任何东西。"""
        owner: dict[str, str] = {}
        for cat, words in censor.RULES.items():
            for w in words:
                owner[w] = cat
        for item in load_censor_seed():
            assert item["word"] in owner, f"种子词不在内置词库：{item}"
            assert owner[item["word"]] == item["category"], f"种子类别不一致：{item}"

    def test_seed_words_unique(self):
        words = [s["word"] for s in load_censor_seed()]
        assert len(words) == len(set(words)), "种子词有重复"

    def test_seed_has_no_pattern_only_garbage(self):
        for item in load_censor_seed():
            assert item["word"].strip() == item["word"] and item["word"], item


# ======================= 端点：censor-check =======================


@pytest.mark.asyncio
async def test_check_endpoint_returns_hits_with_position():
    engine, SL, owner_id, _, nid, _, cid = await _make_world("<p>他学会了制毒配方。</p>")
    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.post(_CHECK.format(nid=nid, cid=cid))
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["total"] == len(body["hits"]) >= 1
            assert body["note"] == NOTE and "不是任何平台的确切词库" in body["note"]
            plain = _plain("<p>他学会了制毒配方。</p>")
            for h in body["hits"]:
                assert set(h) >= {"pos", "length", "snippet", "word", "category", "suggestion"}
                if h["word"]:
                    assert plain[h["pos"] : h["pos"] + h["length"]] == h["word"], h
                    assert h["snippet"] == plain[
                        max(0, h["pos"] - SNIPPET_CONTEXT) : h["pos"] + h["length"] + SNIPPET_CONTEXT
                    ]
            assert body["summary"]["block"] >= 1
    finally:
        _clear_overrides()
    await engine.dispose()


@pytest.mark.asyncio
async def test_check_endpoint_empty_chapter():
    engine, SL, owner_id, _, nid, _, cid = await _make_world("")
    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.post(_CHECK.format(nid=nid, cid=cid))
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["hits"] == [] and body["total"] == 0
            assert body["summary"] == {"block": 0, "fix": 0, "review": 0}
    finally:
        _clear_overrides()
    await engine.dispose()


@pytest.mark.asyncio
async def test_check_endpoint_empty_library_falls_back_to_builtin():
    """词库一行都没有（老书/未灌种子）：内置词库照常工作，不返回空表了事。"""
    engine, SL, owner_id, _, nid, _, cid = await _make_world("<p>他学会了制毒配方。</p>")
    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.post(_CHECK.format(nid=nid, cid=cid))
            assert r.status_code == 200, r.text
            assert r.json()["total"] >= 1
    finally:
        _clear_overrides()
    await engine.dispose()


@pytest.mark.asyncio
async def test_check_endpoint_matches_censor_check_behavior():
    """与既有 censor.check 行为一致：同类别、同命中词，一个不多一个不少。"""
    html = "<p>他抽着大麻，桌上还有海洛因，顺口说了句他妈的。</p>"
    engine, SL, owner_id, _, nid, _, cid = await _make_world(html)
    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.post(_CHECK.format(nid=nid, cid=cid))
            assert r.status_code == 200, r.text
            got = [(h["category"], h["word"]) for h in r.json()["hits"]]
        plain = _plain(html)
        expect = [(i["category"], i.get("match")) for i in censor.check(plain)]
        assert got == expect
    finally:
        _clear_overrides()
    await engine.dispose()


@pytest.mark.asyncio
async def test_whitelist_exempts_hit():
    html = "<p>他抽着大麻，桌上还有海洛因。</p>"
    engine, SL, owner_id, _, nid, _, cid = await _make_world(html)
    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.post(_WL.format(nid=nid), json={"word": "大麻"})
            assert r.status_code == 200, r.text
            r = await c.post(_CHECK.format(nid=nid, cid=cid))
            assert r.status_code == 200, r.text
            words = {h["word"] for h in r.json()["hits"]}
            assert "大麻" not in words
            assert "海洛因" in words
    finally:
        _clear_overrides()
    await engine.dispose()


@pytest.mark.asyncio
async def test_whitelist_also_exempts_custom_word():
    engine, SL, owner_id, _, nid, _, cid = await _make_world("<p>甲乙丙丁</p>")
    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            assert (await c.post(_WORDS.format(nid=nid), json={"word": "甲乙丙丁"})).status_code == 200
            r = await c.post(_CHECK.format(nid=nid, cid=cid))
            assert any(h["word"] == "甲乙丙丁" for h in r.json()["hits"]), "自定义词应先命中"
            assert (await c.post(_WL.format(nid=nid), json={"word": "甲乙丙丁"})).status_code == 200
            r = await c.post(_CHECK.format(nid=nid, cid=cid))
            assert not any(h["word"] == "甲乙丙丁" for h in r.json()["hits"]), "白名单优先于词库"
    finally:
        _clear_overrides()
    await engine.dispose()


@pytest.mark.asyncio
async def test_disabled_builtin_word_is_suppressed():
    engine, SL, owner_id, _, nid, _, cid = await _make_world("<p>他抽着大麻，桌上还有海洛因。</p>")
    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.post(_WORDS.format(nid=nid), json={"word": "大麻", "enabled": False})
            assert r.status_code == 200, r.text
            assert r.json()["enabled"] is False
            r = await c.post(_CHECK.format(nid=nid, cid=cid))
            words = {h["word"] for h in r.json()["hits"]}
            assert "大麻" not in words and "海洛因" in words
    finally:
        _clear_overrides()
    await engine.dispose()


@pytest.mark.asyncio
async def test_custom_word_enabled_after_toggle():
    engine, SL, owner_id, _, nid, _, cid = await _make_world("<p>甲乙丙丁</p>")
    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.post(_WORDS.format(nid=nid), json={"word": "甲乙丙丁", "enabled": False})
            wid = r.json()["id"]
            r = await c.post(_CHECK.format(nid=nid, cid=cid))
            assert not any(h["word"] == "甲乙丙丁" for h in r.json()["hits"]), "停用的自定义词不报"
            r = await c.put(_WORD.format(nid=nid, wid=wid), json={"enabled": True})
            assert r.status_code == 200, r.text
            r = await c.post(_CHECK.format(nid=nid, cid=cid))
            hits = [h for h in r.json()["hits"] if h["word"] == "甲乙丙丁"]
            assert hits and hits[0]["category"] == "自定义"
    finally:
        _clear_overrides()
    await engine.dispose()


# ======================= 端点：词库 / 白名单 CRUD =======================


@pytest.mark.asyncio
async def test_words_crud_roundtrip():
    engine, SL, owner_id, _, nid, _, _ = await _make_world("")
    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            # 初始为空
            r = await c.get(_WORDS.format(nid=nid))
            assert r.status_code == 200 and r.json() == []

            # 增（自定义词，默认 enabled=True，默认类别「自定义」）
            r = await c.post(_WORDS.format(nid=nid), json={"word": "  甲乙丙丁  "})
            assert r.status_code == 200, r.text
            item = r.json()
            assert item["word"] == "甲乙丙丁", "两端空白应被 strip"
            assert item["category"] == "自定义" and item["enabled"] is True and item["builtin"] is False
            wid = item["id"]

            # 列表
            r = await c.get(_WORDS.format(nid=nid))
            assert [w["word"] for w in r.json()] == ["甲乙丙丁"]

            # 重复加 → 409（不静默返回旧行）
            r = await c.post(_WORDS.format(nid=nid), json={"word": "甲乙丙丁"})
            assert r.status_code == 409, r.text

            # 启停
            r = await c.put(_WORD.format(nid=nid, wid=wid), json={"enabled": False})
            assert r.status_code == 200 and r.json()["enabled"] is False
            r = await c.put(_WORD.format(nid=nid, wid=wid), json={"enabled": True})
            assert r.json()["enabled"] is True

            # 删
            r = await c.delete(_WORD.format(nid=nid, wid=wid))
            assert r.status_code == 200 and r.json() == {"ok": True}
            r = await c.get(_WORDS.format(nid=nid))
            assert r.json() == []
            # 删第二次 → 404
            r = await c.delete(_WORD.format(nid=nid, wid=wid))
            assert r.status_code == 404
    finally:
        _clear_overrides()
    await engine.dispose()


@pytest.mark.asyncio
async def test_word_add_builtin_keeps_builtin_category():
    """加内置词库里的词 = 该词的启停开关（类别按内置词库钉死，不许改判）。"""
    engine, SL, owner_id, _, nid, _, _ = await _make_world("")
    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.post(_WORDS.format(nid=nid), json={"word": "大麻", "category": "现实品牌"})
            assert r.status_code == 200, r.text
            assert r.json()["category"] == "毒品违禁" and r.json()["builtin"] is True
    finally:
        _clear_overrides()
    await engine.dispose()


@pytest.mark.asyncio
async def test_word_add_rejects_blank_and_unknown_category():
    engine, SL, owner_id, _, nid, _, _ = await _make_world("")
    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.post(_WORDS.format(nid=nid), json={"word": "   "})
            assert r.status_code == 422, r.text
            r = await c.post(_WORDS.format(nid=nid), json={"word": "丙丁", "category": "不存在的类别"})
            assert r.status_code == 422, r.text
            # 类别别名（censor.CATEGORY_ALIAS）应被接受并归一到全局类别
            r = await c.post(_WORDS.format(nid=nid), json={"word": "丙丁", "category": "色情"})
            assert r.status_code == 200 and r.json()["category"] == "淫秽色情"
    finally:
        _clear_overrides()
    await engine.dispose()


@pytest.mark.asyncio
async def test_word_add_duplicate_is_409():
    engine, SL, owner_id, _, nid, _, _ = await _make_world("")
    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            assert (await c.post(_WORDS.format(nid=nid), json={"word": "QQ群"})).status_code == 200
            r = await c.post(_WORDS.format(nid=nid), json={"word": "QQ群"})
            assert r.status_code == 409, r.text
    finally:
        _clear_overrides()
    await engine.dispose()


@pytest.mark.asyncio
async def test_seed_endpoint_is_idempotent():
    engine, SL, owner_id, _, nid, _, _ = await _make_world("")
    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.post(_SEED.format(nid=nid))
            assert r.status_code == 200, r.text
            first = r.json()
            assert first["added"] == len(load_censor_seed()) == first["total"]
            r = await c.post(_SEED.format(nid=nid))
            assert r.json()["added"] == 0, "重复载入不重复灌"
            assert r.json()["total"] == first["total"]
            r = await c.get(_WORDS.format(nid=nid))
            assert len(r.json()) == first["total"]
    finally:
        _clear_overrides()
    await engine.dispose()


@pytest.mark.asyncio
async def test_seed_endpoint_never_overwrites_user_choice():
    """已存在的行（含用户停用的）零覆盖。"""
    engine, SL, owner_id, _, nid, _, _ = await _make_world("")
    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.post(_WORDS.format(nid=nid), json={"word": "大麻", "enabled": False})
            wid = r.json()["id"]
            r = await c.post(_SEED.format(nid=nid))
            assert r.status_code == 200, r.text
            r = await c.get(_WORDS.format(nid=nid))
            row = next(w for w in r.json() if w["word"] == "大麻")
            assert row["id"] == wid and row["enabled"] is False, "种子灌库不许覆盖用户已做的停用"
    finally:
        _clear_overrides()
    await engine.dispose()


@pytest.mark.asyncio
async def test_whitelist_crud_roundtrip():
    engine, SL, owner_id, _, nid, _, _ = await _make_world("")
    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            assert (await c.get(_WL.format(nid=nid))).json() == []
            r = await c.post(_WL.format(nid=nid), json={"word": " 大麻 "})
            assert r.status_code == 200, r.text
            assert r.json()["word"] == "大麻"
            wid = r.json()["id"]
            assert [w["word"] for w in (await c.get(_WL.format(nid=nid))).json()] == ["大麻"]
            r = await c.post(_WL.format(nid=nid), json={"word": "大麻"})
            assert r.status_code == 409, r.text
            r = await c.delete(_WL_ID.format(nid=nid, wid=wid))
            assert r.status_code == 200 and r.json() == {"ok": True}
            assert (await c.get(_WL.format(nid=nid))).json() == []
    finally:
        _clear_overrides()
    await engine.dispose()


@pytest.mark.asyncio
async def test_new_novel_is_seeded_with_seed_words():
    """新建书自动灌种子词（老书用 POST .../words/seed 补）。"""
    engine, SL, owner_id, _, nid, _, _ = await _make_world("")
    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.post("/api/novels", json={"title": "新书"})
            assert r.status_code == 200, r.text
            new_id = r.json()["id"]
            r = await c.get(_WORDS.format(nid=new_id))
            assert r.status_code == 200, r.text
            assert len(r.json()) == len(load_censor_seed()), "新书应自带种子词库"
    finally:
        _clear_overrides()
    await engine.dispose()


# ======================= 越权 / 未登录 =======================


@pytest.mark.asyncio
async def test_cross_user_is_404_everywhere():
    engine, SL, owner_id, stranger_id, nid, _, cid = await _make_world("<p>他抽着大麻。</p>")
    _install_overrides(SL, stranger_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            assert (await c.post(_CHECK.format(nid=nid, cid=cid))).status_code == 404
            assert (await c.get(_WORDS.format(nid=nid))).status_code == 404
            assert (await c.post(_WORDS.format(nid=nid), json={"word": "丙丁"})).status_code == 404
            assert (await c.post(_SEED.format(nid=nid))).status_code == 404
            assert (await c.get(_WL.format(nid=nid))).status_code == 404
            assert (await c.post(_WL.format(nid=nid), json={"word": "丙丁"})).status_code == 404
    finally:
        _clear_overrides()
    await engine.dispose()


@pytest.mark.asyncio
async def test_chapter_of_other_novel_is_404():
    """本书的 id + 别书的章节 id：越权章节被拒（get_owned_chapter 单一口径）。"""
    engine, SL, owner_id, _, nid, _, cid = await _make_world("<p>他抽着大麻。</p>")
    _install_overrides(SL, owner_id)
    try:
        async with SL() as s:
            other = Chapter(novel_id=nid, title="另一本里的章", content="<p>大麻</p>")
            s.add(other)
            # 另建一本属于 owner 的书 + 章，用 A 书的 novel_id 调 B 书的章节
            novel_c = Novel(user_id=owner_id, title="C7第二本")
            s.add(novel_c)
            await s.flush()
            foreign = Chapter(novel_id=novel_c.id, title="别书章", content="<p>大麻</p>")
            s.add(foreign)
            await s.commit()
            foreign_id = foreign.id
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.post(_CHECK.format(nid=nid, cid=foreign_id))
            assert r.status_code == 404, r.text
    finally:
        _clear_overrides()
    await engine.dispose()


@pytest.mark.asyncio
async def test_unauthenticated_is_401():
    engine, SL, owner_id, _, nid, _, cid = await _make_world("<p>他抽着大麻。</p>")
    _clear_overrides()
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            assert (await c.post(_CHECK.format(nid=nid, cid=cid))).status_code == 401
            assert (await c.get(_WORDS.format(nid=nid))).status_code == 401
    finally:
        _clear_overrides()
    await engine.dispose()


# ======================= 词库与白名单的持久化口径 =======================


@pytest.mark.asyncio
async def test_library_rows_are_scoped_per_novel():
    """词库/白名单按书隔离：A 书的词不影响 B 书。"""
    engine, SL, owner_id, _, nid, nid_b, cid = await _make_world("<p>甲乙丙丁</p>")
    _install_overrides(SL, owner_id)
    try:
        async with SL() as s:
            novel_b = await s.get(Novel, nid_b)
            novel_b.user_id = owner_id
            await s.commit()
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            assert (await c.post(_WORDS.format(nid=nid), json={"word": "甲乙丙丁"})).status_code == 200
            assert (await c.get(_WORDS.format(nid=nid_b))).json() == []
    finally:
        _clear_overrides()
    await engine.dispose()


@pytest.mark.asyncio
async def test_word_update_builtin_category_is_rejected_422():
    """内置词库里的词：PUT 改判类别必须 422（censor.py:193 的闸，此前零测试）。

    评审 rv-c7-censor 探针实测行为正确但无回归保护；同类别传回仍 200（不误伤）。
    """
    engine, SL, owner_id, _, nid, _, _ = await _make_world("")
    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.post(_WORDS.format(nid=nid), json={"word": "大麻"})
            assert r.status_code == 200, r.text
            wid = r.json()["id"]
            assert r.json()["builtin"] is True
            r = await c.put(_WORD.format(nid=nid, wid=wid), json={"category": "现实品牌"})
            assert r.status_code == 422, r.text
            # 同类别传回不误伤
            r = await c.put(_WORD.format(nid=nid, wid=wid), json={"category": "毒品违禁"})
            assert r.status_code == 200, r.text
    finally:
        _clear_overrides()
    await engine.dispose()


@pytest.mark.asyncio
async def test_cross_novel_item_ids_are_404():
    """同一 owner 用 A 书路径操作 B 书的 word_id / whitelist_id → 404（routers/censor.py:188/208/257）。

    评审 rv-c7-censor 探针实测正确、测试未覆盖：test_cross_user_is_404_everywhere 只测了集合端点。
    """
    engine, SL, owner_id, _, nid_a, _, _ = await _make_world("")
    # 再给同一 owner 建第二本书（别书隔离 = 按 novel 隔离，不只看 user）
    async with SL() as s:
        nb = Novel(user_id=owner_id, title="C7同主第二本")
        s.add(nb)
        await s.commit()
        await s.refresh(nb)
        nid_b = nb.id
    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.post(_WORDS.format(nid=nid_b), json={"word": "丙丁"})
            assert r.status_code == 200, r.text
            wid_b = r.json()["id"]
            r = await c.post(_WL.format(nid=nid_b), json={"word": "戊己"})
            assert r.status_code == 200, r.text
            wl_b = r.json()["id"]
            # 用 A 书路径操作 B 书的 id
            r = await c.put(_WORD.format(nid=nid_a, wid=wid_b), json={"enabled": False})
            assert r.status_code == 404, r.text
            r = await c.delete(_WORD.format(nid=nid_a, wid=wid_b))
            assert r.status_code == 404, r.text
            r = await c.delete(f"{_WL.format(nid=nid_a)}/{wl_b}")
            assert r.status_code == 404, r.text
    finally:
        _clear_overrides()
    await engine.dispose()
