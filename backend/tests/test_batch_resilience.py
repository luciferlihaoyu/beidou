"""批次病根修复（批次四）：后台连跑必须「带伤跑完」且全程留痕。

12-07 事故复盘（docs/批次四-批次病根修复-计划.md）钉死的三条防线：

① **循环抗炸**：过去 run_batch_background 循环体里任何一章的意外异常会炸穿循环、
   被外层 except 静默吞进 entry["error"]（零日志），一章炸 = 整批无声死，
   后面的章永远不跑（12-07 项目 3：62 章失败后 63-66 尝试次数恒 0）。
   现在单章意外只损失那一章（results 落一条 reason_code="batch_loop" 的失败项），
   循环继续；外层异常必须 logger.exception 留痕。

② **任务句柄强引用**：asyncio 官方文档明确警告「create_task 的返回值不保存，
   任务可能中途被回收」。现在句柄存 BG_TASK_HANDLES，结束由 done_callback 清除。

③ **排队数如实**：start_batch_background 返回真实 queued（pending/failed 过滤 +
   job_ids 点名 + count 截断之后的真实数字），并预写 entry["total"]——
   前端不再复读用户填的数字（12-07「填 15 实排 8」的错觉根源）。
"""

import asyncio
import logging

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.nightly as nightly
from app.models import AiChapterJob, AiProject, Base, Chapter, Novel, User


@pytest_asyncio.fixture
async def sl():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _seed(sl, *, statuses=("pending", "pending", "pending")) -> dict:
    """一本书 3 章 + 按给定状态造 3 个任务，返回 id 集。"""
    async with sl() as db:
        owner = User(username="batchfix-owner", password_hash="x")
        db.add(owner)
        await db.flush()
        novel = Novel(user_id=owner.id, title="[AI]批次病根测试书")
        db.add(novel)
        await db.flush()
        chapters = [
            Chapter(novel_id=novel.id, title="第%s章骨架" % i, content="", word_count=0)
            for i in (1, 2, 3)
        ]
        db.add_all(chapters)
        await db.flush()
        project = AiProject(user_id=owner.id, seed_prompt="少年逆袭", status="writing", novel_id=novel.id)
        db.add(project)
        await db.flush()
        jobs = []
        for ch, st in zip(chapters, statuses):
            job = AiChapterJob(project_id=project.id, chapter_id=ch.id, status=st)
            db.add(job)
            jobs.append(job)
        await db.commit()
        return {
            "pid": project.id,
            "uid": owner.id,
            "job_ids": [j.id for j in jobs],
            "chapter_ids": [c.id for c in chapters],
        }


@pytest.fixture
def batch_env(monkeypatch, sl):
    """把 nightly 的外部依赖就地换掉：会话工厂 / 大纲续写钩子 / 状态文件。"""
    async def _no_outline(p, db):
        return None

    async def _noop(*a, **k):
        return None

    monkeypatch.setattr(nightly, "SessionLocal", sl)
    monkeypatch.setattr(nightly, "maybe_auto_continue_outline", _no_outline)
    monkeypatch.setattr(nightly, "_update_state_files", _noop, raising=False)

    recorded: list[int] = []

    def _install_generate(raise_on_call: int | None = None):
        async def _gen(p, novel, job, chapter, num, db, on_retry=None):
            recorded.append(job.id)
            if raise_on_call is not None and len(recorded) == raise_on_call:
                raise RuntimeError("注入的第%s次异常" % len(recorded))
            return {"title": "第%s章" % num, "ok": True, "words": 100, "deai_score": 90}

        monkeypatch.setattr(nightly, "_generate_one_with_retry", _gen)

    _install_generate()
    return {"recorded": recorded, "install_generate": _install_generate}


@pytest.fixture(autouse=True)
def _bg_registry_cleanup():
    """BG_TASKS 按 pid 键控且跨测试存活（进程内 dict），每个测试后清场。"""
    yield
    nightly.BG_TASKS.clear()
    if hasattr(nightly, "BG_TASK_HANDLES"):
        nightly.BG_TASK_HANDLES.clear()


# ---------- ① 循环抗炸 ----------


@pytest.mark.asyncio
async def test_one_chapters_crash_does_not_kill_the_batch(sl, batch_env):
    """第 2 章生成器炸穿：批必须带着这条失败跑完 3 章，而不是无声死在第 2 章。"""
    ids = await _seed(sl)
    batch_env["install_generate"](raise_on_call=2)
    nightly.BG_TASKS[ids["pid"]] = {"running": True, "done": 0, "total": 0, "current": "",
                                    "results": [], "error": "", "stop_requested": False}
    await nightly.run_batch_background(ids["pid"], ids["uid"], 10)
    entry = nightly.BG_TASKS[ids["pid"]]
    assert entry["results"], "循环炸掉后 results 不该是空的"
    assert len(entry["results"]) == 3, "一章炸掉后剩余章必须继续跑（实际 %r）" % entry["results"]
    crashed = entry["results"][1]
    assert crashed["ok"] is False and crashed["reason_code"] == "batch_loop", "炸掉的章必须留失败项：%r" % crashed
    assert entry["error"] == "", "单章意外不该算批级错误：%r" % entry["error"]
    assert entry["running"] is False and entry["done"] == 2
    assert len(batch_env["recorded"]) == 3, "第 3 章必须真的被尝试过（实际 %r）" % batch_env["recorded"]


@pytest.mark.asyncio
async def test_outer_crash_is_logged_not_silent(sl, batch_env, caplog):
    """炸在循环之外（这里是排序工具）：entry["error"] 照旧要写，但必须留日志。"""
    ids = await _seed(sl)

    def _boom(chapters, volumes):
        raise RuntimeError("排序炸了（注入）")

    monkey_patch = pytest.MonkeyPatch()
    monkey_patch.setattr(nightly, "order_chapters", _boom, raising=False)
    try:
        nightly.BG_TASKS[ids["pid"]] = {"running": True, "done": 0, "total": 0, "current": "",
                                        "results": [], "error": "", "stop_requested": False}
        with caplog.at_level(logging.WARNING):
            await nightly.run_batch_background(ids["pid"], ids["uid"], 10)
    finally:
        monkey_patch.undo()
    entry = nightly.BG_TASKS[ids["pid"]]
    assert entry["error"], "批级异常必须写进 entry.error（前端红条可见）"
    assert entry["running"] is False
    assert "后台连跑异常" in caplog.text, "批级异常必须留服务器日志（12-07 事故零痕迹的病根）"


@pytest.mark.asyncio
async def test_batch_failure_keeps_done_count_honest(sl, batch_env):
    """失败项不许计入 done：done 只数 ok=True 的章。"""
    ids = await _seed(sl)
    batch_env["install_generate"](raise_on_call=1)
    nightly.BG_TASKS[ids["pid"]] = {"running": True, "done": 0, "total": 0, "current": "",
                                    "results": [], "error": "", "stop_requested": False}
    await nightly.run_batch_background(ids["pid"], ids["uid"], 10)
    entry = nightly.BG_TASKS[ids["pid"]]
    assert entry["done"] == 2 and len(entry["results"]) == 3, "done 必须只数成功的章：%r" % entry


# ---------- ② 任务句柄强引用 ----------


@pytest.mark.asyncio
async def test_start_keeps_a_strong_task_reference(sl, batch_env):
    """start 必须把 task 存进 BG_TASK_HANDLES（官方文档：不保存引用任务可能中途被回收），
    任务结束后由 done_callback 清除。"""
    ids = await _seed(sl)

    async def _quick_run(project_id, user_id, count, job_ids=None):
        nightly.BG_TASKS[project_id]["running"] = False

    monkey_patch = pytest.MonkeyPatch()
    monkey_patch.setattr(nightly, "run_batch_background", _quick_run)
    try:
        res = await nightly.start_batch_background(ids["pid"], ids["uid"], 1)
    finally:
        monkey_patch.undo()
    assert res["ok"] is True
    handles = getattr(nightly, "BG_TASK_HANDLES", {})
    assert handles.get(ids["pid"]) is not None, "后台任务句柄必须被强引用持有"
    task = handles[ids["pid"]]
    await asyncio.wait_for(asyncio.shield(task), timeout=5)
    await asyncio.sleep(0)  # 给 done_callback 一拍执行机会
    assert ids["pid"] not in nightly.BG_TASK_HANDLES, "任务结束后句柄必须被清除，不许积攒"


# ---------- ③ 排队数如实 ----------


@pytest.mark.asyncio
async def test_start_reports_real_queued_count(sl, batch_env):
    """3 个任务里 2 pending + 1 done：填 10 也只能排 2 章，返回值必须说 2。"""
    ids = await _seed(sl, statuses=("pending", "pending", "done"))

    async def _quick_run(project_id, user_id, count, job_ids=None):
        nightly.BG_TASKS[project_id]["running"] = False

    monkey_patch = pytest.MonkeyPatch()
    monkey_patch.setattr(nightly, "run_batch_background", _quick_run)
    try:
        res = await nightly.start_batch_background(ids["pid"], ids["uid"], 10)
    finally:
        monkey_patch.undo()
    assert res.get("queued") == 2, "排队数必须按真实待跑算（返回 %r）" % res.get("queued")
    assert nightly.BG_TASKS[ids["pid"]]["total"] == 2, "total 从第一拍就要真实（前端进度条口径）"


@pytest.mark.asyncio
async def test_queued_respects_job_ids_and_count_cap(sl, batch_env):
    """job_ids 点名只数点到的章；count 截断也要如实（pending 多、count=1 就排 1）。"""
    ids = await _seed(sl, statuses=("pending", "failed", "pending"))

    async def _quick_run(project_id, user_id, count, job_ids=None):
        nightly.BG_TASKS[project_id]["running"] = False

    monkey_patch = pytest.MonkeyPatch()
    monkey_patch.setattr(nightly, "run_batch_background", _quick_run)
    try:
        named = await nightly.start_batch_background(ids["pid"], ids["uid"], 5, [ids["job_ids"][1]])
        assert named.get("queued") == 1, "点名模式只数点到的可跑章（返回 %r）" % named.get("queued")
        nightly.BG_TASKS.pop(ids["pid"], None)
        capped = await nightly.start_batch_background(ids["pid"], ids["uid"], 1)
        assert capped.get("queued") == 1, "count 截断要如实（3 章可跑、count=1 就该排 1，返回 %r）" % capped.get("queued")
    finally:
        monkey_patch.undo()
