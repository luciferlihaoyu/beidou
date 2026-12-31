"""批次五 t4：AI 章节生成 × 伏笔回收联动。

钉住的契约：
- ai.py ``_novel_context`` 上下文升级：未回收伏笔从仅标题升级为
  「标题（埋于第N章）：内容前120字」（planted_chapter_no 为 None 不写埋于段；
  已回收不进列表，进行中仍进——status != 已回收 口径不变）；
- ai_factory 章节生成（jobs/{id}/generate）：``GenerateIn`` 新增可选
  ``resolve_foreshadowing_ids``——端点在 **SSE 流开之前** 校验（不存在/别书 →
  HTTPException 422，job 不得被转 writing），校验过的伏笔以**完整内容**（不截断，
  区别于普通未回收列表的 120 字截断）注入「本章必须回收」段；
- 向后兼容：不传 / 空列表 / body 缺省（None）→ prompt 与升级前语义一致
  （「本章必须回收」段绝不出现——把缺省与空列表两条零行为路径都钉死）。

替身手法（各取既有文件的最稳口径，不发明新桩）：
- 内存 SQLite 真引擎 + 真 ORM 行：照 tests/test_b2_foreshadow_api.py；
- 直接调端点函数 generate_chapter + SessionLocal 桩：照 tests/test_sse_hardening.py；
- 上游 httpx.AsyncClient 全量换 MockTransport 并捕获最终 messages（零真实网络）。

运行：cd backend && PYTHONPATH=/data/dsh/北斗/.pydeps python -m pytest tests/test_b4_foreshadow_prompt.py -q
"""

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models import (
    AIConfig,
    AiChapterJob,
    AiProject,
    Base,
    Chapter,
    Foreshadowing,
    Novel,
    User,
)
from app.routers import ai_factory as factory_mod
from app.routers.ai import _novel_context
from app.routers.ai_factory import GenerateIn, _assemble_context

#: 伏笔 A 的内容：140 字（>120）。必收注入必须**全文**在场（证明不截断）；
#: 普通上下文升级必须截到 120（第 121 个字符是「乙」，不得出现）。
FS_LONG = "甲" * 130 + "乙" * 10

#: 「参数缺省」哨兵：区分「不传」与「显式传空列表」两条零行为路径。
_ABSENT = object()


async def _make_world():
    """内存 SQLite 世界：owner 的本书（项目/章节/任务/伏笔×4）+ stranger 的别书伏笔。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    SL = async_sessionmaker(engine, expire_on_commit=False)
    async with SL() as s:
        owner = User(username="b4-owner", password_hash="x", role="author")
        stranger = User(username="b4-stranger", password_hash="x", role="author")
        s.add_all([owner, stranger])
        await s.flush()
        novel_a = Novel(user_id=owner.id, title="B4本书")
        novel_b = Novel(user_id=stranger.id, title="B4别家的书")
        s.add_all([novel_a, novel_b])
        await s.flush()
        ch = Chapter(novel_id=novel_a.id, title="开局", content="")
        proj = AiProject(user_id=owner.id, novel_id=novel_a.id, status="writing", seed_prompt="少年复仇")
        s.add_all([ch, proj])
        await s.flush()
        job = AiChapterJob(project_id=proj.id, chapter_id=ch.id, outline="主角入局")
        fs_a = Foreshadowing(
            novel_id=novel_a.id, title="玄铁令之谜", content=FS_LONG, status="未回收",
            planted_chapter_no=3, resolution_note="第3章埋下，主角尚未察觉",
        )
        fs_b = Foreshadowing(novel_id=novel_a.id, title="师父之死", content="师父死因蹊跷。", status="未回收")
        fs_done = Foreshadowing(novel_id=novel_a.id, title="旧约已了", content="已了结。", status="已回收")
        fs_doing = Foreshadowing(novel_id=novel_a.id, title="进行中的钩子", content="仍挂着。", status="进行中")
        fs_foreign = Foreshadowing(novel_id=novel_b.id, title="别书伏笔", content="别书内容。", status="未回收")
        s.add_all([job, fs_a, fs_b, fs_done, fs_doing, fs_foreign])
        await s.commit()
        return {
            "engine": engine,
            "SL": SL,
            "owner_id": owner.id,
            "novel_a_id": novel_a.id,
            "proj_id": proj.id,
            "job_id": job.id,
            "chapter_id": ch.id,
            "fs_a_id": fs_a.id,
            "fs_foreign_id": fs_foreign.id,
        }


def _install_upstream_capture(monkeypatch):
    """把 httpx.AsyncClient 换成 MockTransport 并捕获每次请求的 messages（照 sse_hardening 口径）。"""
    captured: list = []

    def handler(request):
        captured.append(json.loads(request.read()))

        async def stream():
            for piece in ("风起了。", "他握紧玄铁令。"):
                yield ("data: " + json.dumps({"choices": [{"delta": {"content": piece}}]}) + "\n\n").encode()
            yield b"data: [DONE]\n\n"

        return httpx.Response(200, content=stream())

    real = httpx.AsyncClient

    def factory(*args, **kwargs):
        if kwargs.get("transport") is None:
            kwargs["transport"] = httpx.MockTransport(handler)
        return real(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", factory)
    return captured


def _install_pick_config(monkeypatch, owner_id):
    """桩掉模型路由：测试世界没有 AIConfig 行，直接给一个纯对象配置（照 sse_hardening 口径）。"""

    async def _pick_config(user, session, route_field):
        return AIConfig(
            id=1, user_id=owner_id, name="测试配置", base_url="https://upstream.invalid",
            api_key="sk-test", model="test-model",
        )

    monkeypatch.setattr(factory_mod, "_pick_config", _pick_config)


def _install_session_stub(monkeypatch, session):
    """把 factory_mod.SessionLocal 桩成固定返回同一会话（FIX-3 替身口径，照 sse_hardening）。"""

    class _Cm:
        async def __aenter__(self):
            return session

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(factory_mod, "SessionLocal", lambda: _Cm())


# ================================================================ 上下文升级（ai.py）


class TestNovelContextUpgrade:
    """t4 目标1：_novel_context 未回收伏笔升级为「标题（埋于第N章）：内容前120字」。"""

    async def _ctx(self):
        world = await _make_world()
        try:
            async with world["SL"]() as s:
                novel = await s.get(Novel, world["novel_a_id"])
                return await _novel_context(novel, s, None)
        finally:
            await world["engine"].dispose()

    def test_upgrade_format_and_truncate_120(self):
        ctx = asyncio.run(self._ctx())
        # 升级格式：标题（埋于第3章）：内容前 120 字
        assert "玄铁令之谜（埋于第3章）：" + "甲" * 120 in ctx
        # 截断口径：第 121 个字符（"乙"）不得出现在普通未回收列表里
        assert "甲" * 120 + "乙" not in ctx

    def test_no_chapter_no_omits_planted_segment(self):
        ctx = asyncio.run(self._ctx())
        assert "师父之死：" in ctx  # 无章号 → 只写标题：内容，不写埋于段
        assert "师父之死（埋于" not in ctx

    def test_status_filter_keeps_inprogress_drops_resolved(self):
        ctx = asyncio.run(self._ctx())
        assert "旧约已了" not in ctx  # 已回收不进列表（口径不变）
        assert "进行中的钩子：" in ctx  # 进行中仍进（status != 已回收）


# ================================================================ 零行为路径（缺省/空列表）


class TestAssembleZeroBehavior:
    """硬要求：_assemble_context 不传 / 传空列表 → prompt 与升级前语义一致。"""

    async def _assemble(self, must_resolve=_ABSENT):
        world = await _make_world()
        try:
            async with world["SL"]() as s:
                p = await s.get(AiProject, world["proj_id"])
                novel = await s.get(Novel, world["novel_a_id"])
                ch = await s.get(Chapter, world["chapter_id"])
                job = await s.get(AiChapterJob, world["job_id"])
                if must_resolve is _ABSENT:
                    return await _assemble_context(p, novel, ch, job, s, include_skill=False)
                return await _assemble_context(
                    p, novel, ch, job, s, include_skill=False, must_resolve=must_resolve
                )
        finally:
            await world["engine"].dispose()

    def test_default_absent_no_injection(self):
        ctx = asyncio.run(self._assemble())
        assert "本章必须回收" not in ctx

    def test_empty_list_no_injection(self):
        ctx = asyncio.run(self._assemble(must_resolve=[]))
        assert "本章必须回收" not in ctx

    def test_explicit_injection_format(self):
        fs = SimpleNamespace(title="玄铁令之谜", content="令牌背面有刻痕。", resolution_note="越早揭越好")
        ctx = asyncio.run(self._assemble(must_resolve=[fs]))
        assert "本章必须回收以下伏笔（务必在正文中自然揭开，不要生硬）：" in ctx
        assert "1. 《玄铁令之谜》：令牌背面有刻痕。" in ctx
        assert "推进备注：越早揭越好" in ctx


# ================================================================ 归属校验 422（流开之前）


class TestMustResolveValidation:
    """422 必须在 SSE 流开之前抛出：HTTPException 直接冒出 + job 不得转 writing。"""

    async def _scenario(self, ids):
        world = await _make_world()
        try:
            async with world["SL"]() as s:
                owner = await s.get(User, world["owner_id"])
                with pytest.raises(HTTPException) as ei:
                    await factory_mod.generate_chapter(
                        world["proj_id"],
                        world["job_id"],
                        GenerateIn(instruction="", resolve_foreshadowing_ids=ids),
                        owner,
                        s,
                    )
                job = await s.get(AiChapterJob, world["job_id"])
                return ei.value, job.status
        finally:
            await world["engine"].dispose()

    def test_foreign_novel_fs_422(self):
        async def scenario():
            world = await _make_world()
            try:
                exc, job_status = await self._scenario([world["fs_foreign_id"]])
                return exc, job_status
            finally:
                await world["engine"].dispose()

        exc, job_status = asyncio.run(scenario())
        assert exc.status_code == 422
        assert "不属于本书" in exc.detail
        assert job_status == "pending", "校验失败发生在流开之前：准备阶段不得把 job 转 writing"

    def test_missing_fs_422(self):
        async def scenario():
            world = await _make_world()
            try:
                exc, job_status = await self._scenario([424242])
                return exc, job_status
            finally:
                await world["engine"].dispose()

        exc, job_status = asyncio.run(scenario())
        assert exc.status_code == 422
        assert "不存在" in exc.detail
        assert job_status == "pending"


# ================================================================ 端到端 prompt 断言


class TestMustResolveEndToEnd:
    """generate 端到端：必收伏笔以完整内容进 prompt；缺省/空/body=None 零变化。"""

    async def _scenario(self, monkeypatch, make_data):
        world = await _make_world()
        captured = _install_upstream_capture(monkeypatch)
        _install_pick_config(monkeypatch, world["owner_id"])
        try:
            async with world["SL"]() as s:
                _install_session_stub(monkeypatch, s)
                owner = await s.get(User, world["owner_id"])
                resp = await factory_mod.generate_chapter(
                    world["proj_id"], world["job_id"], make_data(world), owner, s
                )
                chunks = []
                async for chunk in resp.body_iterator:
                    chunks.append(chunk)
                assert chunks, "SSE 流必须产出内容"
                messages = captured[0]["messages"]
                return "\n".join(m["content"] for m in messages if m.get("role") == "user")
        finally:
            await world["engine"].dispose()

    def test_must_resolve_full_content_and_note(self, monkeypatch):
        async def scenario():
            return await self._scenario(
                monkeypatch, lambda w: GenerateIn(instruction="", resolve_foreshadowing_ids=[w["fs_a_id"]])
            )

        prompt = asyncio.run(scenario())
        assert "本章必须回收以下伏笔（务必在正文中自然揭开，不要生硬）：" in prompt
        # 完整内容不截断：140 字全文在场（含末尾的"乙"）
        assert "1. 《玄铁令之谜》：" + FS_LONG in prompt
        assert "推进备注：第3章埋下，主角尚未察觉" in prompt

    def test_backward_compat_no_ids(self, monkeypatch):
        async def scenario():
            return await self._scenario(monkeypatch, lambda w: GenerateIn(instruction=""))

        prompt = asyncio.run(scenario())
        assert "本章必须回收" not in prompt

    def test_backward_compat_empty_list(self, monkeypatch):
        async def scenario():
            return await self._scenario(
                monkeypatch, lambda w: GenerateIn(instruction="", resolve_foreshadowing_ids=[])
            )

        prompt = asyncio.run(scenario())
        assert "本章必须回收" not in prompt

    def test_backward_compat_body_none(self, monkeypatch):
        async def scenario():
            return await self._scenario(monkeypatch, lambda w: None)

        prompt = asyncio.run(scenario())
        assert "本章必须回收" not in prompt
