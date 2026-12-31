"""AI 模块：接口配置管理 + OpenAI 兼容协议的流式对话/续写/大纲/审查。"""

import asyncio
import json

import time

import httpx
import logging

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from .. import llm_timeouts
from ..chapter_budget import budget_for_words
from ..config import settings
from ..db import get_db
from ..deps import get_ai_config, get_current_user, get_owned_novel
from ..models import AIConfig, Chapter, ChatMessage, Novel, User
from ..sse import paced_upstream, sse_streaming
from ..url_guard import UrlGuardError, ensure_public_http_url_async
from ..utils import strip_html

logger = logging.getLogger("beidou.ai")

router = APIRouter(prefix="/api/ai", tags=["ai"])


def _normalize_base(base_url: str) -> str:
    """规范化接口地址：去掉末尾斜杠和 /v1 后缀，避免拼出 /v1/v1/... 的错误路径。"""
    base = base_url.strip().rstrip("/")
    if base.endswith("/v1"):
        base = base[:-3]
    return base


# ---------- 配置管理 ----------

class AIConfigIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    base_url: str = Field(default="https://api.deepseek.com", max_length=300)
    api_key: str = Field(default="", max_length=300)
    model: str = Field(default="deepseek-chat", max_length=100)
    is_default: bool = False


class AIConfigOut(BaseModel):
    id: int
    name: str
    base_url: str
    model: str
    is_default: bool
    has_key: bool = False

    model_config = {"from_attributes": True}


def _to_out(config: AIConfig) -> AIConfigOut:
    out = AIConfigOut.model_validate(config)
    out.has_key = bool(config.api_key)
    return out


@router.get("/configs", response_model=list[AIConfigOut])
async def list_configs(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        select(AIConfig).where(AIConfig.user_id == user.id).order_by(AIConfig.is_default.desc(), AIConfig.id)
    )
    return [_to_out(c) for c in result.scalars().all()]


@router.get("/configs/{config_id}/models")
async def list_config_models(config_id: int, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """从配置指向的端点拉模型清单（天枢/DeepSeek/任意 OpenAI 兼容端点的 GET /models）。

    用于 AI 工厂五路路由的手动模型切换。端点不可达时返回空列表而非报错，
    前端据此降级为「只能手填模型名」。
    """
    config = await db.get(AIConfig, config_id)
    if config is None or config.user_id != user.id:
        raise HTTPException(404, "配置不存在")
    if not config.api_key:
        raise HTTPException(400, "该配置还没有填写 API Key")
    url = _normalize_base(config.base_url) + "/v1/models"  # OpenAI 兼容标准路径
    try:
        await ensure_public_http_url_async(url)
    except UrlGuardError as exc:
        return {"models": [], "error": f"接口地址校验失败：{exc}"}
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(20.0, connect=8.0), follow_redirects=False
        ) as client:
            resp = await client.get(url, headers={"Authorization": f"Bearer {config.api_key}"})
    except httpx.HTTPError as exc:
        return {"models": [], "error": f"无法连接端点：{exc.__class__.__name__}"}
    if resp.status_code != 200:
        return {"models": [], "error": f"端点返回 HTTP {resp.status_code}"}
    try:
        data = resp.json()
        models = sorted({m["id"] for m in data.get("data", []) if isinstance(m, dict) and m.get("id")})
        if not models:
            return {"models": [], "error": "端点返回了空模型清单"}
        return {"models": models}
    except (ValueError, AttributeError):
        return {"models": [], "error": "端点返回格式无法解析（非标准 /v1/models 响应）"}


@router.post("/configs", response_model=AIConfigOut)
async def create_config(data: AIConfigIn, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    # SSRF 审计（X-31d2229198）：base_url 是用户可控出站目标——保存入口先过统一守卫
    # （出站前每次抓取还有第二次复核，见 _stream_openai / test_connection 等）。
    try:
        await ensure_public_http_url_async(data.base_url)
    except UrlGuardError as exc:
        raise HTTPException(400, f"Base URL 校验失败：{exc}")
    if data.is_default:
        await db.execute(update(AIConfig).where(AIConfig.user_id == user.id).values(is_default=False))
    config = AIConfig(user_id=user.id, **data.model_dump())
    db.add(config)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(400, f"已存在同名配置「{data.name}」，请换个名称或直接编辑原配置")
    await db.refresh(config)
    return _to_out(config)


@router.put("/configs/{config_id}", response_model=AIConfigOut)
async def update_config(
    config_id: int, data: AIConfigIn, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    config = await db.get(AIConfig, config_id)
    if config is None or config.user_id != user.id:
        raise HTTPException(404, "配置不存在")
    try:
        await ensure_public_http_url_async(data.base_url)
    except UrlGuardError as exc:
        raise HTTPException(400, f"Base URL 校验失败：{exc}")
    if data.is_default:
        await db.execute(update(AIConfig).where(AIConfig.user_id == user.id).values(is_default=False))
    for key, value in data.model_dump().items():
        # api_key 留空表示不修改
        if key == "api_key" and not value:
            continue
        setattr(config, key, value)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(400, f"已存在同名配置「{data.name}」，请换个名称")
    await db.refresh(config)
    return _to_out(config)


@router.delete("/configs/{config_id}")
async def delete_config(config_id: int, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    config = await db.get(AIConfig, config_id)
    if config is None or config.user_id != user.id:
        raise HTTPException(404, "配置不存在")
    await db.delete(config)
    await db.commit()
    return {"ok": True}


# ---------- 流式对话核心 ----------

# 等待上游期间的心跳间隔（秒）的**显式覆盖入口**。
# 默认 None = 不覆盖，实际取值由 app/llm_timeouts.keepalive_seconds() 决定
# （环境变量 BEIDOU_KEEPALIVE_SECONDS > 默认 5s）；把它赋成数值即强制生效
# （测试与临时调参用），优先级高于环境变量——不再有「与默认值相同就算没改」的玄学。
# 心跳必须明显小于网关/代理的空闲超时（Envoy 路由默认 15s、nginx 常配 60s），
# 否则安静期会被当空闲连接掐掉，客户端拿到「200 + text/event-stream + 0 字节」。
KEEPALIVE_SECONDS: float | None = None


# 尺寸审计（F-b0776c9534）：流式输出的**累积预算**。正文（parts）与思考段
# （reasoning_parts）的累计字符数各自超过该值即中止整条流（走既有 settle 错误
# 路径，on_complete 不执行、历史不落库）。取值依据：正常回复最多十几万字
# （整章润色预算 24000 tokens），2_000_000 字符留有几十倍余量；而 base_url 是
# 用户可控端点，攻击者可以让它无限吐 delta 把共享进程内存撑爆。模块级变量，
# 测试可临时调小（与 KEEPALIVE_SECONDS 同一取向）。
STREAM_OUTPUT_MAX_CHARS = 2_000_000


# 准备函数的返回形态：messages，或 (实际使用的配置, messages)
PrepareResult = list[dict] | tuple[AIConfig, list[dict]]


async def _stream_openai(
    config: AIConfig | None,
    messages: list[dict] | None,
    on_complete=None,
    prepare=None,
    on_error=None,
    max_tokens: int | None = None,
):
    """以 SSE 形式转发 OpenAI 兼容接口的流式响应。

    max_tokens: **默认 None = 完全沿用旧行为**（payload 不带 max_tokens，也不做
    FIX-9 的预算翻倍重试）。FIX-9 复评的重大发现：给这个共享函数统一套 8000
    上限，会把「整章润色」这类长输出静默截断（输入允许 15000 字、要求返回全文），
    而已有正文时又不触发重试、照样发 done——前端会把截断当完整结果。
    因此预算只由**明确需要它的调用点**显式传入：
      - UI 章节生成 / 补足：16000（重试翻倍到 24000）
      - 整章润色 polish：24000（按允许的最大输入给足）
    其余调用方（对话、续写、大纲建议、审查、AI-assist、技能卡）保持旧行为。

    on_complete: 可选异步回调，流正常结束后收到完整回复文本（用于保存对话历史）。
    prepare:     可选的异步准备函数（「先回包、再干活」的关键）。提供时，本函数
                 **先发 connected、再 await prepare()**：模型路由解析与上下文组装
                 （DB 查询 + 璇玑召回，最坏几十秒）都不许挡在响应头前面，否则客户端
                 拿到的是「200 + text/event-stream + 0 字节」。返回值既可以是
                 messages，也可以是 (config, messages)——后者用于把 _pick_config
                 一起挪进流内。此时入参 config / messages 可以给 None。
    on_error:    可选异步回调，收到最终落到前端的错误文案，供调用方善后
                 （例如把章节任务从 writing 回退成 failed，别让它永远卡住）。

    为什么要有心跳与 connected（重要教训，别回退）：本函数过去在**上游吐出第一个
    token 之前一个字节都不发**。而一个长章节的思考阶段动辄几十秒，中间什么都不过线
    ——网关/代理会把这个「安静」的连接当成空闲连接掐掉，客户端于是收到一个
    **干净结束的空响应**：既没有正文，也没有任何错误事件，用户看到的就是
    「点了一下，过一会什么都没有」。所以现在：
      1. 一连上就先发一条 stage=connected（让字节立刻流动，也让前端能区分「没连上」和「在等模型」）；
      2. 等上游数据期间每 keepalive 秒发一行 SSE 注释（`:` 开头，客户端按协议忽略）
         把连接撑住；
      3. 上游的异常一律转成 error 事件，绝不静默收尾。
    """
    from ..failure_kinds import empty_output_error

    keepalive = llm_timeouts.keepalive_seconds(KEEPALIVE_SECONDS)

    async def generate():
        cfg: AIConfig | None = config
        msgs: list[dict] | None = messages
        parts: list[str] = []
        upstream_ok = False

        async def pump(queue: asyncio.Queue, url: str, payload: dict, headers: dict):
            """把上游 SSE 行搬进队列；结束时投递 eof，任何异常投递 fatal。

            投递与「静默期补心跳」由 app/sse.paced_upstream 统一驱动（batch 也用它），
            本函数只负责把上游的字节搬进队列。
            """
            from ..failure_kinds import classify_failure

            try:
                async with httpx.AsyncClient(
                    timeout=llm_timeouts.openai_timeout(llm_timeouts.stream_read_seconds()),
                    follow_redirects=False,  # SSRF 审计：用户配置端点的重定向不自动跟随
                ) as client:
                    request_payload = payload
                    for _attempt in range(2):
                        async with client.stream("POST", url, json=request_payload, headers=headers) as resp:
                            if resp.status_code != 200:
                                # SSRF 审计（F-edba194892 同源）：归因与展示分家——
                                # 内部错误归因照旧读 body（quota/限流/超时靠它分类，
                                # 回归教训：把 body 从 classify_failure 输入里切断会让
                                # job.last_error_code 退化成 unknown）；客户端文本只带
                                # 状态码+分类码，绝不回显 body 片段。
                                if 400 <= resp.status_code < 500 and (
                                    "stream_options" in request_payload or "reasoning_effort" in request_payload
                                ):
                                    # 与 _chat_text 同口径：老网关不认 include_usage 时去掉字段重发，
                                    # 这只是协议兼容回退，不是 FIX-9 的预算翻倍，max_tokens 保持不变。
                                    request_payload = dict(request_payload)
                                    request_payload.pop("stream_options", None)
                                    request_payload.pop("reasoning_effort", None)
                                    continue
                                try:
                                    excerpt = (await resp.aread()).decode(errors="ignore")[:500]
                                except httpx.HTTPError:
                                    excerpt = ""
                                info = classify_failure(f"{resp.status_code} {excerpt}")
                                suffix = f"（分类 {info.code}）" if info.code != "unknown" else ""
                                await queue.put(("fatal", f"AI 接口返回 {resp.status_code}{suffix}"))
                                return
                            async for line in resp.aiter_lines():
                                await queue.put(("line", line))
                            return
            except httpx.HTTPError as exc:
                await queue.put(("fatal", f"无法连接 AI 接口: {exc.__class__.__name__}"))
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # 任何其他异常也必须报给前端，不能静默结束
                await queue.put(("fatal", f"生成中断: {exc.__class__.__name__}: {exc}"))
            finally:
                await queue.put(("eof", None))

        def error_chunk(message: str) -> str:
            logger.warning("流式生成失败：配置「%s」模型 %s：%s", cfg.name if cfg else "-", cfg.model if cfg else "-", message)
            return f"data: {json.dumps({'error': message}, ensure_ascii=False)}\n\n"

        async def notify_error(message: str) -> None:
            """让调用方收拾状态（任务不能悬在 writing）。"""
            if on_error is None:
                return
            try:
                await on_error(message)
            except Exception as exc:  # noqa: BLE001  善后失败不能掩盖原始错误
                logger.warning("SSE on_error 回调异常：%s", exc)

        async def settle(message: str) -> str:
            """失败出口的唯一样式：**先**善后，**再**把 error 事件发给前端。

            顺序绝不能反过来：生成器一 yield 就挂起，而客户端读到 error 通常就撤
            （或网关 send 失败 / 上层 aclose）——GeneratorExit 正好砸在那个 yield 上，
            排在它后面的 notify_error 永远不会执行，任务于是永久停在 writing、
            last_error 空空（评审复现过的洞：前端拿到了错误，数据库里却什么都没发生）。
            """
            await notify_error(message)
            return error_chunk(message)

        # 1) 一连上就先发字节：响应头 + connected，代理无从按空闲连接掐断。
        #    config 尚未解析时**不发** model 字段——空字符串会让前端显示「模型 ：」这种假信息。
        connected = {"stage": "connected"}
        if cfg is not None:
            connected["model"] = cfg.model
        yield f"data: {json.dumps(connected, ensure_ascii=False)}\n\n"

        if prepare is not None:
            # 昂贵准备放在 connected 之后：响应头与首字节已经下发，代理无从掐断
            try:
                prepared: PrepareResult = await prepare()
            except Exception as exc:  # noqa: BLE001  组装失败也要走 error 事件，不能裸抛
                detail = getattr(exc, "detail", None) or f"{exc.__class__.__name__}: {exc}"
                yield await settle(f"上下文准备失败：{str(detail)[:800]}")
                return
            if isinstance(prepared, tuple):
                cfg, msgs = prepared
            else:
                msgs = prepared

        # 2) 兜底：缺什么就说缺什么（prepare 成功却返回空列表时，别把它说成「没配置」）
        if cfg is None:
            yield await settle("上下文准备失败：没有拿到可用的模型配置")
            return
        if msgs is None:
            yield await settle("上下文准备失败：没有拿到上下文消息")
            return
        if not msgs:
            yield await settle("上下文准备失败：组装结果为空，没有任何消息可发给模型")
            return

        # 配置与消息就位后再补报模型名。只有 connected 那帧没带过 model 才补发
        # （对话入口 config 本来就在手上，connected 里已有 model，别重复发一帧）。
        if config is None:
            yield f"data: {json.dumps({'stage': 'model', 'model': cfg.model}, ensure_ascii=False)}\n\n"

        url = _normalize_base(cfg.base_url) + "/v1/chat/completions"
        # SSRF 审计（X-31d2229198）：出站前对已保存的 base_url 再复核一次
        # （保存入口已校验过一次；DNS 记录可能被改，这里以最新解析为准）。
        try:
            await ensure_public_http_url_async(url)
        except UrlGuardError as exc:
            yield await settle(f"AI 接口地址校验失败：{exc}")
            return
        headers = {"Authorization": f"Bearer {cfg.api_key}"}
        first_round_measurements: dict | None = None

        # 3) 上游等待 + 静默心跳：走 app/sse 的公共骨架（batch 复用同一件，别再各写一份）。
        # FIX-9B：首轮预算被 reasoning 吃光时整请求重试一次；两轮共用这一条 SSE，
        # 第二轮只透传 content，绝不重发 connected/done，前端无须感知预算切换。
        for budget_round in range(2 if max_tokens else 1):
            request_max_tokens = (
                max_tokens if budget_round == 0 else min(max_tokens * 2, settings.chapter_budget_ceiling)
            )
            payload = {
                "model": cfg.model,
                "messages": msgs,
                "stream": True,
                "stream_options": {"include_usage": True},
            }
            if request_max_tokens is not None:
                # 只有显式给了预算才发这个字段（None = 旧行为，不限长）。
                payload["max_tokens"] = request_max_tokens
            if budget_round == 1:
                # A2：与 _chat_text 同口径——首轮预算被推理吃光后，重试轮同时压低思考。
                # 网关不认此字段时由 pump 的 4xx 分支去掉它重发，不会因此硬失败。
                payload["reasoning_effort"] = "minimal"
            round_parts: list[str] = []
            reasoning_parts: list[str] = []
            finish_reason: str | None = None
            usage: dict = {}
            upstream_ok = False
            # 尺寸审计（F-b0776c9534）：累计字符数的运行计数，随 round_parts /
            # reasoning_parts 每轮重置（两者也每轮重置，计数与真实内存峰值一致；
            # parts 虽跨轮累积，但重试只在零正文轮之后发生，此时计数与 parts 同步
            # 归零），超限即中止整条流。命名避开既有日志测量变量 reasoning_chars。
            reply_budget_chars = 0
            reasoning_budget_chars = 0
            stream = paced_upstream(lambda q: pump(q, url, payload, headers), keepalive=keepalive)
            try:
                async for kind, item in stream:
                    if kind == "idle":
                        yield ": keepalive\n\n"
                        continue
                    if kind == "eof":
                        upstream_ok = True
                        continue
                    if kind == "fatal":
                        yield await settle(item)
                        return
                    line = item or ""
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        continue
                    try:
                        chunk = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(chunk.get("usage"), dict):
                        usage["completion"] = int(chunk["usage"].get("completion_tokens") or 0)
                    choices = chunk.get("choices") or []
                    if not choices:
                        continue
                    choice = choices[0]
                    if choice.get("finish_reason"):
                        finish_reason = choice["finish_reason"]
                    delta = choice.get("delta") or {}
                    if delta.get("reasoning_content"):
                        reasoning_budget_chars += len(delta["reasoning_content"])
                        if reasoning_budget_chars > STREAM_OUTPUT_MAX_CHARS:
                            yield await settle(
                                f"上游思考段超过 {STREAM_OUTPUT_MAX_CHARS} 字上限，已中止（防失控输出耗尽内存）"
                            )
                            return
                        reasoning_parts.append(delta["reasoning_content"])
                    content = delta.get("content")
                    if content:
                        reply_budget_chars += len(content)
                        if reply_budget_chars > STREAM_OUTPUT_MAX_CHARS:
                            yield await settle(
                                f"上游输出超过 {STREAM_OUTPUT_MAX_CHARS} 字上限，已中止（防失控输出耗尽内存）"
                            )
                            return
                        parts.append(content)
                        round_parts.append(content)
                        yield f"data: {json.dumps({'content': content}, ensure_ascii=False)}\n\n"
            finally:
                # 关掉骨架即取消 pump：客户端断开时别留一个正等上游（最长 15 分钟）的任务在跑
                await stream.aclose()

            if not "".join(round_parts).strip():
                # 预算耗尽判据：finish_reason=length，或 usage 用量已经打满本轮预算。
                budget_exhausted = finish_reason == "length" or (
                    request_max_tokens is not None and usage.get("completion", 0) >= request_max_tokens
                )
                # 没有显式预算（None）就没有第二轮可翻倍——此时必须直接报错，
                # 不能 continue 把空正文当成功 done 发出去。
                if (
                    budget_round == 0
                    and max_tokens is not None
                    and budget_exhausted
                    and reasoning_parts
                ):
                    reasoning_chars = sum(len(part) for part in reasoning_parts)
                    first_round_measurements = {
                        "content": 0,
                        "reasoning": reasoning_chars,
                        "budget": request_max_tokens,
                    }
                    logger.info(
                        "_stream_openai 推理耗尽，配置「%s」模型 %s：第一轮 content=0/reasoning=%s 字，"
                        "重试预算=%s tokens",
                        cfg.name,
                        cfg.model,
                        reasoning_chars,
                        min(max_tokens * 2, settings.chapter_budget_ceiling),
                    )
                    continue
                # 上游 200 但零增量：以前这里只发 done，前端「无错也无字」。报出
                # 「哪个配置/模型/端点」，用户才知道该改哪一样。
                # 日志由 error_chunk 统一打一条，这里不再重复打（同一次失败两条 warning 是噪音）。
                # FIX-9 复评 minor：只有**第二轮也确实是预算耗尽**时才附实测句，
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
                        "_stream_openai 推理预算重试仍失败：配置「%s」模型 %s；"
                        "第一轮预算=%s tokens，第一轮 content=%s/reasoning=%s 字；"
                        "第二轮预算=%s tokens，第二轮 content=0/reasoning=%s 字",
                        cfg.name,
                        cfg.model,
                        first_round_measurements.get("budget", max_tokens),
                        first_round_measurements["content"],
                        first_round_measurements["reasoning"],
                        request_max_tokens,
                        sum(len(part) for part in reasoning_parts),
                    )
                yield await settle(
                    empty_output_error(cfg.name, cfg.model, cfg.base_url, stream=True, **measured)
                )
                return
            if budget_round == 1 and first_round_measurements is not None:
                logger.info(
                    "_stream_openai 推理预算重试成功：配置「%s」模型 %s；"
                    "第一轮 content=%s/reasoning=%s 字，第二轮 content=%s/reasoning=%s 字",
                    cfg.name,
                    cfg.model,
                    first_round_measurements["content"],
                    first_round_measurements["reasoning"],
                    sum(len(part) for part in round_parts),
                    sum(len(part) for part in reasoning_parts),
                )
            break

        yield f"data: {json.dumps({'done': True, 'chars': sum(len(x) for x in parts)})}\n\n"
        if upstream_ok and on_complete is not None:
            try:
                await on_complete("".join(parts))
            except Exception:
                pass  # 保存历史失败不影响已完成的回复

    # 抗缓冲头由 app/sse 统一带上（generate_chapter 复用本响应时自动继承）
    return sse_streaming(generate())


class TestIn(BaseModel):
    """测试连通性的入参。

    两种用法（与 ``POST /api/ai/models`` 同一口径）：
    - 传 ``config_id``：``base_url`` / ``api_key`` 从数据库里已保存的配置取
      （模型清单里逐个「测试」走这条路，不必把 key 再送回前端）；
    - 传 ``base_url`` + ``api_key``：dry-run，适合「还没保存配置就先试一下」。

    显式传入的 ``base_url`` / ``api_key`` **优先于** DB 值——这样用户能用新 key
    先测通再保存，不必为了试一次就把草稿写进库。
    """

    base_url: str | None = Field(default=None, max_length=300)
    api_key: str | None = Field(default=None, max_length=300)
    model: str = Field(min_length=1, max_length=200)
    config_id: int | None = None


@router.post("/test")
async def test_connection(
    data: TestIn,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """测试接口连通性（非流式，限制输出长度）。地址带 /v1 后缀也没关系，会自动规范化。

    失败时给出可操作提示（复用 failure_kinds 分类），成功时回报模型名与耗时——
    只回一句「连接成功」不足以判断配置是否真的可用。
    """
    from ..failure_kinds import classify_failure

    base_url = (data.base_url or "").strip()
    api_key = (data.api_key or "").strip()
    # db 仅此分支使用（函数默认值让既有测试无需传 db）：
    # tests/test_ai_factory_pure.py 以 ``test_connection(TestIn(...), None)`` 两参调用，
    # db 落到 ``Depends(get_db)`` 默认值上；不传 config_id 时**绝不触库**，故那处调用无需改动。
    if data.config_id is not None:
        config = await db.get(AIConfig, data.config_id)
        if config is None or config.user_id != user.id:
            raise HTTPException(404, "配置不存在")
        if not base_url:
            base_url = (config.base_url or "").strip()
        if not api_key:
            api_key = (config.api_key or "").strip()
            if not api_key:
                # 该配置库里根本没存 key，用户也没给新 key：别再用「请提供 config_id…」
                # 那句误导人的话——它让人以为是没传参，实际是配置本身缺 key。
                raise HTTPException(400, "该配置没有保存 API Key，请先在配置里填写")
    if not base_url or not api_key:
        raise HTTPException(400, "请提供 config_id，或同时提供 base_url 与 api_key")

    url = _normalize_base(base_url) + "/v1/chat/completions"
    # SSRF 审计（F-edba194892）：dry-run 的 base_url 完全由请求体给出，出站前必须过守卫；
    # 顺带把「错误信息回显上游 body」一并掐掉（下面的非 200 分支只报状态码）。
    try:
        await ensure_public_http_url_async(url)
    except UrlGuardError as exc:
        raise HTTPException(400, f"Base URL 校验失败：{exc}")
    payload = {
        "model": data.model,
        "messages": [{"role": "user", "content": "回复「连接成功」四个字即可。"}],
        "max_tokens": 32,
        "stream": False,
    }

    def fail(status: int, raw: str) -> HTTPException:
        info = classify_failure(raw)
        extra = f"\n建议：{info.hint}" if info.code != "unknown" else ""
        return HTTPException(status, f"{raw}{extra}")

    started = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=False) as client:
            # 天枢前置 Cloudflare 会拦裸 python-urllib UA（403 error code: 1010）；httpx 默认 UA 实测可通，勿改用 urllib/裸 requests。
            resp = await client.post(url, json=payload, headers={"Authorization": f"Bearer {api_key}"})
    except httpx.TimeoutException:
        raise fail(504, f"连接超时（30 秒未响应）：{url}")
    except httpx.HTTPError as exc:
        raise fail(502, f"无法连接 {url}：{exc.__class__.__name__}")
    elapsed_ms = int((time.monotonic() - started) * 1000)

    if resp.status_code == 401 or resp.status_code == 403:
        raise fail(401, f"API Key 无效或没有权限（{resp.status_code}）")
    if resp.status_code == 404:
        raise fail(404, f"接口路径不存在（404）：{url}，请检查 Base URL 是否正确")
    if resp.status_code == 429:
        raise fail(429, "触发限流或额度不足（429）")
    if resp.status_code != 200:
        raise fail(502, f"接口返回 {resp.status_code}")

    # 健壮解析：上游可能返回 {"error": ...}（却带 200）、缺 choices、或推理模型的
    # content 为空而把正文放在 reasoning_content 里——直接取键会 500。
    # SSRF 审计（F-edba194892）：下面的分类仍然读上游 body（给建议用），
    # 但**错误文案一律不回显 body**——只带状态码/分类码/我们自己的建议句。
    try:
        body = resp.json()
    except ValueError:
        raise fail(502, f"接口返回的不是 JSON（HTTP {resp.status_code}）")
    if isinstance(body, dict) and body.get("error"):
        err = body["error"]
        msg = err if isinstance(err, str) else json.dumps(err, ensure_ascii=False)
        info = classify_failure(msg)
        extra = f"\n建议：{info.hint}" if info.code != "unknown" else ""
        raise HTTPException(502, f"接口返回错误（分类 {info.code}）{extra}")
    choices = body.get("choices") if isinstance(body, dict) else None
    if not choices:
        raise fail(502, "响应里没有 choices 字段")
    message = choices[0].get("message") or {}
    content = (message.get("content") or "").strip()
    if not content:
        # 推理模型（如 deepseek-reasoner）有时 content 为空，正文在 reasoning_content
        content = (message.get("reasoning_content") or "").strip()
    if not content:
        raise fail(
            502,
            "接口连通但返回内容为空——该模型可能不支持此调用方式，或已被供应商下架，"
            "请确认模型名是否正确",
        )
    return {
        "ok": True,
        "reply": content[:200],
        "model": body.get("model") or data.model,
        "latency_ms": elapsed_ms,
    }


class ModelsIn(BaseModel):
    """拉取模型列表的入参：二选一传 config_id（用 DB 已存 key）或 base_url+api_key（dry-run）。"""

    base_url: str | None = Field(default=None, max_length=300)
    api_key: str | None = Field(default=None, max_length=300)
    config_id: int | None = None


@router.post("/models")
async def list_models(data: ModelsIn, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """从接口方拉取可用模型列表（OpenAI 兼容 GET /v1/models）。

    两种用法：
    - 传 ``config_id``：从数据库读已保存的 base_url + api_key（推荐，避免重复输入）
    - 传 ``base_url`` + ``api_key``：dry-run（适合"还没保存配置就想试一下"的场景）
    至少传其中一种。
    """
    base_url = (data.base_url or "").strip()
    api_key = (data.api_key or "").strip()
    if data.config_id is not None:
        config = await db.get(AIConfig, data.config_id)
        if config is None or config.user_id != user.id:
            raise HTTPException(404, "配置不存在")
        if not base_url:
            base_url = config.base_url
        if not api_key:
            if not config.api_key:
                raise HTTPException(400, "该配置没有保存 API Key，请先在配置里填写")
            api_key = config.api_key
    if not base_url or not api_key:
        raise HTTPException(400, "请提供 config_id 或同时提供 base_url 与 api_key")
    url = _normalize_base(base_url) + "/v1/models"
    try:
        await ensure_public_http_url_async(url)
    except UrlGuardError as exc:
        raise HTTPException(400, f"Base URL 校验失败：{exc}")
    try:
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=False) as client:
            resp = await client.get(url, headers={"Authorization": f"Bearer {api_key}"})
    except httpx.HTTPError as exc:
        raise HTTPException(400, f"无法连接: {exc.__class__.__name__}")
    if resp.status_code in (401, 403):
        raise HTTPException(400, "API Key 无效或没有权限（401/403）")
    if resp.status_code != 200:
        raise HTTPException(400, f"接口返回 {resp.status_code}")
    try:
        models = sorted(m["id"] for m in resp.json().get("data", []) if isinstance(m, dict) and "id" in m)
    except Exception:
        raise HTTPException(400, "返回内容不是 OpenAI 兼容的模型列表格式")
    return {"models": models}


@router.post("/configs/{config_id}/test")
async def test_saved_config(config_id: int, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """用已保存的 Key 测试某个配置，无需重新输入。"""
    config = await db.get(AIConfig, config_id)
    if config is None or config.user_id != user.id:
        raise HTTPException(404, "配置不存在")
    if not config.api_key:
        raise HTTPException(400, "该配置没有保存 API Key，请编辑并填写")
    return await test_connection(
        TestIn(base_url=config.base_url, api_key=config.api_key, model=config.model), user, db
    )


# ---------- 小说上下文组装 ----------

async def _novel_context(novel: Novel, db: AsyncSession, chapter_id: int | None = None) -> str:
    parts = [f"作品：《{novel.title}》"]
    if novel.author:
        parts.append(f"作者：{novel.author}")
    if novel.genre:
        parts.append(f"类型：{novel.genre}")
    if novel.description:
        parts.append(f"简介：{novel.description}")

    from ..models import Character, Foreshadowing

    chars = (
        await db.execute(select(Character).where(Character.novel_id == novel.id).limit(20))
    ).scalars().all()
    if chars:
        parts.append("主要角色：" + "；".join(f"{c.name}（{c.role}）：{c.description[:100]}" for c in chars))

    fss = (
        await db.execute(
            select(Foreshadowing).where(Foreshadowing.novel_id == novel.id, Foreshadowing.status != "已回收").limit(10)
        )
    ).scalars().all()
    if fss:
        # 批次五 t4 上下文升级：仅标题 → 「标题（埋于第N章）：内容前120字」。
        # N 取冗余章号 planted_chapter_no（None = 未挂章，不写埋于段）；
        # status != 已回收 与 limit 10 口径不变。
        def _fmt_fs(f: Foreshadowing) -> str:
            head = f"{f.title}（埋于第{f.planted_chapter_no}章）：" if f.planted_chapter_no else f"{f.title}："
            return head + (f.content or "")[:120]

        parts.append("未回收伏笔：" + "；".join(_fmt_fs(f) for f in fss))

    if chapter_id:
        chapter = await db.get(Chapter, chapter_id)
        if chapter is not None and chapter.novel_id == novel.id:
            from ..models import Volume
            from ..utils import chapter_display_title, order_chapters

            chapters = (await db.execute(select(Chapter).where(Chapter.novel_id == novel.id))).scalars().all()
            volumes = (await db.execute(select(Volume).where(Volume.novel_id == novel.id))).scalars().all()
            ordered = order_chapters(chapters, volumes)
            number = next((i + 1 for i, c in enumerate(ordered) if c.id == chapter.id), 1)
            title = chapter_display_title(chapter.title, number)
            text = strip_html(chapter.content)
            parts.append(f"当前章节《{title}》正文（节选结尾）：\n{text[-3000:]}")
    return "\n".join(parts)


SYSTEM_PROMPT = (
    "你是一位资深网文创作助手，熟悉中文网文的节奏、爽点与读者期待。"
    "回答使用简体中文，直接给出可用的创作内容或具体建议，避免空泛客套。"
)


class ChatIn(BaseModel):
    novel_id: int
    message: str = Field(min_length=1, max_length=4000)
    chapter_id: int | None = None
    config_id: int | None = None
    skill: str | None = Field(default=None, max_length=60)  # 技能卡 slug，挂接到本轮对话
    # 技能卡要加载的参考文件（rel 路径）；留空 = 按本轮任务关键词自动选择
    skill_docs: list[str] | None = Field(default=None, max_length=40)


@router.get("/history")
async def chat_history(
    novel_id: int,
    limit: int = 50,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """对话历史（按时间正序），用于面板打开时恢复上下文。"""
    novel = await get_owned_novel(novel_id, user, db)
    rows = (
        await db.execute(
            select(ChatMessage)
            .where(ChatMessage.novel_id == novel.id)
            .order_by(ChatMessage.id.desc())
            .limit(min(limit, 200))
        )
    ).scalars().all()
    rows.reverse()
    return [{"role": m.role, "content": m.content, "created_at": m.created_at.isoformat()} for m in rows]


@router.delete("/history")
async def clear_history(novel_id: int, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    novel = await get_owned_novel(novel_id, user, db)
    from sqlalchemy import delete as sql_delete

    await db.execute(sql_delete(ChatMessage).where(ChatMessage.novel_id == novel.id))
    await db.commit()
    return {"ok": True}


async def _save_assistant_reply(novel_id: int, content: str) -> None:
    from ..db import SessionLocal

    async with SessionLocal() as session:
        session.add(ChatMessage(novel_id=novel_id, role="assistant", content=content))
        await session.commit()


@router.post("/chat")
async def chat(data: ChatIn, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    novel = await get_owned_novel(data.novel_id, user, db)
    config = await get_ai_config(user, db, data.config_id)

    history = (
        await db.execute(
            select(ChatMessage).where(ChatMessage.novel_id == novel.id).order_by(ChatMessage.id.desc()).limit(20)
        )
    ).scalars().all()
    history.reverse()

    context = await _novel_context(novel, db, data.chapter_id)
    system = SYSTEM_PROMPT + "\n\n" + context
    if data.skill:
        # 技能卡：注入工作手册 + 按维度加载的参考文件全文 + 服务端工具实测数据。
        # 此前只注入 SKILL.md 正文，卡里「按速查表加载 references/xxx.md」这一步
        # 在 web 应用里从未真正发生（模型看不到磁盘），参考清单形同不存在。
        from .skills import READING_CARDS, card_block, get_card, novel_texts, reading_context, tool_output_for

        card = get_card(data.skill)
        if card is None:
            raise HTTPException(404, "技能卡不存在")
        tool_out = tool_output_for(data.skill, await novel_texts(db, novel.id))
        # 拆书卡：模型没有文件系统，由服务端按卡内阅读量规则代读（黄金三章 +
        # 每卷抽样 + 章节索引），否则「拆这本书」连第 2、3 章原文都读不到。
        reading = await reading_context(db, novel.id) if data.skill in READING_CARDS else ""
        system += "\n\n" + card_block(
            data.skill, task=data.message, requested=data.skill_docs, tool_output=tool_out, reading=reading
        )
    messages = [{"role": "system", "content": system}]
    messages += [{"role": m.role, "content": m.content} for m in history]
    messages.append({"role": "user", "content": data.message})

    db.add(ChatMessage(novel_id=novel.id, role="user", content=data.message))
    await db.commit()
    return await _stream_openai(
        config, messages, on_complete=lambda text: _save_assistant_reply(novel.id, text)
    )


class QuickActionIn(BaseModel):
    novel_id: int
    chapter_id: int | None = None
    instruction: str = Field(default="", max_length=1000)
    config_id: int | None = None
    target_words: int | None = Field(default=None, ge=50, le=4000)  # 续写字数（P3-2）


ACTION_PROMPTS = {
    "continue": "请基于以上设定与当前章节内容，直接续写约 800 字的正文。只输出正文，不要解释。",
    "outline": "请基于以上设定，为后续剧情设计 5 个章节的大纲建议，每章一行，格式「章节名：剧情要点」。",
    "review": "请审查当前章节内容，指出其中可能存在的逻辑矛盾、设定冲突或与未回收伏笔的脱节，按条列出并给出修改建议。",
    # B5 整章润色：输出改写全文（前端流式接收后可一键替换，原文走快照兜底）
    "polish": "请润色以上章节全文：优化语句流畅度、修正标点与明显语病、增强画面感，但严格保持情节走向、人物对话含义与段落顺序不变，不要增删情节。直接输出润色后的完整正文（纯文本，段落之间空一行），不要输出标题、解释或任何额外内容。",
}


@router.post("/action/{action}")
async def quick_action(
    action: str, data: QuickActionIn, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    if action not in ACTION_PROMPTS:
        raise HTTPException(404, "不支持的操作")
    novel = await get_owned_novel(data.novel_id, user, db)
    config = await get_ai_config(user, db, data.config_id)
    # B5 润色：注入章节全文（而非 _novel_context 的末尾 3000 字节选）
    if action == "polish":
        if not data.chapter_id:
            raise HTTPException(400, "润色需要指定章节")
        chapter = await db.get(Chapter, data.chapter_id)
        if chapter is None or chapter.novel_id != novel.id:
            raise HTTPException(404, "章节不存在")
        full_text = strip_html(chapter.content).strip()
        if len(full_text) < 20:
            raise HTTPException(400, "章节内容太短，无需润色")
        if len(full_text) > 15000:
            raise HTTPException(400, "章节超 15000 字，请分段润色（BubbleMenu 选中段落用 AI 改写）")
        context = (
            f"作品：《{novel.title}》\n\n"
            f"待润色章节《{chapter.title or '未命名'}》全文：\n{full_text}"
        )
    else:
        context = await _novel_context(novel, db, data.chapter_id)
    prompt = ACTION_PROMPTS[action]
    # 续写：用户可指定字数（短 200 / 中 500 / 长 1500）
    if action == "continue" and data.target_words:
        prompt = f"请基于以上设定与当前章节内容，直接续写约 {data.target_words} 字的正文。只输出正文，不要解释。"
    if data.instruction:
        prompt += f"\n补充要求：{data.instruction}"
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": context + "\n\n" + prompt},
    ]
    # 整章润色要返回**全文**（输入允许 15000 字）：给足预算，绝不能被默认上限静默截断。
    # 其余动作（续写/大纲建议/审查）沿用旧行为：不传预算 = 不限长。
    # A3：润色整章按 2000 字目标给额度（含推理预留），不再写死 24000。
    return await _stream_openai(config, messages, max_tokens=budget_for_words(2000) if action == "polish" else None)
