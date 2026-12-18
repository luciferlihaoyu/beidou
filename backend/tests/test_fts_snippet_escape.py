"""t2-xss-snippet-snapshot：FTS 摘要输出转义（审计 X-f8aa3cd85b / F-7bb74e8fbf /
F-dbbb914798 / X-1563f9e88c）。

判据（形状事实，锚定 backend/app/search_fts.py 的两条 snippet 查询）：
- FTS 索引正文里即使出现 live 标签（编辑器/导入把 &lt;img&gt; 存成实体，strip_html
  在去标签**之后**还原实体 → 索引正文出现 "<img …>"；资料库旧索引还可能有原始
  标记），接口返回的 snippet 里也只能出现 `&lt;img …&gt;` 这样的文本，绝不能出现
  原始 `<img`，且除 <mark>/</mark> 外不得有任何标签；
- 合法高亮标记 `<mark>needle</mark>` 必须保留（不能把整个摘要当纯文本丢掉高亮）；
- 资料库入库先 strip_html：条目正文里的原始 HTML 标签不进入索引。

⚠️ 本容器（dsh-lingxiao）无 fastapi/pytest/jwt：本文件**留待 beidou 镜像内验证**；
同步测试函数 + asyncio.run（不依赖 pytest_asyncio，照 test_sso_disarm/test_u0a 夹具）。
"""

import asyncio
import re

import pytest
from fastapi.testclient import TestClient

from app.db import Base, SessionLocal, engine
from app.models import Chapter, Novel, User
from app.search_fts import ensure_fts, sync_chapter
from app.security import create_token

# 载荷：原始 HTML 形态（资料库直写路径）与实体形态（编辑器/导入存储路径）
PAYLOAD_RAW = '<img src=x onerror="alert(1)">'
PAYLOAD_ESCAPED = '&lt;img src=x onerror="alert(1)"&gt;'
_TAG_RE = re.compile(r"<[^>]*>")


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture()
def client():
    """每用例建表 + 清表 + 建 FTS 虚拟表；TestClient 不触发 lifespan（同 test_u0a）。"""
    from sqlalchemy import delete, text

    from app.main import app

    async def _prepare():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await ensure_fts(conn)  # chapter_fts / library_items_fts 不在 metadata 里
        async with SessionLocal() as db:
            for table in reversed(Base.metadata.sorted_tables):
                await db.execute(delete(table))
            await db.execute(text("DELETE FROM chapter_fts"))
            await db.execute(text("DELETE FROM library_items_fts"))
            await db.commit()

    _run(_prepare())
    c = TestClient(app, raise_server_exceptions=False)
    yield c
    app.dependency_overrides.clear()


async def _seed_chapter() -> tuple[int, str, int]:
    """建用户 + 书 + 一章；正文含实体形态载荷（strip_html 会把它还原成 \"<img …>\"）。"""
    async with SessionLocal() as db:
        user = User(username="xss-chapter-probe", password_hash="x", role="author")
        db.add(user)
        await db.flush()
        novel = Novel(user_id=user.id, title="XSS 探针书", author="", description="", genre="")
        db.add(novel)
        await db.flush()
        chapter = Chapter(
            novel_id=novel.id,
            title="探针章",
            content=f"<p>needle {PAYLOAD_ESCAPED} tail</p>",
            sort_order=0,
        )
        db.add(chapter)
        await db.commit()
        # 走生产同款索引钩子（strip_html 会复活实体 → 索引正文里是 live 标签文本）
        await sync_chapter(db, chapter.id)
        return user.id, user.username, novel.id


def _auth(user_id: int, username: str) -> dict:
    return {"Authorization": f"Bearer {create_token(user_id, username)}"}


def _assert_only_mark_tags(snippet: str) -> None:
    """除 <mark>/</mark> 外，返回摘要里不得出现任何标签。"""
    tags = _TAG_RE.findall(snippet)
    bad = [t for t in tags if t not in ("<mark>", "</mark>")]
    assert not bad, f"摘要含非 mark 标签：{bad!r}（snippet={snippet!r}）"
    assert snippet.count("<mark>") == snippet.count("</mark>"), (
        f"高亮标记不成对：{snippet!r}"
    )


def test_chapter_snippet_escapes_payload_and_keeps_mark(client):
    """章节搜索：strip_html 复活的 live <img> 必须以 &lt;img 返回，<mark> 高亮保留。"""
    user_id, username, novel_id = _run(_seed_chapter())

    resp = client.get(
        f"/api/novels/{novel_id}/search/fts",
        params={"q": "needle"},
        headers=_auth(user_id, username),
    )
    assert resp.status_code == 200, resp.text
    results = resp.json()["results"]
    assert results, "FTS 应命中探针章节"
    snippet = results[0]["snippet"]

    assert "<img" not in snippet, f"原始 <img 标签不得出现在摘要：{snippet!r}"
    assert "&lt;img" in snippet, f"载荷应以实体形态保留在摘要：{snippet!r}"
    assert "<mark>needle</mark>" in snippet, f"高亮标记必须保留：{snippet!r}"
    _assert_only_mark_tags(snippet)


def test_library_snippet_escapes_resurrected_markup(client):
    """资料库搜索：入库 strip_html 后复活的实体载荷，输出仍须转义，只留 <mark>。"""
    user_id, username, _ = _run(_seed_chapter())  # 借用户与 token；书不参与本用例
    headers = _auth(user_id, username)

    # 编辑器/导入路径：正文含实体形态的载荷（落库 HTML）
    r = client.post(
        "/api/library/items",
        json={
            "title": "资料探针-实体",
            "content": f"<p>needlelib {PAYLOAD_ESCAPED} tail</p>",
            "tags": "",
            "summary": "",
        },
        headers=headers,
    )
    assert r.status_code == 200, r.text

    resp = client.get("/api/library/search", params={"q": "needlelib"}, headers=headers)
    assert resp.status_code == 200, resp.text
    hits = resp.json()
    assert hits, "资料库 FTS 应命中探针条目"
    snippet = hits[0]["snippet"]

    assert "<img" not in snippet, f"原始 <img 标签不得出现在摘要：{snippet!r}"
    assert "&lt;img" in snippet, f"载荷应以实体形态保留在摘要：{snippet!r}"
    assert "<mark>needlelib</mark>" in snippet, f"高亮标记必须保留：{snippet!r}"
    _assert_only_mark_tags(snippet)


def test_library_index_strips_raw_tags(client):
    """资料库入库先 strip_html：原始 <p>/<img> 标记不进入索引，摘要只可能含 <mark>。"""
    user_id, username, _ = _run(_seed_chapter())
    headers = _auth(user_id, username)

    # 攻击者直写的原始 HTML 形态（审计 X-1563f9e88c 的 POST 路径）
    r = client.post(
        "/api/library/items",
        json={
            "title": "资料探针-原始",
            "content": f"<p>needlelibraw {PAYLOAD_RAW} tail</p>",
            "tags": "",
            "summary": "",
        },
        headers=headers,
    )
    assert r.status_code == 200, r.text

    resp = client.get("/api/library/search", params={"q": "needlelibraw"}, headers=headers)
    assert resp.status_code == 200, resp.text
    hits = resp.json()
    assert hits, "资料库 FTS 应命中探针条目"
    snippet = hits[0]["snippet"]

    assert "<mark>needlelibraw</mark>" in snippet, f"高亮标记必须保留：{snippet!r}"
    _assert_only_mark_tags(snippet)
    # 原始 HTML 标签被 strip_html 移除，不应进入索引/摘要
    assert "<p" not in snippet and "<img" not in snippet, f"原始标签不应入索引：{snippet!r}"
    assert "&lt;img" not in snippet, (
        f"原始标签形态的载荷应在入库时被剥掉，而不是以实体留在索引：{snippet!r}"
    )


def test_snippet_truncation_keeps_ellipsis_and_escapes(client):
    """长正文触发 snippet() 截断：省略号 "…" 是文本，不能被转义弄坏；载荷仍只输出实体。"""
    user_id, username, novel_id = _run(_seed_long_chapter())

    resp = client.get(
        f"/api/novels/{novel_id}/search/fts",
        params={"q": "needle"},
        headers=_auth(user_id, username),
    )
    assert resp.status_code == 200, resp.text
    results = resp.json()["results"]
    assert results, "FTS 应命中长正文章节"
    snippet = results[0]["snippet"]

    assert "…" in snippet, f"截断省略号必须保留：{snippet!r}"
    assert "<img" not in snippet, f"原始 <img 标签不得出现在摘要：{snippet!r}"
    assert "&lt;img" in snippet, f"载荷应以实体形态保留在摘要：{snippet!r}"
    assert "<mark>needle</mark>" in snippet, f"高亮标记必须保留：{snippet!r}"
    _assert_only_mark_tags(snippet)


async def _seed_long_chapter() -> tuple[int, str, int]:
    """正文足够长以触发 snippet() 截断（20 个词 + 命中词 + 载荷）。"""
    async with SessionLocal() as db:
        user = User(username="xss-long-probe", password_hash="x", role="author")
        db.add(user)
        await db.flush()
        novel = Novel(user_id=user.id, title="XSS 长文探针", author="", description="", genre="")
        db.add(novel)
        await db.flush()
        content = (
            "<p>"
            + " ".join(["word"] * 20)
            + f" needle {PAYLOAD_ESCAPED} tail</p>"
        )
        chapter = Chapter(novel_id=novel.id, title="长文探针章", content=content, sort_order=0)
        db.add(chapter)
        await db.commit()
        await sync_chapter(db, chapter.id)
        return user.id, user.username, novel.id
