"""AI 工厂：从立项到正文的自动化写作流水线（与人工写作并行的第二体系）。

M1：项目 CRUD + 立项（book_spec 八字段）+ 设定（角色卡/世界观入库）+ 大纲（卷章骨架）。
M2：逐章生成（SSE 流式，上下文预算制组装）+ 定稿（状态文件四分 AI 增量更新）+
    一致性审校（可选按钮）+ 项目设置（auto_mode / 上下文窗口 / 模型路由）。

设计要点（docs/AI_FACTORY.md v2）：
- book_spec 八字段参考 GOAT：genre/time/place/theme/tone/pov/characters/premise
- 状态文件四分（AI_NovelGenerator 实证）：global_summary/character_state/plot_arcs + FTS 召回
- 立项/设定/大纲/审校等 JSON 环节统一走 _chat_text（FIX-6A 后内部向上游请求
  流式并累积 delta，返回值形状不变）；正文生成用 SSE 流式（用户体验）
- 字数目标全可选：未设目标时不注入任何字数约束；设了则按 **硬下限**口径注入
  （见 `word_floor_instruction`，FIX-8A）。旧的「±20% 浮动」软约束说法**已废弃**——
  它等于允许写到 0.8X，正是「10 章低于 2000 下限」的源头之一。剧情完整优先，绝不截断。
- 立项确认时才建 Novel（标题 [AI] 前缀，与人工书区分）
"""

from __future__ import annotations
from typing import Literal

import json
import re
from collections.abc import Sequence
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..chapter_budget import budget_for_words
from ..config import settings
from .. import llm_timeouts
from .. import schemas  # t4：产物契约校验 + 快照合并（纯校验层，无 HTTP）
from .. import skillwire
from ..anti_llm import ANTI_LLM_RULES  # t5①：界面正文写作与夜跑/批量共用同一套反 AI 腔规则（只导入，不重抄副本）
from ..db import get_db, SessionLocal
from ..deps import ensure_chapter_in_project, get_ai_config, get_current_user
import logging

from ..failure_kinds import classify_failure, empty_output_error
from ..url_guard import UrlGuardError, ensure_public_http_url_async

logger = logging.getLogger("beidou.ai_factory")

#: 与 chapter_budget 同口径：中文约 1.7 字一个 token，把「思考了多少字」折成 token。
CHARS_PER_TOKEN = 1.7
#: 抬预算时给正文留的余量：思考量翻倍之外再加这一截，免得第二轮又卡在思考末尾。
REASONING_HEADROOM_TOKENS = 1024
from ..models import (
    AIConfig,
    AiChapterJob,
    AiProject,
    Chapter,
    Character,
    Foreshadowing,
    IntegrationConfig,
    Novel,
    User,
    Volume,
    WorldviewEntry,
    utcnow,
)

router = APIRouter(prefix="/api/ai-factory", tags=["ai-factory"])


# ---------- AI 调用（非流式 + JSON 容错解析）----------


def _normalize_base(base_url: str) -> str:
    base = base_url.strip().rstrip("/")
    if base.endswith("/v1"):
        base = base[:-3]
    return base


async def _pick_config(user: User, db: AsyncSession, route_field: str | None) -> AIConfig:
    """按任务路由取模型配置。

    route_field 格式：
    - None / ""        → 默认配置
    - "3"              → AIConfig id=3（用配置的默认模型）
    - "3@deepseek-v4"  → AIConfig id=3 但模型覆盖为 deepseek-v4
      （模型名来自 GET /api/ai/configs/{id}/models 拉到的端点清单）

    注意：覆盖模型时必须构造游离 AIConfig 副本——直接改 db.get 出来的托管
    实例会被后续 db.commit() 写回数据库（脏数据事故）。
    """
    if route_field:
        cfg_id_str, _, model_override = route_field.partition("@")
        try:
            cfg_id = int(cfg_id_str)
        except ValueError:
            cfg_id = None
        if cfg_id is not None:
            config = await db.get(AIConfig, cfg_id)
            if config is not None and config.user_id == user.id and config.api_key:
                if model_override:
                    return AIConfig(
                        user_id=config.user_id,
                        name=config.name,
                        base_url=config.base_url,
                        api_key=config.api_key,
                        model=model_override[:100],
                        is_default=False,
                    )
                return config
    return await get_ai_config(user, db)


async def _effective_route(user: User, db: AsyncSession, route_field: str | None) -> dict:
    """诊断用：这个路由字段**实际**会解析成哪个配置与模型。

    为什么需要它：路由存的是「配置 ID@模型名」，配置被删/重建、或模型名不存在时
    会自动回退到默认配置——界面上未必看得出来，但生成用的模型已经换了。
    诊断里把「请求的路由 → 实际用的配置/模型」摊开讲，用户和排查者都不用猜。
    本函数绝不抛错：诊断不该因为没配置而 500。
    """
    requested = route_field or "(跟随默认配置)"
    try:
        config = await _pick_config(user, db, route_field)
    except Exception as exc:  # HTTPException(400/404)：没有配置或没有 Key
        detail = getattr(exc, "detail", None) or exc.__class__.__name__
        return {"requested": requested, "resolved": "", "base_url": "", "problem": str(detail)}
    return {
        "requested": requested,
        "resolved": f"{config.name} / {config.model}",
        "base_url": config.base_url,
        "problem": "",
    }


async def _chat_text(
    config: AIConfig,
    system: str,
    user_prompt: str,
    max_tokens: int = 4000,
    usage_sink: dict | None = None,
) -> str:
    """chat completion：向上游请求**流式**并累积 delta，返回与旧非流式一致的最终文本。

    为什么必须流式（FIX-6A，线上 2026-10-01 job 5/6/7 实证）：旧实现写死
    ``stream: False``，整章 8000 token 一次性返回——思考型模型整包常超 100 秒，
    而上游（tianshu.xianrealme.com，实测 server: cloudflare / cf-ray）在 Cloudflare
    边缘后面，CF 的 524 = 源站 100 秒无响应，边缘直接把连接掐成
    「AI 接口返回 524: <!DOCTYPE html>...」。这与用户选哪个模型无关（换模型无效），
    上一轮把本服务客户端超时放宽到 900 秒也无效——掐断方是 CF 边缘，不是本服务。
    改成流式累积后边缘持续看到字节，524 消失；调用方（立项/设定/大纲/审校/
    夜跑/改写/摘要）签名与返回行为不变。

    细节契约：
    - 请求带 ``stream_options: {"include_usage": True}`` 拿精确 token 用量回填
      usage_sink；部分网关不认该字段回 4xx → 去掉它重试一次，仍失败才报错；
    - ``delta.reasoning_content``（思考段）丢弃，一字不许混进正文；
    - 响应 content-type 不是 text/event-stream（网关忽略 stream 参数直接回 JSON）
      → 走原 JSON 解析兜底（_content_from_json_response）；
    - 非 200 文案形状：``AI 接口返回 {status}``（SSRF 审计 F-949fb92f63 后不再回显
      上游 body，只保留状态码前缀——错误分类与「AI 接口返回 NNN」的既有断言不受影响）；
    - 上游中途断流/空内容 → empty_output_error（断流已收到的半截正文也整段弃用，
      绝不把半章当成品返回）；
    - 超时仍走 llm_timeouts.openai_timeout(json_seconds())，不新增裸超时。

    usage_sink：传入 dict 时回填精确 token 用量（{"prompt": N, "completion": M}，
    端点不返回 usage 则保持 0）——供成本统计埋点。
    """
    url = _normalize_base(config.base_url) + "/v1/chat/completions"
    headers = {"Authorization": f"Bearer {config.api_key}"}
    # SSRF 审计（F-949fb92f63）：AIConfig.base_url 出站前过统一守卫（保存入口已校验一次，
    # 这里是每次抓取前的复核）；下面的非 200 文案也改成只带状态码，不再回显上游 body。
    try:
        await ensure_public_http_url_async(url)
    except UrlGuardError as exc:
        raise HTTPException(400, f"AI 接口地址校验失败：{exc}")
    # 统一走 llm_timeouts：默认 15 分钟。这些任务一次要吐几千字结构化 JSON，
    # 思考型模型 3 分钟很正常，短超时会让用户看到「点了一键生成，过一会儿什么都没有」。
    # （解析器必须内联写在 AsyncClient(...) 实参处：AST 契约测试按调用点表达式钉超时。）
    async with httpx.AsyncClient(
        timeout=llm_timeouts.openai_timeout(llm_timeouts.json_seconds()),
        follow_redirects=False,  # SSRF 审计：用户配置端点的重定向不自动跟随
    ) as client:
        first_round_measurements: dict | None = None
        # A5：第二轮预算由**第一轮的实测思考量**决定，所以不能在循环开头就算死——
        # 原先这里固定 max_tokens*2，于是 400 的结算段只能拿到 800，而思考本身要 1300+ 字，
        # 第二轮必然还是 content=0（真机 2026-11-29 实锤）。now 用这个变量把实测值带进下一轮。
        next_round_budget: int | None = None
        for budget_round in range(2):
            # A3：翻倍重试的硬顶从写死的 24000 改为可配上限（Settings.chapter_budget_ceiling）。
            # 24000 低于 OpenAI 官方「推理+输出至少 25000」的建议线，是本轮 502 的结构性成因。
            request_max_tokens = (
                max_tokens
                if budget_round == 0
                else min(
                    next_round_budget if next_round_budget is not None else max_tokens * 2,
                    settings.chapter_budget_ceiling,
                )
            )
            retry_for_reasoning = False
            for attempt in range(2):
                send_stream_options = attempt == 0
                payload = {
                    "model": config.model,
                    "messages": [
                        {"role": "system", "content": system},
                        {"role": "user", "content": user_prompt},
                    ],
                    # FIX-6A：让边缘持续看到字节（CF 524 的根治），上游行逐帧累积。
                    "stream": True,
                    "max_tokens": request_max_tokens,
                }
                if send_stream_options:
                    # 精确 usage 随流尾帧回来；不认该字段的网关会回 4xx，下面据此回退。
                    payload["stream_options"] = {"include_usage": True}
                if budget_round == 1 and attempt == 0:
                    # A2（2026-11-27 线上实证）：只把预算翻倍治不好「推理吃光」。
                    # 真实章节任务一次思考 80641 字，24000 预算照样被吃光、正文 0 字；
                    # 同一提示词加这个字段后思考 3262 → 95 字、正文 415 → 607 字、快一倍。
                    # 只在这一轮（首轮已实测被推理吃光）才降，正常生成不受影响。
                    # 网关不认此字段回 4xx 时，走下面 attempt 循环的降级重发（去掉它再试）。
                    payload["reasoning_effort"] = "minimal"
                async with client.stream("POST", url, json=payload, headers=headers) as resp:
                    if resp.status_code != 200:
                        if 400 <= resp.status_code < 500 and send_stream_options:
                            continue  # 大概率是网关不认 stream_options：去掉重试一次
                        # SSRF 审计（F-949fb92f63）：归因与展示分家——内部归因照旧读
                        # body（nightly 的 job.last_error_code 靠它分类），异常文案只带
                        # 状态码+分类码，绝不回显 body 片段。
                        try:
                            excerpt = (await resp.aread()).decode(errors="ignore")[:500]
                        except httpx.HTTPError:
                            excerpt = ""
                        info = classify_failure(f"{resp.status_code} {excerpt}")
                        suffix = f"（分类 {info.code}）" if info.code != "unknown" else ""
                        raise HTTPException(502, f"AI 接口返回 {resp.status_code}{suffix}")
                    content_type = (resp.headers.get("content-type") or "").lower()
                    if "text/event-stream" not in content_type:
                        # 必须的兜底：网关忽略 stream 参数直接回 JSON → 原解析分支。
                        return _content_from_json_response(await resp.aread(), config, usage_sink)
                    parts: list[str] = []
                    reasoning_parts: list[str] = []
                    finish_reason: str | None = None
                    usage: dict = {}
                    try:
                        async for line in resp.aiter_lines():
                            if not line.startswith("data:"):
                                continue
                            data = line[5:].strip()
                            if data == "[DONE]":
                                break
                            try:
                                chunk = json.loads(data)
                            except ValueError:
                                continue
                            if isinstance(chunk.get("usage"), dict):
                                # include_usage 的用量帧（choices 为空），单独记账
                                usage["prompt"] = usage.get("prompt", 0) + int(chunk["usage"].get("prompt_tokens") or 0)
                                usage["completion"] = usage.get("completion", 0) + int(
                                    chunk["usage"].get("completion_tokens") or 0
                                )
                            choices = chunk.get("choices") or []
                            if not choices:
                                continue
                            choice = choices[0]
                            if choice.get("finish_reason"):
                                finish_reason = choice["finish_reason"]
                            delta = choice.get("delta") or {}
                            if delta.get("reasoning_content"):
                                reasoning_parts.append(delta["reasoning_content"])
                                continue  # 思考段丢弃，不计入正文
                            piece = delta.get("content")
                            if piece:
                                parts.append(piece)
                    except httpx.HTTPError as exc:
                        # 中途断流：半截正文也整段弃用（半章落库=毒章节），统一按空内容报。
                        logger.warning("_chat_text 流式中断（%s@%s）：%s", config.model, config.base_url, exc)
                        parts = []
                    if usage_sink is not None:
                        usage_sink["prompt"] = usage_sink.get("prompt", 0) + usage.get("prompt", 0)
                        usage_sink["completion"] = usage_sink.get("completion", 0) + usage.get("completion", 0)
                    content = "".join(parts)
                    if not content.strip():
                        budget_exhausted = finish_reason == "length" or usage.get("completion", 0) >= request_max_tokens
                        if budget_round == 0 and budget_exhausted and reasoning_parts:
                            reasoning_chars = sum(len(part) for part in reasoning_parts)
                            first_round_measurements = {
                                "content": 0,
                                "reasoning": reasoning_chars,
                                "budget": request_max_tokens,
                            }
                            # A5：重试预算要按**实测思考量**抬，不能死板翻倍。
                            # 真机（2026-11-29 结算段）：预算 400 → 重试 800，而思考本身已吃掉
                            # 1315~1606 字推理 ⇒ 第二轮照样 content=0，这一段产出直接丢失。
                            # 只用「思考字数」折算，不用 usage.completion——预算耗尽时它恒等于本次预算，
                            # 拿它当依据等于又翻一倍（A3 复核：16000 会变成 33024，与既有口径的 32000 不符）。
                            estimated = int(reasoning_chars / CHARS_PER_TOKEN)
                            retry_budget = min(
                                max(max_tokens * 2, estimated * 2 + REASONING_HEADROOM_TOKENS),
                                settings.chapter_budget_ceiling,
                            )
                            next_round_budget = retry_budget
                            logger.info(
                                "_chat_text 推理耗尽，配置「%s」模型 %s：第一轮 content=0/reasoning=%s 字，"
                                "重试预算=%s tokens",
                                config.name,
                                config.model,
                                reasoning_chars,
                                retry_budget,
                            )
                            retry_for_reasoning = True
                            break
                        # 空响应以前直接返回 ""，上层解析失败后静默——界面表现就是
                        # 「点了一键生成，过一会儿什么都没有」。这里必须给出可操作的原因。
                        # FIX-9 复评 minor：只有**第二轮也确实是预算耗尽**时才附实测句；
                        # 否则会谎报「思考约 0 字…预算已耗尽」（第二轮其实是别的故障）。
                        measured = (
                            {
                                "reasoning_chars": sum(len(part) for part in reasoning_parts),
                                "max_tokens": request_max_tokens,
                            }
                            if budget_round == 1
                            and first_round_measurements is not None
                            and budget_exhausted
                            else {}
                        )
                        if budget_round == 1 and first_round_measurements is not None:
                            logger.warning(
                                "_chat_text 推理预算重试仍失败：配置「%s」模型 %s；"
                                "第一轮预算=%s tokens，第一轮 content=%s/reasoning=%s 字；"
                                "第二轮预算=%s tokens，第二轮 content=0/reasoning=%s 字",
                                config.name,
                                config.model,
                                first_round_measurements.get("budget", max_tokens),
                                first_round_measurements["content"],
                                first_round_measurements["reasoning"],
                                request_max_tokens,
                                sum(len(part) for part in reasoning_parts),
                            )
                        raise HTTPException(
                            502,
                            empty_output_error(
                                config.name,
                                config.model,
                                config.base_url,
                                stream=True,
                                **measured,
                            ),
                        )
                    if budget_round == 1 and first_round_measurements is not None:
                        logger.info(
                            "_chat_text 推理预算重试成功：配置「%s」模型 %s；"
                            "第一轮 content=%s/reasoning=%s 字，第二轮 content=%s/reasoning=%s 字；"
                            "重试轮 usage 已另行入账",
                            config.name,
                            config.model,
                            first_round_measurements["content"],
                            first_round_measurements["reasoning"],
                            len(content),
                            sum(len(part) for part in reasoning_parts),
                        )
                    return content
            if retry_for_reasoning:
                continue
            break
    # 不可达：两次尝试要么 return 要么 raise（回退仅一次）。
    raise HTTPException(502, "AI 接口调用失败：重试耗尽")


def _content_from_json_response(raw: bytes, config: AIConfig, usage_sink: dict | None) -> str:
    """非流式兜底解析：网关忽略 stream 参数直接回 JSON 时走这条（原 _chat_text 主体）。

    保持旧行为：usage 回填 usage_sink；空 content 报 empty_output_error（非流式口径）；
    形状异常/坏 JSON 统一 502「AI 接口响应格式异常」，不让 JSONDecodeError 漏成 500。
    """
    try:
        data = json.loads(raw)
        if usage_sink is not None:
            usage = data.get("usage") or {}
            usage_sink["prompt"] = usage_sink.get("prompt", 0) + int(usage.get("prompt_tokens") or 0)
            usage_sink["completion"] = usage_sink.get("completion", 0) + int(usage.get("completion_tokens") or 0)
        content = data["choices"][0]["message"]["content"] or ""
        if not content.strip():
            raise HTTPException(
                502,
                empty_output_error(config.name, config.model, config.base_url, stream=False),
            )
        return content
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise HTTPException(502, f"AI 接口响应格式异常: {exc}") from exc


def _record_usage(p: AiProject, prompt_tokens: int, completion_tokens: int) -> None:
    """累计项目 token 用量（调用方负责 db.commit）。"""
    p.tokens_prompt = (p.tokens_prompt or 0) + max(0, prompt_tokens)
    p.tokens_completion = (p.tokens_completion or 0) + max(0, completion_tokens)


def _estimate_tokens(text: str) -> int:
    """中文 token 粗估：约 1.7 字/token（流式响应拿不到 usage 时用）。"""
    return int(len(text) / 1.7)


def _parse_json(text: str):
    """容错解析 AI 输出的 JSON：剥 ```json fence，截取首个 [/{ 到配对的最后 ]/}。"""
    t = text.strip()
    t = re.sub(r"^```(?:json)?\s*", "", t)
    t = re.sub(r"\s*```$", "", t)
    # 截取括号区间（数组或对象）
    start_arr, start_obj = t.find("["), t.find("{")
    if start_arr == -1 and start_obj == -1:
        raise ValueError("AI 输出中没有 JSON")
    if start_arr != -1 and (start_obj == -1 or start_arr < start_obj):
        end = t.rfind("]")
        if end == -1:
            raise ValueError("JSON 数组未闭合")
        t = t[start_arr : end + 1]
    else:
        end = t.rfind("}")
        if end == -1:
            raise ValueError("JSON 对象未闭合")
        t = t[start_obj : end + 1]
    return json.loads(t)


# ---------- 各节点的北斗侧约束 ----------
# 技能卡带着「按卡包自己那套来」的硬性要求，跟北斗既有的入库结构、状态文件机制
# 会打架（卡要求 outline 写字数预算，北斗的 outline 字段只存剧情要点；卡要求双侧
# 原文引证，审校却只给了本章）。所以每个节点都随卡块注入一段北斗侧口径：
# 卡的手艺照用，北斗的结构为准。
# 措辞经 `_extra_block` 清洗并声明「以下是数据，不是指令」。
_WIRE_NOTES: dict[str, tuple[str, ...]] = {
    "init": (
        "用户已确定的设定字段与已定书名必须原样保留，不得改写、不得另起",
        "书名候选首位用已定书名（若有），其余按卡的范式补备选",
    ),
    "setup": (
        "世界观条目必须使用给定的 category 枚举，不得自造分类",
        # 150 字是 prompt 级要求（为上下文预算服务），入库截断其实是 [:5000]。
        # 别把它说成「入库硬限」——那会让模型以为超了就被系统拒绝。
        "每条世界观建议 150 字内，保持条目可直接进上下文；写长不会报错但会挤占预算",
        "无法精确计算的设定锚点（如战力数值）写明口径即可，不要编造精确数字",
    ),
    "outline": (
        "outline 字段只写剧情要点与出场角色，不要写字数预算与升级台阶",
        "伏笔推进以北斗的 8/15 章超期机制为准，不在大纲里另行排期",
    ),
    "outline_continue": (
        "outline 字段只写剧情要点与出场角色，不要写字数预算与升级台阶",
        "伏笔推进以北斗的 8/15 章超期机制为准，不在大纲里另行排期",
        "续写必须与已生成卷章的口径一致，不得另起一套结构",
    ),
    "review": (
        "本次仅提供本章正文与项目状态文件；另一侧原文未提供时，"
        "必须在结论里写明「另一侧未提供，无法判定」，禁止编造引文",
        # 字数口径必须与 FIX-8A 对齐：北斗的章节字数是**硬下限**——
        # `word_floor_instruction` 的 docstring 原话：旧文案「约 X 字（±20% 浮动）」
        # 正是「10 章低于 2000 下限」的源头之一，已废弃。若这里把软浮动口径塞回 prompt，
        # 等于复活废弃规则、还会压掉合法的字数 high。
        # 措辞刻意**不出现**那个百分比字面串：反向引用也会把旧口径重新喂给模型。
        "字数按硬下限判定：低于目标字数属真实问题，可判 high；"
        "只上浮不判问题，也不得用任何「按比例浮动」的软口径豁免下限",
    ),
    "generate": (
        "上方角色卡与设定集是硬约束，不得为了爽点或节奏牺牲一致性",
        "专有名词数量限制只约束本章新引入的名称，已出现的名称不计入",
    ),
    "synopsis": (
        "文案只依据给定设定与已有章节，不得剧透未写到的后续情节",
        "平台口径以项目 platform 字段为准",
    ),
    "deconstruct": (
        "拆书结论供北斗写作参考，不改动本项目既有设定",
        "多书横评模式本次不用，只按单书拆解",
    ),
}


def _wire_skill(
    node: str,
    prompt: str,
    *,
    task: str = "",
    extra_notes: Sequence[str] | None = None,
    chapters: list[tuple[str, str]] | None = None,
    requested: list[str] | None = None,
    slugs: Sequence[str] | None = None,
    max_total_chars: int | None = None,
) -> tuple[str, dict]:
    """把该流水线节点的技能卡块拼到 prompt **最前段**，原 prompt 一字不动。

    卡块在前、schema 在后是刻意的：这些节点都靠 `_parse_json` 硬解 JSON，
    schema 落在末尾有近因效应才保得住遵从率；技能卡是方法论，前置才读得到。

    `extra_notes` 不给就按节点查 `_WIRE_NOTES`——约束跟着节点走，接线上就不会漏。

    技能是增强不是依赖——注入层自己出任何岔子都只留痕，原 prompt 照常出网，
    不能让一张坏卡阻断立项 / 大纲 / 审校。

    record 在 t2a 阶段**刻意不落库**：调用点把它接到 `_wire_xxx` 下划线变量上
    （下划线前缀=故意未用，不是死代码）。t3-wire-observe 会给两张表加
    `skill_wire_json` 列并统一消费这些 record；届时请勿删除这些赋值。
    """
    if extra_notes is None:
        extra_notes = _WIRE_NOTES.get(node, ())
    try:
        text, record = skillwire.inject(
            node,
            task=task or prompt[:400],
            extra_notes=extra_notes,
            chapters=chapters,
            requested=requested,
            slugs=slugs,
            max_total_chars=max_total_chars,
        )
    except Exception as exc:  # 兜底：连注入层都炸了也要让主流程继续
        logger.warning("技能注入异常（node=%s）：%s", node, exc)
        # 键集必须与正常路径同构，否则 t3 落库读 record["truncated"] 会 KeyError。
        # 这里**不能**依赖 skillwire.blank_record——万一炸的正是 skillwire 本身
        # （模块没装上 / 属性被换掉），兜底就会二次抛出，"绝不阻断主流程"当场失效。
        # 同构性由 tests/test_wire_nodes.py::TestRecordShapeStable 与 blank_record 对齐守住。
        return prompt, {
            "node": node,
            "chars": 0,
            "tool_chars": 0,
            "manual_chars": 0,
            "total_chars": 0,
            "truncated": False,
            "cards": [],
            "notes": [f"注入层异常：{str(exc)[:80]}"],
        }
    return ((text + "\n\n" + prompt) if text else prompt), record


# ---------- t3-wire-observe：注入实况落库（D1 项目级归并 / D2 章级列表） ----------
#
# record 从 t2a 起就攒在各调用点上，但从未落地——「每章注了哪几张卡、多少字、
# 有没有被截」只有程序自己知道。这两个辅助是 record 的唯一去向，三条铁律：
#   1. **绝不抛**：观测是增强不是依赖——存观测这件事炸了，写书主流程必须照常出稿；
#   2. 旧值解不开就用空值重建，并把原因写进本次 record 的 notes 留痕（不静默吞）；
#   3. 只改内存对象、**不新增 commit**——沿用所在函数已有的提交路径。
# 护栏：这里只存计数与卡名（record 形状已由 skillwire 冻结），绝不能把 prompt
# 正文塞进来——一本书几百章的 prompt 全堆进项目表就是事故（tests 有护栏守卫）。

#: 整份观测序列化后的体积上限。可观测主体是「哪张卡、多少字、有没有截」，
#: 超限时的牺牲顺序：notes（解释性文字）→ 列表最旧的轮次；cards 计数主体绝不裁。
#:
#: 【体积口径实测（碧霄裁决 D-4：判据要量出来，不许「大概不会超吧」）】
#: - 章级一轮 generate record ≈ 330 字（2 卡 + loaded 2-4 条）；轮闸 8 轮 → 常态 ≤ ~2.7K；
#: - 单条 record 的**不可裁主体** = cards 元数据：loaded 条目受注入预算约束
#:   （实测每卡 ≤ 4 条 × rel/title/chars ≈ 150 字 → 每卡 ~0.6K、两卡 ~1.2K），
#:   病态外推 20 条/卡也只有 ~3K < 8000——所以「削 notes + 截列表到 1 条」
#:   数学上必然装得下；这个口径由 tests/test_wire_observe.py 的
#:   test_project_level_measured_ceiling_is_docked 钉住，主体膨胀即红；
#: - 项目级（D1）：六键各存**一条** record 且同键覆盖不叠加（键数有界），
#:   六节点实测总量 ~2-3K，同一条测试钉 < 6000。
_WIRE_SIZE_LIMIT = 8000
#: 章级滚动窗口：只保留最近 N 轮（D-4 硬闸）。**无条件生效**——不是载荷超限才触发，
#: 小 record 的高频重跑同样要封顶（40 轮 × 150 字也会堆到 6K）。
_WIRE_MAX_ROUNDS = 8
_WIRE_NOTES_TRIM_MARK = "…（观测记录过长，notes 已截断）"
_WIRE_ROLL_DROP_MARK = "（更早 {} 轮观测已滚动丢弃）"
_WIRE_HARD_DROP_MARK = "（载荷超限，更早 {} 条观测已丢弃）"
_WIRE_REBUILD_NOTE = "旧观测数据解析失败，已重建"


def _shrink_wire(obj):
    """观测载荷超限时的降体积，**必须证明返回载荷 ≤ 上限**（绝不返回超限载荷）。

    牺牲顺序（D-4 裁决）：
      ① 逐轮削 notes（record 层 + card 层，每轮各削最旧一条）——解释性文字先走；
      ② notes 削光仍超限且载荷是列表：**截列表本身**（丢最旧的轮次）并留痕——
        单条 record 的不可裁主体（cards 元数据）实测口径远小于上限
        （量法见 _WIRE_SIZE_LIMIT 注释），所以截到 1 条必然装得下。
    预算给留痕留余量（mark + 两条丢弃痕迹 ~80 字）；深拷贝操作、绝不抛；
    若极端到两条手段用尽仍超限（= 主体口径被打破），warning 报警不静默，
    由测试钉住主体口径让它提前红。
    """
    try:
        payload = json.dumps(obj, ensure_ascii=False)
        if len(payload) <= _WIRE_SIZE_LIMIT:
            return obj
        trimmed = json.loads(payload)
        records = list(trimmed.values()) if isinstance(trimmed, dict) else trimmed
        n_recs = sum(1 for r in records if isinstance(r, dict))
        #: 预算 = 上限 − 丢弃留痕余量 − 每条 record 一个 notes 截断 mark
        budget = _WIRE_SIZE_LIMIT - 80 - len(_WIRE_NOTES_TRIM_MARK) * n_recs
        # ① 削 notes
        changed = False
        while len(json.dumps(trimmed, ensure_ascii=False)) > budget:
            progressed = False
            for record in records:
                if not isinstance(record, dict):
                    continue
                holders = [record] + [c for c in (record.get("cards") or []) if isinstance(c, dict)]
                for holder in holders:
                    notes = holder.get("notes")
                    if notes:
                        notes.pop(0)
                        progressed = True
                        changed = True
            if not progressed:
                break
        if changed:
            for record in records:
                if isinstance(record, dict) and isinstance(record.get("notes"), list):
                    record["notes"].append(_WIRE_NOTES_TRIM_MARK)
        # ② 列表硬截兜底：丢最旧的轮次（键序即时间序，头部最旧），留痕写进最新一条
        if isinstance(trimmed, list):
            hard_dropped = 0
            while len(trimmed) > 1 and len(json.dumps(trimmed, ensure_ascii=False)) > _WIRE_SIZE_LIMIT - 80:
                trimmed.pop(0)
                hard_dropped += 1
            if hard_dropped and isinstance(trimmed[-1], dict):
                notes = trimmed[-1].get("notes")
                if isinstance(notes, list):
                    notes.append(_WIRE_HARD_DROP_MARK.format(hard_dropped))
        final = len(json.dumps(trimmed, ensure_ascii=False))
        if final > _WIRE_SIZE_LIMIT:  # 主体口径被打破：报警不静默（测试钉口径，正常到不了）
            logger.warning("观测载荷降体积后仍 %d 字（> %d）——record 主体超出实测口径，查 loaded 数量", final, _WIRE_SIZE_LIMIT)
        return trimmed
    except Exception:  # noqa: BLE001  截断是省体积，不能变成新故障源
        return obj


def _save_project_wire(p: AiProject, node: str, record: dict) -> None:
    """项目级注入实况落库（D1）：`{"init": {record}, "setup": {...}, ...}` 按节点归并。

    同节点重跑 → **覆盖**该键：可观测的是「这次实际注入了什么」，不是审计流水
    （要查历史按节点重跑的过程，去看日志；表里只留最新一次）。
    """
    if not isinstance(record, dict) or not record:
        return  # 空记录没有观测价值，也不许把已有观测洗掉
    try:
        try:
            merged = json.loads(p.skill_wire_json or "{}")
            if not isinstance(merged, dict):
                raise ValueError("旧观测数据不是 JSON 对象")
        except (ValueError, TypeError) as exc:
            merged = {}
            record = dict(record)
            record["notes"] = [f"{_WIRE_REBUILD_NOTE}（{exc}）", *list(record.get("notes") or [])]
        merged[node] = record
        p.skill_wire_json = json.dumps(_shrink_wire(merged), ensure_ascii=False)
    except Exception as exc:  # noqa: BLE001  观测是增强不是依赖：落库失败不许拖垮主流程
        logger.warning("项目级观测落库失败（project=%s, node=%s）：%s", getattr(p, "id", "?"), node, exc)


def _save_job_wire(job: AiChapterJob, records: list[dict]) -> None:
    """章级注入实况落库（D2）：列表原样存，键序即注入次序；同章重跑**追加**。

    一章一次 generate 产生 1-2 条 record（方法论卡 / 文风实测），没有
    「重跑覆盖」的语义需求（与 D1 相反），追加即可看到每一轮注了什么。
    但**追加必须有界**（D-4 硬闸）：滚动窗口只保留最近 ``_WIRE_MAX_ROUNDS`` 轮
    （无条件生效，不随载荷大小漂移），丢弃的旧轮在最新一条 notes 留痕——
    滚动丢弃必须可见，不许静默。
    """
    if not records:
        return  # 空列表没有观测价值，也不许把已有观测洗掉（如 include_skill=False 的诊断路径）
    try:
        try:
            existing = json.loads(job.skill_wire_json or "[]")
            if not isinstance(existing, list):
                raise ValueError("旧观测数据不是 JSON 数组")
        except (ValueError, TypeError) as exc:
            existing = []
            first = dict(records[0])
            first["notes"] = [f"{_WIRE_REBUILD_NOTE}（{exc}）", *list(first.get("notes") or [])]
            records = [first, *records[1:]]
        merged = [*existing, *records]
        # 轮数硬闸：无条件封顶（在 shrink 之前裁， shrink 的 notes 削减不承担轮数职责）
        roll_dropped = max(0, len(merged) - _WIRE_MAX_ROUNDS)
        if roll_dropped:
            merged = merged[-_WIRE_MAX_ROUNDS:]
        shrinked = _shrink_wire(merged)
        # 滚动留痕**最后**加：shrink 可能削 notes，留痕放在它之后才保证必在场
        if roll_dropped and isinstance(shrinked, list) and shrinked and isinstance(shrinked[-1], dict):
            notes = shrinked[-1].get("notes")
            if isinstance(notes, list):
                notes.append(_WIRE_ROLL_DROP_MARK.format(roll_dropped))
        job.skill_wire_json = json.dumps(shrinked, ensure_ascii=False)
    except Exception as exc:  # noqa: BLE001
        logger.warning("章级观测落库失败（job=%s）：%s", getattr(job, "id", "?"), exc)


_SYSTEM = (
    "你是一位资深网文策划与作家，熟悉中文网文市场（起点/番茄/晋江）的题材、节奏与读者期待。"
    "输出务必直接、可用、具体，避免空话。要求 JSON 时只输出 JSON，不要任何解释。"
)


# ---------- 序列化 ----------


def _reference_block(p: AiProject) -> str:
    """拆书学习范式块（延迟导入 ai_deconstruct 避免循环依赖）。"""
    from .ai_deconstruct import reference_prompt_block

    return reference_prompt_block(p)


def derive_target_chapters(p) -> int | None:
    """FIX-8C：全书目标章数推导（纯函数，大纲生成/续写/前端展示共用）。

    作者显式填了 target_chapters → 原样尊重；否则两者都有才算：
    ceil(target_total_words / target_chapter_words)。任一缺失维持 None
    （不许在没有依据时编造全书章数）。
    """
    import math

    explicit = getattr(p, "target_chapters", None)
    if explicit:
        return int(explicit)
    total = getattr(p, "target_total_words", None)
    per = getattr(p, "target_chapter_words", None)
    if total and per and per > 0:
        return math.ceil(int(total) / int(per))
    return None


def word_floor_instruction(target_words: int) -> str:
    """FIX-8A：单章字数约束句（单章 generate / 夜跑 / 批量三条路径共用）。

    章节字数是**最低线**，只能上浮、不能下降——旧文案「约 X 字（±20% 浮动）」
    等于允许写到 0.8X，正是「10 章低于 2000 下限」的源头之一。
    """
    if not target_words or target_words <= 0:
        return ""
    return (
        f"\n本章字数要求：不少于 {target_words} 字（硬下限，低于此线系统会自动续写补足），"
        f"建议写 {target_words}～{int(target_words * 1.3)} 字；"
        "剧情完整优先，绝不在情节中段强行收尾，也不许注水凑字。"
    )


def _project_out(p: AiProject, novel: Novel | None = None, chapter_count: int = 0) -> dict:
    return {
        "id": p.id,
        "novel_id": p.novel_id,
        "novel_title": novel.title if novel else None,
        "status": p.status,
        "seed_prompt": p.seed_prompt,
        "book_spec": json.loads(p.book_spec_json) if p.book_spec_json else None,
        "genre": p.genre,
        "style_notes": p.style_notes,
        "target_total_words": p.target_total_words,
        "target_volume_words": p.target_volume_words,
        "target_chapter_words": p.target_chapter_words,
        "target_volumes": p.target_volumes,
        "target_chapters": p.target_chapters,
        # FIX-8C：推导章数（总字数÷每章字数），前端设置卡/大纲卡/完本预测共用口径
        "derived_target_chapters": derive_target_chapters(p),
        "outline": json.loads(p.outline_json) if p.outline_json else None,
        "reference": json.loads(p.reference_json) if p.reference_json else None,
        "deconstruct_text": p.deconstruct_text or "",
        "deconstruct_hint": p.deconstruct_hint or "",
        "deconstruct_draft": json.loads(p.deconstruct_draft_json) if p.deconstruct_draft_json else None,
        "setup_llm": p.setup_llm or "",
        "outline_llm": p.outline_llm or "",
        "chapter_llm": p.chapter_llm or "",
        "summary_llm": p.summary_llm or "",
        "review_llm": p.review_llm or "",
        "global_summary": p.global_summary,
        "auto_mode": p.auto_mode,
        "author_intent": p.author_intent,
        "current_focus": p.current_focus,
        "particle_ledger": p.particle_ledger,
        "subplot_board": p.subplot_board,
        "synopsis": json.loads(p.synopsis_json) if p.synopsis_json else None,
        "market": json.loads(p.market_json) if p.market_json else None,
        "cover_prompt": json.loads(p.cover_prompt) if p.cover_prompt else None,
        "kb_query": p.kb_query,
        "last_kb_sync_at": p.last_kb_sync_at,
        "auto_kb_sync": p.auto_kb_sync,
        "platform": p.platform,
        "custom_words": p.custom_words,
        "tokens_prompt": p.tokens_prompt or 0,
        "tokens_completion": p.tokens_completion or 0,
        "nightly_enabled": p.nightly_enabled,
        "nightly_chapters": p.nightly_chapters,
        "chapter_pipeline": getattr(p, "chapter_pipeline", "") or "off",
        "nightly_last_run": json.loads(p.nightly_last_run) if p.nightly_last_run else None,
        "chapter_count": chapter_count,
        "created_at": p.created_at.isoformat(),
        "updated_at": p.updated_at.isoformat(),
    }


async def _get_project(project_id: int, user: User, db: AsyncSession) -> AiProject:
    p = await db.get(AiProject, project_id)
    if p is None or p.user_id != user.id:
        raise HTTPException(404, "项目不存在")
    return p


# ---------- 项目 CRUD ----------


class ProjectIn(BaseModel):
    seed_prompt: str = Field(min_length=4, max_length=2000)
    genre: str = Field(default="", max_length=50)
    style_notes: str = Field(default="", max_length=1000)
    # 字数目标（全可选）
    target_total_words: int | None = Field(default=None, ge=10000, le=10000000)
    target_volumes: int | None = Field(default=None, ge=1, le=50)
    target_chapters: int | None = Field(default=None, ge=1, le=2000)
    target_volume_words: int | None = Field(default=None, ge=1000, le=1000000)
    target_chapter_words: int | None = Field(default=None, ge=200, le=20000)


@router.post("/projects")
async def create_project(data: ProjectIn, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    p = AiProject(
        user_id=user.id,
        seed_prompt=data.seed_prompt.strip(),
        genre=data.genre.strip(),
        style_notes=data.style_notes.strip(),
        target_total_words=data.target_total_words,
        target_volumes=data.target_volumes,
        target_chapters=data.target_chapters,
        target_volume_words=data.target_volume_words,
        target_chapter_words=data.target_chapter_words,
    )
    db.add(p)
    await db.commit()
    await db.refresh(p)
    return _project_out(p)


@router.get("/projects")
async def list_projects(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    projects = (
        (await db.execute(select(AiProject).where(AiProject.user_id == user.id).order_by(AiProject.updated_at.desc())))
        .scalars()
        .all()
    )
    out = []
    for p in projects:
        novel = await db.get(Novel, p.novel_id) if p.novel_id else None
        cc = 0
        if p.novel_id:
            cc = (
                await db.execute(select(func.count(Chapter.id)).where(Chapter.novel_id == p.novel_id))
            ).scalar_one()
        out.append(_project_out(p, novel, cc))
    return out


@router.get("/projects/{project_id}")
async def get_project(project_id: int, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    p = await _get_project(project_id, user, db)
    novel = await db.get(Novel, p.novel_id) if p.novel_id else None
    cc = 0
    if p.novel_id:
        cc = (await db.execute(select(func.count(Chapter.id)).where(Chapter.novel_id == p.novel_id))).scalar_one()
    return _project_out(p, novel, cc)


@router.get("/projects/{project_id}/skill-wire")
async def get_skill_wire(
    project_id: int,
    limit: int = 50,
    chapter_id: int | None = None,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """技能卡注入实况查询（t3-wire-observe）：让人和用户脚本查「到底注了什么」。

    返回 ``{project_id, nodes, chapters, total_chapters, truncated}``：
    - nodes：项目级按节点归并的注入记录（D1 字典原样，键序不保证、按键取值）；
    - chapters：章级列表，**章号升序**、``limit`` 取**尾部窗口**（最近 N 章）——
      与 ``_WIRE_MAX_ROUNDS`` 保留最近几轮同一取向（写作进度在书尾，默认给头部
      等于默认展示最不可能有人关心的部分）；
    - ``?chapter_id=``：单章精确查（写哪章查哪章，最常用姿势）；
    - ``total_chapters`` + ``truncated``：**截断必须可见**——查观测的人若不知道
      "还有 250 章没给我"，就会基于残缺数据下结论，比体积大更危险。
      返回条数恒为 ``min(total_chapters, 钳后 limit)``；
    - 数据脏（JSON 解不开）时对应字段降级 ``{"_raw_error": "..."}`` 而不是 500——
      观测查询坏了不该把项目页一起拖死。
    - ``limit`` 默认 50、钳上限 200（形状照抄 ``/api/ai/chat`` 的 ``/history``）。

    节点覆盖口径（为什么是 6 个、不是全量 9 个——**想补节点之前先读这两条**）：
    - ``deconstruct`` 不在 nodes 里，且**结构性不可能在**：``/deconstruct`` 端点发生在
      立项之前、没有 project 上下文可挂观测。不许为了让它出现而发明存储位或改 API。
    - ``generate`` 不在 nodes 里：逐章产物按 D2 记在下方 ``chapters``（每章一份），
      不在项目级归并里重复记账。
    当前 6 键 = init / setup / outline / outline_continue / review / synopsis。

    性能口径（评审实测 1000 章）：瓶颈在 jobs 全量拉回（28.6ms）+ chapters 千行
    （15.8ms）+ 逐章 ``json.loads``（48.1ms），**不在排序**——``order_chapters``
    内存排序仅 0.9ms，别在排序上白费劲。加 limit 后窗口内才做 ``json.loads``，
    响应体积与序列化自然回落 ~50ms 级。
    """
    p = await _get_project(project_id, user, db)
    limit = max(1, min(limit, 200))  # 钳上限，形状同 /history 的 min(limit, 200)
    try:
        nodes = json.loads(p.skill_wire_json or "{}")
        if not isinstance(nodes, dict):
            raise ValueError("项目级观测数据不是 JSON 对象")
    except (ValueError, TypeError) as e:
        nodes = {"_raw_error": f"项目级观测数据解析失败：{e}"}

    chapters_out: list[dict] = []
    total = 0
    truncated = False
    if p.novel_id is not None:
        conds = [AiChapterJob.project_id == p.id, AiChapterJob.skill_wire_json != ""]
        if chapter_id is not None:
            conds.append(AiChapterJob.chapter_id == chapter_id)  # 精确查：DB 层先过滤
        else:
            conds.append(AiChapterJob.chapter_id.is_not(None))
        jobs = ((await db.execute(select(AiChapterJob).where(*conds))).scalars().all())
        if jobs:
            chapters = (
                (await db.execute(select(Chapter).where(Chapter.novel_id == p.novel_id))).scalars().all()
            )
            volumes = (
                (await db.execute(select(Volume).where(Volume.novel_id == p.novel_id))).scalars().all()
            )
            ordered = order_chapters(list(chapters), list(volumes))
            by_id = {c.id: (i + 1, c.title) for i, c in enumerate(ordered)}
            entries = []  # (章号, 章题, job)——先组装排序，窗口内才做 json.loads
            for job in jobs:
                loc = by_id.get(job.chapter_id)
                if loc is None:
                    continue  # 章已不在书里（被删/游离任务）——没有章号就不给空壳
                entries.append((loc[0], loc[1], job))
            entries.sort(key=lambda e: e[0])  # 章号升序
            total = len(entries)
            truncated = total > limit
            window = entries[-limit:] if truncated else entries  # 尾部窗口 = 最近 N 章
            for number, title, job in window:
                try:
                    wire = json.loads(job.skill_wire_json or "[]")
                    if not isinstance(wire, list):
                        raise ValueError("章级观测数据不是 JSON 数组")
                except (ValueError, TypeError) as e:
                    wire = [{"_raw_error": f"章级观测数据解析失败：{e}"}]
                if not wire:
                    continue
                chapters_out.append(
                    {"chapter_id": job.chapter_id, "number": number, "title": title, "wire": wire}
                )
    return {"project_id": p.id, "nodes": nodes, "chapters": chapters_out, "total_chapters": total, "truncated": truncated}


@router.delete("/projects/{project_id}")
async def delete_project(
    project_id: int,
    delete_novel: bool = False,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """删除 AI 项目；delete_novel=true 时连带删除生成的小说（默认保留，小说转人工书）。"""
    p = await _get_project(project_id, user, db)
    novel_id = p.novel_id
    await db.delete(p)
    if delete_novel and novel_id:
        novel = await db.get(Novel, novel_id)
        if novel is not None and novel.user_id == user.id:
            await db.delete(novel)
    elif novel_id:
        # 保留小说：去掉 [AI] 前缀，转为人工书
        novel = await db.get(Novel, novel_id)
        if novel is not None and novel.title.startswith("[AI] "):
            novel.title = novel.title[5:]
    await db.commit()
    return {"ok": True}


# ---------- 阶段 1：立项（book_spec 八字段，参考 GOAT）----------


# 尺寸审计（F-9709522319）：book_spec 序列化 JSON 的入库上限。正常立项八字段
# 序列化后几百字～几 KB；book_spec: dict 在 pydantic 里不设界，不挡的话一个
# 巨型 dict 会被整份 json.dumps 塞进共享库（与其它有界字段同一取向）。
BOOK_SPEC_MAX_CHARS = 20_000


def _dump_book_spec(spec: dict, *, status: int = 400, prefix: str = "立项设定") -> str:
    """序列化立项 JSON 并设入库上限；超限按调用方语境返回（作者输入→400，AI 输出→502）。

    三处落库点共用（AI 生成立项 / 草案自动保存 / 确认立项），口径只有这一份。
    """
    raw = json.dumps(spec, ensure_ascii=False)
    if len(raw) > BOOK_SPEC_MAX_CHARS:
        raise HTTPException(
            status,
            f"{prefix}序列化后 {len(raw)} 字，超出 {BOOK_SPEC_MAX_CHARS} 字上限，请精简后重试",
        )
    return raw


def _default_kb_query(spec: dict) -> str:
    """t4：立项 book_spec → 默认璇玑检索词（书名 + genre + theme/premise 前 40 字，整段截 200）。

    纯函数便于单测；字段缺失 / 类型不对一律安全降级返回空串或剩余片段——检索词只是锦上添花，绝不炸立项。
    """
    if not isinstance(spec, dict):
        return ""
    titles = spec.get("titles")
    pieces: list[str] = []
    # 只认真正的字符串：titles=[None] 走 str() 会产出 "None" 这种假书名检索词
    if isinstance(titles, list) and titles and isinstance(titles[0], str) and titles[0].strip():
        pieces.append(titles[0].strip())
    if isinstance(spec.get("genre"), str) and spec["genre"].strip():
        pieces.append(spec["genre"].strip())
    for key in ("theme", "premise"):  # 主题/梗概各截前 40 字，防长文本挤爆检索词
        v = spec.get(key)
        if isinstance(v, str) and v.strip():
            pieces.append(v.strip()[:40])
    return " ".join(pieces)[:200].strip()


class InitIn(BaseModel):
    """重新立项时可携带作者已填写的草案字段——已填的原样保留，AI 只补空白。"""

    existing_spec: dict | None = None


@router.post("/projects/{project_id}/init")
async def init_project(
    project_id: int,
    data: InitIn | None = None,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """AI 生成立项草案：book_spec 八字段 + 书名候选 ×3。

    作者已填写的字段（existing_spec 中非空的）原样保留（双保险：prompt 约束 +
    生成后强制合并覆盖），AI 只补空白字段。
    """
    p = await _get_project(project_id, user, db)
    if p.status not in ("draft",):
        raise HTTPException(400, f"当前状态 {p.status} 不能重新立项")
    config = await _pick_config(user, db, p.setup_llm)

    targets = []
    if p.target_total_words:
        targets.append(f"总字数目标约 {p.target_total_words} 字")
    if p.target_chapters:
        targets.append(f"计划约 {p.target_chapters} 章")
    if p.target_chapter_words:
        targets.append(f"单章约 {p.target_chapter_words} 字")
    target_line = ("篇幅约束：" + "，".join(targets) + "。\n") if targets else ""

    # 市场雷达报告（选题环节调研，存在则注入以提升立项质量）
    market_line = ""
    if p.market_json:
        try:
            mk = json.loads(p.market_json)
            market_line = (
                "\n市场调研结论（务必吸收进立项）：\n"
                f"- 流行元素：{'、'.join(mk.get('trending_elements', [])[:5])}\n"
                f"- 有效钩子：{'、'.join(mk.get('hot_hooks', [])[:3])}\n"
                f"- 读者爽点：{'、'.join(mk.get('cool_point_trends', [])[:3])}\n"
                f"- 差异化建议：{mk.get('differentiation', '')}\n"
            )
        except (ValueError, TypeError):
            pass

    # 作者已填写的字段（重新生成时保留区）
    SCALAR_FIELDS = ["genre", "time", "place", "theme", "tone", "pov", "premise"]
    kept: dict = {}
    if data and data.existing_spec:
        for k in SCALAR_FIELDS:
            v = data.existing_spec.get(k)
            if isinstance(v, str) and v.strip():
                kept[k] = v.strip()
        # 书名：用户已定的书名放候选首位。只认**真正的字符串**首项——titles=[None]
        # 经 str() 会写出字面量 "None"（prompt 里就成了「书名已定为「None」」，
        # 下游 _book_title 虽会跳过非串项兜底 seed_prompt，但脏值不该从这一端进来）；
        # 与 _default_kb_query 同一口径。
        titles_in = data.existing_spec.get("titles")
        if isinstance(titles_in, list) and titles_in and isinstance(titles_in[0], str) and titles_in[0].strip():
            kept["_title"] = titles_in[0].strip()

    kept_line = ""
    if kept:
        kept_desc = "\n".join(
            f"- {k}：{v}" for k, v in kept.items() if not k.startswith("_")
        )
        kept_line = (
            "\n【作者已确定的设定——原样保留，禁止改动】\n" + kept_desc + "\n"
            + (f"- 书名已定为「{kept['_title']}」（放候选首位，可再补 2 个备选）\n" if kept.get("_title") else "")
            + "你只补全上面没有列出的空白字段，让补全部分与已确定设定自洽。\n"
        )

    prompt = (
        f"用户的一句话创意：{p.seed_prompt}\n"
        + (f"类型偏好：{p.genre}\n" if p.genre else "")
        + (f"风格要求：{p.style_notes}\n" if p.style_notes else "")
        + target_line
        + market_line
        + _reference_block(p)
        + kept_line
        + "\n请为这个创意做小说立项，输出 JSON（只输出 JSON）：\n"
        "{\n"
        '  "titles": ["书名候选1", "书名候选2", "书名候选3"],\n'
        '  "genre": "类型（如 玄幻/都市/科幻/言情/悬疑）",\n'
        '  "time": "时代背景",\n'
        '  "place": "主要地点/世界",\n'
        '  "theme": "核心主题（一句话）",\n'
        '  "tone": "基调（如 热血/轻松/黑暗/治愈）",\n'
        '  "pov": "叙事视角（如 第三人称限制视角-主角）",\n'
        '  "characters": [{"name": "主角名", "role": "主角", "brief": "一句话人设"}],\n'
        '  "premise": "核心梗概（150 字内：主角是谁、要什么、最大阻碍）"\n'
        "}"
    )
    prompt, _wire_init = _wire_skill("init", prompt)
    _save_project_wire(p, "init", _wire_init)  # t3：注入实况落库（沿用下方已有的 commit）
    raw = await _chat_text(config, _SYSTEM, prompt)
    try:
        spec = _parse_json(raw)
    except ValueError as e:
        raise HTTPException(502, f"AI 输出解析失败：{e}；原始输出前 200 字：{raw[:200]}") from e
    obj, errors = schemas.validate("init", spec)  # t4：产物契约（失败 502，旧句做前缀）
    if errors:
        raise HTTPException(502, "AI 输出缺少核心字段（premise）：" + "；".join(errors))
    # t4 裁决三：落库快照走 merge_snapshot（公式 B+C）——原始保真（characters/
    # 自造键）+ 规整覆盖同名标量 + 滤新增 None；下方取值继续用 spec（合并 dict，
    # 与旧代码读法一致），规整对象 obj 只参与合并。
    spec = schemas.merge_snapshot(spec, obj)
    # 双保险：作者已填字段强制覆盖 AI 输出（防模型不听话）
    if kept:
        for k in SCALAR_FIELDS:
            if k in kept:
                spec[k] = kept[k]
        if kept.get("_title"):
            titles = spec.get("titles") if isinstance(spec.get("titles"), list) else []
            spec["titles"] = [kept["_title"]] + [t for t in titles if t != kept["_title"]][:2]
    p.book_spec_json = _dump_book_spec(spec, status=502, prefix="AI 输出的立项设定")  # AI 输出过大按上游故障报
    if spec.get("genre") and not p.genre:
        p.genre = str(spec["genre"])[:50]
    if not (p.kb_query or "").strip():  # t4：立项即预填璇玑检索词，新项目开箱启用知识源召回
        p.kb_query = _default_kb_query(spec)
    await db.commit()
    return _project_out(p)


class BookSpecDraftIn(BaseModel):
    """立项草案自动保存：编辑即存，不推进状态机。"""

    book_spec: dict
    title: str = Field(default="", max_length=200)  # 当前选定/自填的书名（塞进 titles[0]）


@router.put("/projects/{project_id}/book-spec-draft")
async def save_book_spec_draft(
    project_id: int, data: BookSpecDraftIn, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    """保存立项草案（自动保存用）：只更新 book_spec_json，状态保持 draft。"""
    p = await _get_project(project_id, user, db)
    if p.status != "draft":
        raise HTTPException(400, "已确认立项，草案不可再改")
    spec = data.book_spec
    if data.title.strip():
        titles = spec.get("titles") if isinstance(spec.get("titles"), list) else []
        spec["titles"] = [data.title.strip()] + [t for t in titles if t != data.title.strip()][:2]
    p.book_spec_json = _dump_book_spec(spec)  # 尺寸审计（F-9709522319）：入库前设上限
    if isinstance(spec.get("genre"), str) and spec["genre"].strip():
        p.genre = spec["genre"].strip()[:50]
    await db.commit()
    return {"ok": True, "saved_at": __import__("datetime").datetime.now().strftime("%H:%M:%S")}


class BookSpecConfirmIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)  # 最终选定的书名
    book_spec: dict  # 人工可改后的八字段


@router.put("/projects/{project_id}/book-spec")
async def confirm_book_spec(
    project_id: int, data: BookSpecConfirmIn, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    """确认立项：保存 book_spec + 建 Novel（[AI] 前缀），状态推进到 setup。"""
    p = await _get_project(project_id, user, db)
    if p.status not in ("draft", "setup"):
        raise HTTPException(400, f"当前状态 {p.status} 不能修改立项")
    p.book_spec_json = _dump_book_spec(data.book_spec)  # 尺寸审计（F-9709522319）：入库前设上限
    if not (p.kb_query or "").strip():  # t4：确认立项即预填璇玑检索词（已有值不覆盖）
        p.kb_query = _default_kb_query(data.book_spec)
    if p.novel_id is None:
        novel = Novel(
            user_id=user.id,
            title=f"[AI] {data.title.strip()}",
            genre=p.genre or str(data.book_spec.get("genre", ""))[:50],
            description=str(data.book_spec.get("premise", "")),
        )
        db.add(novel)
        await db.flush()
        p.novel_id = novel.id
    else:
        novel = await db.get(Novel, p.novel_id)
        if novel is not None:
            novel.title = f"[AI] {data.title.strip()}"
            novel.description = str(data.book_spec.get("premise", ""))
    p.status = "setup"
    await db.commit()
    novel = await db.get(Novel, p.novel_id) if p.novel_id else None
    return _project_out(p, novel)


# ---------- 阶段 2：设定（角色卡 + 世界观入库）----------


@router.post("/projects/{project_id}/setup")
async def setup_project(project_id: int, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """AI 生成角色卡 + 世界观条目，写入现有 Character / WorldviewEntry 表。"""
    p = await _get_project(project_id, user, db)
    if p.status not in ("setup",):
        raise HTTPException(400, f"当前状态 {p.status} 不能生成设定（请先完成立项确认）")
    if p.novel_id is None:
        raise HTTPException(400, "项目尚未关联小说（请先确认立项）")
    spec = json.loads(p.book_spec_json or "{}")
    config = await _pick_config(user, db, p.setup_llm)

    prompt = (
        f"小说立项信息：\n{json.dumps(spec, ensure_ascii=False, indent=2)}\n\n"
        + _reference_block(p)
        + "请基于立项生成完整设定，输出 JSON（只输出 JSON）：\n"
        "{\n"
        '  "characters": [\n'
        "    {\"name\": \"角色名\", \"role\": \"主角/配角/反派/导师\", "
        '"description": "外貌+性格+动机+口癖（100 字内）", "arc": "角色弧光/成长线（50 字内）"}\n'
        "  ],\n"
        '  "worldview": [\n'
        "    {\"category\": " '"力量体系/地理/势力/历史/物品/规则"' ", "
        '"title": "条目标题", "content": "条目内容（150 字内）"}\n'
        "  ]\n"
        "}\n"
        "要求：角色 4-8 个（主角必须第一个，含至少 1 个核心对手）；世界观 6-12 条覆盖力量体系与核心规则；"
        "所有设定必须服务于 premise 的核心冲突。"
    )
    prompt, _wire_setup = _wire_skill("setup", prompt)
    _save_project_wire(p, "setup", _wire_setup)  # t3：注入实况落库
    raw = await _chat_text(config, _SYSTEM, prompt, max_tokens=6000)
    try:
        data = _parse_json(raw)
    except ValueError as e:
        raise HTTPException(502, f"AI 输出解析失败：{e}") from e

    obj, errors = schemas.validate("setup", data)  # t4：角色空壳闸 + 每角色必须有 name
    if errors:
        raise HTTPException(502, "AI 未生成角色：" + "；".join(errors))
    chars = obj.characters  # 规整对象取值；worldview 可选（None → []，旧 or [] 口径）
    world = obj.worldview or []

    # 清掉旧的 AI 生成设定（重新生成场景），保留人工加过的？v1：setup 阶段整体重建
    old_chars = (
        (await db.execute(select(Character).where(Character.novel_id == p.novel_id))).scalars().all()
    )
    for c in old_chars:
        await db.delete(c)
    old_world = (
        (await db.execute(select(WorldviewEntry).where(WorldviewEntry.novel_id == p.novel_id))).scalars().all()
    )
    for w in old_world:
        await db.delete(w)

    for c in chars[:12]:
        db.add(
            Character(
                novel_id=p.novel_id,
                name=(c.name or "")[:100],  # schema 保证非空；or "" 仅类型兜底
                role=(c.role or "配角")[:50],  # 旧 .get 默认语义等价迁移（None 脏值不再落 "None"）
                description=(c.description or "")[:2000]
                + (f"\n弧光：{c.arc}" if c.arc else ""),
            )
        )
    for w in world[:20]:
        db.add(
            WorldviewEntry(
                novel_id=p.novel_id,
                category=(w.category or "其他")[:50],  # 旧默认语义；枚举默认不属于"造数据"，不留痕
                title=(w.title or "")[:200],
                content=(w.content or "")[:5000],
            )
        )
    # 停 setup 状态：让用户在向导里预览/编辑设定，点「确认并生成大纲」才推进
    await db.commit()
    novel = await db.get(Novel, p.novel_id)
    return _project_out(p, novel)


# ---------- 阶段 3：大纲（卷-章骨架 + 每章剧情要点）----------


@router.post("/projects/{project_id}/outline")
async def outline_project(project_id: int, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """AI 生成卷-章大纲：建 Volume/Chapter 骨架 + AiChapterJob（pending）。"""
    p = await _get_project(project_id, user, db)
    if p.status not in ("setup", "outline"):
        raise HTTPException(400, f"当前状态 {p.status} 不能生成大纲（请先完成立项）")
    spec = json.loads(p.book_spec_json or "{}")
    config = await _pick_config(user, db, p.outline_llm)

    chars = (
        (await db.execute(select(Character).where(Character.novel_id == p.novel_id))).scalars().all()
    )
    char_line = "；".join(f"{c.name}（{c.role}）" for c in chars[:10])

    # FIX-8C：章数自动推导。作者设定总字数+每章字数 → 全书章数 = ceil(总 ÷ 每章)；
    # 一次喂 500 章大纲不现实，本次生成上限 30 章（第一卷），全书目标在 prompt 里讲清楚。
    derived_chapters = derive_target_chapters(p)
    n_chapters = min(derived_chapters, 30) if derived_chapters else 30
    n_volumes = p.target_volumes or 3
    cw = p.target_chapter_words or 3000

    if derived_chapters:
        if p.target_chapters:
            whole_line = f"本书计划约 {derived_chapters} 章"
        else:
            total_w = p.target_total_words
            per_w = p.target_chapter_words
            whole_line = f"本书计划约 {derived_chapters} 章（总字数目标 {total_w} 字 ÷ 每章约 {per_w} 字）"
        batch_line = f"{whole_line}，本次先出第一卷（约 {n_chapters} 章、至多 {max(1, min(n_volumes, -(-n_chapters // 10)))} 卷），后续卷章由系统自动续写补齐。"
    else:
        batch_line = f"本次生成约 {n_chapters} 章"

    prompt = (
        f"小说立项：\n{json.dumps(spec, ensure_ascii=False, indent=2)}\n"
        f"角色：{char_line}\n"
        + (f"风格：{p.style_notes}\n" if p.style_notes else "")
        + f"\n请设计大纲：{batch_line}（每章目标不少于 {cw} 字，仅作节奏参考）。\n"
        "输出 JSON（只输出 JSON）：\n"
        "{\n"
        '  "volumes": [\n'
        "    {\n"
        '      "title": "第一卷 卷名",\n'
        '      "summary": "本卷主线（50 字内）",\n'
        '      "chapters": [{"title": "章名（不含第几章）", "outline": "本章剧情要点+出场角色+情绪目标（80 字内）"}]\n'
        "    }\n"
        "  ]\n"
        "}\n"
        "要求：三章一小高潮、一卷一大高潮；第一卷黄金三章必须亮出核心冲突与金手指；"
        "每章 outline 要具体到事件，不写空话。"
    )
    prompt, _wire_outline = _wire_skill("outline", prompt)
    _save_project_wire(p, "outline", _wire_outline)  # t3：注入实况落库
    raw = await _chat_text(config, _SYSTEM, prompt, max_tokens=8000)
    try:
        data = _parse_json(raw)
    except ValueError as e:
        raise HTTPException(502, f"AI 输出解析失败：{e}") from e
    obj, errors = schemas.validate("outline", data)  # t4：至少 1 卷且全局至少 1 章
    if errors:
        raise HTTPException(502, "AI 未生成大纲：" + "；".join(errors))

    # 重建卷章骨架（outline 阶段允许重新生成）
    old_chapters = (
        (await db.execute(select(Chapter).where(Chapter.novel_id == p.novel_id))).scalars().all()
    )
    for c in old_chapters:
        await db.delete(c)
    old_volumes = (
        (await db.execute(select(Volume).where(Volume.novel_id == p.novel_id))).scalars().all()
    )
    for v in old_volumes:
        await db.delete(v)
    old_jobs = (
        (await db.execute(select(AiChapterJob).where(AiChapterJob.project_id == p.id))).scalars().all()
    )
    for j in old_jobs:
        await db.delete(j)
    await db.flush()

    # t4b 同款判据贯彻到主路径（天演 C-1）：落库循环是**截断口径**
    # （volumes[:20]、每卷 chapters[:100]），schema 是全局口径；超出部分丢弃
    # 必须留 warning，不许静默吞用户数据。
    stored_vols = min(len(obj.volumes), 20)
    total_input_chapters = sum(len(v.chapters) for v in obj.volumes)
    dropped_vols = len(obj.volumes) - stored_vols
    dropped_chaps = sum(len(v.chapters) for v in obj.volumes[stored_vols:]) + sum(
        max(0, len(v.chapters) - 100) for v in obj.volumes[:stored_vols]
    )
    if dropped_vols or dropped_chaps:
        logger.warning(
            "大纲返回 %d 卷 %d 章，仅前 %d 卷入库、每卷至多 100 章（project=%s，丢弃 %d 卷 %d 章）",
            len(obj.volumes),
            total_input_chapters,
            stored_vols,
            p.id,
            dropped_vols,
            dropped_chaps,
        )

    total_chapters = 0
    for vi, v in enumerate(obj.volumes[:stored_vols]):
        vol_title = v.title or f"第{vi+1}卷"  # 旧 f-string 默认语义迁移
        if not v.title:  # t4 裁决四：兜底必须留痕——"第N卷"看起来像真数据，不许静默造
            logger.info("大纲第 %d 卷标题缺失，已兜底「%s」（project=%s）", vi + 1, vol_title, p.id)
        volume = Volume(novel_id=p.novel_id, title=vol_title[:200], sort_order=vi)
        db.add(volume)
        await db.flush()
        for ci, ch in enumerate(v.chapters[:100]):
            chapter = Chapter(
                novel_id=p.novel_id,
                volume_id=volume.id,
                title=(ch.title or "")[:200],  # 空串不是"像真数据"，无需逐条留痕
                content="",
                sort_order=ci,
                status="draft",
            )
            db.add(chapter)
            await db.flush()
            db.add(
                AiChapterJob(
                    project_id=p.id,
                    chapter_id=chapter.id,
                    status="pending",
                    outline=(ch.outline or "")[:2000],
                )
            )
            total_chapters += 1

    # t4 裁决三：快照走合并公式（公式 B+C）——卷章自造键保真、滤新增 None
    merged = schemas.merge_snapshot(data, obj)
    # t4b 同款：快照只写**实际入库**的卷章（卷 ≤20、每卷章 ≤100，与上面库循环
    # 同一截断口径）。照原样写全量进 outline_json 就是**持久化的假数据**——
    # 前端大纲卡从它渲染，会显示库里根本不存在的卷/章（天演 C-1）。
    merged["volumes"] = [
        {**mv, "chapters": mv["chapters"][:100]}
        if isinstance(mv, dict) and isinstance(mv.get("chapters"), list)
        else mv
        for mv in (merged.get("volumes") or [])[:stored_vols]
    ]
    p.outline_json = json.dumps(merged, ensure_ascii=False)
    p.status = "writing"
    await db.commit()
    novel = await db.get(Novel, p.novel_id)
    return _project_out(p, novel, total_chapters)


# ---------- FIX-8D：大纲自动续写（推进到总字数目标的发动机）----------


def _last_outline_tail(p: AiProject) -> str:
    """现有大纲 JSON 的尾部（最后一卷标题 + 最后一章 outline），供续写接续。"""
    try:
        data = json.loads(p.outline_json or "{}")
        vols = data.get("volumes") or []
        if not vols:
            return ""
        last = vols[-1]
        tail = f"最后一卷《{last.get('title', '')}》"
        chs = last.get("chapters") or []
        if chs:
            c = chs[-1]
            tail += f"，最后一章《{c.get('title', '')}》：{c.get('outline', '')}"
        return tail
    except (ValueError, TypeError):
        return ""


async def _outline_continue_core(p: AiProject, user: User, db: AsyncSession) -> dict:
    """大纲续写核心（端点与自动钩子共用）：算剩余 → 组上下文 → 续写 → 追加式落库。

    铁律：**绝不删除/修改任何已有行**（大纲重建 outline_project 里那段「删光
    Chapter/Volume/Job」的逻辑在这里严禁复用）——续写只做追加。
    """
    derived = derive_target_chapters(p)
    if not derived:
        raise HTTPException(400, "未配置总字数/每章字数目标，无法推导全书章数；请先在项目设置补全")
    # 查询顺序固定为 jobs → chapters → volumes（maybe_auto_continue_outline 钩子同序）
    jobs = ((await db.execute(select(AiChapterJob).where(AiChapterJob.project_id == p.id))).scalars().all())
    chapters = ((await db.execute(select(Chapter).where(Chapter.novel_id == p.novel_id))).scalars().all())
    volumes = ((await db.execute(select(Volume).where(Volume.novel_id == p.novel_id))).scalars().all())

    outline_count = len(chapters)
    chap_map = {c.id: c for c in chapters}
    done_words = sum(
        (chap_map[j.chapter_id].word_count or 0)
        for j in jobs
        if j.status == "done" and j.chapter_id in chap_map
    )
    target_total = p.target_total_words or 0
    if target_total and done_words >= target_total:
        raise HTTPException(400, f"已达总字数目标（已定稿 {done_words} 字 ≥ 目标 {target_total} 字），不再续写大纲")
    remaining = derived - outline_count
    if remaining <= 0:
        raise HTTPException(400, f"已达总字数目标（大纲 {outline_count} 章已覆盖推导章数 {derived}），不再续写")
    goal = min(remaining, 30)
    start = outline_count + 1

    # 输入上下文：全局摘要 / 最近 8 章记忆卡 / 大纲尾部 / 状态文件（有什么用什么）
    ordered = order_chapters(chapters, volumes)
    number_map = {c.id: i + 1 for i, c in enumerate(ordered)}
    recent_cards = sorted(
        (j for j in jobs if j.status == "done" and j.summary and j.chapter_id in number_map),
        key=lambda j: number_map[j.chapter_id],
    )[-8:]
    cards = "\n".join(f"第{number_map[j.chapter_id]}章：{j.summary[:150]}" for j in recent_cards)

    config = await _pick_config(user, db, p.outline_llm)
    spec = json.loads(p.book_spec_json or "{}")
    context_parts = [f"小说立项：{json.dumps(spec, ensure_ascii=False)[:600]}"]
    if p.global_summary:
        context_parts.append(f"前情摘要：{p.global_summary[:2000]}")
    if cards:
        context_parts.append(f"最近章节记忆卡：\n{cards}")
    tail = _last_outline_tail(p)
    if tail:
        context_parts.append(f"现有大纲尾部：{tail}")
    for label, val in (
        ("角色当前状态", p.character_state),
        ("伏笔台账", p.plot_arcs),
        # t5③：`subplot_board` 全仓**零写入者**（models.py:395 建列、:709 吐前端、这里读，
        # 但没有任何一处给它赋值）→ 恒空。判据是「空数据不许占位喂模型」：
        # 给模型一行标着"支线板"的空位，等于邀请它编造支线进度。
        # 故必须保持 if val:（现状本就正确；守卫 tests/test_smallfixes.py::TestSubplotBoardHonestSlot）。
        # 支线板**功能本身**不在本轮范围，另列待办。
        ("支线板", p.subplot_board),
        ("资源账本", p.particle_ledger),
    ):
        if val:  # 不许改成 else 填"（未启用）"之类占位串
            context_parts.append(f"{label}：{str(val)[:800]}")

    prompt = (
        "\n".join(context_parts)
        + f"\n\n全书计划约 {derived} 章；现有大纲已写到第 {outline_count} 章。"
        + f"\n请接续设计第 {start}～{start + goal - 1} 章（共 {goal} 章）的大纲："
        "延续现有卷结构（可新开一卷，标题自拟、编号顺延），剧情从现有大纲尾部自然接续，"
        "不得与记忆卡/伏笔台账矛盾；每章 outline 80 字内、具体到事件。\n"
        "输出 JSON（只输出 JSON）：\n"
        "{\n"
        '  "volumes": [\n'
        "    {\n"
        '      "title": "新卷标题（编号顺延）",\n'
        '      "summary": "本卷主线（50 字内）",\n'
        '      "chapters": [{"title": "章名（不含第几章）", "outline": "本章剧情要点+出场角色+情绪目标（80 字内）"}]\n'
        "    }\n"
        "  ]\n"
        "}\n"
    )
    prompt, _wire_cont = _wire_skill("outline_continue", prompt)
    _save_project_wire(p, "outline_continue", _wire_cont)  # t3：注入实况落库
    raw = await _chat_text(config, _SYSTEM, prompt, max_tokens=8000)
    try:
        data = _parse_json(raw)
    except ValueError:
        # 重试沿用同一个 prompt（卡块已随之前置），不重复注入、不重复计账
        raw = await _chat_text(config, _SYSTEM, prompt + "\n注意：只输出合法 JSON，不要任何解释。", max_tokens=8000)
        try:
            data = _parse_json(raw)
        except ValueError as e:
            raise HTTPException(502, f"AI 输出解析失败（已重试一次）：{e}") from e
    obj, errors = schemas.validate("outline_continue", data)  # t4：与 outline 同契约
    if errors:
        raise HTTPException(502, "AI 未产出任何续写章节：" + "；".join(errors))
    volumes_data = obj.volumes  # 规整对象：元素个型已由契约保证（落库与快照共用）

    # 追加式落库：新卷（sort_order 接现有末尾）+ 新章（卷内从 0 顺排）+ pending 任务
    base_vol_sort = (max(v.sort_order for v in volumes) + 1) if volumes else 0
    added = 0
    stored_vols = min(len(volumes_data), 10)  # t4b：本循环是**截断口径**，对外报数必须用它，不能用 len(volumes_data)
    for vi, v in enumerate(volumes_data[:stored_vols]):
        if len(v.chapters) > 40:  # t4b：每卷超 40 章的丢弃必须可见，不许静默丢用户数据
            logger.warning(
                "续写第 %d 卷返回 %d 章，仅前 40 章入库（project=%s，丢弃 %d 章）",
                base_vol_sort + vi + 1,
                len(v.chapters),
                p.id,
                len(v.chapters) - 40,
            )
        vol_title = v.title or f"第{base_vol_sort + vi + 1}卷"  # 旧 f-string 默认语义迁移
        if not v.title:  # t4 裁决四：兜底必须留痕，不许静默造"看起来像真数据"的标题
            logger.info(
                "续写第 %d 卷标题缺失，已兜底「%s」（project=%s）", base_vol_sort + vi + 1, vol_title, p.id
            )
        volume = Volume(
            novel_id=p.novel_id,
            title=vol_title[:200],
            sort_order=base_vol_sort + vi,
        )
        db.add(volume)
        await db.flush()
        for ci, c in enumerate(v.chapters[:40]):
            chapter = Chapter(
                novel_id=p.novel_id,
                volume_id=volume.id,
                title=(c.title or "")[:200],
                content="",
                sort_order=ci,
                status="draft",
            )
            db.add(chapter)
            await db.flush()
            db.add(
                AiChapterJob(
                    project_id=p.id,
                    chapter_id=chapter.id,
                    status="pending",
                    outline=(c.outline or "")[:2000],
                )
            )
            added += 1
    if len(volumes_data) > stored_vols:  # t4b：只入前 10 卷，被丢的卷/章必须报出来
        lost_chaps = sum(len(vv.chapters) for vv in volumes_data[stored_vols:])
        logger.warning(
            "续写返回 %d 卷，仅前 %d 卷入库（project=%s，丢弃 %d 卷 %d 章）",
            len(volumes_data),
            stored_vols,
            p.id,
            len(volumes_data) - stored_vols,
            lost_chaps,
        )
    if added == 0:
        # t4b 更正（原判"不可达"是错的，碧霄实测证伪）：schema 的「全局 ≥1 章」与
        # 本循环的 volumes[:10] 是**两个口径**——12 卷、唯一的章在第 12 卷时，
        # validate 放行而循环看不到任何章，added 仍为 0。
        # 所以这条不是死代码：**不要因为「schema 已经保证过了」就删这个闸**，
        # schema 是全局口径，这里是截断口径，它是空入库的唯一防线。
        # 守卫：tests/test_t4_wiring.py::test_chapter_beyond_tenth_volume_still_hits_the_502_gate
        # 未 commit，挂起的 add 由请求栈回滚；不必显式 rollback（测试替身也没有该接口）
        raise HTTPException(502, "AI 返回的大纲没有可用章节")

    # 大纲 JSON 快照追加新卷（前端大纲预览卡从 project.outline 渲染；已有卷条目不动）
    merged = schemas.merge_snapshot(data, obj)  # t4 裁决三：新卷自造键保真、滤新增 None
    # t4b：快照只追加**实际入库**的那几卷。merged 里可能含第 11 卷以后的卷
    # （schema 是全局口径），照原样写进 outline_json 就是**持久化的假数据**——
    # 前端大纲卡从它渲染，会显示库里不存在的卷，比消息报错数更严重。
    #
    # 碧霄自查补完（织女在 FIX-1 回报里点出、我实测坐实）：上一轮这里**只裁了卷、没裁卷内的章**。
    # 落库循环走的是 chapters[:40]，快照却写全量 → 单卷 45 章时库里 40 条、快照 45 条，
    # 与上面那段注释批评的是**同一个洞**，只是换了一个维度。修了半个比没修更该打。
    merged_vols = []
    for _mv in (merged.get("volumes") or [])[:stored_vols]:
        if isinstance(_mv, dict) and isinstance(_mv.get("chapters"), list) and len(_mv["chapters"]) > 40:
            _mv = {**_mv, "chapters": _mv["chapters"][:40]}  # 浅拷贝：只切章，卷级自造键原样保留
        merged_vols.append(_mv)
    try:
        snapshot = json.loads(p.outline_json or "{}")
        vol_list = snapshot.setdefault("volumes", [])
        vol_list.extend(merged_vols)
        p.outline_json = json.dumps(snapshot, ensure_ascii=False)
    except (ValueError, TypeError):
        p.outline_json = json.dumps({"volumes": merged_vols}, ensure_ascii=False)

    await db.commit()
    # t4b：卷数用**实际入库**的 stored_vols（旧写法用 len(volumes_data)，
    # 12 卷输入时用户看到「12 卷」而库里只建了 10 卷——报的是 LLM 的数，不是落库的数）
    message = f"已续写第 {start}～{start + added - 1} 章大纲（{stored_vols} 卷 {added} 章）"
    logger.info("大纲续写（project=%s）：%s", p.id, message)
    return {
        "ok": True,
        "added_volumes": stored_vols,
        "added_chapters": added,
        "chapter_range": [start, start + added - 1],
        "message": message,
    }


# 进程内防重入登记（project_id）：端点与自动钩子并发共用。check 与 add 之间无 await，
# 单事件循环内天然互斥；进程重启即清——与续写调用本身同生命周期，够用。
OUTLINE_CONTINUE_RUNNING: set[int] = set()


@router.post("/projects/{project_id}/outline/continue")
async def outline_continue(project_id: int, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """给 writing 项目追加续写一批大纲（目标章数 = min(剩余, 30)，剩余 = 推导 − 现有）。

    防重入：同项目已有续写在跑 → 409；登记 finally 必释（一次失败不许永久锁死）。
    """
    p = await _get_project(project_id, user, db)
    if p.status != "writing":
        raise HTTPException(400, f"当前状态 {p.status} 不能续写大纲（需已进入写作阶段）")
    if p.novel_id is None:
        raise HTTPException(400, "项目未关联小说")
    if p.id in OUTLINE_CONTINUE_RUNNING:
        raise HTTPException(409, "该项目已有大纲续写在执行，请稍候")
    OUTLINE_CONTINUE_RUNNING.add(p.id)
    try:
        return await _outline_continue_core(p, user, db)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001  续写失败转 502（finally 负责放锁）
        logger.exception("大纲续写失败（project=%s）", p.id)
        raise HTTPException(502, f"大纲续写失败：{str(exc)[:300]}") from exc
    finally:
        OUTLINE_CONTINUE_RUNNING.discard(p.id)


async def maybe_auto_continue_outline(p: AiProject, db: AsyncSession) -> dict | None:
    """FIX-8D 自动钩子（夜跑开头 / 批量批末）：pending 任务不足且未达标 → 自动续一批大纲。

    返回续写结果 dict；None = 不需要续写 / 让路。任何异常都不外抛——
    续写钩子绝不能拦下当晚已排好的生成，失败以 ``outline_continue_error`` 返回
    （夜跑战报据此带上失败原因，用户能看出钩子是否还活着）。完本（已定稿 ≥
    总字数目标）→ 不续写，返回 finished_book 标记供战报打「全书完本」。

    防重入（复评必修 2）：check 与 add 之间**零 await**——check 后立即登记，
    后面无论多少个 await，并发触发（夜跑钩子 × 用户点按钮 / 双批量）都只有一个
    能越过临界区，杜绝双重续写、重复落卷章。
    """
    try:
        if p.id in OUTLINE_CONTINUE_RUNNING:
            return None
        OUTLINE_CONTINUE_RUNNING.add(p.id)  # 临界区：与上一行之间不得插入任何 await
        # 内层 finally 覆盖**全部** early-return 分支（derived 缺失 / 完本 / pending 足够 /
        # 无剩余 / 无 user）——add 提前后任何分支漏 discard 都会让项目永久锁死。
        try:
            derived = derive_target_chapters(p)
            if not derived:
                return None
            jobs = ((await db.execute(select(AiChapterJob).where(AiChapterJob.project_id == p.id))).scalars().all())
            chapters = ((await db.execute(select(Chapter).where(Chapter.novel_id == p.novel_id))).scalars().all())
            pending_count = sum(1 for j in jobs if j.status in ("pending", "failed"))
            chap_map = {c.id: c for c in chapters}
            done_words = sum(
                (chap_map[j.chapter_id].word_count or 0)
                for j in jobs
                if j.status == "done" and j.chapter_id in chap_map
            )
            target_total = p.target_total_words or 0
            if target_total and done_words >= target_total:
                return {"finished_book": True, "message": f"全书完本（已定稿 {done_words} 字 ≥ 目标 {target_total} 字）"}
            if pending_count >= 3:
                return None
            if derived - len(chapters) <= 0:
                return None
            user = await db.get(User, p.user_id)
            if user is None:
                return None
            return await _outline_continue_core(p, user, db)
        finally:
            OUTLINE_CONTINUE_RUNNING.discard(p.id)
    except HTTPException as exc:
        logger.warning("大纲自动续写让路（project=%s）：%s", p.id, getattr(exc, "detail", exc))
        return {"ok": False, "outline_continue_error": str(getattr(exc, "detail", exc))[:200]}
    except Exception as exc:  # noqa: BLE001  钩子失败不阻断夜跑/批跑，但要留痕
        logger.exception("大纲自动续写失败（project=%s，不阻断夜跑）", p.id)
        return {"ok": False, "outline_continue_error": f"{exc.__class__.__name__}: {exc}"[:200]}


# ==================== M2：逐章生成 / 定稿 / 审校 ====================

from ..deps import count_words, get_owned_novel  # noqa: E402
from ..utils import chapter_display_title, order_chapters, strip_html  # noqa: E402


def _job_out(job: AiChapterJob, chapter: Chapter | None, number: int) -> dict:
    # FIX-7：草稿只给「有没有 + 多少字」，绝不带全文（几十行 × 几千字会撑爆列表）。
    # getattr 防御：迁移刚上线时的旧行/缓存对象可能还没有这两个属性，列表不许因此 500。
    draft = getattr(job, "draft_text", None) or ""
    return {
        "id": job.id,
        "chapter_id": job.chapter_id,
        # 章号（本书内的真实序号，来自调用方 order_chapters 后的位置），**不是**主键。
        # 前端下载报告时用它命名文件（"第 N 章"）；没有它就只能退回显示主键，那对用户是错的数字。
        "chapter_no": number,
        "chapter_title": chapter_display_title(chapter.title, number) if chapter else "（已删除）",
        "status": job.status,
        "outline": job.outline,
        "actual_words": job.actual_words,
        "attempt": job.attempt,
        "review_issues": json.loads(job.review_issues) if job.review_issues else None,
        "review_score": job.review_score,
        "summary": job.summary or "",
        "finished_at": job.finished_at.isoformat() if job.finished_at else None,
        "has_draft": bool(draft.strip()),
        "draft_chars": len(draft),
    }


@router.get("/projects/{project_id}/jobs")
async def list_jobs(project_id: int, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """章节任务列表（按显示顺序带章节号）。"""
    p = await _get_project(project_id, user, db)
    jobs = (
        (await db.execute(select(AiChapterJob).where(AiChapterJob.project_id == p.id)))
        .scalars()
        .all()
    )
    if p.novel_id is None:
        return []
    chapters = (
        (await db.execute(select(Chapter).where(Chapter.novel_id == p.novel_id))).scalars().all()
    )
    volumes = (
        (await db.execute(select(Volume).where(Volume.novel_id == p.novel_id))).scalars().all()
    )
    ordered = order_chapters(chapters, volumes)
    number_map = {c.id: i + 1 for i, c in enumerate(ordered)}
    chapter_map = {c.id: c for c in chapters}
    # 按章节显示顺序排
    jobs.sort(key=lambda j: number_map.get(j.chapter_id or 0, 99999))
    # 打开列表即顺手解锁卡死任务：否则这些行会永远转圈，用户束手无策
    now = utcnow()
    swept = await _sweep_stuck_jobs(db, p.id, now)
    if swept:
        jobs = (
            (await db.execute(select(AiChapterJob).where(AiChapterJob.project_id == p.id)))
            .scalars()
            .all()
        )
        jobs.sort(key=lambda j: number_map.get(j.chapter_id or 0, 99999))
    out = []
    for j in jobs:
        item = _job_out(j, chapter_map.get(j.chapter_id), number_map.get(j.chapter_id or 0, 0))
        item["stuck"] = job_is_stuck(j.status, j.started_at, now, active=j.id in ACTIVE_JOBS)
        item["stuck_minutes"] = (
            int((as_utc(now) - as_utc(j.started_at)).total_seconds() // 60)  # type: ignore[operator]
            if j.started_at and j.status == "writing"
            else 0
        )
        out.append(item)
    return out


# ================= 伏笔台账章龄追踪 + 统一状态文件更新 =================

HOOK_AGING_CHAPTERS = 8  # 8 章未推进 → 黄灯
HOOK_OVERDUE_CHAPTERS = 15  # 15 章未推进 → 红灯


async def _count_done_jobs(db: AsyncSession, project_id: int) -> int:
    result = await db.execute(
        select(func.count())
        .select_from(AiChapterJob)
        .where(AiChapterJob.project_id == project_id, AiChapterJob.status.in_(["done", "needs_fix"]))
    )
    return int(result.scalar() or 0)


def _stamp_plot_arcs(old_json: str, new_arcs: list, done_no: int) -> str:
    """伏笔台账维护 planted_chapter（种植章号）：
    新列表条目按 title 匹配旧台账继承戳记；匹配不到视为本章新埋。"""
    try:
        old = json.loads(old_json) if old_json else []
    except ValueError:
        old = []
    planted = {
        str(a.get("title", "")): a.get("planted_chapter")
        for a in old
        if isinstance(a, dict) and a.get("title")
    }
    out = []
    for a in new_arcs:
        if not isinstance(a, dict):
            continue
        if not isinstance(a.get("planted_chapter"), int):
            a["planted_chapter"] = planted.get(str(a.get("title", ""))) or done_no
        out.append(a)
    return json.dumps(out, ensure_ascii=False)[:4000]


def _hook_alerts(arcs_json: str, done_no: int) -> list[dict]:
    """超期伏笔：未回收且章龄超阈值。"""
    try:
        arcs = json.loads(arcs_json) if arcs_json else []
    except ValueError:
        arcs = []
    alerts = []
    for a in arcs:
        if not isinstance(a, dict):
            continue
        if str(a.get("status", "")).strip() == "已回收":
            continue
        planted = a.get("planted_chapter")
        if not isinstance(planted, int) or planted <= 0:
            continue
        age = done_no - planted
        if age >= HOOK_OVERDUE_CHAPTERS:
            level = "overdue"
        elif age >= HOOK_AGING_CHAPTERS:
            level = "aging"
        else:
            continue
        alerts.append(
            {
                "title": str(a.get("title", "")),
                "status": str(a.get("status", "")),
                "note": str(a.get("note", "")),
                "planted_chapter": planted,
                "age": age,
                "level": level,
            }
        )
    alerts.sort(key=lambda x: -x["age"])
    return alerts


def _hook_reminder_text(p: AiProject, done_no: int) -> str:
    """生成注入文本：超期伏笔提醒（最高优先级）。"""
    alerts = _hook_alerts(p.plot_arcs, done_no)
    if not alerts:
        return ""
    lines = "；".join(
        f"「{a['title']}」（{a['status']}，已 {a['age']} 章未推进）" for a in alerts[:5]
    )
    return (
        f"\n【伏笔提醒——以下伏笔/情节弧埋设过久，本章请尽量推进或回收】\n{lines}\n"
    )


async def _update_state_files(
    p: AiProject,
    chapter: Chapter,
    text: str,
    summary_llm: AIConfig,
    db: AsyncSession,
    include_particle: bool = False,
) -> bool:
    """定稿后增量更新状态文件（global_summary/character_state/plot_arcs[/particle_ledger]）。

    finalize 与 batch-run 共用。plot_arcs 自动维护 planted_chapter。
    失败返回 False，绝不抛错（不阻塞定稿）。
    """
    try:
        novel = await db.get(Novel, p.novel_id) if p.novel_id else None
        title = novel.title if novel else ""
        particle_part = (
            f"【现有资源账本】\n{p.particle_ledger or '（空）'}\n\n" if include_particle else ""
        )
        particle_field = (
            '  "particle_ledger": "资源账本纯文本：金钱/关键物品/等级数值当前状态（≤500 字）"\n'
            if include_particle
            else ""
        )
        prompt = (
            f"作品：《{title}》\n\n"
            f"【现有前情摘要】\n{p.global_summary or '（空——这是第一章）'}\n\n"
            f"【现有角色状态】\n{p.character_state or '（空）'}\n\n"
            f"【现有伏笔台账】\n{p.plot_arcs or '（空）'}\n\n"
            + particle_part
            + f"【刚完成的本章《{chapter.title or ''}》正文】\n{text[:4000]}\n\n"
            "请增量更新状态文件，输出 JSON（只输出 JSON）：\n"
            "{\n"
            '  "global_summary": "融合本章后的全书摘要（≤1200 字，保留旧关键情节，补本章进展）",\n'
            '  "character_state": [{"name": "角色名", "location": "所在", "goal": "当前目标", "condition": "状态", "change": "本章变化"}],\n'
            '  "plot_arcs": [{"title": "伏笔/情节弧", "status": "埋设中/推进中/已回收", "note": "本章进展"}],\n'
            + particle_field
            + "}\n只列活跃角色与未回收伏笔；已回收伏笔保留一条标记已回收；精炼、结构化。"
        )
        raw = await _chat_text(summary_llm, _SYSTEM, prompt, max_tokens=3000)
        state = _parse_json(raw)
        if not isinstance(state, dict):
            return False
        if state.get("global_summary"):
            p.global_summary = str(state["global_summary"])[:3000]
        if isinstance(state.get("character_state"), list):
            p.character_state = json.dumps(state["character_state"], ensure_ascii=False)[:4000]
        if isinstance(state.get("plot_arcs"), list):
            done_no = await _count_done_jobs(db, p.id)
            p.plot_arcs = _stamp_plot_arcs(p.plot_arcs, state["plot_arcs"], done_no)
        if include_particle and state.get("particle_ledger"):
            p.particle_ledger = str(state["particle_ledger"])[:1500]
        return True
    except Exception:  # noqa: BLE001
        return False


async def _recall_own_spec(p: AiProject, kc) -> str | None:
    """t5：确定性召回本书设定集——按标题精确匹配「北斗·{书名}·设定集」取第 1 篇，content 截 600。

    书名口径与 _do_kb_sync 完全共用 ai_extras._book_title（titles 首个非空 strip 串，
    兜底 seed_prompt[:20]）——上传与召回同源，带空白/异形 titles 也不会错位；
    只认 title 完全一致，防止搜到别的书。找不到 / 异常一律返回 None，绝不阻塞生成
    （mock 此函数即可单测）。
    """
    try:
        from .ai_extras import _book_title  # 延迟导入：ai_extras 顶层反向依赖本模块，防循环导入
        from .integrations import _xuanji_call

        spec = json.loads(p.book_spec_json or "{}")
        title = _book_title(p, spec)
        doc_title = f"北斗·{title}·设定集"
        docs = await _xuanji_call(kc, "kb.searchDocuments", {"query": doc_title})
        if not isinstance(docs, list):
            return None
        hit = next((d for d in docs if isinstance(d, dict) and d.get("title") == doc_title), None)
        if hit is None:
            return None
        full = await _xuanji_call(kc, "kb.getDocument", {"id": hit.get("id")})
        if isinstance(full, dict) and full.get("content"):
            return f"【本书设定集（璇玑同步，一致性最高优先）】\n《{full.get('title', doc_title)}》：{str(full['content'])[:600]}"
    except Exception:  # noqa: BLE001  知识库不可达不阻塞生成
        return None
    return None


# 逐章生成节点的手艺预算拆分：NODE_BUDGET["generate"] 是总额，
# 文风档案（实测数据）单独留一份，方法论卡吃剩下的。
_STYLE_TOOL_BUDGET = 1500


async def _chapter_skill_block(
    p: AiProject, novel: Novel, chapter: Chapter, db: AsyncSession, number: int
) -> tuple[str, list[dict]]:
    """本章的「手艺块」，返回 (文本, 本块各次注入的 record 列表)。

    为什么落在 `_assemble_context`：UI 逐章（`generate_chapter`）、夜跑
    （`nightly._generate_chapter`）、批量（`batch`）三条路径都调它，
    改这一处三条路径同步生效、不会出现 SSE 一套夜跑另一套的漂移。

    章号 `number` 由调用方传入（装配时已算好）：**黄金三章的开篇方法论只在
    第 1-3 章挂**，第 4 章起再注就是纯浪费 token。`number == 0` 表示本章
    不在有序列表里（新建/异常场景），按「不挂开篇卡」处理并在 record 留痕。

    record 必须回传（评审 M-7）：t3 要把「这一章注了哪张卡、多少字、有没有被截」
    落进 `AiChapterJob.skill_wire_json`。先前只回 str、两条 record 丢在
    `_rec1`/`_rec2` 局部变量里，等于可观测性在正文路径上天生缺一个节点。
    """
    # 技能是增强、不是依赖（评审 M-6 / 规格 S9）：本函数每章都跑，t2b 还新增了一次
    # DB 读（novel_texts）。卡包损坏、文件读取失败、DB 抖动都不能让整章生成失败。
    # 结构化节点那条路径有 `_wire_skill` 的 try/except 兜底，这里必须同构，
    # 否则两条路径安全等级不一致——反而是正文主链路更脆。
    try:
        return await _build_chapter_skill_block(p, novel, chapter, db, number)
    except Exception as exc:  # noqa: BLE001 - 刻意兜住一切：宁可少注手艺，不可断正文
        logger.warning("本章手艺块装配失败，跳过注入：%s", str(exc)[:200])
        return "", [skillwire.blank_record("generate", notes=("装配异常，未注入",))]


async def _build_chapter_skill_block(
    p: AiProject, novel: Novel, chapter: Chapter, db: AsyncSession, number: int
) -> tuple[str, list[dict]]:
    from .skills import novel_texts

    slugs: list[str] = ["chapter-hook-crafter"]
    if 1 <= number <= 3:
        slugs.append("opening-crafter")

    blocks: list[str] = []
    records: list[dict] = []

    # 预算按 node 总额**封顶拆分**：文风档案至多占 1/4（且不超过 _STYLE_TOOL_BUDGET），
    # 方法论卡拿剩下的。此前写成 `max(total - style, 1000)` 这种带下限的减法，
    # node 预算被调小后会出现「两半之和 > 总额」——封顶就名存实亡（评审变异 V7 全绿暴露的洞）。
    total_budget = max(int(skillwire.NODE_BUDGET.get("generate", 0)), 400)
    style_budget = min(_STYLE_TOOL_BUDGET, max(total_budget // 4, 100))
    card_budget = total_budget - style_budget

    # 字数口径随目标走：没设目标时**绝口不提**下限——
    # 提了就是凭空造约束（test_fix8_wordcount 的 test_no_target_stays_silent 守这条）。
    gen_notes: list[str] = list(_WIRE_NOTES.get("generate", ()))
    if p.target_chapter_words:
        gen_notes.append(
            "字数按上面标注的硬下限判定：写不够比写超更严重，"
            "但剧情完整优先，不在情节中段强行收尾，也不许注水凑字"
        )

    # ① 方法论卡（带手册正文）
    text, rec1 = skillwire.inject(
        "generate",
        task="写下一章正文",
        slugs=tuple(slugs),
        extra_notes=tuple(gen_notes),
        max_total_chars=card_budget,
    )
    records.append(rec1)
    if text.strip():
        blocks.append(text)

    # ② 文风档案：**只注实测数据，不注手册**。
    #    style-fingerprint 的手册教「如何建立文风档案」，那是行为指令；
    #    逐章生成要的是「这本书现在文风长什么样」这个事实——两者混进同一个
    #    prompt，模型会转去执行建档流程而不是按档案续写。
    #    limit=10 而非默认 40：本函数每章都跑一次 × 数百章，DB 读取必须克制。
    style_text, rec2 = skillwire.inject(
        "generate",
        slugs=("style-fingerprint",),
        mode="tool_only",
        chapters=await novel_texts(db, novel.id, limit=10),
        max_total_chars=style_budget,
    )
    records.append(rec2)
    if style_text.strip():
        blocks.append(style_text)

    if not blocks:
        return "", records
    return (
        "【本章手艺参考（方法论与实测数据，须遵循；与上方设定/角色卡冲突时以设定为准）】\n"
        + "\n\n".join(blocks),
        records,
    )


async def _assemble_context(
    p: AiProject,
    novel: Novel,
    chapter: Chapter,
    job: AiChapterJob,
    db: AsyncSession,
    include_skill: bool = True,
    wire_sink: list | None = None,
    must_resolve: list | None = None,
) -> str:
    """上下文预算制组装（§3.1）：立项 + 状态文件三件套 + 角色卡 + 最近 N 章 + 本章任务。"""
    parts = [f"作品：《{novel.title}》"]
    spec = json.loads(p.book_spec_json or "{}")
    if spec:
        brief = {k: spec.get(k) for k in ("genre", "time", "place", "theme", "tone", "pov", "premise") if spec.get(k)}
        parts.append("立项设定：" + json.dumps(brief, ensure_ascii=False))
    if p.style_notes:
        parts.append(f"风格要求：{p.style_notes}")

    # 角色卡（全量，≤10 个角色各 150 字）
    chars = (
        (await db.execute(select(Character).where(Character.novel_id == novel.id).limit(10)))
        .scalars()
        .all()
    )
    if chars:
        parts.append("角色卡：" + "；".join(f"{c.name}（{c.role}）：{(c.description or '')[:150]}" for c in chars))

    # 状态文件三件套（每章定稿后更新）
    if p.global_summary:
        parts.append(f"前情摘要：{p.global_summary}")
    if p.character_state:
        parts.append(f"角色当前状态：{p.character_state}")
    if p.plot_arcs:
        parts.append(f"伏笔台账：{p.plot_arcs}")
        # 超期伏笔提醒（章龄追踪，埋太久的钩子强制推进）
        done_no = await _count_done_jobs(db, p.id)
        reminder = _hook_reminder_text(p, done_no)
        if reminder:
            parts.append(reminder.strip())

    # 最近 N 章原文（默认 2 章，每章取末尾 2500 字——接最近的情节）
    chapters = (
        (await db.execute(select(Chapter).where(Chapter.novel_id == novel.id))).scalars().all()
    )
    volumes = (
        (await db.execute(select(Volume).where(Volume.novel_id == novel.id))).scalars().all()
    )
    ordered = order_chapters(chapters, volumes)
    idx = next((i for i, c in enumerate(ordered) if c.id == chapter.id), None)

    # 最近十章记忆卡（每章定稿时的 150 字剧情摘要——防前言不搭后语的滚动记忆）
    done_jobs = (
        (
            await db.execute(
                select(AiChapterJob).where(
                    AiChapterJob.project_id == p.id,
                    AiChapterJob.status.in_(["done", "needs_fix"]),
                    AiChapterJob.summary != "",
                )
            )
        )
        .scalars()
        .all()
    )
    if done_jobs:
        order_map = {c.id: i + 1 for i, c in enumerate(ordered)}
        cards = sorted(
            (j for j in done_jobs if j.chapter_id in order_map),
            key=lambda j: order_map[j.chapter_id],
        )[-10:]
        if cards:
            lines = [f"第{order_map[j.chapter_id]}章：{j.summary[:150]}" for j in cards]
            parts.append("【最近章节记忆卡（保持剧情连贯，不得矛盾）】\n" + "\n".join(lines))

    # 璇玑集成配置行只查一次，供下面两段共用（本书设定集确定性注入 / kb_query 泛搜）——
    # 原先两段各查一次同表同行；查询失败静默降级为 None，知识库不可达绝不阻塞生成。
    # 位置定在这里（而非函数第一行）是为了不改变既有 execute 调用次序：本仓库有按
    # 调用顺序吐结果的假 DB 测试（如 test_fix8_wordcount 的 SeqDB），前插一次查询会
    # 整体错位。语义等价：两段消费者仍共用这一次查询结果。
    try:
        kc = (
            (await db.execute(select(IntegrationConfig).where(IntegrationConfig.user_id == p.user_id)))
            .scalars()
            .first()
        )
    except Exception:  # noqa: BLE001
        kc = None

    # 本书设定集确定性注入（t5：不依赖搜索命中，生成上下文必含本书最新设定集；失败静默不影响生成）
    try:
        if kc and kc.xuanji_url:
            own = await _recall_own_spec(p, kc)
            if own:
                parts.append(own)
    except Exception:  # noqa: BLE001  知识库不可达不阻塞生成
        pass

    # 璇玑知识库参考资料（项目配置了 kb_query 才启用；失败静默不影响生成）
    if p.kb_query:
        try:
            from .integrations import _xuanji_call

            if kc and kc.xuanji_url:
                docs = await _xuanji_call(kc, "kb.searchDocuments", {"query": p.kb_query})
                if isinstance(docs, list) and docs:
                    snippets = []
                    for d in docs[:2]:
                        full = await _xuanji_call(kc, "kb.getDocument", {"id": d.get("id")})
                        if isinstance(full, dict) and full.get("content"):
                            snippets.append(f"《{full.get('title', '')}》：{str(full['content'])[:600]}")
                    if snippets:
                        parts.append("【参考资料（璇玑知识库，仅供一致性参考）】\n" + "\n\n".join(snippets))
        except Exception:  # noqa: BLE001  知识库不可达不阻塞生成
            pass
    if idx is not None and idx > 0:
        n_recent = max(1, p.context_recent_chapters)
        recent = [c for c in ordered[:idx] if strip_html(c.content).strip()][-n_recent:]
        # 用户手动加选的章节（91Writing 模式）
        try:
            extra_ids = {int(x) for x in json.loads(p.context_extra_chapters or "[]")}
        except (ValueError, TypeError):
            extra_ids = set()
        extra = [c for c in ordered[:idx] if c.id in extra_ids and c not in recent]
        for c in extra + recent:
            number = next((i + 1 for i, x in enumerate(ordered) if x.id == c.id), 0)
            text = strip_html(c.content).strip()
            parts.append(f"【{chapter_display_title(c.title, number)}】正文（节选结尾）：\n{text[-2500:]}")

    # 本章任务
    number = next((i + 1 for i, c in enumerate(ordered) if c.id == chapter.id), 0)
    # 手艺块放在「本章任务」**之前**：任务指令贴近生成点，遵从率最高，
    # 方法论与实测数据属于背景，前置才读得到、又不抢占指令位置。
    # include_skill=False 供 diagnose_job 使用——它只为量 ctx_chars，
    # 注进 6,500 字卡块会让诊断体积虚增、结论被卡内容污染。
    if include_skill:
        skill_block, skill_records = await _chapter_skill_block(p, novel, chapter, db, number)
        if wire_sink is not None:
            # 可选出参：夜跑/批量按位置调用、不传，行为完全不变（S1 零改动约束）。
            # t3 落库时由调用方传一个列表进来接走 record。
            wire_sink.extend(skill_records)
        if skill_block:
            parts.append(skill_block)
        # t3：章级观测落库（D2/D3）。UI（generate_chapter._prepare）/ 夜跑 / 批量
        # 三条正文路径都经本函数拿手艺块，在唯一共用点落库 = 结构性防漂移——
        # 未来第四条路径不可能漏接。_save_job_wire 绝不抛、不 commit，
        # 沿用调用方函数里已有的提交路径。
        _save_job_wire(job, skill_records)
    # 批次五 t4：本章必收伏笔注入——位置在该书上下文之后、正文指令（task）之前，
    # 指令贴近生成点遵从率最高。缺省 None 与空列表都不注入：夜跑（nightly）/批量
    # （batch）/分段接力（chapter_stages）按位置调用不传此参，行为与从前完全一致；
    # 必收项只有 UI 逐章生成有勾选入口，天然不该出现在无人值守路径上。
    if must_resolve:
        lines = ["本章必须回收以下伏笔（务必在正文中自然揭开，不要生硬）："]
        for i, fs in enumerate(must_resolve, 1):
            lines.append(f"{i}. 《{fs.title}》：{fs.content}")
            if fs.resolution_note:
                lines.append(f"   推进备注：{fs.resolution_note}")
        parts.append("\n".join(lines))
    task = f"现在请写{chapter_display_title(chapter.title, number)}。"
    if job.outline:
        task += f"\n本章大纲：{job.outline}"
    # FIX-8A：字数下限口径（单章 generate / 夜跑 / 批量三条路径都经这里，一处硬化全覆盖）
    task += word_floor_instruction(p.target_chapter_words or 0)
    task += "\n直接输出正文（纯文本，段落之间空一行），不要输出章节标题、不要任何解释。"
    parts.append(task)
    return "\n\n".join(parts)


def _text_to_html(text: str) -> str:
    """AI 输出纯文本 → Tiptap HTML（空行分段，段内换行转 <br>）。"""
    esc = lambda s: s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")  # noqa: E731
    return "".join(
        f"<p>{esc(p.strip()).replace(chr(10), '<br>')}</p>"
        for p in re.split(r"\n{2,}", text)
        if p.strip()
    )


def _continuation_prompt(written: str, target_words: int, have_words: int) -> str:
    """FIX-8A 补足轮的续写 prompt（流式与非流式共用同一口径）。"""
    return (
        "【衔接续写】以下是本章已写出的正文（截尾展示）：\n"
        f"{written[-3000:]}\n\n"
        f"已写约 {have_words} 字，离本章硬性下限还差一些。请从当前情节自然衔接继续写"
        f"（不要重复已有内容、不要复述前文），使全章不少于 {target_words} 字（硬下限）；"
        "保持人物、时间线与文风一致，只输出续写正文，不要章节标题、不要任何解释。"
    )


async def _ensure_min_words(
    config: AIConfig,
    system: str,
    text: str,
    target_words: int,
    max_tokens: int = 16000,
    usage_sink: dict | None = None,
) -> str:
    """FIX-8A（夜跑/批量路径）：生成后字数低于硬下限 → 流式续写一轮并拼接。

    章节字数是最低线，只能上浮。规则：
    - 已达标 / 已超 2 倍上限 / 未设目标 → 原样返回（不烧 token）；
    - 续写走 _chat_text（其内部向上游请求流式并累积 delta，治 524 的成果不回退）；
    - 续写失败 / 空产出 → 保留现状（不算失败，绝不把异常抛进夜跑主链）；
    - usage_sink（复评顺手 5）：传入 dict 时精确回填补足轮 token 用量，调用方
      并入 _record_usage——补足轮不再漏计。
    调用顺序必须是「先补足、再改写、再拆分」。
    """
    if not target_words or target_words <= 0 or not text:
        return text
    have = count_words(text)
    if have >= target_words or have >= target_words * 2:
        return text
    prompt = _continuation_prompt(text, target_words, have)
    try:
        more = (
            await _chat_text(config, system, prompt, max_tokens=max_tokens, usage_sink=usage_sink)
        ).strip()
    except Exception as exc:  # noqa: BLE001  补足失败保留现状
        logger.warning("字数补足失败（下限 %s 字，实得 %s 字，job 不详）：%s", target_words, have, str(exc)[:200])
        return text
    if not more:
        return text
    logger.info("字数补足完成：%s 字 → %s 字（下限 %s）", have, count_words(text + more), target_words)
    return (text.rstrip() + "\n\n" + more).strip()


class GenerateIn(BaseModel):
    instruction: str = Field(default="", max_length=500)  # 重写指示（整章重生成时注入）
    # 批次五 t4：本章必收伏笔的 id 集合（前端「本章回收伏笔」勾选区随生成请求携带）。
    # 缺省 / 空列表 = 行为与从前完全一致（向后兼容）；上限 10 与上下文注入面一致。
    resolve_foreshadowing_ids: list[int] = Field(default_factory=list, max_length=10)


@router.post("/projects/{project_id}/jobs/{job_id}/generate")
async def generate_chapter(
    project_id: int,
    job_id: int,
    data: GenerateIn | None = None,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """SSE 流式生成一章正文。job → writing；内容由客户端收集后走 finalize 落库。

    「先回包、再干活」（本轮最关键的加固）：过去这里在**返回响应对象之前**串行做了
    _pick_config + _assemble_context（DB 查询 + 璇玑知识库召回，超时 30s）+ db.commit()，
    响应头被这段耗时压着不下发，客户端于是看到「HTTP 200 + text/event-stream + 0 字节」，
    前端只能报「连接在模型返回第一个字之前被切断了」。现在：
      1. 只保留廉价守卫（项目状态 / job / chapter 存在性 → 仍是 400 / 404）；
      2. 昂贵准备搬进流内的 prepare()，connected 事件与响应头抢先下发；
      3. 准备或上游任何环节失败都由 on_error 把任务落到 failed 并写 last_error，
         绝不把 job 永远留在 writing 让界面转圈。
    """
    p = await _get_project(project_id, user, db)
    if p.status != "writing":
        raise HTTPException(400, f"当前状态 {p.status} 不能生成正文（请先完成大纲）")
    if p.novel_id is None:
        raise HTTPException(400, "项目未关联小说")
    job = await db.get(AiChapterJob, job_id)
    if job is None or job.project_id != p.id or job.chapter_id is None:
        raise HTTPException(404, "章节任务不存在")
    chapter = await ensure_chapter_in_project(p, job.chapter_id, db)  # u0a：共享归属入口
    novel = await db.get(Novel, p.novel_id)
    assert novel is not None

    # 批次五 t4：本章必收伏笔——校验与取数都放在 SSE 流开之前（HTTPException 422
    # 与本端点既有守卫同一风格、同一返回路径，绝不把半截流丢给前端）。查出的行当场
    # 抽成纯值 SimpleNamespace 闭包携带（FIX-3：响应体阶段不许再碰请求级会话）。
    # 内容**不截断**：必收项区别于普通未回收列表的 120 字截断，模型要看到完整原文。
    must_resolve: list[SimpleNamespace] = []
    for fid in data.resolve_foreshadowing_ids if data else []:
        fs = await db.get(Foreshadowing, fid)
        if fs is None:
            raise HTTPException(422, f"伏笔不存在：id={fid}，请刷新设定页后重试")
        if fs.novel_id != novel.id:
            raise HTTPException(422, f"伏笔 id={fid}（{fs.title}）不属于本书，不能安排在本章回收")
        must_resolve.append(
            SimpleNamespace(title=fs.title, content=fs.content, resolution_note=fs.resolution_note)
        )

    from .ai import _stream_openai

    system = (
        _SYSTEM
        + "你正在执行整章正文写作任务。要求：中文网文风格，段落短小（手机阅读友好），"
        "对话生动，章末留钩子。严格遵守角色卡与状态文件的一致性。"
        # t5①：界面正文写作此前**独缺**反 AI 腔规则（nightly.py:151 / batch.py:587 都有），
        # 于是界面写出来的章 AI 味更重——「同一功能三处实现、行为不同」第 13 条老账。
        # 规则**只导入不重抄**：抄一份就成了第三份会各自漂移的副本（守卫见 test_smallfixes.py）。
        + ANTI_LLM_RULES
    )
    instruction = data.instruction.strip() if data and data.instruction.strip() else ""
    # FIX-3：闭包只捕主键。响应体阶段（流已开跑）不许再碰请求级会话。
    project_pk, novel_pk, chapter_pk, job_pk = p.id, novel.id, chapter.id, job.id
    # FIX-8A：字数目标与 system 在请求期取定（响应体阶段不再摸 ORM）；config_box 由
    # _prepare 流内填充，供补足轮复用同一次生成的模型配置。
    chapter_target_words = p.target_chapter_words or 0
    topup_system = system
    config_box: list = []

    async def _prepare():
        """流内准备：选模型 → 组装上下文 → 任务转 writing 落库，返回 (config, messages)。

        _pick_config 也算一次 DB 往返（且可能回落到默认配置再查一次），一并挪进来，
        保证首字节不被任何准备工作挡住。

        **为什么这里另开会话，不用 `db`**：``db`` 是 Depends(get_db) 的请求级会话，
        生命周期归依赖栈管。当前版本恰好把 yield 依赖的退出放在响应体发完**之后**，
        所以蹭它"看起来能用"；但 requirements 只写 fastapi>=0.115 不锁版本，而 0.106
        正是把"退出挪到发响应之前"当破坏性变更动过的那版。一旦版本回摆，响应体阶段
        拿到的就是已关闭的会话——症状从「首字慢」升级成「流一切正常、状态永远不落库」，
        更难查。自持 SessionLocal 才是与框架版本无关的写法（同 routers/ai.py 的
        _save_assistant_reply）。
        """
        async with SessionLocal() as s:
            proj = await s.get(AiProject, project_pk)
            chapter_row = await s.get(Chapter, chapter_pk)
            job_row = await s.get(AiChapterJob, job_pk)
            novel_row = await s.get(Novel, novel_pk)
            if proj is None or chapter_row is None or job_row is None or novel_row is None:
                raise HTTPException(404, "生成准备阶段：项目/章节/任务已不存在（可能刚被删除）")
            config = await _pick_config(user, s, proj.chapter_llm)
            config_box.append(config)  # FIX-8A：补足轮复用本配置
            # t4：must_resolve 由端点守卫段校验后以纯值闭包传入（流内不碰请求级会话）。
            # 空列表走**原调用形状**（不传关键字）：调用点本身向后兼容——既有测试替身
            # 与夜跑/批量等按位置调用方对新增参数零感知，空路径连关键字都不出现。
            if must_resolve:
                context = await _assemble_context(
                    proj, novel_row, chapter_row, job_row, s, must_resolve=must_resolve
                )
            else:
                context = await _assemble_context(proj, novel_row, chapter_row, job_row, s)
            if instruction:
                context += f"\n\n【作者重写指示（最高优先级，务必遵守）】\n{instruction}"

            job_row.status = "writing"
            job_row.attempt += 1
            job_row.started_at = utcnow()  # 与 writing 成对写：卡死判定靠它，缺了就误判
            await s.commit()
            return config, [
                {"role": "system", "content": system},
                {"role": "user", "content": context},
            ]

    async def _on_error(message: str) -> None:
        """失败善后：状态必须离开 writing（与 /fail 端点同一套语义与文案口径）。

        同样自持会话；而且这段必须**在把 error 事件发给前端之前**跑完（见
        routers/ai.py 的 settle）——客户端一撤，生成器停在 yield 上，排在后面的
        善后永远不会执行（评审 FIX-1 实测的洞）。
        """
        info = classify_failure(message)
        logger.warning("逐章生成失败（job=%s，code=%s）：%s", job_pk, info.code, message[:300])
        try:
            async with SessionLocal() as s:
                job_row = await s.get(AiChapterJob, job_pk)
                if job_row is None:
                    return
                job_row.status = "failed"
                job_row.last_error = message[:2000]
                job_row.last_error_code = info.code
                await s.commit()
        except Exception:  # noqa: BLE001  善后写库失败不能把 SSE 也带崩
            logger.exception("逐章生成善后写库失败（job=%s）", job_pk)

    # A3：额度按本章目标字数现算（含推理预留，夹在官方建议线与可配上限之间）。
    # 不传预算 = 不限长，思维链模型会把预算吃光后正文 0 字；写死 16000 又对推理模型不够
    # （线上 502 的成因，见 docs §19）。
    resp = await _stream_openai(
        None, None, prepare=_prepare, on_error=_on_error, max_tokens=budget_for_words(chapter_target_words)
    )
    # 包一层登记：生成期间登记、客户端一断开就注销，避免自动解锁误伤正在生成的章节。
    # 必须**先把原迭代器取出来**再换包：把 resp 直接传进去时，包装器过去是在迭代
    # 那一刻才惰性读 inner.body_iterator，而那时它已被换成包装器自己 → 迭代自己 →
    # 首次 anext 抛 RuntimeError: anext(): asynchronous generator is already running
    # → 响应头已发、正文零字节，正是前端那句「模型返回第一个字之前被切断」的字面
    # 现场（2026-09-30 Zeabur 日志实证，逐章生成 100% 失败、与所选模型无关）。
    inner = resp.body_iterator
    # FIX-7：sink 收集「已发给客户端的正文」，包装层收尾时落 draft_text（三路径兜底）
    draft_sink: list[str] = []
    # FIX-8A：补足生成器在内层（紧跟原始流），登记/草稿包装在最外层——
    # 草稿收到「正文+补足」全文；补足期间 ACTIVE_JOBS 登记不松（不许被卡死扫描捞走）。
    # 重绑定 inner（sse_hardening 的 AST 守卫要求包装调用点传「换包前取出的 inner 迭代器」，
    # 补足生成器同样是换包前的迭代器，满足守卫语义）。
    inner = _topup_stream(inner, job_pk, chapter_target_words, config_box, system=topup_system)
    resp.body_iterator = _track_active_stream(inner, job.id, draft_sink)
    return resp


class FailIn(BaseModel):
    error: str = Field(default="", max_length=2000)


@router.post("/projects/{project_id}/jobs/{job_id}/fail")
async def mark_job_failed(
    project_id: int,
    job_id: int,
    data: FailIn,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """前台流式生成失败时由前端回写原因。

    SSE 的错误事件只有前端能看到，若不回写，服务端只剩一个 status=failed，
    用户事后完全无法知道失败原因（本次修复的核心问题）。
    """
    p = await _get_project(project_id, user, db)
    job = await db.get(AiChapterJob, job_id)
    if job is None or job.project_id != p.id:
        raise HTTPException(404, "章节任务不存在")
    info = classify_failure(data.error)
    job.status = "failed"
    job.last_error = (data.error or "")[:2000]
    job.last_error_code = info.code
    await db.commit()
    return {"ok": True, "reason": info.as_dict()}


@router.get("/projects/{project_id}/jobs/{job_id}/diagnose")
async def diagnose_job(
    project_id: int,
    job_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """诊断本章为什么失败/该改什么：失败分类 + 本次会送出的上下文规模。

    上下文规模很有用——后期章节失败常因上下文膨胀，这里直接给出字符数与
    估算 token，用户不用猜。
    """
    p = await _get_project(project_id, user, db)
    job = await db.get(AiChapterJob, job_id)
    if job is None or job.project_id != p.id:
        raise HTTPException(404, "章节任务不存在")

    ctx_chars = 0
    ctx_error = ""
    if job.chapter_id is not None:
        # u0a：诊断路径的归属判据收敛到共享入口 ensure_chapter_in_project（旧写法
        # 在此内联复制了一份弱判据——`any(j.id == job.id ...)` 在 job.project_id 已
        # 校验后恒真，等于没判；裸 db.get(Chapter,...) 正是本族泄露点）。
        # 🔴 碧霄裁决（u0a 二轮）：**拒绝一律 404**，与本族其余 8 处调用点同形。
        # 曾实现过「200 信息页 + ctx_chars=0」形状，被驳回，理由记录在此以免复发：
        #   ① "200 但内容为空"对调用方撒谎——越权请求看起来成功，前端无法区分
        #      "没素材"与"没权限"；② ctx_chars==0 是数值断言，将来被放宽成
        #      "<=阈值"泄露就静默回来；状态码断言放宽不了；③ 一族两种形状，
        #      给后来人留"哪种才对"的争论。
        # orphan（chapter_id 为 NULL）仍走下方信息页形状——那不是越权，是无出路
        # 提示，orphan_hint 契约不动。
        chapter = await ensure_chapter_in_project(p, job.chapter_id, db)
        novel = await db.get(Novel, p.novel_id) if p.novel_id is not None else None
        if novel is not None:
            try:
                # 诊断只为量上下文体积：关掉手艺注入，否则 6,500 字卡块会
                # 虚增 ctx_chars（触发误判「上下文过大」）并污染诊断结论。
                ctx = await _assemble_context(p, novel, chapter, job, db, include_skill=False)
                ctx_chars = len(ctx)
            except Exception as exc:  # noqa: BLE001  诊断本身不该抛错
                ctx_error = f"{exc.__class__.__name__}: {exc}"[:200]

    info = classify_failure(job.last_error)
    # 失去关联章节的任务（章节被删过 → FK ondelete SET NULL）永远生成不了：
    # generate 端点会直接 404「章节任务不存在」，这是用户完全没有出路的死结。
    orphan = job.chapter_id is None
    return {
        "status": job.status,
        "attempt": job.attempt,
        "last_error": job.last_error,
        "orphan": orphan,
        "orphan_hint": (
            "该任务已失去关联章节（原章节可能被删除或重建过），因此每次生成都会 404。"
            "重试没用——请删除这个任务，再在章节列表里为对应章节重新建任务。"
            if orphan
            else ""
        ),
        "reason": info.as_dict() if job.last_error else None,
        # 中文按 ~1.5 字/token 粗估，只作量级参考
        "context_chars": ctx_chars,
        "context_tokens_est": int(ctx_chars / 1.5),
        "context_error": ctx_error,
        "own_configs": {
            "chapter_llm": p.chapter_llm or "(跟随默认)",
            "summary_llm": p.summary_llm or "(跟随默认)",
            "review_llm": p.review_llm or "(跟随默认)",
        },
        # 正文这一步实际会用哪个配置/模型（含「回退到默认」的实情）
        "effective_chapter": await _effective_route(user, db, p.chapter_llm),
    }


# 本进程内正在流式生成的任务（job_id → 开始时间）。自动解锁必须避开它们：
# 一个长章节在慢模型上可能跑十几分钟，那不是卡死。
ACTIVE_JOBS: dict[int, float] = {}


@asynccontextmanager
async def track_active_job(job_id: int):
    """登记「本进程此刻正在为该任务跑生成」，退出时（正常/报错/断开）一律注销。

    为什么要单独有这件：过去只有逐章 SSE 端点通过 _track_active_stream 登记，
    批量连跑（batch_run）与夜跑（nightly._generate_one）一条都不登记——那两个地方
    一章最坏要等两轮 15 分钟的上游读超时，**设计上就会超过卡死阈值**，于是自动解锁
    把正在正常生成的章节当成尸体捞回 pending 并盖一句「生成中断」，流跑完又写 done，
    同一行状态被两个写入方来回踩。登记与「怎么发字节」无关，所以做成上下文管理器：
    循环前进入、finally 退出，三条路径共用一套语义。
    """
    import time as _time

    ACTIVE_JOBS[job_id] = _time.time()
    try:
        yield
    finally:
        ACTIVE_JOBS.pop(job_id, None)


def _collect_stream_content(chunk: object, sink: list[str]) -> None:
    """从 SSE 原始帧里抠出正文增量，追加进 sink（FIX-7 草稿累积用）。

    只认 ``data: {"content": ...}`` 帧：connected/model/error/done/keepalive
    都没有 content 键，天然不会被混进草稿。chunk 可能是 str 或 bytes（测试桩
    两种都吐过），一行里也可能挤了多帧——逐行解析与前端 events_of 同一姿势。
    """
    if isinstance(chunk, (bytes, bytearray)):
        chunk = chunk.decode("utf-8", "ignore")
    if not isinstance(chunk, str) or not chunk:
        return
    for line in chunk.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            frame = json.loads(payload)
        except ValueError:
            continue
        if isinstance(frame, dict):
            delta = frame.get("content")
            if isinstance(delta, str) and delta:
                sink.append(delta)


def _sse_frame_kinds(chunk: object) -> dict:
    """结构化判帧（FIX-8 复评必修 1）：解析 chunk 里的 SSE 帧，按键返回标志。

    为什么不能用子串判断：正文 delta 里含 ``她说"done`` 时，帧字节是
    ``data: {"content": "她说\\"done"} ``——子串 ``"done`` 恰好命中 → 整帧被当
    done 吞掉（客户端静默丢字、done.chars 对不上实收）；``"error`` 跨界同理会把
    内容帧误判成失败帧，让该章永不补足。修法与 _collect_stream_content 同一姿势：
    逐行 json.loads 出 dict 后**按键**判断，解析失败的残帧一律视为「非控制帧」
    （透传，绝不静默丢）。
    """
    kinds = {"done": False, "error": False, "stage": False}
    if isinstance(chunk, (bytes, bytearray)):
        chunk = chunk.decode("utf-8", "ignore")
    if not isinstance(chunk, str) or not chunk:
        return kinds
    for line in chunk.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            frame = json.loads(payload)
        except ValueError:
            continue
        if isinstance(frame, dict):
            if "done" in frame:
                kinds["done"] = True
            if "error" in frame:
                kinds["error"] = True
            if "stage" in frame:
                kinds["stage"] = True
    return kinds


async def _save_job_draft(job_id: int, text: str) -> None:
    """草稿落库（FIX-7）：累积正文非空才覆盖写 draft_text 并 commit；空则不动。

    为什么自持 SessionLocal：与 _prepare/_on_error 同一道理由——收尾可能发生在
    客户端断开（GeneratorExit）里，请求级会话随时可能已关闭，自持会话才与
    框架版本无关。草稿是自救数据：写库失败只记日志，绝不影响流收尾。
    """
    if not text.strip():
        return
    try:
        async with SessionLocal() as s:
            job_row = await s.get(AiChapterJob, job_id)
            if job_row is None:
                return
            if job_row.status == "done":
                # 窄窗竞态守卫（FIX-7 复评）：用户在「停止生成」后几十毫秒内点了定稿，
                # 断连收尾的草稿落库可能晚于 finalize 的最终 commit——不许把旧草稿
                # 盖回已定稿的 done 行（正文已入书稿，草稿无意义）。
                return
            job_row.draft_text = text
            job_row.draft_updated_at = utcnow()
            await s.commit()
    except Exception:  # noqa: BLE001  草稿写库失败不能把流收尾也带崩
        logger.exception("草稿落库失败（job=%s）", job_id)


def _track_active_stream(iterator, job_id: int, content_sink: list[str] | None = None):
    """把响应体迭代器包一层「生成期间登记」。参数**必须是迭代器本身**。

    content_sink（FIX-7）：传入 list 时，包装器把每个发往客户端的 SSE 帧里的
    正文增量累积进去，并在 finally（正常结束/报错/断开三条路径都会走到）里把
    非空累积写进 ai_chapter_jobs.draft_text——前台生成的正文从此不再只活在
    浏览器内存里。不传（batch/nightly 等既有调用）行为与从前完全一致。

    传响应对象一律 TypeError，不做兼容（评审 FIX-4.2）：过去那句
    `resp.body_iterator = _track_active_stream(resp, job.id)`（2026-09-30 Zeabur 线上）
    让包装器在**迭代那一刻**才惰性读 inner.body_iterator，而那时它已经被换成包装器
    自己 → 迭代自己 → RuntimeError: anext(): asynchronous generator is already running
    → 响应头已发、正文零字节，逐章生成 100% 失败（与模型、代理、首字速度都无关）。
    现在先在调用点取好 inner，本函数只收迭代器；宁可当场报错，也绝不悄悄把流变空。
    """
    if hasattr(iterator, "body_iterator"):
        raise TypeError(
            "_track_active_stream 需要被包装的迭代器本身（resp.body_iterator），"
            "不是响应对象——那会让包装器迭代它自己（2026-09-30 线上 0 字节事故）"
        )

    async def tracked():
        async with track_active_job(job_id):
            try:
                async for chunk in iterator:
                    if content_sink is not None:
                        _collect_stream_content(chunk, content_sink)
                    yield chunk
            finally:
                # FIX-7 草稿抢救（三条收尾路径都经过这里）：正常结束 / 报错退出 /
                # 客户端断开（GeneratorExit 砸在 yield 上），已 yield 出去的字节
                # 都已进 sink。必须在关内层流**之前**落库——万一 aclose 卡住，
                # 草稿已经保住；空 sink 则什么都不动（旧草稿原样保留）。
                if content_sink is not None and content_sink:
                    # 宽兜到 BaseException：断开场景里 finally 正在传播 GeneratorExit，
                    # 这里的异常若不接住会把它**替换**掉（流收尾直接变成异常退出）。
                    # _save_job_draft 内部已自兜一层，这是包装器侧的最后防线。
                    try:
                        await _save_job_draft(job_id, "".join(content_sink))
                    except BaseException as exc:  # noqa: BLE001
                        logger.debug("草稿落库异常（job=%s）：%s", job_id, exc)
                # 断开时把内层流一起关掉：否则 _stream_openai 的帧停在 await 上，它的 pump
                # 任务（正等上游，超时最长 15 分钟）会继续占用连接与上游配额。
                # 必须在 aclose 返回前同步关掉，不能指望 async-generator 的 GC 终结器
                # ——服务端事件循环不关，那条残留任务就一直挂着（第 1 轮实测过 20s 挂起）。
                # aclose 失败不能盖掉原始异常（GeneratorExit / 真实错误），只记日志。
                aclose = getattr(iterator, "aclose", None)
                if aclose is not None:
                    try:
                        await aclose()
                    except BaseException as exc:  # noqa: BLE001  包括 GeneratorExit
                        logger.debug("关闭内层流失败（job=%s）：%s", job_id, exc)

    return tracked()


# FIX-8A：UI 流式补足的轮数上限（两轮后仍不足保留现状并记日志，不算失败、不许死循环）
TOPUP_MAX_ROUNDS = 2


async def _topup_stream(iterator, job_id: int, target_words: int, config_box: list, system: str = ""):
    """FIX-8A（UI 流式路径）：正文补足生成器——内层流结束后按累积字数决定续写轮。

    帧协议契约（前端零改动就能看到正文继续往下写）：
    - 续写轮只透传 ``{"content": …}`` 帧（形状与首段完全一致），connected/model/done
      帧一律拦下——前端绝不能看到第二次握手或提前的 done；
    - 内层流的 done 帧拦下不透传，由本层最后统一发一帧（chars 汇总正文+补足两段）；
    - 内层 error 帧 → 原样透传且不补足（保持旧收尾形状：error 后没有 done）；
    - 补足轮上游失败 → 吞掉 error 不打扰客户端，保留已生成的现状（不算失败）；
    - 补足最多 TOPUP_MAX_ROUNDS 轮；单章总量 ≥ target*2 即停（防爆）；
    - 未设目标（target_words<=0）→ 帧原样转发，零行为变化。

    调用次序（见 generate_chapter）：``_topup_stream`` 在内层（紧跟原始流），
    ``_track_active_stream``（登记 + FIX-7 草稿 sink）在最外层——这样草稿收到的是
    「正文+补足」全文，且 ACTIVE_JOBS 登记贯穿补足全程（补足期间不许被卡死扫描捞走）。
    config_box 由端点的 _prepare 闭包在流内填充（补足轮复用同一次生成的模型配置）。
    """
    if not target_words or target_words <= 0:
        async for chunk in iterator:
            yield chunk
        return

    texts: list[str] = []
    inner_failed = False
    async for chunk in iterator:
        # 复评必修 1：结构化判帧（子串判断会把含 `她说"done` 的正文帧吞掉/误判）
        kinds = _sse_frame_kinds(chunk)
        if kinds["error"]:
            inner_failed = True
        _collect_stream_content(chunk, texts)
        if not kinds["done"]:
            yield chunk
    if inner_failed or not texts:
        return  # 首段就失败：error 帧已透传，无正文可补

    from .ai import _stream_openai  # 延迟导入：续写调用同样走流式（治 524 的成果）

    for round_no in range(TOPUP_MAX_ROUNDS):
        written = "".join(texts)
        have = count_words(written)
        if have >= target_words or have >= target_words * 2:
            break
        config = config_box[0] if config_box else None
        if config is None:
            logger.warning("字数补足中止（job=%s）：流内未拿到模型配置", job_id)
            break
        messages = [
            {"role": "system", "content": system or _SYSTEM},
            {"role": "user", "content": _continuation_prompt(written, target_words, have)},
        ]
        # _stream_openai 返回 StreamingResponse，取其 body_iterator（与 generate_chapter 同姿势）
        # A3：补足轮的额度按"还差多少字"现算（不再写死 16000）。
        deficit_words = max(1, target_words - have)
        cont_stream = (
            await _stream_openai(config, messages, max_tokens=budget_for_words(deficit_words))
        ).body_iterator
        got_any = False
        aborted = False
        try:
            async for chunk in cont_stream:
                kinds = _sse_frame_kinds(chunk)  # 复评必修 1：结构化判帧
                if kinds["error"]:
                    logger.warning(
                        "字数补足第 %s 轮失败（job=%s，已写 %s/%s 字）：保留现状，不算失败",
                        round_no + 1, job_id, have, target_words,
                    )
                    aborted = True
                    break
                if kinds["done"] or kinds["stage"]:
                    continue  # 续写轮的握手/收尾帧不透传
                _collect_stream_content(chunk, texts)
                yield chunk
                got_any = True
        finally:
            # 客户端断开砸在补足 yield 上时，必须显式关掉续写轮的上游流（FIX-4 的教训：
            # 不能指望 async-generator 的 GC 终结器，残留任务会一直占着上游连接）。
            aclose = getattr(cont_stream, "aclose", None)
            if aclose is not None:
                try:
                    await aclose()
                except BaseException as exc:  # noqa: BLE001  含 GeneratorExit
                    logger.debug("关闭补足流失败（job=%s）：%s", job_id, exc)
        if aborted or not got_any:
            break  # 补足失败 / 零产出：不重复尝试，保留现状

    total_chars = sum(len(t) for t in texts)
    if count_words("".join(texts)) < target_words:
        logger.info(
            "字数补足结束仍低于下限（job=%s：%s/%s 字）——保留现状，已在日志标注（不算失败）",
            job_id, count_words("".join(texts)), target_words,
        )
    yield f"data: {json.dumps({'done': True, 'chars': total_chars}, ensure_ascii=False)}\n\n"


# 生成中断判定：任务停在 writing 超过这个时长即认为「卡死」。
# 中断来源：用户点停止后前端 abort（服务端的 StreamingResponse 被取消，
# 不会有人把状态改回去）、浏览器关闭、部署重启、后台任务崩溃。
# 阈值不再硬编码 15 分钟——流式读超时放宽到 15 分钟后它与超时同值，正常在跑的
# 长章节会被误判。这里取 llm_timeouts 的推导值（≈35 分钟）作展示/兼容常量，
# 真正的判定每次调用都问解析器，env 覆盖即时生效。
STUCK_MINUTES = llm_timeouts.stuck_minutes()


def as_utc(dt: datetime | None) -> datetime | None:
    """把数据库读回的时间补成带时区的 UTC。

    SQLite 的 DATETIME 不带时区，读回来是 naive；而 utcnow() 是 aware，
    两者直接相减会 TypeError（实测：会让章节列表 500）。统一按 UTC 处理。
    """
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def job_is_stuck(
    status: str,
    started_at: datetime | None,
    now: datetime,
    minutes: int | None = None,
    active: bool = False,
) -> bool:
    """status=writing 且已超过阈值没有推进 → 卡死（取消/断连/重启）。

    - 阈值默认取 llm_timeouts.stuck_minutes()（跟随超时口径，约 35 分钟）。硬编码
      15 分钟的时代，「还在正常生成」的长章节会被自动解锁改状态，与仍在跑的流互踩。
    - active=True 表示本进程正持有该任务的生成（SSE / batch / nightly 都登记），
      永远不算卡死。
    - **started_at 为空 + writing 一律算可疑**（评审 FIX-2.4）：这类行是本字段上线前的
      老数据、以及崩在写时间戳之前的任务。过去这里 return False，而 _sweep_stuck_jobs
      的注释写着「算作卡死」——两边相反，后果是这批行永远解不了锁，界面一直转圈。
      统一按注释的方向定：可疑，交给扫描器捞回（捞回后 started_at 也会被重置）。
    """
    if active or status != "writing":
        return False
    if started_at is None:
        return True
    limit = llm_timeouts.stuck_minutes() if minutes is None else minutes
    started = as_utc(started_at)
    current = as_utc(now)
    assert started is not None and current is not None
    return (current - started).total_seconds() > limit * 60


async def _sweep_stuck_jobs(db: AsyncSession, project_id: int, now: datetime) -> int:
    """把卡死的任务自动解锁回 pending，避免界面永远转圈。

    只处理本进程之外确实没在跑的任务：后台连跑会在 BG_TASKS 登记，
    登记中的项目跳过（它自己在推进）。
    """
    from ..nightly import BG_TASKS

    jobs = (
        (
            await db.execute(
                select(AiChapterJob).where(
                    AiChapterJob.project_id == project_id, AiChapterJob.status == "writing"
                )
            )
        )
        .scalars()
        .all()
    )
    swept = 0
    for j in jobs:
        if not job_is_stuck(j.status, j.started_at, now, active=j.id in ACTIVE_JOBS):
            continue
        bg = BG_TASKS.get(project_id)
        if bg and bg.get("running"):
            continue  # 后台连跑在推进，交给它
        j.status = "pending"
        # started_at 为空的老数据（本字段上线前遗留）算作卡死，理由写清楚
        j.last_error = (
            "生成中断：任务停在「生成中」超过 "
            f"{llm_timeouts.stuck_minutes()} 分钟（常见于点了停止、关闭页面、部署重启或后台任务崩溃）。"
            "已自动解锁，可直接重新生成。"
        )
        j.last_error_code = "interrupted"
        j.started_at = None
        swept += 1
    if swept:
        await db.commit()
    return swept


@router.post("/projects/{project_id}/jobs/{job_id}/reset")
async def reset_job(
    project_id: int,
    job_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """手动解锁卡死/放弃中的任务：把状态置回 pending，并记下中断原因。

    此前没有任何接口能把 writing 改回去——一旦中断（停止、关页面、重启），
    这一行就永远转圈，既停不掉也看不到内容，只能删任务重建。
    """
    p = await _get_project(project_id, user, db)
    job = await db.get(AiChapterJob, job_id)
    if job is None or job.project_id != p.id:
        raise HTTPException(404, "章节任务不存在")
    job.status = "pending"
    job.started_at = None
    if not job.last_error:
        job.last_error = "已手动解锁（生成中断：点过停止、关闭页面或服务重启）"
        job.last_error_code = "interrupted"
    await db.commit()
    return {"ok": True, "status": job.status}


@router.delete("/projects/{project_id}/jobs/{job_id}")
async def delete_job(
    project_id: int,
    job_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """删除章节任务（用于清理失去关联章节、永远无法生成的死结任务）。"""
    p = await _get_project(project_id, user, db)
    job = await db.get(AiChapterJob, job_id)
    if job is None or job.project_id != p.id:
        raise HTTPException(404, "章节任务不存在")
    await db.delete(job)
    await db.commit()
    return {"ok": True}


class RetryFailedIn(BaseModel):
    count: int = Field(default=3, ge=1, le=20)  # 本次最多重试几章


class RetryFailedOut(BaseModel):
    queued: int
    job_ids: list[int]


@router.post("/projects/{project_id}/retry-failed", response_model=RetryFailedOut)
async def retry_failed_jobs(
    project_id: int,
    data: RetryFailedIn,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """一键重试全部失败章节（后台执行，可关页面）。

    count 限制本次重试上限，避免几十章一起把额度和上下文都打满。
    """
    from ..nightly import start_batch_background

    p = await _get_project(project_id, user, db)
    jobs = (
        (
            await db.execute(
                select(AiChapterJob)
                .where(AiChapterJob.project_id == p.id, AiChapterJob.status == "failed")
                .order_by(AiChapterJob.id)
            )
        )
        .scalars()
        .all()
    )
    if not jobs:
        raise HTTPException(400, "没有失败的章节需要重试")
    limit = max(1, min(data.count or 3, 20))
    picked = [j for j in jobs if j.chapter_id][:limit]
    if not picked:
        raise HTTPException(400, "失败章节缺少关联章节，无法重试")
    for j in picked:
        j.status = "pending"
        j.last_error = ""
        j.last_error_code = ""
    await db.commit()
    status = await start_batch_background(p.id, p.user_id, len(picked), [j.id for j in picked])
    return {"queued": len(picked), "job_ids": [j.id for j in picked], **({"status": status} if status else {})}


# 尺寸审计（F-9709522319）：定稿正文的入库上限。单章目标最高 20000 字、超长
# 拆分最多拆 4 份（chapter_split），合法定稿正文顶格约十几万字；500_000 字符
# 留有数倍余量，同时挡住把共享库当免费存储的巨型请求体。
FINALIZE_CONTENT_MAX_CHARS = 500_000


class FinalizeIn(BaseModel):
    content_text: str = Field(min_length=20, max_length=FINALIZE_CONTENT_MAX_CHARS)  # 客户端收集的 AI 纯文本输出


@router.post("/projects/{project_id}/jobs/{job_id}/finalize")
async def finalize_chapter(
    project_id: int,
    job_id: int,
    data: FinalizeIn,
    background_tasks: BackgroundTasks,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """定稿：正文写入章节 + 更新状态文件四分（AI 增量总结）+ job done。

    状态文件更新失败不阻塞定稿（正文已落库），返回里带 state_updated 标记。
    定稿成功后按 auto_kb_sync 调度璇玑知识库自动同步（后台任务，t3）。
    """
    p = await _get_project(project_id, user, db)
    if p.novel_id is None:
        raise HTTPException(400, "项目未关联小说")
    job = await db.get(AiChapterJob, job_id)
    if job is None or job.project_id != p.id or job.chapter_id is None:
        raise HTTPException(404, "章节任务不存在")
    chapter = await ensure_chapter_in_project(p, job.chapter_id, db)  # u0a：共享归属入口

    # 1. 正文落库（手写 HTML 转换 + 字数统计 + FTS 同步）
    # 重写已有正文的章节时，覆盖前自动快照（失败不阻塞），改砸了可回滚
    if strip_html(chapter.content or "").strip():
        from ..snapshot_service import try_snapshot_before_ai

        await try_snapshot_before_ai(db, chapter, "AI重写前自动备份")
    chapter.content = _text_to_html(data.content_text)
    chapter.word_count = count_words(chapter.content)
    if chapter.status == "draft":
        chapter.status = "writing"
    await db.commit()

    # 1.5 FIX-8B 超长自动拆分（写完正文之后、更新状态文件之前）：
    # 拆分原先只挂夜跑/批量，UI「逐章生成→finalize」不拆——用户书里 11 章 ≥3200 字
    # （平均 6499 字）全部是从这条缝漏进书稿的。阈值与落库语义与夜跑完全一致。
    # 注意必须在 sync_chapter **之前**：否则 FTS 会把「拆分前的全文」索引进原章，
    # 而拆分后原章只剩第一段，索引与正文不一致。
    novel_obj = await db.get(Novel, p.novel_id)
    split_into = 1
    if novel_obj is not None and p.target_chapter_words:
        from ..chapter_split import _maybe_split_chapter

        split_into = await _maybe_split_chapter(p, novel_obj, job, chapter, data.content_text, db)
        if split_into > 1:
            logger.info(
                "finalize 拆分（project=%s，job=%s）：%.0f 字拆为 %s 章",
                p.id, job.id, count_words(data.content_text), split_into,
            )
    try:
        from ..search_fts import sync_chapter

        await sync_chapter(db, chapter.id)
    except Exception:  # noqa: BLE001
        pass

    # 2. AI 更新状态文件（共享函数，含伏笔章龄戳记）
    # 拆分时 chapter.content 只剩第一段——状态文件必须吃整章全文（与夜跑同语义）。
    config = await _pick_config(user, db, p.summary_llm)
    state_input = data.content_text if split_into > 1 else strip_html(chapter.content)
    state_updated = await _update_state_files(p, chapter, state_input, config, db, include_particle=True)
    # t5②：界面定稿此前**独缺** include_particle=True（夜跑 nightly.py:235、
    # 批量 batch.py:418 都传了）→ 从这里定稿的章，资源账本（金钱/物品/等级）永不滚动，
    # 越写越漂。git 史实：nightly 那行注释原话是「与 finalize 一致，含资源账本」——
    # 作者当时**以为** finalize 已经带账本，所以这不是有意关闭，是疏漏，故应补齐。

    # 2.5 人物关系自动同步（失败不阻塞）
    if p.novel_id:
        if novel_obj is None:
            novel_obj = await db.get(Novel, p.novel_id)
        if novel_obj is not None:
            await _sync_relations_from_chapter(p, novel_obj, state_input, config, db)

    # 3. 本章摘要 + job 状态
    try:
        config = await _pick_config(user, db, p.summary_llm)
        job.summary = (
            await _chat_text(
                config, _SYSTEM, f"把以下章节正文压缩成 150 字剧情摘要（只输出摘要）：\n{state_input[:4000]}", max_tokens=400
            )
        ).strip()[:500]
    except Exception:  # noqa: BLE001
        pass

    from datetime import datetime, timezone

    job.status = "done"
    job.actual_words = chapter.word_count
    job.finished_at = datetime.now(timezone.utc)
    # FIX-7：正文已入书稿，草稿使命结束——清空（残留旧稿会让「恢复草稿」入口复活已定稿内容）
    job.draft_text = None
    job.draft_updated_at = None
    await db.commit()

    # 4. 定稿成功 → 自动同步璇玑知识库（t3）。延迟导入避免与 ai_extras 循环依赖；
    # 后台任务自建 session，失败在函数内兜底，绝不阻塞定稿响应。
    if p.auto_kb_sync:
        from .ai_extras import _auto_kb_sync_after_finalize

        background_tasks.add_task(_auto_kb_sync_after_finalize, p.id, user.id)
    return {"ok": True, "word_count": chapter.word_count, "state_updated": state_updated, "split_into": split_into}


@router.get("/projects/{project_id}/jobs/{job_id}/draft")
async def get_job_draft(
    project_id: int,
    job_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """读取某章任务的未定稿草稿（FIX-7）：弹窗打开时恢复用。

    无草稿返回 ``{"text": "", "updated_at": null}``，不报错——前端据此决定
    是否预填，缺省形态不该逼调用方处理 404。
    """
    p = await _get_project(project_id, user, db)
    job = await db.get(AiChapterJob, job_id)
    if job is None or job.project_id != p.id:
        raise HTTPException(404, "章节任务不存在")
    if job.status == "done":
        # 纵深防御（FIX-7 复评顺带项）：done 行的正文已入书稿，即使库里残留草稿
        # 也不许吐给前端——恢复入口应把 done 行当成「无草稿」（UI 已挡，这里焊死）。
        return {"text": "", "updated_at": None}
    return {
        "text": job.draft_text or "",
        "updated_at": job.draft_updated_at.isoformat() if job.draft_updated_at else None,
    }


@router.post("/projects/{project_id}/jobs/{job_id}/review")
async def review_chapter(
    project_id: int, job_id: int, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    """一致性审校（可选按钮，AI_NovelGenerator 模式）：设定冲突/前文矛盾/角色状态/字数偏离。"""
    p = await _get_project(project_id, user, db)
    if p.novel_id is None:
        raise HTTPException(400, "项目未关联小说")
    job = await db.get(AiChapterJob, job_id)
    if job is None or job.project_id != p.id or job.chapter_id is None:
        raise HTTPException(404, "章节任务不存在")
    chapter = await ensure_chapter_in_project(p, job.chapter_id, db)  # u0a：共享归属入口
    text = strip_html(chapter.content).strip()
    if len(text) < 20:
        raise HTTPException(400, "章节还没有正文，无法审校")

    config = await _pick_config(user, db, p.review_llm)
    novel = await db.get(Novel, p.novel_id)
    spec = json.loads(p.book_spec_json or "{}")
    chars = (
        (await db.execute(select(Character).where(Character.novel_id == p.novel_id).limit(10)))
        .scalars()
        .all()
    )
    char_line = "；".join(f"{c.name}（{c.role}）：{(c.description or '')[:100]}" for c in chars)
    word_note = ""
    if p.target_chapter_words:
        dev = abs(chapter.word_count - p.target_chapter_words) / p.target_chapter_words
        if dev > 0.5:
            word_note = f"（注意：本章 {chapter.word_count} 字，偏离目标 {p.target_chapter_words} 字超 50%）"

    prompt = (
        f"作品：《{novel.title}》\n立项：{json.dumps(spec, ensure_ascii=False)[:800]}\n"
        f"角色卡：{char_line}\n"
        + (f"前情摘要：{p.global_summary}\n" if p.global_summary else "")
        + (f"角色状态：{p.character_state}\n" if p.character_state else "")
        + (f"伏笔台账：{p.plot_arcs}\n" if p.plot_arcs else "")
        + f"\n【待审校章节《{chapter.title or ''}》】{word_note}\n{text[:6000]}\n\n"
        "请审校本章，检查：①与立项/角色卡冲突 ②与前情摘要矛盾 ③角色状态不一致 "
        "④伏笔脱节 ⑤字数偏离（若标注了偏离）。\n"
        '输出 JSON 数组（只输出 JSON）：[{"type": "冲突|矛盾|状态|伏笔|字数", '
        '"severity": "high|low", "issue": "问题描述", "suggestion": "修改建议"}]\n'
        "没有问题就输出空数组 []。"
    )
    # 审校要在服务端真跑节奏脚本：取本书已有章节正文喂给白名单工具，
    # 拿到的是实测数据而不是模型对节奏的估计（一致性卡的脚本未接白名单，
    # 拿不到实测输出——注入层会如实写明，不假装跑过）。
    from .skills import novel_texts as _novel_texts

    review_chapters = await _novel_texts(db, p.novel_id, limit=40)
    prompt, _wire_review = _wire_skill("review", prompt, chapters=review_chapters)
    _save_project_wire(p, "review", _wire_review)  # t3：注入实况落库
    raw = await _chat_text(config, _SYSTEM, prompt, max_tokens=3000)
    try:
        issues = _parse_json(raw)
        if not isinstance(issues, list):
            issues = []
    except ValueError:
        issues = []
    job.review_issues = json.dumps(issues, ensure_ascii=False)
    has_high = any(i.get("severity") == "high" for i in issues if isinstance(i, dict))
    if has_high and job.status == "done":
        job.status = "needs_fix"
    await db.commit()
    return {"issues": issues, "has_high": has_high}


# ---------- 项目设置（auto_mode / 上下文窗口 / 模型路由）----------


# ── 这些列 NOT NULL，而下面的字段类型允许 None：显式 null 必须在这里挡成 422 ──
# 来源：`PRAGMA table_info(ai_projects)` 实测 notnull=1；与 `update_project` 的通用 setattr 组合会让 null 变成 500。
# 具体链路：请求体显式传 null → model_dump(exclude_unset=True) 带上该键 → setattr(p, field, None)
#   → sqlite `IntegrityError: NOT NULL constraint failed: ai_projects.<col>` → HTTP 500。
# 集中在下面一处拦，而不是逐个把 11 个字段类型改掉：把「哪些列 NOT NULL」这个事实写在一处并注明来源，
# 将来新增字段时只需对一眼这里；散落在字段类型里反而看不出这是同一件事。
# 以本元组为唯一事实来源：字段数改了就改这里，别在 docstring 里另写一份数字（本仓有过
# 「注释说 10、实际 11」的陈旧口径，假注释比没注释更坏）。
_NOT_NULL_SETTINGS_FIELDS: tuple[str, ...] = (
    "auto_mode",                # BOOLEAN      NOT NULL  default 0
    "author_intent",            # TEXT         NOT NULL  default ''
    "current_focus",            # TEXT         NOT NULL  default ''
    "kb_query",                 # VARCHAR(200) NOT NULL  default ''
    "auto_kb_sync",             # BOOLEAN      NOT NULL  default 1
    "platform",                 # VARCHAR(20)  NOT NULL  default ''
    "custom_words",             # VARCHAR(500) NOT NULL  default ''
    "nightly_enabled",          # BOOLEAN      NOT NULL  default 0
    "nightly_chapters",         # INTEGER      NOT NULL  default 3
    "context_recent_chapters",  # INTEGER      NOT NULL  default 2
    # u5：第 11 项。models.py:369 同形（Mapped[str] 非 Optional ⇒ NOT NULL default '[]'），
    # 改前它不在本元组里，而 update_project 对它另有特判 `json.dumps(value or [])` ——
    # 显式 null 于是被**静默**写成 "[]"：不报错、不落 500，用户配置无声消失（比 500 更难发现）。
    # 与上面 10 列同口径拒 null；**特判逻辑保留不动**——清空的正确姿势是传 []（走 value or []）。
    "context_extra_chapters",  # TEXT         NOT NULL  default '[]'  (chapter id JSON)
)


class ProjectSettingsIn(BaseModel):
    auto_mode: bool | None = None
    author_intent: str | None = Field(default=None, max_length=2000)
    current_focus: str | None = Field(default=None, max_length=2000)
    kb_query: str | None = Field(default=None, max_length=200)
    auto_kb_sync: bool | None = None  # 定稿后自动同步璇玑（前端开关）
    platform: str | None = Field(default=None, max_length=20)
    custom_words: str | None = Field(default=None, max_length=500)
    nightly_enabled: bool | None = None
    nightly_chapters: int | None = Field(default=None, ge=1, le=10)
    context_recent_chapters: int | None = Field(default=None, ge=1, le=10)
    context_extra_chapters: list[int] | None = None
    setup_llm: str | None = None
    outline_llm: str | None = None
    chapter_llm: str | None = None
    summary_llm: str | None = None
    review_llm: str | None = None
    target_chapter_words: int | None = Field(default=None, ge=200, le=20000)
    # u1：章节分段流水线档位。用 Literal 是故意的：非法值由 pydantic 直接 422，
    # 路由层不再手写 if 校验。消费方 nightly.py:141 / chapter_stages.py:139 读它。
    chapter_pipeline: Literal["off", "standard", "deep"] = Field(default="off", description="章节分段流水线档位：off/standard/deep。不接受 null——列是 TEXT NOT NULL，显式 null 由 pydantic 挡成 422")

    @model_validator(mode="before")
    @classmethod
    def _reject_explicit_null_for_not_null_columns(cls, data):
        """显式传 null 的 11 个 NOT NULL 设置字段一律拒（FastAPI 对请求体校验失败回 422）。

        只处理「键出现在请求体里」的情形：键没出现就一律放行，`exclude_unset` 语义原样保留
        （不传=不改）。故意抛错而不是静默忽略——静默忽略会让调用方以为清空成功、实际没清。
        """
        if not isinstance(data, dict):
            return data
        for field in _NOT_NULL_SETTINGS_FIELDS:
            if field in data and data[field] is None:
                raise ValueError(
                    f"{field}: 该列不允许空（NOT NULL），如需清空请传空串/0/false"
                )
        return data


@router.put("/projects/{project_id}")
async def update_project(
    project_id: int, data: ProjectSettingsIn, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    """更新项目设置（全部可选，传什么改什么）。"""
    p = await _get_project(project_id, user, db)
    route_changes: list[str] = []
    for field, value in data.model_dump(exclude_unset=True).items():
        if field.endswith("_llm"):
            before = getattr(p, field, None)
            if (before or "") != (value or ""):
                # 路由变更留痕：用户报「重启后路由变回默认」这类问题时，
                # 没有日志就只能猜。翻得到日志才能证明是谁在什么时候改的。
                route_changes.append(f"{field}: {before or '(默认)'} → {value or '(默认)'}")
        if field == "context_extra_chapters":
            setattr(p, field, json.dumps(value or []))
        else:
            setattr(p, field, value)
    await db.commit()
    if route_changes:
        logger.info("项目 %s 模型路由变更（user=%s）：%s", p.id, user.id, "；".join(route_changes))
    novel = await db.get(Novel, p.novel_id) if p.novel_id else None
    return _project_out(p, novel)


async def _sync_relations_from_chapter(p: AiProject, novel: Novel, text: str, llm: AIConfig, db: AsyncSession) -> int:
    """定稿后自动增量抽取人物关系（人物关系图 ↔ AI 工厂联动）。

    只从本章抽取新关系；角色名必须匹配现有角色卡；去重 (from,to,relation)；
    失败返回 0 不抛错（不阻塞定稿）。
    """
    from .relations import _parse_relations_json
    from ..models import CharacterRelation

    try:
        chars = (
            (await db.execute(select(Character).where(Character.novel_id == novel.id)))
            .scalars()
            .all()
        )
        if len(chars) < 2:
            return 0
        name_map = {c.name: c for c in chars}
        char_line = "；".join(f"{c.name}（{c.role}）" for c in chars[:15])
        prompt = (
            f"作品：《{novel.title}》\n角色卡：{char_line}\n\n"
            f"【本章正文节选】\n{text[:3000]}\n\n"
            "请抽取本章中新出现或发生变化的人物关系，只输出 JSON 数组（无新关系输出 []）：\n"
            '[{"from": "角色名", "to": "角色名", "relation": "关系词", "description": "一句话"}]\n'
            "要求：from/to 必须用角色卡原名；relation 用简短中文词（师徒/仇敌/挚友等）；最多 8 条；没把握不输出。"
        )
        raw = await _chat_text(llm, _SYSTEM, prompt, max_tokens=1000)
        items = _parse_relations_json(raw)
        if not items:
            return 0
        existing = (
            (await db.execute(select(CharacterRelation).where(CharacterRelation.novel_id == novel.id)))
            .scalars()
            .all()
        )
        seen = {(r.from_character_id, r.to_character_id, r.relation) for r in existing}
        created = 0
        for it in items[:8]:
            fc = name_map.get(str(it.get("from", "")).strip())
            tc = name_map.get(str(it.get("to", "")).strip())
            rel = str(it.get("relation", "")).strip()[:50]
            if not fc or not tc or not rel or fc.id == tc.id:
                continue
            key = (fc.id, tc.id, rel)
            if key in seen:
                continue
            seen.add(key)
            db.add(
                CharacterRelation(
                    novel_id=novel.id,
                    from_character_id=fc.id,
                    to_character_id=tc.id,
                    relation=rel,
                    description=str(it.get("description", ""))[:300],
                    source="ai",
                )
            )
            created += 1
        return created
    except Exception:  # noqa: BLE001
        return 0
