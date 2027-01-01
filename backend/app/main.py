from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from .config import settings
from .db import engine, init_db
from .routers import ai, ai_assist, ai_deconstruct, ai_extras, ai_factory, ai_import, auth, batch, censor as censor_router, chapters, evidence, export, hooks, integrations, library, novels, pomodoro, recycle, relations, search, sso, skills, snapshots, stats, volumes, settings as settings_router


async def _auto_backup_loop():
    """每 30 分钟检查一次：给开启自动备份且今日未备份的用户备份到 AList。"""
    import asyncio

    from .nightly import nightly_tick
    from .routers.integrations import auto_backup_tick

    while True:
        for tick in (auto_backup_tick, nightly_tick):
            try:
                await tick()
            except Exception:  # noqa: BLE001  后台任务绝不炸掉主进程
                pass
        await asyncio.sleep(30 * 60)


async def _xj_sync_loop():
    """每 60 秒醒一次：给启用同步且已到点的用户跑一轮璇玑 ↔ 资料库对账（批E r5）。

    每轮的查库/到期判定/逐个执行都在 ``xj_sync._xj_sync_tick`` 里（那里对**单个**
    config 的异常只 ``logging.warning`` 后继续下一个，并自建 SessionLocal）；
    本循环只负责节拍，且绝不因一轮异常退出——与 ``_auto_backup_loop`` 同款写法。
    """
    import asyncio
    import logging

    from .xj_sync import _xj_sync_tick

    logger = logging.getLogger("beidou.xj_sync")
    while True:
        await asyncio.sleep(60)
        try:
            await _xj_sync_tick()
        except Exception:  # noqa: BLE001  后台任务绝不炸掉主进程
            logger.warning("璇玑定时同步轮次异常", exc_info=True)


@asynccontextmanager
async def lifespan(app: FastAPI):
    import asyncio

    await init_db()
    backup_task = asyncio.create_task(_auto_backup_loop())
    xj_sync_task = asyncio.create_task(_xj_sync_loop())
    yield
    backup_task.cancel()
    xj_sync_task.cancel()
    # 必须 await 收尾：cancel() 只是"发出取消请求"，被取消的任务要等下一次事件循环调度
    # 才真正结束。这里若直接返回，关服瞬间两条循环仍是 pending —— 本仓实测后果是同进程
    # 反复建拆 TestClient 的测试会卡死在 anyio blocking portal 的 join()。
    # return_exceptions=True 让 CancelledError 被 gather 收集而不是抛回本协程，
    # 免得把正常关服变成一次异常。
    await asyncio.gather(backup_task, xj_sync_task, return_exceptions=True)


app = FastAPI(title="北斗 · AI 网文创作平台", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 全局安全响应头：禁用 Referrer 外泄（防 SSO 票等敏感参数经 Referer 泄漏）
@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["Referrer-Policy"] = "no-referrer"
    return response

app.include_router(auth.router)
app.include_router(sso.router)
app.include_router(novels.router)
app.include_router(volumes.router)
app.include_router(chapters.router)
app.include_router(evidence.router)
app.include_router(censor_router.router)
app.include_router(settings_router.router)
app.include_router(ai.router)
app.include_router(pomodoro.router)
app.include_router(recycle.router)
app.include_router(skills.router)
app.include_router(library.router)
app.include_router(integrations.router)
app.include_router(export.router)
app.include_router(stats.router)
app.include_router(search.router)
app.include_router(snapshots.router)
app.include_router(relations.router)
app.include_router(ai_factory.router)
app.include_router(batch.router)
app.include_router(ai_import.router)
app.include_router(ai_extras.router)
app.include_router(ai_assist.router)
app.include_router(ai_deconstruct.router)
app.include_router(hooks.router)


@app.get("/api/health")
async def health():
    return {"ok": True, "name": "beidou"}


@app.get("/health")
async def unified_health():
    """统一健康端点（P0-3）：与璇玑/天宫一致，GET /health → {ok, name, db}。

    探活方式：对 SQLite 执行 ``SELECT 1``；失败则 db=False。保留上方
    ``/api/health`` 仅做向后兼容，不再扩展。
    """
    from sqlalchemy import text

    try:
        async with engine.begin() as conn:
            await conn.execute(text("SELECT 1"))
        db_ok = True
    except Exception:
        db_ok = False
    return {"ok": db_ok, "name": "beidou", "db": db_ok}


# 静态托管前端构建产物（SPA 回退）
static_dir = Path(settings.static_dir) if settings.static_dir else None
# 前端入口 HTML 必须每次回源校验，否则浏览器会启发式缓存旧 index.html，
# 导致部署新版本后用户仍拿到引用旧资源哈希的页面（表现为白屏或资源 404）。
# 与天宫的 Cache-Control: no-cache 口径保持一致。
# 注：/assets 下的文件名带内容哈希，可长期缓存，故仅对 SPA 回退响应加此头。
_SPA_HTML_HEADERS = {"Cache-Control": "no-cache"}

if static_dir and (static_dir / "index.html").exists():
    app.mount("/assets", StaticFiles(directory=static_dir / "assets"), name="assets")

    @app.get("/{full_path:path}")
    async def spa(full_path: str) -> FileResponse:
        """SPA 回退：命中静态目录内的真实文件则返回之，否则回退 index.html。

        安全：``full_path`` 来自 URL 路径段（Starlette 已做 URL 解码，
        ``%2e%2e%2f`` 会变成 ``../``）。先 ``resolve()`` 归一化目标路径，
        再用 ``is_relative_to`` 校验其仍位于静态目录之内；不满足（含符号
        链接逃逸、绝对路径注入等）一律回退 index.html，杜绝读取静态
        目录之外的任意文件。
        """
        root = static_dir.resolve()
        target = (static_dir / full_path).resolve()
        if full_path and target.is_relative_to(root) and target.is_file():
            return FileResponse(target, headers=_SPA_HTML_HEADERS)
        return FileResponse(static_dir / "index.html", headers=_SPA_HTML_HEADERS)
