"""t5-size-limits：尺寸上限批（P2 安全审计 7 条）的判据钉。

对应审计发现与修复位置（变异靶点：任何人放松任何一条上限，本文件必红）：

- F-b0776c9534 [medium] ai.py::_stream_openai —— 上游输出累积预算
  （STREAM_OUTPUT_MAX_CHARS，正文/思考段分别累计，超限走既有 settle 错误
  路径中止；on_complete 不执行 ⇒ 对话历史不落库）+ app/sse.paced_upstream
  有界队列（PACED_QUEUE_MAX_LINES）背压；
- F-9709522319 [low] ai_factory.py —— FinalizeIn.content_text 上限
  （FINALIZE_CONTENT_MAX_CHARS）与 book_spec 序列化 JSON 上限
  （_dump_book_spec / BOOK_SPEC_MAX_CHARS，三处落库点共用）；
- F-f315de2b05 [low] chapters.py —— ChapterUpdateIn 正文上限
  （CHAPTER_CONTENT_MAX_CHARS）+ tags 数量/单项长度上限；
- F-bcd6ddb1c3 [medium] library.py::_extract_docx —— zip bomb 双保险：
  central directory 的 file_size 预检（声明超限一个字节都不解压）+ 分块
  读取累计计数（声明可伪造时兜底）；
- F-57b80c1beb [medium] library.py::upload_files —— 分块流式读取 + 累计
  一超 20MB 立即中止（不再先整读内存再看大小）+ 单请求文件数上限；
- F-3efdb7ad77 [low] xj_sync.py —— 入站镜像正文/基线截断（截断必留日志）
  + 单轮拉取文档数上限（延后项不冒充 skipped，基线未动下轮续传）；
- F-a9ba1836eb [medium] alist.py::get_bytes —— P1 基线已复用
  url_guard.guarded_request（256MB 单一口径），本文件钉死：常量同源、
  Content-Length 预检拒绝、累计超限拒绝、正常小文件不受影响。

⏱ 零网络纪律：HTTP 一律 httpx.MockTransport（conftest 另有公网 DNS 解析桩
兜底）；璇玑读通道打桩 _xuanji_call。绝不真打外网/内网。

🚫 风格照 tests/test_sso_disarm.py：不用 pytest_asyncio（asyncio.run）；
TestClient 前先建表/清表；期望值硬编码在本文件（不从实现 import 常量当基准，
模块级 monkeypatch 目标除外）。

⚠️ 本容器（dsh-lingxiao）无 fastapi/jwt/pytest：本文件**留待 beidou 镜像内
验证**（``pytest backend/tests/test_size_limits.py`` 单文件即可跑）。
"""

import asyncio
import io
import json
import logging
import zipfile
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

# 期望值硬编码在本文件（本项目铁律：不从实现 import 常量当基准）
_STREAM_CAP = 2_000_000
_FINALIZE_CAP = 500_000
_BOOK_SPEC_CAP = 20_000
_CHAPTER_CONTENT_CAP = 2_000_000
_CHAPTER_TAGS_MAX = 50
_CHAPTER_TAG_CHARS = 50
_DOCX_XML_CAP = 100 * 1024 * 1024
_UPLOAD_FILES_MAX = 10
_ALIST_CAP = 256 * 1024 * 1024
_XJ_CONTENT_CAP = 500_000
_XJ_DOCS_PER_ROUND = 2  # 用例内把配额压小来测（默认 50 需造 51+ 篇树）
_XJ_BASELINE_CAP = 64

SSE_CT = {"content-type": "text/event-stream"}


# ---------------------------------------------------------------- 共享替身


def _sse(*deltas) -> bytes:
    """把若干 delta 拼成 OpenAI 兼容的 SSE 响应体（不带 usage 尾帧）。

    deltas 必须是 OpenAI delta **对象**（``{"content": ...}`` /
    ``{"reasoning_content": ...}``）——生产 pump 会做 ``delta.get(...)``，
    喂裸字符串会在生产侧炸 AttributeError（既不是测试要的中止路径，也不真实）。
    """
    lines = ["data: " + json.dumps({"choices": [{"delta": d}]}, ensure_ascii=False) for d in deltas]
    lines.append("data: [DONE]")
    return ("\n\n".join(lines) + "\n\n").encode()


def _install_stream_stub(monkeypatch, responses):
    """把 httpx.AsyncClient 指到 MockTransport 桩（零网络），照 test_fix6 同款。"""
    real = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs.setdefault("transport", httpx.MockTransport(_queue_handler(responses)))
        return real(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", factory)


def _queue_handler(responses):
    queue = list(responses)

    def handler(request: httpx.Request) -> httpx.Response:
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(item, Exception):
            raise item
        status, headers, body = item
        return httpx.Response(status, headers=headers, content=body)

    return handler


@pytest.fixture(autouse=True)
def _size_limits_db():
    """每用例建表/清表（照 test_sso_disarm 夹具惯例：TestClient 不进 with 块，
    lifespan 不跑，无人 create_all；统一建表/清表让用例世界一致）。"""
    from app.db import Base, SessionLocal, engine

    async def _prepare():
        from sqlalchemy import delete

        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with SessionLocal() as db:
            for table in reversed(Base.metadata.sorted_tables):
                await db.execute(delete(table))
            await db.commit()

    asyncio.run(_prepare())
    yield


# ================================================================
# 1. F-b0776c9534：_stream_openai 累积预算 + paced_upstream 有界队列
# ================================================================


class TestStreamAccumulationBudget:
    def test_default_budget_pinned(self):
        """默认预算钉死 2_000_000 字符（放松即红；测试里可临时调小验证行为）。"""
        from app.routers import ai as ai_mod

        assert ai_mod.STREAM_OUTPUT_MAX_CHARS == _STREAM_CAP

    def _run_stream(self, monkeypatch, deltas, cap_chars):
        from app.routers import ai as ai_mod

        monkeypatch.setattr(ai_mod, "STREAM_OUTPUT_MAX_CHARS", cap_chars)
        config = ai_mod.AIConfig(
            id=1, user_id=1, name="测试配置", base_url="https://upstream.invalid", api_key="sk-t", model="m"
        )
        saved: list[str] = []

        async def on_complete(text):
            saved.append(text)

        async def run():
            # 生产真实形状：_stream_openai 是普通 async 函数，await 后返回
            # sse_streaming(generate()) 即 StreamingResponse；路由层把它交给
            # Starlette，由框架消费 body_iterator。测试同形状：await → 迭代
            # body_iterator（就是 generate()，逐帧吐 data: ... 字符串）。
            resp = await ai_mod._stream_openai(
                config, [{"role": "user", "content": "写点什么"}], on_complete=on_complete
            )
            frames = [str(frame) async for frame in resp.body_iterator]
            return frames

        _install_stream_stub(monkeypatch, [(200, SSE_CT, _sse(*deltas))])
        frames = asyncio.run(run())
        return frames, saved

    def test_content_accumulation_over_budget_aborts_and_keeps_history_clean(self, monkeypatch):
        """正文累计超预算：中止并走既有错误帧；on_complete 不执行（不落库）。

        两段各 300 字（单段都不超 500 的预算），累计 600 才超——证明是**累计**
        判据而不是单帧判据。错误帧走既有 settle 形状（data: {"error": ...}），
        之后没有 done 帧。
        """
        frames, saved = self._run_stream(
            monkeypatch, [{"content": "x" * 300}, {"content": "y" * 300}], 500
        )
        assert saved == [], "中止后绝不能把半截回复写进对话历史"
        assert not any('"done"' in f for f in frames), "中止后不得发 done（前端会把截断当完整）"
        error_frames = [f for f in frames if '"error"' in f]
        assert error_frames, "必须走既有错误路径（data: {error}）"
        assert "上限" in error_frames[-1]
        # 前一段正常透传给过前端（部分内容已流出，属既有流式语义）
        assert any('"content"' in f for f in frames)

    def test_reasoning_accumulation_over_budget_aborts_too(self, monkeypatch):
        """思考段同样受预算约束：失控端点不能借 reasoning_content 绕开上限。"""
        frames, saved = self._run_stream(monkeypatch, [{"reasoning_content": "思" * 600}], 500)
        assert saved == []
        error_frames = [f for f in frames if '"error"' in f]
        assert error_frames and "思考段" in error_frames[-1] and "上限" in error_frames[-1]

    def test_under_budget_stream_completes_normally(self, monkeypatch):
        """预算内的正常流不受影响：done 帧 + on_complete 收到全文（防误伤）。"""
        frames, saved = self._run_stream(
            monkeypatch, [{"content": "x" * 300}, {"content": "y" * 199}], 500
        )
        assert saved == ["x" * 300 + "y" * 199], "预算内必须完整收尾"
        assert any('"done"' in f for f in frames)


class TestPacedQueueBounded:
    def test_all_lines_drained_despite_backpressure(self):
        """有界队列不丢行：上游 3000 行（> 队列上限 1024）经背压逐条送达。"""
        from app import sse as sse_mod

        async def main():
            got: list[str] = []

            async def pump(q):
                for i in range(3000):
                    await q.put(("line", f"l{i}"))
                await q.put(("eof", None))

            async for kind, item in sse_mod.paced_upstream(pump):
                if kind == "line":
                    got.append(item)
            return len(got)

        assert asyncio.run(main()) == 3000

    def test_pump_cancelled_when_consumer_abandons(self):
        """消费端中途断开：pump 卡在队满 put 上也必须被取消（不留孤儿协程）。"""
        from app import sse as sse_mod

        async def main():
            flags = [False]

            async def pump(q):
                try:
                    for i in range(200_000):
                        await q.put(("line", str(i)))
                except asyncio.CancelledError:
                    flags[0] = True
                    raise

            stream = sse_mod.paced_upstream(pump)
            count = 0
            async for _kind, _item in stream:
                count += 1
                if count == 5:
                    break
            await stream.aclose()
            await asyncio.sleep(0)
            return flags[0]

        assert asyncio.run(main()) is True, "aclose 后 pump 必须已被取消"


# ================================================================
# 2. F-9709522319：FinalizeIn.content_text + book_spec JSON 上限
# ================================================================


class TestFinalizeAndBookSpecCaps:
    def test_finalize_content_text_cap(self):
        from app.routers.ai_factory import FINALIZE_CONTENT_MAX_CHARS, FinalizeIn

        assert FINALIZE_CONTENT_MAX_CHARS == _FINALIZE_CAP
        assert FinalizeIn(content_text="字" * _FINALIZE_CAP).content_text
        with pytest.raises(ValidationError):
            FinalizeIn(content_text="字" * (_FINALIZE_CAP + 1))
        with pytest.raises(ValidationError):
            FinalizeIn(content_text="短")  # 既有 min_length=20 不许松动

    def test_dump_book_spec_cap_and_status_by_context(self):
        from app.routers import ai_factory as factory_mod

        raw = factory_mod._dump_book_spec({"genre": "玄幻", "premise": "少年得剑"})
        assert "玄幻" in raw
        big = {"premise": "长" * (_BOOK_SPEC_CAP + 1)}
        with pytest.raises(HTTPException) as ei:
            factory_mod._dump_book_spec(big)  # 作者输入语境 → 400
        assert ei.value.status_code == 400
        with pytest.raises(HTTPException) as ei2:
            factory_mod._dump_book_spec(big, status=502, prefix="AI 输出的立项设定")
        assert ei2.value.status_code == 502  # AI 输出语境 → 502

    def test_book_spec_draft_endpoint_rejects_huge_spec(self, monkeypatch):
        """草案保存端点（直呼路由函数）：巨型 dict 不许序列化入库，正常草案照常。

        生产形状：端点返回的是响应 dict（{"ok": True, ...}），落库对象要从
        _get_project 打桩处捕获；落库值必须是 JSON **字符串**（三处口径一致）。
        """
        from app.routers import ai_factory as factory_mod

        holder: list = []

        async def fake_get_project(project_id, user, db):
            p = SimpleNamespace(id=project_id, status="draft", genre="", kb_query="", book_spec_json="")
            holder.append(p)
            return p

        class _FakeDb:
            async def commit(self):
                return None

        async def call(spec):
            return await factory_mod.save_book_spec_draft(
                1, factory_mod.BookSpecDraftIn(book_spec=spec), SimpleNamespace(id=1), _FakeDb()
            )

        monkeypatch.setattr(factory_mod, "_get_project", fake_get_project)
        resp = asyncio.run(call({"genre": "玄幻"}))
        assert resp.get("ok") is True
        saved = holder[0].book_spec_json
        assert isinstance(saved, str) and "玄幻" in saved, "正常草案照常落库，且落库为 JSON 字符串"
        with pytest.raises(HTTPException) as ei:
            asyncio.run(call({"premise": "长" * (_BOOK_SPEC_CAP + 1)}))
        assert ei.value.status_code == 400


# ================================================================
# 3. F-f315de2b05：ChapterUpdateIn 正文 + tags 上限
# ================================================================


class TestChapterUpdateCaps:
    def test_content_cap(self):
        from app.routers.chapters import CHAPTER_CONTENT_MAX_CHARS, ChapterUpdateIn

        assert CHAPTER_CONTENT_MAX_CHARS == _CHAPTER_CONTENT_CAP
        assert ChapterUpdateIn(content="正文").content == "正文"
        assert ChapterUpdateIn(content="字" * _CHAPTER_CONTENT_CAP).content
        with pytest.raises(ValidationError):
            ChapterUpdateIn(content="字" * (_CHAPTER_CONTENT_CAP + 1))

    def test_tags_count_and_item_caps(self):
        from app.routers.chapters import ChapterUpdateIn

        assert ChapterUpdateIn(tags=["标" * _CHAPTER_TAG_CHARS]).tags  # 单项恰在上限内
        assert ChapterUpdateIn(tags=[]).tags == [], "显式清空语义不受影响"
        with pytest.raises(ValidationError):
            ChapterUpdateIn(tags=["字" * (_CHAPTER_TAG_CHARS + 1)])
        with pytest.raises(ValidationError):
            ChapterUpdateIn(tags=[f"t{i}" for i in range(_CHAPTER_TAGS_MAX + 1)])


# ================================================================
# 4. F-bcd6ddb1c3：docx 解压 zip bomb 双保险
# ================================================================


def _docx_xml(paras: int) -> str:
    body = "".join(f"<w:p><w:r><w:t>段落{i}灵材图鉴条目内容</w:t></w:r></w:p>" for i in range(paras))
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{body}</w:body></w:document>"
    )


def _make_docx(xml_text: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", xml_text)
    return buf.getvalue()


class TestDocxZipBomb:
    def test_normal_docx_still_parses(self):
        """防误伤：正常小 docx 照常抽出全文。"""
        from app.routers.library import extract_text

        text = extract_text("book.docx", _make_docx(_docx_xml(3)))
        assert "段落0灵材图鉴条目内容" in text and "段落2灵材图鉴条目内容" in text

    def test_cap_pinned(self):
        from app.routers import library as library_mod

        assert library_mod.DOCX_XML_MAX_BYTES == _DOCX_XML_CAP

    def test_declared_oversize_rejected_before_decompression(self, monkeypatch):
        """双保险①：central directory 声明的 file_size 超上限 → 400（不解压）。"""
        from app.routers import library as library_mod

        monkeypatch.setattr(library_mod, "DOCX_XML_MAX_BYTES", 4096)
        data = _make_docx(_docx_xml(400))  # 实际 ~15KB > 4096
        with pytest.raises(HTTPException) as ei:
            library_mod.extract_text("bomb.docx", data)
        assert ei.value.status_code == 400
        assert "上限" in str(ei.value.detail)

    def test_oversized_decompression_stream_rejected_by_cumulative_cap(self, monkeypatch):
        """双保险②：解压流实际吐出超上限字节时，分块累计照样拦。

        实测事实：Python zipfile 会按声明值截断解压流并校验 CRC——谎报
        file_size 的 zip 在这里只会拿到 BadZipFile（声明与实际不符本身就被
        zipfile 拒了），根本走不到炸弹体积。所以累计兜底用**受控假流**直击
        我们写的分块循环本身（等价于换一个不讲武德的解压源）。
        """
        import zipfile as zipfile_mod

        from app.routers import library as library_mod

        monkeypatch.setattr(library_mod, "DOCX_XML_MAX_BYTES", 4096)
        data = _make_docx(_docx_xml(3))  # 合法小 docx：预检通过

        class _FloodStream:
            """假装的解压流：无视声明值，实际吐 64KB（>> 4096 上限）。"""

            def __init__(self, total):
                self._remaining = total

            def read(self, n):
                if self._remaining <= 0:
                    return b""
                take = min(n, self._remaining)
                self._remaining -= take
                return b"\x00" * take

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_open(self, name, *args, **kwargs):
            return _FloodStream(64 * 1024)

        monkeypatch.setattr(zipfile_mod.ZipFile, "open", fake_open)
        with pytest.raises(HTTPException) as ei:
            library_mod.extract_text("bomb.docx", data)
        assert ei.value.status_code == 400, "解压流实际超限必须被分块累计拦下"


# ================================================================
# 5. F-57b80c1beb：上传分块流式 + 文件数上限
# ================================================================


def _auth_client():
    """建用户 + 真实 JWT 的 TestClient（认证走真实链路，照 test_library_search_scope 口径）。"""
    from app.db import SessionLocal
    from app.main import app
    from app.models import User
    from app.security import create_token

    async def _create():
        async with SessionLocal() as db:
            user = User(username="size-limits-user", password_hash="x")
            db.add(user)
            await db.commit()
            await db.refresh(user)
            return user.id

    uid = asyncio.run(_create())
    client = TestClient(app, raise_server_exceptions=False)
    return client, {"Authorization": f"Bearer {create_token(uid, 'size-limits-user')}"}


def _library_item_count() -> int:
    from app.db import SessionLocal
    from app.models import LibraryItem

    async def _count():
        async with SessionLocal() as db:
            rows = (await db.execute(select(LibraryItem))).scalars().all()
            return len(rows)

    return asyncio.run(_count())


class TestUploadLimits:
    def test_too_many_files_rejected(self):
        """单请求文件数上限：11 个 > UPLOAD_MAX_FILES(10) → 400，一条都不入库。"""
        client, headers = _auth_client()
        files = [("files", (f"f{i}.txt", "内容".encode("utf-8"), "text/plain")) for i in range(_UPLOAD_FILES_MAX + 1)]
        resp = client.post("/api/library/upload", files=files, headers=headers)
        assert resp.status_code == 400
        assert "最多" in resp.json()["detail"]
        assert _library_item_count() == 0, "超限请求必须整单拒绝，不得留下半批条目"

    def test_upload_files_cap_pinned(self):
        from app.routers import library as library_mod

        assert library_mod.UPLOAD_MAX_FILES == _UPLOAD_FILES_MAX

    def test_oversize_file_aborts_during_read_before_parse(self, monkeypatch):
        """分块流式：累计一超 20MB 立即拒，且绝不把整包送去解析（拒得足够早）。"""
        from app.routers import library as library_mod

        client, headers = _auth_client()

        def _must_not_parse(filename, data):
            raise AssertionError("超大文件不应进入解析（应在分块读取阶段就被拒）")

        monkeypatch.setattr(library_mod, "extract_text", _must_not_parse)
        oversize = b"x" * (20 * 1024 * 1024 + 1)
        resp = client.post(
            "/api/library/upload",
            files=[("files", ("big.txt", oversize, "text/plain"))],
            headers=headers,
        )
        assert resp.status_code == 400
        assert "20MB" in resp.json()["detail"], "错误文案沿用既有形状（超过 20MB 限制）"
        assert _library_item_count() == 0

    def test_small_file_roundtrip_unaffected(self):
        """防误伤：正常小文件照常解析入库。"""
        client, headers = _auth_client()
        resp = client.post(
            "/api/library/upload",
            files=[("files", ("素材.txt", "第一段灵材。", "text/plain"))],
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["count"] == 1 and body["items"][0]["content"] == "第一段灵材。"
        assert _library_item_count() == 1


# ================================================================
# 6. F-3efdb7ad77：xj_sync 入站镜像上限
# ================================================================


def _patch_xuanji(monkeypatch, *, tree, fulls):
    """打桩璇玑读通道（照 test_xj_sync 口径：桩在 integrations 模块上）。"""
    from app.routers import integrations as integ_mod

    calls: list[str] = []

    async def fake_call(config, procedure, input_data=None):
        calls.append(procedure)
        if procedure == "kb.getTree":
            return tree
        if procedure == "kb.getDocument":
            return fulls.get((input_data or {}).get("id"))
        return None

    monkeypatch.setattr(integ_mod, "_xuanji_call", fake_call)
    return calls


def _xj_tree(doc_ids, *, updated_at="2026-10-13T10:00:00.000Z"):
    docs = [{"id": i, "title": f"文档{i}", "updatedAt": updated_at, "folderId": 1} for i in doc_ids]
    return {"folders": [{"id": 1, "name": "设定集"}], "documents": docs}


def _sync_once():
    """独立内存库跑一轮 sync_from_xuanji（读通道桩须已打），返回 (out, item)。"""
    from app import xj_sync
    from app.models import Base, IntegrationConfig, LibraryItem, User

    async def main():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        SL = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with SL() as db:
                user = User(username="xj-size-user", password_hash="x")
                db.add(user)
                await db.flush()
                cfg = IntegrationConfig(
                    user_id=user.id, xuanji_url="https://xj.example", xj_sync_folders="设定集"
                )
                db.add(cfg)
                await db.commit()
                fresh = await db.get(IntegrationConfig, cfg.id)
                out = await xj_sync.sync_from_xuanji(fresh, db)
                item = (await db.execute(select(LibraryItem).order_by(LibraryItem.id))).scalars().first()
                return out, item
        finally:
            await engine.dispose()

    return asyncio.run(main())


class TestInboundMirrorLimits:
    def test_oversize_content_truncated_with_log(self, monkeypatch, caplog):
        """新增镜像路径：超限正文截到上限入库，且 warning 日志说明截断。"""
        from app import xj_sync

        big = "长" * (_XJ_CONTENT_CAP + 10)
        calls = _patch_xuanji(
            monkeypatch, tree=_xj_tree([9]), fulls={9: {"id": 9, "title": "大文档", "content": big}}
        )
        with caplog.at_level(logging.WARNING, logger="beidou.xj_sync"):
            out, item = _sync_once()
        assert out["added"] == 1
        assert item is not None and len(item.content) == _XJ_CONTENT_CAP, "入库正文必须截到上限"
        assert item.content != big
        assert calls.count("kb.getDocument") == 1
        assert any("截断" in r.getMessage() for r in caplog.records), "截断必须留日志说明"

    def test_oversize_content_truncated_on_overwrite_path_too(self, monkeypatch, caplog):
        """覆盖路径同样截断：镜像条目不能借「璇玑更新」绕开上限。"""
        from app import xj_sync
        from app.models import Base, IntegrationConfig, LibraryItem, User

        big = "长" * (_XJ_CONTENT_CAP + 1)
        tree = _xj_tree([7])
        fulls = {7: {"id": 7, "title": "大文档", "content": big}}

        async def main():
            engine = create_async_engine("sqlite+aiosqlite:///:memory:")
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            SL = async_sessionmaker(engine, expire_on_commit=False)
            try:
                async with SL() as db:
                    user = User(username="xj-size-user2", password_hash="x")
                    db.add(user)
                    await db.flush()
                    cfg = IntegrationConfig(
                        user_id=user.id, xuanji_url="https://xj.example", xj_sync_folders="设定集"
                    )
                    db.add(cfg)
                    await db.commit()
                    db.add(
                        LibraryItem(
                            novel_id=None, title="别名保留", content="旧正文", tags="璇玑同步", source="xuanji",
                            xj_doc_id="7", xj_doc_updated_at="2026-10-01T10:00:00.000Z", xj_owner_user_id=user.id,
                        )
                    )
                    await db.commit()
                    fresh = await db.get(IntegrationConfig, cfg.id)
                    return await xj_sync.sync_from_xuanji(fresh, db)
            finally:
                await engine.dispose()

        _patch_xuanji(monkeypatch, tree=tree, fulls=fulls)
        with caplog.at_level(logging.WARNING, logger="beidou.xj_sync"):
            out = asyncio.run(main())
        assert out["updated"] == 1
        assert any("截断" in r.getMessage() for r in caplog.records)

    def test_baseline_clamped_and_logged(self, monkeypatch, caplog):
        """畸形超长 updatedAt 截到 64 字符并留日志（不整串入库）。"""
        from app import xj_sync

        weird = "x" * 200
        _patch_xuanji(
            monkeypatch,
            tree=_xj_tree([5], updated_at=weird),
            fulls={5: {"id": 5, "title": "t", "content": "正文"}},
        )
        with caplog.at_level(logging.WARNING, logger="beidou.xj_sync"):
            _out, item = _sync_once()
        assert item is not None and len(item.xj_doc_updated_at) == _XJ_BASELINE_CAP
        assert any("基线" in r.getMessage() for r in caplog.records)

    def test_round_fetch_cap_defers_without_faking_skipped(self, monkeypatch, caplog):
        """单轮拉取数上限：只处理前 N 篇；延后项不冒充 skipped（skipped 仍按全集口径）。"""
        from app import xj_sync

        monkeypatch.setattr(xj_sync, "XJ_SYNC_MAX_DOCS_PER_ROUND", _XJ_DOCS_PER_ROUND)
        fulls = {i: {"id": i, "title": f"文档{i}", "content": "正文"} for i in range(4)}
        calls = _patch_xuanji(monkeypatch, tree=_xj_tree(range(4)), fulls=fulls)
        with caplog.at_level(logging.WARNING, logger="beidou.xj_sync"):
            out, _item = _sync_once()
        assert out["added"] == 2, "只处理配额内的前 2 篇"
        assert out["skipped"] == 0, "延后项不许冒充 skipped（基线未动，下轮续传）"
        assert calls.count("kb.getDocument") == 2, "配额外一篇全文都不拉"
        assert any("延后" in r.getMessage() for r in caplog.records)

    def test_under_cap_round_unaffected(self, monkeypatch):
        """防误伤：篇数在配额内时行为与原语义一致（小树全部入库、skipped 口径不变）。"""
        fulls = {i: {"id": i, "title": f"文档{i}", "content": "正文"} for i in range(3)}
        _patch_xuanji(monkeypatch, tree=_xj_tree(range(3)), fulls=fulls)
        out, item = _sync_once()
        assert out["added"] == 3 and out["skipped"] == 0
        assert item is not None and item.content == "正文"


# ================================================================
# 7. F-a9ba1836eb：AList get_bytes 下载上限（复用 url_guard 单一口径）
# ================================================================


def _alist_client(download_handler):
    """假 AList：login/fs/get 走标准信封，raw_url 指向桩直链，下载交给 download_handler。"""
    from app.alist import AlistClient

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/login":
            return httpx.Response(200, json={"code": 200, "message": "ok", "data": {"token": "tok"}})
        if request.url.path == "/api/fs/get":
            return httpx.Response(
                200, json={"code": 200, "message": "ok", "data": {"raw_url": "https://dl.example.com/d/backup.zip"}}
            )
        return download_handler(request)

    return AlistClient("https://alist.example.com", "u", "p", transport=httpx.MockTransport(handler))


class TestAlistGetBytesCap:
    def test_cap_is_the_shared_url_guard_constant(self):
        """单一口径：alist 里用的上限就是 url_guard 的 MAX_DOWNLOAD_BYTES（256MB）。"""
        from app.alist import MAX_DOWNLOAD_BYTES
        from app.url_guard import MAX_DOWNLOAD_BYTES as GUARD_CAP

        assert MAX_DOWNLOAD_BYTES is GUARD_CAP
        assert GUARD_CAP == _ALIST_CAP

    def test_normal_download_unaffected(self):
        async def main():
            al = _alist_client(lambda request: httpx.Response(200, content=b"PK\x03\x04small"))
            return await al.get_bytes("/backup.zip")

        assert asyncio.run(main()) == b"PK\x03\x04small"

    def _download_expect_error(self, download_handler):
        """跑一次 get_bytes，返回捕获到的异常（无异常返回 None）。"""

        async def main():
            try:
                al = _alist_client(download_handler)
                await al.get_bytes("/backup.zip")
            except Exception as exc:  # noqa: BLE001
                return exc
            return None

        return asyncio.run(main())

    def test_declared_oversize_rejected_before_reading(self):
        """Content-Length 预检：声明 300MB > 256MB 上限 → 拒（一个字节都不读）。"""

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, headers={"content-length": str(300 * 1024 * 1024)}, content=b"")

        exc = self._download_expect_error(handler)
        assert exc is not None, "声明超限必须被拒"
        assert "上限" in str(exc)

    def test_cumulative_oversize_rejected_even_with_lying_length(self, monkeypatch):
        """累计计数：声明值谎报很小时，实际流超限照样拦（content-length 说谎的兜底）。"""
        from app import alist as alist_mod

        monkeypatch.setattr(alist_mod, "MAX_DOWNLOAD_BYTES", 16)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, headers={"content-length": "8"}, content=b"x" * 64)

        exc = self._download_expect_error(handler)
        assert exc is not None, "实际字节超上限必须被累计计数拦下"
        assert "上限" in str(exc)
