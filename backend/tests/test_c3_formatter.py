"""批次六 c3：一键排版——纯函数规则集 / dry_run 预览 / apply 落库。

对应实现：
- app/formatter.py 纯函数 ``format_text(text)``：规则集与前端既有
  ``frontend/src/lib/punctRules.ts``（单一事实来源）同口径——半角标点
  在中文上下文转全角、直引号配对、省略号/破折号归一、重复标点收敛、
  段首尾空白清理；结构规则（段间空行恰好一个 / 全篇首尾 trim）对纯文本
  逐行、对 HTML 按块级标签（空段=空行段，连续空段只留一个）。
- routers/chapters.py 新增 ``POST /api/novels/{nid}/chapters/{cid}/format``：
  dry_run=true（默认）不落库返回 changes 汇总+一处前后对照示例；
  dry_run=false 先存「一键排版前」manual 快照（失败即中止）再落库，
  同步字数与 FTS（存证链不挂钩——与 c2「其余写入路径不入链」口径一致）。

诚实边界（测试反例即边界清单）：
- 数字上下文不改：3.14 / 10:30 / 1,000（half→full 仅在「前一个非空字符
  为 CJK/全角标点」时发生，数字/拉丁前缀天然挡住）；
- 英文语境不改：Hello, world / e.g. / 英文单词后的半角标点（保守：只看
  前一个非空字符，不看后文——「他说Hello,然后」里的逗号也不改）；
- URL 区间整段保护（https://… / www. 起，直到中文标点或空白为止）；
- 代码块不改：纯文本 ``` 围栏内逐字保留；HTML <pre>/<code> 块整块跳过；
- 直双引号按对转换：仅「内含 CJK」或「配对前一个字符是 CJK/全角标点」
  的对才转（他说"hi"很好 → 转中文引号包英文；纯英文句子引号不动）；
- 直单引号按对转换且要求中文语境邻接 → don't / rock 'n' roll 这类撇号
  绝不被误当引号（奇数个单引号不成对，全部保留）；
- ！？ 叠用是网文强调手法，≤3 个保留，≥4 个收敛为本轮前两个字符
  （后端修正了前端 punctRules 里「任意 4+ 混叠一律换成 ！?」的边角——
  收敛结果保留原字符顺序，如 ？？？？→？？、？！！！→？！）；
- HTML 未变化的块逐字节保留（行内加粗/图片不动）；发生变化的块按前端
  既有客户端排版同口径重建为纯文本（行内格式随排版展开，可经
  「一键排版前」快照整体撤销）；
- 幂等是硬要求：format(format(x)) == format(x)，且第二遍 changes 总数
  必须为 0（不动点）。

范式沿用 tests/test_b9_publish_plan.py：内存 SQLite + dependency_overrides
注入 _AnonUser 替身，走真实路由栈，不经 JWT。
"""

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.deps import count_words, get_current_user, get_db
from app.formatter import RULE_NAMES, format_text
from app.main import app
from app.models import Base, Chapter, ChapterSnapshot, Novel, User

_FMT_URL = "/api/novels/{nid}/chapters/{cid}/format"

#: 与实现固定契约：五条规则、固定顺序、恒在 changes 里（count 可为 0）
_EXPECTED_RULES = ["punctuation", "punct_normalize", "blank_lines", "paragraph_trim", "text_trim"]


def _m(result: dict, rule: str) -> int:
    """取某条规则的计数。"""
    got = {c["rule"]: c["count"] for c in result["changes"]}
    return got[rule]


def _total(result: dict) -> int:
    return sum(c["count"] for c in result["changes"])


class _AnonUser:
    """E2E 依赖覆盖用的轻量用户替身：与 test_b9 同款。"""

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
        owner = User(username="c3-owner", password_hash="x", role="author")
        stranger = User(username="c3-stranger", password_hash="x", role="author")
        s.add_all([owner, stranger])
        await s.flush()
        novel_a = Novel(user_id=owner.id, title="C3本书")
        novel_b = Novel(user_id=stranger.id, title="C3别家的书")
        s.add_all([novel_a, novel_b])
        await s.flush()
        chapter = Chapter(novel_id=novel_a.id, title="c3章", content=content, sort_order=1)
        s.add(chapter)
        await s.commit()
        await s.refresh(chapter)
        return engine, SL, owner.id, stranger.id, novel_a.id, chapter.id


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


# ---------- 规则契约：五条规则恒在、顺序固定 ----------


def test_changes_always_contain_all_rules_in_order():
    result = format_text("你好,世界")
    assert [c["rule"] for c in result["changes"]] == _EXPECTED_RULES, "changes 应恒含五条规则且顺序固定"
    assert [r["rule"] for r in RULE_NAMES] == _EXPECTED_RULES, "RULE_NAMES 模板与契约一致"
    assert _total(result) > 0


# ---------- 规则①：半角标点 → 全角（正例） ----------


def test_punct_converts_in_cjk_context():
    assert format_text("你好,世界。好!")["formatted"] == "你好，世界。好！"
    assert format_text("第一;第二:完?")["formatted"] == "第一；第二：完？"
    assert format_text("他笑(哈哈)")["formatted"] == "他笑（哈哈）"


def test_punct_counts_are_exact():
    r = format_text("你好,世界。好!")
    assert _m(r, "punctuation") == 2, "仅 , 和 ! 应计数（。已是全角）"
    r2 = format_text("他笑(哈哈)")
    assert _m(r2, "punctuation") == 2


# ---------- 规则①：反例（绝不能改的东西） ----------


def test_punct_keeps_number_contexts():
    for s in ("版本 3.14 更新", "会议 10:30 开始", "共 1,000 人"):
        r = format_text(s)
        assert r["formatted"] == s, f"数字上下文不得改：{s!r} → {r['formatted']!r}"
        assert _m(r, "punctuation") == 0


def test_punct_converts_cjk_comma_but_keeps_digit_dot_in_same_text():
    r = format_text("比例约2.5倍,好")
    assert r["formatted"] == "比例约2.5倍，好", "2.5 的小数点不动，中文语境逗号要转"
    assert _m(r, "punctuation") == 1


def test_punct_keeps_english_contexts():
    for s in ("Hello, world. This is a test.", "见 e.g. 与 U.S. 等写法"):
        r = format_text(s)
        assert r["formatted"] == s, f"英文语境不得改：{s!r} → {r['formatted']!r}"
    # 保守边界：英文单词后的半角标点不改（只看前一个字符，避免误伤英文句子）
    r = format_text("他说Hello,然后走了")
    assert r["formatted"] == "他说Hello,然后走了"
    assert _m(r, "punctuation") == 0


def test_punct_keeps_urls():
    for s in ("访问 https://a.com/q=1,2 看看", "见 www.example.com,好", "去 https://x.cn 吧"):
        r = format_text(s)
        assert r["formatted"] == s, f"URL 内标点不得改：{s!r} → {r['formatted']!r}"


def test_punct_keeps_plain_fenced_code_verbatim():
    text = "```\n好:x,好?\n```"
    r = format_text(text)
    # 围栏内逐字保留：中文语境下的 : , ? 一律不动
    assert "好:x,好?" in r["formatted"], f"围栏代码不得改：{r['formatted']!r}"
    assert _m(r, "punctuation") == 0


def test_punct_keeps_html_pre_and_code_blocks():
    text = "<p>说明</p><pre><code>if (a,b) { x:y } 好的,继续</code></pre><p>结束.好</p>"
    r = format_text(text)
    assert "<pre><code>if (a,b) { x:y } 好的,继续</code></pre>" in r["formatted"], "pre/code 块整块跳过"
    assert r["formatted"].endswith("<p>结束。好</p>"), "块外的中文语境标点仍要转"
    assert _m(r, "punctuation") == 1


# ---------- 引号配对（规则①的引号部分） ----------


def test_quotes_pair_converts_with_cjk_enclosure_or_context():
    assert format_text('他说"你好"呀')["formatted"] == "他说“你好”呀"
    # 内含英文但配对语境是中文 → 转中文引号包英文
    assert format_text('他说"hello"很好')["formatted"] == "他说“hello”很好"
    assert format_text("这是'重点'段")["formatted"] == "这是‘重点’段"


def test_quotes_keep_pure_english_and_unpaired():
    r = format_text('He said "hi" loudly')
    assert r["formatted"] == 'He said "hi" loudly', "纯英文句子的直引号不改"
    assert _m(r, "punctuation") == 0
    r2 = format_text("一个\"引号")
    assert r2["formatted"] == "一个\"引号", "不成对的直引号不改"


def test_single_quotes_never_mangle_apostrophes():
    r = format_text("don't stop")
    assert r["formatted"] == "don't stop", "撇号不成对，必须原样保留"
    r2 = format_text("rock 'n' roll")
    assert r2["formatted"] == "rock 'n' roll", "英文短语里的成对单引号无中文语境，不改"


# ---------- 规则①附：省略号/破折号/重复标点 ----------


def test_ellipsis_dash_and_duplicate_punct_normalized():
    r = format_text("等一下...")
    assert r["formatted"] == "等一下……"
    assert _m(r, "punct_normalize") == 1
    assert format_text("风—雨")["formatted"] == "风——雨"
    assert format_text("等--等")["formatted"] == "等——等"
    r2 = format_text("太好了！！！")
    assert r2["formatted"] == "太好了！！", "！叠用 ≤3 保留强调，≥4 才收敛"
    assert format_text("什么？？？？？")["formatted"] == "什么？？"
    assert format_text("？！！！")["formatted"] == "？！", "混合叠用收敛保留原字符顺序"
    assert format_text("你敢？！")["formatted"] == "你敢？！"


# ---------- 规则②：段间空行规范 ----------


def test_blank_lines_collapse_in_plain_text():
    r = format_text("a\n\n\n\nb")
    assert r["formatted"] == "a\n\nb", "连续多空行压成恰好一个"
    assert _m(r, "blank_lines") == 1
    r2 = format_text("a\nb")
    assert r2["formatted"] == "a\n\nb", "段间无空行也要补到恰好一个"
    assert _m(r2, "blank_lines") == 1
    r3 = format_text("a\n\nb")
    assert r3["formatted"] == "a\n\nb", "已规范则零改动"
    assert _total(r3) == 0


def test_blank_lines_collapse_empty_html_blocks():
    r = format_text("<p>a</p><p></p><p></p><p>b</p>")
    assert r["formatted"] == "<p>a</p><p></p><p>b</p>", "连续空段=连续空行，只留一个"
    assert _m(r, "blank_lines") == 1
    r2 = format_text("<p>a</p>\n\n\n\n<p>b</p>")
    assert r2["formatted"] == "<p>a</p>\n\n<p>b</p>", "块间多余字面空行压成一个"
    assert _m(r2, "blank_lines") == 1
    r3 = format_text("<p>a</p>\n<p>b</p>")
    assert r3["formatted"] == "<p>a</p>\n<p>b</p>", "块间已有单个换行则不动（HTML 渲染自带段距）"
    assert _total(r3) == 0


# ---------- 规则③：去每段首尾空白 ----------


def test_paragraph_trim_in_plain_text():
    r = format_text("  段一  \n\t段二\t")
    assert r["formatted"] == "段一\n\n段二"
    assert _m(r, "paragraph_trim") == 2


def test_paragraph_trim_in_html_and_space_before_punct():
    r = format_text("<p>  你好  </p>")
    assert r["formatted"] == "<p>你好</p>"
    assert _m(r, "paragraph_trim") == 1
    # 标点前的多余空格一并清（计入所在段的 paragraph_trim，一段计 1）
    r2 = format_text("你好 ， 世界")
    assert r2["formatted"] == "你好，世界"
    assert _m(r2, "paragraph_trim") == 1
    assert _m(r2, "punctuation") == 0
    r3 = format_text("你好 , 世界")
    assert r3["formatted"] == "你好，世界", "半角标点转换时顺手收掉标点前空格"


# ---------- 规则④：全篇首尾 trim ----------


def test_text_trim_edges():
    r = format_text("\n\n a \n\n")
    assert r["formatted"] == "a"
    assert _m(r, "text_trim") == 1
    assert _m(r, "blank_lines") == 0, "首尾空行归 text_trim，不计 blank_lines"
    r2 = format_text("  <p>x</p>  ")
    assert r2["formatted"] == "<p>x</p>"
    assert _m(r2, "text_trim") == 1


# ---------- HTML 结构保护：未变化块逐字节保留 / 图片段不删 ----------


def test_html_unchanged_blocks_kept_verbatim_and_changed_blocks_rebuilt_plain():
    text = "<p><strong>加粗</strong>不动</p><p>改动,处</p>"
    r = format_text(text)
    assert r["formatted"] == "<p><strong>加粗</strong>不动</p><p>改动，处</p>", (
        "未变化的块保留行内格式；变化的块按前端客户端排版同口径重建为纯文本"
    )


def test_html_image_blocks_never_dropped():
    text = '<p><img src="x"></p><p><img src="y"></p>'
    r = format_text(text)
    assert r["formatted"] == text, "仅含图片的段不算空段，绝不删"
    assert _total(r) == 0


# ---------- 幂等（硬要求）：不动点 ----------


@pytest.mark.parametrize(
    "sample",
    [
        '你好,世界.好!他说"你好"呀',
        "<p>  你好 , 世界  </p><p></p><p></p><p>等一下...</p>",
        "a\nb\n\n\n\nc  \n  d",
        '<p>访问 https://a.com/q=1,2 与 3.14 和 10:30</p><pre>x:y,好</pre><p>He said "hi"</p>',
        "",
        "   ",
        "好——好！？",
        "<p></p>",
    ],
)
def test_idempotent_fixpoint(sample: str):
    r1 = format_text(sample)
    r2 = format_text(r1["formatted"])
    assert r2["formatted"] == r1["formatted"], f"一阶与二阶结果必须相同：{sample!r}"
    assert _total(r2) == 0, f"第二遍必须零改动（不动点）：{sample!r} → {r1['formatted']!r}"


# ---------- 边界：空内容 / 全空白 / 超长文本 ----------


def test_empty_content():
    r = format_text("")
    assert r["formatted"] == ""
    assert _total(r) == 0


def test_whitespace_only_content():
    r = format_text("   \n  ")
    assert r["formatted"] == ""
    assert _m(r, "text_trim") == 1


def test_long_text_boundary_and_scale():
    para = "第一段,内容."
    text = "\n\n\n\n".join([para] * 20000)  # ≈18 万字符
    r = format_text(text)
    assert r["formatted"] == "\n\n".join(["第一段，内容。"] * 20000)
    assert _m(r, "punctuation") == 40000, "每段 , 与 . 各转 1 处 ×2 万段"
    assert _m(r, "blank_lines") == 19999
    r2 = format_text(r["formatted"])
    assert _total(r2) == 0, "超长文本同样必须是不动点"


# ---------- API：dry_run 预览不落库 ----------

_HTML_DIRTY = '<p>  你好 , 世界  </p><p></p><p></p><p>他说"你好".</p>'
_HTML_FORMATTED = "<p>你好，世界</p><p></p><p>他说“你好”。</p>"


@pytest.mark.asyncio
async def test_dry_run_returns_changes_and_example_without_persisting():
    engine, SL, owner_id, _, novel_a, cid = await _make_world(_HTML_DIRTY)
    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.post(_FMT_URL.format(nid=novel_a, cid=cid) + "?dry_run=true")
            assert r.status_code == 200, f"dry_run 应 200，实际 {r.status_code}: {r.text}"
            b = r.json()
            assert [x["rule"] for x in b["changes"]] == _EXPECTED_RULES
            got = {x["rule"]: x["count"] for x in b["changes"]}
            assert got == {
                "punctuation": 4,
                "punct_normalize": 0,
                "blank_lines": 1,
                "paragraph_trim": 1,
                "text_trim": 0,
            }, f"规则计数应精确，实际 {got}"
            assert b["total"] == 6
            assert b["example"] is not None
            assert b["example"]["before"] != b["example"]["after"], "示例必须展示前后对照"

            # 不带参数默认 dry_run=true，同样不落库
            r2 = await c.post(_FMT_URL.format(nid=novel_a, cid=cid))
            assert r2.status_code == 200 and r2.json()["total"] == 6

        async with SL() as s:
            row = await s.get(Chapter, cid)
            assert row.content == _HTML_DIRTY, "dry_run 绝不落库"
            snaps = (await s.execute(select(ChapterSnapshot))).scalars().all()
            assert len(snaps) == 0, "dry_run 不应产生快照"
    finally:
        _clear_overrides()
    await engine.dispose()


# ---------- API：apply 落库 + 快照安全网 + 幂等 ----------


@pytest.mark.asyncio
async def test_apply_persists_and_creates_pre_format_snapshot():
    engine, SL, owner_id, _, novel_a, cid = await _make_world(_HTML_DIRTY)
    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.post(_FMT_URL.format(nid=novel_a, cid=cid) + "?dry_run=false")
            assert r.status_code == 200, f"apply 应 200，实际 {r.status_code}: {r.text}"
            b = r.json()
            assert b["changed"] is True
            assert b["content"] == _HTML_FORMATTED
            assert b["word_count"] == count_words(_HTML_FORMATTED)

        async with SL() as s:
            row = await s.get(Chapter, cid)
            assert row.content == _HTML_FORMATTED, "apply 必须落库新内容"
            assert row.word_count == count_words(_HTML_FORMATTED)
            snaps = (await s.execute(select(ChapterSnapshot))).scalars().all()
            assert len(snaps) == 1, "apply 前应恰好存一条「一键排版前」快照"
            assert snaps[0].trigger == "manual"
            assert snaps[0].label == "一键排版前"
            assert snaps[0].content == _HTML_DIRTY, "快照存的是排版前原文（可整体撤销）"

            # 二次 apply：内容已规范 → changed=false，不再新增快照
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r2 = await c.post(_FMT_URL.format(nid=novel_a, cid=cid) + "?dry_run=false")
            assert r2.status_code == 200
            b2 = r2.json()
            assert b2["changed"] is False, "已规范内容二次 apply 应为 no-op"
            assert b2["content"] == _HTML_FORMATTED
        async with SL() as s:
            snaps = (await s.execute(select(ChapterSnapshot))).scalars().all()
            assert len(snaps) == 1, "no-op apply 不应新增快照"
    finally:
        _clear_overrides()
    await engine.dispose()


@pytest.mark.asyncio
async def test_apply_keeps_url_and_numbers_intact():
    content = "<p>访问 https://a.com/q=1,2 结束.好</p>"
    engine, SL, owner_id, _, novel_a, cid = await _make_world(content)
    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.post(_FMT_URL.format(nid=novel_a, cid=cid) + "?dry_run=false")
            assert r.status_code == 200, r.text
            assert "https://a.com/q=1,2" in r.json()["content"], "落库内容里 URL 必须原样"
    finally:
        _clear_overrides()
    await engine.dispose()


@pytest.mark.asyncio
async def test_cross_user_access_is_404():
    engine, SL, owner_id, stranger_id, novel_a, cid = await _make_world(_HTML_DIRTY)
    _install_overrides(SL, stranger_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            for q in ("?dry_run=true", "?dry_run=false"):
                r = await c.post(_FMT_URL.format(nid=novel_a, cid=cid) + q)
                assert r.status_code == 404, f"越权 format{q} 应 404，实际 {r.status_code}"
    finally:
        _clear_overrides()
    await engine.dispose()


@pytest.mark.asyncio
async def test_empty_chapter_is_safe_noop():
    engine, SL, owner_id, _, novel_a, cid = await _make_world("")
    _install_overrides(SL, owner_id)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.post(_FMT_URL.format(nid=novel_a, cid=cid) + "?dry_run=true")
            assert r.status_code == 200, r.text
            b = r.json()
            assert b["total"] == 0
            assert b["example"] is None, "空内容无示例"

            r2 = await c.post(_FMT_URL.format(nid=novel_a, cid=cid) + "?dry_run=false")
            assert r2.status_code == 200, r2.text
            assert r2.json()["changed"] is False
        async with SL() as s:
            snaps = (await s.execute(select(ChapterSnapshot))).scalars().all()
            assert len(snaps) == 0, "空内容 no-op 不应产生快照"
    finally:
        _clear_overrides()
    await engine.dispose()
