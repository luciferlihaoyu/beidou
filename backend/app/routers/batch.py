"""AI 工厂 M3：批量连跑 + 28 维增强审校 + 追读力（借鉴上官婉儿分享的
webnovel-master（美智子作品，源自 inkos）的 reviewer 循环修订 / retention / daemon 设计）。

端点：
- POST /projects/{id}/batch-run   SSE 批量连跑：自动挑下一章 → 生成 → 本地 AI 味检测 →
  （不达标时 LLM 去味改写）→ 落库 → 状态文件更新 → 下一章。每次事件为 {event:...} JSON。
- POST /projects/{id}/jobs/{job_id}/review-full   28 维增强审校：确定性 AI 味检测 +
  LLM 结构化审校（逻辑/伏笔/节奏/钩子）+ 追读力提取，总分落 job.review_score。
- GET  /projects/{id}/retention   全书追读力仪表盘数据（由各 job.retention_json 汇总）。

连跑中断策略（daemon 分级思想）：AI 味检测是本地确定性计算（零成本），不达标自动
LLM 改写一次；LLM 生成失败 = 关键问题 → 停止并回报，绝不静默跳章。
"""

from __future__ import annotations

import asyncio
import json
import logging

import httpx as _httpx
from fastapi import APIRouter, Depends, HTTPException
from fastapi import HTTPException as _RealHTTPException  # u0a：与 HTTPException 同一对象；SSE 循环 catch 归属拒绝用显式别名，让"这里必须抓真异常"在字面上可见
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import llm_timeouts
from ..anti_llm import ANTI_LLM_RULES, deflavor_rewrite_prompt, detect
from ..db import get_db
from ..deps import count_words, ensure_chapter_in_project, get_current_user
from ..failure_kinds import classify_failure
from ..models import AiChapterJob, AiProject, Chapter, Novel, User, Volume, utcnow  # u0a：db.get(Chapter,...) 裸取点清零，取章挪进 deps.ensure_chapter_in_project（select(Chapter) 列表查询保留）
from ..sse import paced_await, paced_upstream, sse_streaming
from ..url_guard import UrlGuardError, ensure_public_http_url_async
from ..utils import chapter_display_title, order_chapters, strip_html
from .ai_factory import (
    _estimate_tokens,
    _record_usage,  # noqa: F401  router 不复用（避免重复注册），仅借工具函数
    _SYSTEM,
    _chat_text,
    _get_project,
    _hook_alerts,
    _normalize_base,
    _parse_json,
    _pick_config,
    _text_to_html,
    _update_state_files,
    track_active_job,
)
from .ai_factory import router as _ai_factory_router  # noqa: F401  仅确保初始化顺序

router = APIRouter(prefix="/api/ai-factory", tags=["ai-factory"])

logger = logging.getLogger("beidou.batch")




def _sse(event: dict) -> str:
    return f"data: {json.dumps(event, ensure_ascii=False)}\n\n"


@router.post("/projects/{project_id}/jobs/{job_id}/review-full")
async def review_full(
    project_id: int,
    job_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """28 维增强审校：本地 AI 味检测 + LLM 结构化审校 + 追读力提取，总分落库。"""
    p = await _get_project(project_id, user, db)
    if p.novel_id is None:
        raise HTTPException(400, "项目未关联小说")
    job = await db.get(AiChapterJob, job_id)
    if job is None or job.project_id != p.id or job.chapter_id is None:
        raise HTTPException(404, "章节任务不存在")
    # u0a：取章必须经共享归属入口（旧写法裸 db.get 不校验章节↔项目，同族洞 N 份拷贝之一）
    chapter = await ensure_chapter_in_project(p, job.chapter_id, db)
    text = strip_html(chapter.content).strip()
    if len(text) < 20:
        raise HTTPException(400, "章节还没有正文，无法审校")

    # 1. 本地确定性 AI 味检测（零成本）
    deai = detect(text)

    # 2. LLM 结构化审校
    novel = await db.get(Novel, p.novel_id)
    assert novel is not None
    from ..models import Character

    chars = (
        (await db.execute(select(Character).where(Character.novel_id == p.novel_id).limit(10)))
        .scalars()
        .all()
    )
    char_line = "；".join(f"{c.name}（{c.role}）：{(c.description or '')[:100]}" for c in chars)
    spec = json.loads(p.book_spec_json or "{}")
    word_note = ""
    if p.target_chapter_words:
        dev = abs(chapter.word_count - p.target_chapter_words) / p.target_chapter_words
        if dev > 0.5:
            word_note = f"（注意：本章 {chapter.word_count} 字，偏离目标 {p.target_chapter_words} 字超 50%）"

    prompt = (
        f"作品：《{novel.title}》\n立项：{json.dumps(spec, ensure_ascii=False)[:600]}\n"
        f"角色卡：{char_line}\n"
        + (f"前情摘要：{p.global_summary[:800]}\n" if p.global_summary else "")
        + (f"伏笔台账：{p.plot_arcs[:600]}\n" if p.plot_arcs else "")
        + (f"作者意图：{p.author_intent[:300]}\n" if p.author_intent else "")
        + f"\n【待审校章节《{chapter.title or ''}》】{word_note}\n{text[:6000]}\n\n"
        "另外给出本地 AI 味检测结果供参考：\n"
        + json.dumps(deai, ensure_ascii=False)[:600]
        + "\n\n按系统要求输出 JSON。"
    )
    config = await _pick_config(user, db, p.review_llm)
    raw = await _chat_text(config, _SYSTEM, prompt, max_tokens=2500)
    data = _parse_json(raw)
    if not isinstance(data, dict):
        data = {"score": None, "issues": [], "retention": None}

    issues = data.get("issues") if isinstance(data.get("issues"), list) else []
    issues = issues + [
        {"type": "AI味", "severity": i.get("severity", "low"), "issue": i.get("detail", ""), "suggestion": ""}
        for i in deai["issues"]
        if i.get("severity") in ("high", "medium")
    ]
    # 文字规范检测合并（错别字/敏感词/重复词/标点）
    from ..textlint import lint

    lint_report = lint(text, platform=p.platform, custom_words=[w.strip() for w in p.custom_words.split(",") if w.strip()])
    issues = issues + [
        {"type": f"规范·{i['type']}", "severity": i["severity"], "issue": i["detail"], "suggestion": ""}
        for i in lint_report["issues"]
        if i["severity"] in ("high", "medium")
    ]
    retention = data.get("retention") if isinstance(data.get("retention"), dict) else None
    score = data.get("score")
    if isinstance(score, (int, float)) and deai["score"] < 70:
        score = max(0, round(min(score, deai["score"] + 10)))  # AI 味硬上限压分

    job.review_issues = json.dumps(issues, ensure_ascii=False)
    job.review_score = int(score) if isinstance(score, (int, float)) else None
    job.retention_json = json.dumps(retention, ensure_ascii=False) if retention else ""
    has_high = any(i.get("severity") == "high" for i in issues if isinstance(i, dict))
    if has_high and job.status == "done":
        job.status = "needs_fix"
    await db.commit()
    return {
        "score": job.review_score,
        "issues": issues,
        "has_high": has_high,
        "deai_score": deai["score"],
        "lint_score": lint_report["score"],
        "retention": retention,
    }


class _BatchHttpPlaceholder(Exception):
    """u0a 修复记录：原名 `HTTPException`，是一个**遮蔽 fastapi 同名导入的占位类**。

    它旧 docstring 自述「实际不会被触发」是假的——本模块 16 处 `raise HTTPException(...)`
    在调用时解析到的正是这个类（Python 按定义域取全局名），于是每一处都以非 FastAPI
    异常逃出端点、被 Starlette 转成 **500 + traceback**（TestClient 探针实测）。
    u0a 的处置：把本类改名为不再遮蔽真名的 `_BatchHttpPlaceholder`，让 16 个 raise 点
    重新落到模块顶部 `from fastapi import HTTPException`（经 `_RealHTTPException` 别名
    确认同一对象）上——用户形状「未关联小说的项目发起批量连跑」恢复拿到人话 400。
    SSE 循环里 catch 归属拒绝仍用 `_RealHTTPException` 显式别名（语义不变，只是现在
    两个名字指向同一个类；保留别名是为了让"这里必须抓真异常"在字面上可见）。
    """

    def __init__(self, status: int, msg: str):
        self.status = status
        self.msg = msg


@router.post("/projects/{project_id}/batch-run")
async def batch_run(
    project_id: int,
    count: int = 5,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """SSE 批量连跑（daemon 模式）：自动挑下一章 → 生成 → AI 味检测/改写 → 定稿 → 下一章。

    事件流：{event: "start"|"chapter_start"|"content"|"deai"|"rewrite"|"finalize"|
             "chapter_done"|"error"|"done", ...}
    全部生成完或出错即结束。前端用 AbortController 可随时停。
    """
    p = await _get_project(project_id, user, db)
    if p.status != "writing" or p.novel_id is None:
        raise HTTPException(400, "项目未就绪（需已完成大纲）")

    novel = await db.get(Novel, p.novel_id)
    assert novel is not None
    jobs = (
        (await db.execute(select(AiChapterJob).where(AiChapterJob.project_id == p.id)))
        .scalars()
        .all()
    )
    chapters = (
        (await db.execute(select(Chapter).where(Chapter.novel_id == p.novel_id))).scalars().all()
    )
    volumes = (
        (await db.execute(select(Volume).where(Volume.novel_id == p.novel_id))).scalars().all()
    )
    ordered = order_chapters(chapters, volumes)
    number_map = {c.id: i + 1 for i, c in enumerate(ordered)}
    pending = [j for j in jobs if j.status in ("pending", "failed") and j.chapter_id]
    pending.sort(key=lambda j: number_map.get(j.chapter_id or 0, 99999))
    pending = pending[: max(1, min(count, 10))]

    chapter_llm = await _pick_config(user, db, p.chapter_llm)
    summary_llm = await _pick_config(user, db, p.summary_llm)

    # 上下文组装（复用 M2 的 _assemble_context）
    from .ai_factory import _assemble_context

    async def generate():
        async def _hb(awaitable, box: list):
            """FIX-6B：等一个长 await 期间按心跳间隔向本流发 ': keepalive'，结果放 box[0]。

            为什么需要：每章正文生成之后还有 AI 味改写 / 状态文件更新 / 关系同步 /
            摘要四段完整 LLM 往返（超时口径最长各 15 分钟）。过去全是裸 await，
            期间整条 SSE 一个字节不发——天演探针实测该段静默 3.01 秒起步，Envoy/CF
            在 15 秒～100 秒级就掐断，整批停在当前章。paced_await 的异常在
            async for 处**原样外抛**（绝不吞），怎么处置失败仍由各调用点决定。
            """
            stream = paced_await(awaitable)
            try:
                async for kind, item in stream:
                    if kind == "idle":
                        yield ": keepalive\n\n"
                    else:
                        box.append(item)
            finally:
                await stream.aclose()

        total = len(pending)
        yield _sse({"event": "start", "total": total})
        done_n = 0
        low_quality_streak = 0  # 质量门禁：连续低分（AI味<60）达到 2 章自动暂停
        fail_streak = 0  # 批次病根修复③：连续生成失败达到 2 章自动熔断（模型层面坏了别烧额度）
        for job in pending:
            # u0a：批量循环同样必须经共享归属入口。旧写法只在 chapter is None 时
            # continue——跨用户章畅通无阻进生成流。归属不成立 = 该 job 被跳过，
            # 绝不许把他人章喂进 _assemble_context / prompt。
            try:
                chapter = await ensure_chapter_in_project(p, job.chapter_id, db)
            except _RealHTTPException:  # u0a：真 FastAPI HTTPException——裸 HTTPException 在此抓到 157 行占位类，等于没 catch
                continue
            num = number_map.get(chapter.id, 0)
            title = chapter_display_title(chapter.title, num)
            yield _sse({"event": "chapter_start", "job_id": job.id, "title": title, "index": done_n + 1, "total": total})
            # 本章生成期间登记：批量连跑一章最坏要等两轮 15 分钟的上游读超时，
            # 不登记就会被卡死扫描当成尸体捞回（详见 ai_factory.track_active_job）。
            async with track_active_job(job.id):
                # 与 nightly/_prepare 一致：进 writing 必须**成对**写 started_at。
                # 过去只写 status/attempt，于是行上留着上一轮的时间戳（甚至为空），
                # 一被 _sweep_stuck_jobs 看到就「早已超时」→ 正在跑的章被误判卡死、
                # 改回 pending 并盖一句生成中断，与这条流互踩状态。
                job.status = "writing"
                job.attempt += 1
                job.started_at = utcnow()
                await db.commit()

                context = await _assemble_context(p, novel, chapter, job, db)
                system = (
                    _SYSTEM
                    + "你正在执行整章正文写作任务。中文网文风格，段落短小，对话生动，章末留钩子。"
                    + ANTI_LLM_RULES  # 源头控制：写前注入去 AI 味规则
                )
                if p.author_intent:
                    system += f"\n【作者长期意图】{p.author_intent[:300]}"
                if p.current_focus:
                    system += f"\n【当前阶段焦点】{p.current_focus[:300]}"

                # ---- 生成（复用 _stream_openai 的 httpx 流式；失败自动重试一次）----
                parts: list[str] = []
                url = _normalize_base(chapter_llm.base_url) + "/v1/chat/completions"

                payload = {
                    "model": chapter_llm.model,
                    "messages": [{"role": "system", "content": system}, {"role": "user", "content": context}],
                    "stream": True,
                }
                headers = {"Authorization": f"Bearer {chapter_llm.api_key}"}

                text = ""
                gen_error = ""
                # SSRF 审计（X-31d2229198）：批量连跑同样出站到用户配置的 base_url，
                # 每章生成前复核一次；校验失败按既有「单章失败」口径走（不炸整批）。
                try:
                    await ensure_public_http_url_async(url)
                except UrlGuardError as exc:
                    gen_error = f"AI 接口地址校验失败：{exc}"
                for attempt in range(2):
                    if gen_error:
                        break
                    if attempt:
                        # 重试前：SSE 注明「重试中」，job 重置回 pending 再重跑
                        yield _sse({"event": "retry", "job_id": job.id, "title": title, "message": f"生成失败，重试中（{gen_error[:80]}）"})
                        job.status = "pending"
                        await db.commit()
                        parts = []
                    # 上游等待交给 app/sse.paced_upstream：静默期照样发心跳。
                    # 过去这里是「裸 stream + async for」，一章思考几十秒时连接上一个字节
                    # 都不过线——批量连跑正是无人值守跑得最久的路径，却一帧心跳都没有。
                    async def pump(queue: asyncio.Queue) -> None:
                        try:
                            async with _httpx.AsyncClient(
                                timeout=llm_timeouts.openai_timeout(llm_timeouts.stream_read_seconds()),
                                follow_redirects=False,  # SSRF 审计：用户配置端点的重定向不自动跟随
                            ) as client:
                                async with client.stream("POST", url, json=payload, headers=headers) as resp:
                                    if resp.status_code != 200:
                                        # SSRF 审计（X-31d2229198 同源）：归因与展示分家——
                                        # 内部错误归因照旧读 body（quota/限流靠它分类），
                                        # 客户端文本只带状态码+分类码，绝不回显 body 片段。
                                        try:
                                            excerpt = (await resp.aread()).decode(errors="ignore")[:500]
                                        except _httpx.HTTPError:
                                            excerpt = ""
                                        info = classify_failure(f"{resp.status_code} {excerpt}")
                                        suffix = f"（分类 {info.code}）" if info.code != "unknown" else ""
                                        await queue.put(("fatal", f"AI 接口返回 {resp.status_code}{suffix}"))
                                        return
                                    async for line in resp.aiter_lines():
                                        await queue.put(("line", line))
                        except _httpx.HTTPError as exc:
                            await queue.put(("fatal", f"无法连接 AI 接口: {exc.__class__.__name__}"))
                        except Exception as exc:  # noqa: BLE001  任何异常都得报给前端，不能静默收尾
                            await queue.put(("fatal", f"生成中断: {exc.__class__.__name__}: {exc}"))
                        finally:
                            await queue.put(("eof", None))

                    stream = paced_upstream(pump)
                    try:
                        async for kind, item in stream:
                            if kind == "idle":
                                yield ": keepalive\n\n"
                                continue
                            if kind == "eof":
                                continue
                            if kind == "fatal":
                                gen_error = item
                                break
                            line = item or ""
                            if not line.startswith("data:"):
                                continue
                            data = line[5:].strip()
                            if data == "[DONE]":
                                continue
                            try:
                                chunk = json.loads(data)
                                delta = chunk["choices"][0].get("delta", {}).get("content")
                                if delta:
                                    parts.append(delta)
                                    yield _sse({"event": "content", "job_id": job.id, "text": delta})
                            except (json.JSONDecodeError, KeyError, IndexError):
                                continue
                    finally:
                        await stream.aclose()
                    if gen_error:
                        continue
                    text = "".join(parts).strip()
                    if len(text) < 100:
                        gen_error = "生成内容过短"
                        continue
                    gen_error = ""
                    break

                if gen_error:
                    # 批次病根修复③：一章失败只损失那一章——过去这里 `return` 直接终止整批，
                    # 62 章卡住 → 63-66 永远不跑（12-07 事故）。失败原因也要落 job 行，
                    # 否则列表里只有 status=failed、看不出为什么（与夜跑路径同口径）。
                    reason = f"重试后仍失败：{gen_error}"[:2000]
                    yield _sse({"event": "error", "message": reason, "job_id": job.id, "title": title})
                    job.status = "failed"
                    job.last_error = reason
                    job.last_error_code = classify_failure(reason).code
                    await db.commit()
                    fail_streak += 1
                    if fail_streak >= 2:
                        yield _sse({
                            "event": "paused",
                            "reason": f"连续 {fail_streak} 章生成失败，已自动暂停——请检查写作模型/配置后重跑（最近错误：{gen_error[:80]}）",
                            "done": done_n,
                            "total": total,
                        })
                        return
                    continue

                # ---- FIX-8A 字数下限补足（先补足、再改写、再拆分）----
                # 复评顺手 5：补足轮 token 精确入账（usage_sink 回填，生成完成处并入记账）
                topup_usage: dict = {}
                if p.target_chapter_words:
                    from .ai_factory import _ensure_min_words

                    before_topup = text
                    text = await _ensure_min_words(chapter_llm, system, text, p.target_chapter_words, usage_sink=topup_usage)
                    if text != before_topup:
                        yield _sse({
                            "event": "content",
                            "job_id": job.id,
                            "text": text[len(before_topup):],
                            "topup": True,
                        })

                # ---- AI 味检测 + 自动改写（batch-ai-deflavor 循环思想）----
                report = detect(text)
                yield _sse({"event": "deai", "job_id": job.id, "score": report["score"]})
                if report["score"] < 70:
                    yield _sse({"event": "rewrite", "job_id": job.id, "score": report["score"]})
                    try:
                        # FIX-6B：改写是一整次 LLM 调用（最长 15 分钟），等待期间照发心跳。
                        # 异常语义不变：仍由下面的 except 兜住「改写失败就用原稿」。
                        rewrite_box: list = []
                        async for _frame in _hb(
                            _chat_text(summary_llm, _SYSTEM, deflavor_rewrite_prompt(text, report), max_tokens=16000),
                            rewrite_box,
                        ):
                            yield _frame
                        rewritten = rewrite_box[0].strip()
                        if len(rewritten) > 100:
                            after = detect(rewritten)
                            if after["score"] > report["score"]:
                                text = rewritten
                                yield _sse({"event": "deai", "job_id": job.id, "score": after["score"], "rewritten": True})
                    except Exception:  # noqa: BLE001  改写失败就用原稿
                        yield _sse({"event": "deai", "job_id": job.id, "score": report["score"], "rewritten": False})

                # ---- 落库（同 finalize）----
                chapter.content = _text_to_html(text)
                chapter.word_count = count_words(chapter.content)
                if chapter.status == "draft":
                    chapter.status = "writing"
                await db.commit()

                # ---- 超长自动分章（定稿后）：拆出的后续段只写正文+FTS，摘要/状态文件按完整章跑 ----
                from ..nightly import _maybe_split_chapter

                split_into = await _maybe_split_chapter(p, novel, job, chapter, text, db)
                if split_into > 1:
                    yield _sse({
                        "event": "split",
                        "job_id": job.id,
                        "title": title,
                        "split_into": split_into,
                        "message": f"{title} 过长（目标 {p.target_chapter_words} 字），已自动拆分为 {split_into} 章",
                    })
                try:
                    from ..search_fts import sync_chapter

                    await sync_chapter(db, chapter.id)
                except Exception:  # noqa: BLE001
                    pass

                # ---- 状态文件增量更新 + 人物关系自动同步（FIX-6B：两段都是完整 LLM 往返，
                #      等待期间照发心跳；异常必须把该章落 failed——过去这里裸 await 一旦
                #      炸掉，整条流无声死掉、任务永远停在 writing 等卡死扫描捞尸）----
                state_box: list = []
                try:
                    async for _frame in _hb(
                        _update_state_files(p, chapter, text, summary_llm, db, include_particle=True), state_box
                    ):
                        yield _frame
                    state_updated = state_box[0] if state_box else False

                    from .ai_factory import _sync_relations_from_chapter

                    relation_box: list = []
                    async for _frame in _hb(
                        _sync_relations_from_chapter(p, novel, text, summary_llm, db), relation_box
                    ):
                        yield _frame
                except Exception as exc:  # noqa: BLE001
                    reason = f"定稿后处理失败：{exc.__class__.__name__}: {exc}"[:2000]
                    logger.warning("batch 定稿后处理失败（job=%s）：%s", job.id, reason)
                    yield _sse({"event": "error", "message": reason, "job_id": job.id, "title": title})
                    job.status = "failed"
                    job.last_error = reason
                    job.last_error_code = classify_failure(reason).code
                    await db.commit()
                    return

                # ---- 本章摘要 + job 收尾（FIX-6B：摘要也是一整次 LLM 调用，等待期间发心跳）----
                try:
                    summary_box: list = []
                    async for _frame in _hb(
                        _chat_text(
                            summary_llm, _SYSTEM, f"把以下章节正文压缩成 150 字剧情摘要（只输出摘要）：\n{text[:4000]}", max_tokens=400
                        ),
                        summary_box,
                    ):
                        yield _frame
                    job.summary = summary_box[0].strip()[:500]
                except Exception:  # noqa: BLE001
                    pass
                from datetime import datetime, timezone

                job.status = "done"
                job.actual_words = chapter.word_count
                job.finished_at = datetime.now(timezone.utc)
                await db.commit()
                done_n += 1
                fail_streak = 0  # 有成功章就清连败计数：熔断只认「连续」失败

                # ---- 质量门禁：最终成稿 AI 味 <60 记一记，连续 2 章自动暂停 ----
                final_score = detect(strip_html(chapter.content))["score"]

                # 成本账本：流式生成拿不到 usage，按字数粗估（生成 + 摘要 + 可能的改写）
                est_prompt = _estimate_tokens(context) + _estimate_tokens(text[:4000])
                est_completion = _estimate_tokens(text) + 120
                if report["score"] < 70:
                    est_prompt += _estimate_tokens(text[:8000])
                    est_completion += _estimate_tokens(text)
                _record_usage(p, est_prompt, est_completion)
                # 复评顺手 5：补足轮精确用量单独入账（topup_usage 由上方补足调用回填）
                if topup_usage:
                    _record_usage(p, int(topup_usage.get("prompt", 0)), int(topup_usage.get("completion", 0)))
                await db.commit()

                if final_score < 60:
                    low_quality_streak += 1
                    yield _sse({"event": "quality_warn", "job_id": job.id, "title": title, "score": final_score, "streak": low_quality_streak})
                else:
                    low_quality_streak = 0

                yield _sse({
                    "event": "chapter_done",
                    "job_id": job.id,
                    "title": title + (f"（过长自动拆 {split_into} 章）" if split_into > 1 else ""),
                    "words": chapter.word_count,
                    "state_updated": state_updated,
                    "split_into": split_into,
                    "done": done_n,
                    "total": total,
                })

                if low_quality_streak >= 2:
                    yield _sse({
                        "event": "paused",
                        "reason": f"连续 {low_quality_streak} 章 AI 味低于 60 分，已自动暂停——建议调整提示词或更换正文模型后重跑",
                        "done": done_n,
                        "total": total,
                    })
                    return

        yield _sse({"event": "done", "completed": done_n, "total": total})

    # 抗缓冲头由 app/sse 统一带上：nginx 类边缘默认 proxy_buffering on，
    # 没有这两个头，批量连跑明明在吐事件，客户端却看到 0 字节。
    return sse_streaming(generate())


@router.get("/projects/{project_id}/retention")
async def retention_dashboard(
    project_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """追读力仪表盘（retention 模块思想的落地）：汇总各章 hooks/cool_points。"""
    p = await _get_project(project_id, user, db)
    jobs = (
        (await db.execute(select(AiChapterJob).where(AiChapterJob.project_id == p.id)))
        .scalars()
        .all()
    )
    hooks: list[dict] = []
    cool_points: list[dict] = []
    chapters_done = 0
    for j in jobs:
        if not j.retention_json:
            continue
        if j.status in ("done", "needs_fix"):
            chapters_done += 1
        try:
            r = json.loads(j.retention_json)
        except (ValueError, TypeError):
            continue
        for h in r.get("hooks", []):
            if isinstance(h, dict) and h.get("desc"):
                hooks.append({"job_id": j.id, **h})
        for c in r.get("cool_points", []):
            if isinstance(c, dict) and c.get("desc"):
                cool_points.append({"job_id": j.id, **c})

    chapters_total = len([j for j in jobs if j.status in ("done", "needs_fix")])
    # 追读力分（webnovel-retention 公式简化版）
    hook_score = min(100, len(hooks) * 12)
    cool_score = min(100, len(cool_points) * 18)
    retention_score = round(hook_score * 0.5 + cool_score * 0.5) if chapters_total else 0
    return {
        "chapters_done": chapters_total,
        "hooks": hooks,
        "cool_points": cool_points,
        "hook_score": hook_score,
        "cool_score": cool_score,
        "retention_score": retention_score,
    }


# ================= M6：修订闭环 + 局部重写 =================

@router.post("/projects/{project_id}/jobs/{job_id}/revise")
async def revise_chapter(project_id: int, job_id: int, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """一键按审校意见修订（婉儿包 revise loop 的北斗化）：全文修订保剧情保字数。

    前置：job 已有 review_issues（先跑 review-full）。
    后置：正文落库 + FTS 同步 + 复检 AI 味（review_score 更新）+ 清问题置 done。
    """
    p = await _get_project(project_id, user, db)
    job = await db.get(AiChapterJob, job_id)
    if job is None or job.project_id != p.id or job.chapter_id is None:
        raise HTTPException(404, "章节任务不存在")
    chapter = await ensure_chapter_in_project(p, job.chapter_id, db)  # u0a：共享归属入口
    issues = json.loads(job.review_issues) if job.review_issues else []
    if not issues:
        raise HTTPException(400, "没有待修订的问题（请先运行审校）")

    text = strip_html(chapter.content)
    issue_lines = "\n".join(
        f"- [{i.get('severity', 'medium')}] {i.get('type', '')}：{i.get('issue', '')}（建议：{i.get('suggestion', '')}）"
        for i in issues[:20]
    )
    config = await _pick_config(user, db, p.chapter_llm)
    prompt = (
        f"以下是小说《{p.seed_prompt[:30]}》的一章正文，审校发现以下问题：\n{issue_lines}\n\n"
        "请修订全文。要求：\n"
        "1. 只修复上述问题，不改变剧情走向、人物设定和关键场景\n"
        "2. 保持原篇幅（±15%）\n"
        "3. 遵守以下反 AI 味写作规则：\n" + ANTI_LLM_RULES + "\n"
        "4. 只输出修订后的正文全文，不要任何解释\n\n"
        f"原文：\n{text[:12000]}"
    )
    usage: dict = {}
    raw = await _chat_text(config, _SYSTEM, prompt, max_tokens=16000, usage_sink=usage)
    _record_usage(p, usage.get("prompt", 0), usage.get("completion", 0))
    revised = raw.strip()
    if len(revised) < len(text) * 0.3:
        raise HTTPException(400, "AI 修订结果过短（疑似截断），未保存，请重试")

    # 覆盖正文前自动快照（失败不阻塞），改砸了可从快照面板回滚
    from ..snapshot_service import try_snapshot_before_ai

    await try_snapshot_before_ai(db, chapter, "AI修订前自动备份")
    chapter.content = _text_to_html(revised)
    chapter.word_count = count_words(chapter.content)
    # 复检 AI 味
    report = detect(revised)
    job.review_score = report["score"]
    job.review_issues = None  # 已按意见修订，清空待办
    job.status = "done"
    job.actual_words = chapter.word_count
    await db.commit()
    try:
        from ..search_fts import sync_chapter

        await sync_chapter(db, chapter.id)
        await db.commit()
    except Exception:  # noqa: BLE001
        pass
    return {
        "word_count": chapter.word_count,
        "deai_score": report["score"],
        "fixed_issues": len(issues),
    }


@router.post("/projects/{project_id}/jobs/{job_id}/deflavor")
async def deflavor_chapter(project_id: int, job_id: int, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """手动去 AI 味：三遍法改写（去泛化→落回角色视角→冷读），保剧情保字数。

    与 revise 的区别：revise 按审校意见修问题，deflavor 专职去 AI 味（结构层+词句层）。
    返回前后分数对比。改写后复检分数不升反降则不保存（防越改越糟）。
    """
    p = await _get_project(project_id, user, db)
    job = await db.get(AiChapterJob, job_id)
    if job is None or job.project_id != p.id or job.chapter_id is None:
        raise HTTPException(404, "章节任务不存在")
    chapter = await ensure_chapter_in_project(p, job.chapter_id, db)  # u0a：共享归属入口

    text = strip_html(chapter.content)
    if len(text) < 100:
        raise HTTPException(400, "章节内容太短，无需去味")
    before = detect(text)

    config = await _pick_config(user, db, p.chapter_llm)
    from ..anti_llm import deflavor_rewrite_prompt

    usage2: dict = {}
    raw = await _chat_text(config, _SYSTEM, deflavor_rewrite_prompt(text, before), max_tokens=16000, usage_sink=usage2)
    _record_usage(p, usage2.get("prompt", 0), usage2.get("completion", 0))
    rewritten = raw.strip()
    if len(rewritten) < len(text) * 0.3:
        raise HTTPException(400, "去味结果过短（疑似截断），未保存，请重试")

    after = detect(rewritten)
    if after["score"] <= before["score"]:
        return {
            "saved": False,
            "before_score": before["score"],
            "after_score": after["score"],
            "message": "改写后分数未提升，已放弃保存（原文保留）",
        }

    # 覆盖正文前自动快照（失败不阻塞）
    from ..snapshot_service import try_snapshot_before_ai

    await try_snapshot_before_ai(db, chapter, "AI去味前自动备份")
    chapter.content = _text_to_html(rewritten)
    chapter.word_count = count_words(chapter.content)
    job.review_score = after["score"]
    job.actual_words = chapter.word_count
    if job.status == "needs_fix" and after["score"] >= 70:
        job.status = "done"
        job.review_issues = None
    await db.commit()
    try:
        from ..search_fts import sync_chapter

        await sync_chapter(db, chapter.id)
        await db.commit()
    except Exception:  # noqa: BLE001
        pass
    return {
        "saved": True,
        "word_count": chapter.word_count,
        "before_score": before["score"],
        "after_score": after["score"],
        "before_issues": [i["type"] for i in before["issues"]],
        "after_issues": [i["type"] for i in after["issues"]],
    }


class RewritePartialIn(BaseModel):
    excerpt: str = Field(min_length=10, max_length=3000)  # 要重写的原文摘段
    instruction: str = Field(default="", max_length=500)


@router.post("/projects/{project_id}/jobs/{job_id}/rewrite-partial")
async def rewrite_partial(
    project_id: int,
    job_id: int,
    data: RewritePartialIn,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """局部重写：只改指定的摘段，其余原样保留。"""
    p = await _get_project(project_id, user, db)
    job = await db.get(AiChapterJob, job_id)
    if job is None or job.project_id != p.id or job.chapter_id is None:
        raise HTTPException(404, "章节任务不存在")
    chapter = await ensure_chapter_in_project(p, job.chapter_id, db)  # u0a：共享归属入口

    text = strip_html(chapter.content)
    excerpt = data.excerpt.strip()
    pos = text.find(excerpt)
    if pos < 0:
        raise HTTPException(400, "在正文中找不到该摘段（请从正文原样复制，含标点）")

    context_before = text[max(0, pos - 200) : pos]
    context_after = text[pos + len(excerpt) : pos + len(excerpt) + 200]
    config = await _pick_config(user, db, p.chapter_llm)
    prompt = (
        "以下是小说某章的一个段落，请按要求重写它。\n"
        f"前文（供衔接，不要输出）：…{context_before}\n"
        f"【待重写段落】\n{excerpt}\n"
        f"后文（供衔接，不要输出）：{context_after}…\n\n"
        f"重写要求：{data.instruction or '提升表达质量，去除 AI 腔，增强画面感'}\n"
        "只输出重写后的段落文本（长度可与原文不同，但须与前后文自然衔接）。"
    )
    raw = await _chat_text(config, _SYSTEM, prompt, max_tokens=3000)
    new_excerpt = raw.strip()
    if not new_excerpt:
        raise HTTPException(400, "AI 返回为空，请重试")

    new_text = text[:pos] + new_excerpt + text[pos + len(excerpt) :]
    # 覆盖正文前自动快照（失败不阻塞）
    from ..snapshot_service import try_snapshot_before_ai

    await try_snapshot_before_ai(db, chapter, "AI重写前自动备份")
    chapter.content = _text_to_html(new_text)
    chapter.word_count = count_words(chapter.content)
    job.actual_words = chapter.word_count
    await db.commit()
    try:
        from ..search_fts import sync_chapter

        await sync_chapter(db, chapter.id)
        await db.commit()
    except Exception:  # noqa: BLE001
        pass
    return {
        "word_count": chapter.word_count,
        "new_excerpt": new_excerpt,
        "deai_score": detect(new_excerpt)["score"],
    }


# ================= 伏笔到期提醒 + 文本规范检测 =================

@router.get("/projects/{project_id}/hook-alerts")
async def hook_alerts(project_id: int, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """超期伏笔列表（前端进度卡展示：黄灯 ≥8 章，红灯 ≥15 章）。"""
    from .ai_factory import _count_done_jobs

    p = await _get_project(project_id, user, db)
    done_no = await _count_done_jobs(db, p.id)
    alerts = _hook_alerts(p.plot_arcs, done_no)
    return {
        "done_chapters": done_no,
        "alerts": alerts,
        "aging_count": sum(1 for a in alerts if a["level"] == "aging"),
        "overdue_count": sum(1 for a in alerts if a["level"] == "overdue"),
    }


# ---------- 后台批量连跑（窗口可关，轮询查进度） ----------


class BgStartIn(BaseModel):
    count: int = Field(default=5, ge=1, le=10)
    job_ids: list[int] | None = None  # 指定后只跑这些章（单章后台生成用），忽略 count


@router.post("/projects/{project_id}/batch-bg/start")
async def batch_bg_start(
    project_id: int, data: BgStartIn, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    """启动后台批量连跑：服务端异步执行，窗口可关；轮询 status 拿进度。"""
    p = await _get_project(project_id, user, db)
    if p.status != "writing":
        raise HTTPException(400, "项目未进入写作阶段")
    from ..nightly import start_batch_background

    result = await start_batch_background(p.id, user.id, data.count, data.job_ids)
    if not result["ok"]:
        raise HTTPException(409, result["error"])
    # 批次病根修复④：排队数如实回传（前端 toast 不再复读用户填的数字）
    return {"ok": True, "queued": result.get("queued", 0)}


@router.get("/projects/{project_id}/batch-bg/status")
async def batch_bg_status(project_id: int, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """查询后台连跑进度：{running, done, total, current, results, error, started_at}。"""
    p = await _get_project(project_id, user, db)
    from ..nightly import get_batch_background

    entry = get_batch_background(p.id)
    if entry is None:
        return {"running": False, "done": 0, "total": 0, "results": [], "error": "", "current": ""}
    return entry


@router.post("/projects/{project_id}/batch-bg/stop")
async def batch_bg_stop(project_id: int, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """请求停止后台连跑（当前章写完后停，不强杀——防半截正文）。"""
    p = await _get_project(project_id, user, db)
    from ..nightly import stop_batch_background

    return {"ok": stop_batch_background(p.id)}


class LintIn(BaseModel):
    text: str = Field(min_length=1, max_length=30000)


@router.post("/projects/{project_id}/lint")
async def lint_text(
    project_id: int, data: LintIn, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    """文本规范检测（本地零成本）：重复词/敏感词/标点问题。

    供编辑器与定稿前自检使用，与 anti_llm 互补（那个查 AI 味，这个查文字规范）。
    """
    p = await _get_project(project_id, user, db)
    from ..textlint import lint

    return lint(data.text, platform=p.platform, custom_words=[w.strip() for w in p.custom_words.split(",") if w.strip()])
