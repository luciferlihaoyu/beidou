"""第三方集成：AList 原生接口（备份/上传/封面存储）与璇玑知识库（预留）。

配置存于 integration_configs 表（每用户一行），密码类字段不出接口。
"""

import io
import json
import os
import tempfile
import zipfile
from datetime import datetime, timezone

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import create_engine, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..alist import AlistClient, AlistError
from ..db import Base, get_db
from ..deps import get_current_user
from ..url_guard import UrlGuardError, ensure_public_http_url_async, guarded_request
from ..models import (
    AiChapterJob,
    AiProject,
    Chapter,
    ChapterSnapshot,
    Character,
    CharacterRelation,
    ChatMessage,
    Foreshadowing,
    IntegrationConfig,
    LibraryFolder,
    LibraryItem,
    Novel,
    NovelTerm,
    OutlineNode,
    PomoLog,
    RecycleBin,
    User,
    Volume,
    WorldviewEntry,
    WritingHourlyStat,
    WritingStat,
)

router = APIRouter(prefix="/api/integrations", tags=["integrations"])


async def _get_config(user: User, db: AsyncSession) -> IntegrationConfig:
    result = await db.execute(select(IntegrationConfig).where(IntegrationConfig.user_id == user.id))
    config = result.scalars().first()
    if config is None:
        config = IntegrationConfig(user_id=user.id)
        db.add(config)
        await db.commit()
        await db.refresh(config)
    return config


class IntegrationIn(BaseModel):
    alist_url: str = Field(default="", max_length=300)
    alist_username: str = Field(default="", max_length=100)
    alist_password: str = Field(default="", max_length=300)  # 留空 = 不修改
    alist_root: str = Field(default="", max_length=200)  # 留空 = 直接用该 AList 账户的基本路径作为根目录
    xuanji_url: str = Field(default="", max_length=300)
    xuanji_api_key: str = Field(default="", max_length=300)  # 留空 = 不修改
    auto_backup_enabled: bool = False
    # 批E r4：资料库双向同步三字段可写（xj_sync_last_at 是**只读留痕**，只在 GET 回显，
    # 本模型不收——避免前端回传把调度节奏写歪）。
    # M1「留空=不改」：三键一律 Optional，**None（= body 里没这个键）→ PUT 不触碰该列**，
    # 与上面 xuanji_api_key 同款约定；要关掉/清空就**显式**传 False / ""（空串即清空白名单）。
    xj_sync_enabled: bool | None = None
    xj_sync_folders: str | None = Field(default=None, max_length=500)  # 逗号分隔的璇玑文件夹白名单
    xj_sync_interval_min: int | None = Field(default=None, ge=5, le=1440)  # 钳位 5 分钟..24 小时


@router.get("")
async def get_integration(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    config = await _get_config(user, db)
    return {
        "alist_url": config.alist_url,
        "alist_username": config.alist_username,
        "alist_root": config.alist_root,
        "has_alist_password": bool(config.alist_password),
        "xuanji_url": config.xuanji_url,
        "has_xuanji_key": bool(config.xuanji_api_key),
        "auto_backup_enabled": config.auto_backup_enabled,
        "last_backup_at": config.last_backup_at,
        # 批E r4：同步四字段（前三可写、last_at 只读回显）
        "xj_sync_enabled": config.xj_sync_enabled,
        "xj_sync_folders": config.xj_sync_folders,
        "xj_sync_interval_min": config.xj_sync_interval_min,
        "xj_sync_last_at": config.xj_sync_last_at,
    }


@router.put("")
async def save_integration(data: IntegrationIn, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    config = await _get_config(user, db)
    # SSRF 审计（F-04dff08c15）：alist_url / xuanji_url 是用户可控出站目标——保存入口先过
    # 统一守卫（留空 = 清空/停用该集成，不校验）；每次出站前另有逐跳复核。
    if data.alist_url.strip():
        try:
            await ensure_public_http_url_async(data.alist_url)
        except UrlGuardError as exc:
            raise HTTPException(400, f"AList 地址校验失败：{exc}")
    if data.xuanji_url.strip():
        try:
            await ensure_public_http_url_async(data.xuanji_url)
        except UrlGuardError as exc:
            raise HTTPException(400, f"璇玑地址校验失败：{exc}")
    config.alist_url = data.alist_url.strip()
    config.alist_username = data.alist_username.strip()
    config.alist_root = ("/" + data.alist_root.strip().strip("/")) if data.alist_root.strip() else "/"
    config.xuanji_url = data.xuanji_url.strip()
    config.auto_backup_enabled = data.auto_backup_enabled
    # 批E r4 + M1：同步三字段「留空=不改」——只有显式传了（非 None）才落库。
    # 白名单按原样存（解析期再做全角逗号/空白归一，见 xj_sync）；显式 "" 即清空。
    if data.xj_sync_enabled is not None:
        config.xj_sync_enabled = data.xj_sync_enabled
    if data.xj_sync_folders is not None:
        config.xj_sync_folders = data.xj_sync_folders.strip()
    if data.xj_sync_interval_min is not None:
        config.xj_sync_interval_min = data.xj_sync_interval_min
    if data.alist_password:
        config.alist_password = data.alist_password
    if data.xuanji_api_key:
        config.xuanji_api_key = data.xuanji_api_key
    await db.commit()
    return {"ok": True}


def _alist_client(config: IntegrationConfig) -> AlistClient:
    if not (config.alist_url and config.alist_username and config.alist_password):
        raise HTTPException(400, "请先完整填写 AList 地址、账号和密码")
    return AlistClient(config.alist_url, config.alist_username, config.alist_password)


@router.post("/alist/test")
async def test_alist(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """分步诊断 AList：① 登录与读取 → ② 创建目录 → ③ 写入并删除测试文件。"""
    config = await _get_config(user, db)
    client = _alist_client(config)
    root = config.alist_root.strip("/")

    # ① 登录 + 原生接口读取（网络异常已在客户端内统一包装为 AlistError）
    try:
        await client.test()
    except AlistError as exc:
        if exc.status == 0:
            # status==0 表示请求未到达业务层（域名/DNS/连接失败等网络层错误）
            raise HTTPException(400, f"无法连接 AList，请检查地址与网络（{exc.message}）")
        raise HTTPException(400, f"AList 拒绝了登录：{exc.message}。请核对用户名和密码")

    # ② 确认根目录存在（不创建根目录本身——账户通常被限制在某个文件夹内，
    #    碰上级路径会被拒），只在根目录下创建子目录
    try:
        root_exists = await client.exists(root or "/")
    except AlistError as exc:
        raise HTTPException(400, f"登录成功，但检查基本路径失败：{exc.message}")
    if not root_exists:
        raise HTTPException(
            400,
            f"基本路径 /{root} 不存在。请检查「基本路径」设置是否正确，"
            "或先在 AList 文件管理里创建该文件夹",
        )
    try:
        for sub in ("backup", "uploads", "covers"):
            await client.ensure_dirs(f"{root}/{sub}")
    except AlistError as exc:
        raise HTTPException(
            400,
            f"读取正常，但在 /{root} 下创建子目录失败：{exc.message}。该账号可能对此目录没有写入权限，"
            "请到 AList 后台确认该账号的权限设置",
        )

    # ③ 真实写入测试：写到 backup 子目录（与 backup_to_alist 同路径），避免
    # 部分挂载"根目录只读、子目录可写"导致的"测试失败但备份成功"假阳性
    probe = f"{root}/backup/.beidou-write-test" if root else "/backup/.beidou-write-test"
    try:
        await client.put(probe, b"ok", "text/plain")
        await client.remove(probe)
    except AlistError as exc:
        raise HTTPException(
            400,
            f"目录已就绪，但写入测试文件失败：{exc.message}。目标存储可能不允许写入"
            "（如部分网盘挂载），请把该 AList 账户挂载到一个可写的本地存储作为其根目录",
        )

    return {"ok": True, "message": f"连接成功，{config.alist_root}（backup、uploads、covers）已就绪，读写均正常"}


def _orm_row_dict(obj) -> dict:
    """把 ORM 持久化对象展开成列名 -> 值的字典（含主键 id，跨表引用关系随行保留）。"""
    return {c.name: getattr(obj, c.name) for c in obj.__table__.columns}


async def _collect_user_rows(db: AsyncSession, user_id: int) -> dict[str, list[dict]]:
    """按白名单收集该用户的全部数据行，返回 {表名: [行字典]}。

    审计修复（原 integrations.py:181）：旧实现把整库 SQLite 文件直接打包进 zip，
    任何登录用户都能借此拖走全站数据（他人正文/记忆 + 明文第三方凭据列）。
    现改为**白名单**导出——fail-safe 语义：只有登记过的表才可能进备份，
    新增表若忘记登记，后果是「少备份」而不是「多泄密」。

    以下内容**不进备份**，逐表理由：
    - integration_configs：alist_password / xuanji_api_key 是明文第三方凭据列，
      恢复后由用户在「集成」页重填；
    - ai_configs：api_key 是 AI 提供商明文凭据列，恢复后由用户重填；
    - library_folders / library_items 中 novel_id 为 NULL 的行：公共库
      （见 library.py——「novel_id 为 None 表示公共库（全用户共享）」），
      无个人归属，不属于「该用户自己的数据行」，被 novel_id IN (...) 天然排除；
    - users 仅导出本人一行（见下），其他用户的行一律不进。
    """
    rows: dict[str, list[dict]] = {}

    # 本人账号行：仅一行，保证恢复（停服替换 beidou.db）后 novels.user_id 等
    # 归属仍能解析到本人用户名；其他用户行（含其 password_hash）绝不进备份。
    me = (await db.execute(select(User).where(User.id == user_id))).scalars().first()
    if me is not None:
        rows[User.__tablename__] = [_orm_row_dict(me)]

    # 直接挂 user_id 的表
    for model in (Novel, AiProject, PomoLog, RecycleBin):
        result = await db.execute(select(model).where(model.user_id == user_id))
        rows[model.__tablename__] = [_orm_row_dict(o) for o in result.scalars().all()]

    # 经 novel_id 归属的表（novel 属于本人）——select(列) 的 scalars() 已是 int 标量，直接收集
    novel_ids = (await db.execute(select(Novel.id).where(Novel.user_id == user_id))).scalars().all()
    for model in (
        Volume,
        Chapter,
        Character,
        WorldviewEntry,
        Foreshadowing,
        NovelTerm,
        OutlineNode,
        ChatMessage,
        WritingStat,
        WritingHourlyStat,
        CharacterRelation,
        LibraryFolder,
        LibraryItem,
    ):
        if not novel_ids:
            rows[model.__tablename__] = []
            continue
        result = await db.execute(select(model).where(model.novel_id.in_(novel_ids)))
        rows[model.__tablename__] = [_orm_row_dict(o) for o in result.scalars().all()]

    # 二级归属：chapter_snapshots.chapter_id → chapters、ai_chapter_jobs.project_id → ai_projects
    chapter_ids = [r["id"] for r in rows.get(Chapter.__tablename__, [])]
    project_ids = [r["id"] for r in rows.get(AiProject.__tablename__, [])]
    for model, ref_col, ref_ids in (
        (ChapterSnapshot, ChapterSnapshot.chapter_id, chapter_ids),
        (AiChapterJob, AiChapterJob.project_id, project_ids),
    ):
        if not ref_ids:
            rows[model.__tablename__] = []
            continue
        result = await db.execute(select(model).where(ref_col.in_(ref_ids)))
        rows[model.__tablename__] = [_orm_row_dict(o) for o in result.scalars().all()]

    return rows


def _build_scoped_db_bytes(rows_by_table: dict[str, list[dict]]) -> bytes:
    """把白名单行重建为独立 SQLite 库，返回其字节流。

    schema 按**当前代码**的 Base.metadata 生成（含索引）：恢复到本版本代码时
    表结构必然匹配。行以 SQLAlchemy 表插入（datetime 等类型由列类型正确序列化），
    主键 id 原样保留，章节快照/AI 任务等跨表引用关系不变。
    """
    fd, tmp_path = tempfile.mkstemp(prefix="beidou-scope-", suffix=".db")
    os.close(fd)
    engine = create_engine(f"sqlite:///{tmp_path}")
    try:
        with engine.begin() as conn:
            Base.metadata.create_all(conn)
            for name, table_rows in rows_by_table.items():
                if not table_rows:
                    continue
                conn.execute(Base.metadata.tables[name].insert(), table_rows)
        with open(tmp_path, "rb") as fh:
            return fh.read()
    finally:
        engine.dispose()
        os.unlink(tmp_path)


async def _do_backup(config: IntegrationConfig, db: AsyncSession, user_id: int) -> dict:
    """备份核心：导出**该用户自己的数据行**重建 SQLite，打包 zip 上传 AList。

    供手动端点与自动后台任务共用（db 为请求侧/任务侧会话，user_id 为备份归属人）。
    zip 布局与旧版兼容：beidou.db + manifest.json，前端/恢复流程（停服替换文件）不变。
    """
    client = _alist_client(config)

    rows_by_table = await _collect_user_rows(db, user_id)
    scoped_db = _build_scoped_db_bytes(rows_by_table)

    now = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("beidou.db", scoped_db)
        zf.writestr(
            "manifest.json",
            json.dumps(
                {
                    "app": "beidou",
                    "created_at": now,
                    "format": "sqlite-zip",
                    "scope": "user",  # 审计修复：产物只含该用户的数据行，不再是整库
                },
                ensure_ascii=False,
                indent=2,
            ),
        )
    data = buf.getvalue()
    remote = f"{config.alist_root.strip('/')}/backup/beidou-{now}.zip"
    try:
        # AList 原生 put 不自动建目录——先确保 backup/ 存在，否则报路径不存在
        await client.ensure_dirs(f"{config.alist_root.strip('/')}/backup")
        await client.put(remote, data, "application/zip")
    except AlistError as exc:
        raise HTTPException(400, str(exc))
    return {"ok": True, "path": remote, "size": len(data)}


@router.post("/alist/backup")
async def backup_to_alist(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """把本人数据行重建为 SQLite 打包 zip 上传到 AList 的 {root}/backup/ 目录。"""
    config = await _get_config(user, db)
    result = await _do_backup(config, db, user.id)
    config.last_backup_at = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    await db.commit()
    return result


async def auto_backup_tick() -> int:
    """后台定时任务一跳：给开启自动备份且今日未备份的用户执行备份。返回执行数。"""
    from sqlalchemy import select as _select

    from ..db import SessionLocal
    from ..models import IntegrationConfig as IC

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    async with SessionLocal() as db:
        rows = (
            (await db.execute(_select(IC).where(IC.auto_backup_enabled.is_(True))))
            .scalars()
            .all()
        )
        n = 0
        for config in rows:
            if not config.alist_url or config.last_backup_at == today:
                continue
            try:
                await _do_backup(config, db, config.user_id)
                config.last_backup_at = today
                await db.commit()
                n += 1
            except Exception:  # noqa: BLE001  单个用户备份失败不影响其他人
                await db.rollback()
        return n


@router.get("/alist/backups")
async def list_alist_backups(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """列出 AList 上 {root}/backup/ 目录里的 beidou-*.zip 备份，按时间倒序（最新在前）。

    返回 [{filename, size, modified_at}]。仅列出 beidou- 开头的 zip，避免误暴露其他文件。
    失败时抛 400，错误文案与 backup 端点一致。
    """
    config = await _get_config(user, db)
    client = _alist_client(config)
    root = config.alist_root.strip("/")
    backup_dir = f"{root}/backup" if root else "/backup"
    try:
        items = await client.list_dir(backup_dir)
    except AlistError as exc:
        raise HTTPException(400, f"读取 AList 备份目录失败：{exc.message}")
    backups = []
    for item in items:
        name = item.get("name") or ""
        if not (name.startswith("beidou-") and name.endswith(".zip")):
            continue
        if item.get("is_dir"):
            continue
        modified = item.get("modified") or item.get("updated_at") or ""
        backups.append({
            "filename": name,
            "size": int(item.get("size") or 0),
            "modified_at": str(modified),
        })
    backups.sort(key=lambda b: b["modified_at"], reverse=True)
    return {"backups": backups}


@router.get("/alist/backups/{filename:path}/download")
async def download_alist_backup(
    filename: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """从 AList 拉一个备份 zip 到本地下载（流式）。用户在 UI 选备份后浏览器直接下载。

    路径防穿越：filename 必须以 beidou- 开头、.zip 结尾，且不含 "/"（防 ../）。
    """
    if not (filename.startswith("beidou-") and filename.endswith(".zip")):
        raise HTTPException(400, "备份文件名必须以 beidou- 开头、.zip 结尾")
    if "/" in filename or "\\" in filename or ".." in filename:
        raise HTTPException(400, "备份文件名非法")
    config = await _get_config(user, db)
    client = _alist_client(config)
    root = config.alist_root.strip("/")
    remote = f"{root}/backup/{filename}" if root else f"/backup/{filename}"
    try:
        data = await client.get_bytes(remote)
    except AlistError as exc:
        raise HTTPException(400, f"从 AList 拉取备份失败：{exc.message}")
    return StreamingResponse(
        io.BytesIO(data),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ---------- 璇玑知识库 ----------

async def _xuanji_base(config: IntegrationConfig) -> str:
    """取璇玑出站基址并过出站守卫（SSRF 审计 F-04dff08c15：保存时校验 + 这里每次出站前复核）。"""
    if not config.xuanji_url:
        raise HTTPException(400, "请先在「账号设置 → 集成」里填写璇玑地址")
    base = config.xuanji_url.rstrip("/")
    try:
        await ensure_public_http_url_async(base)
    except UrlGuardError as exc:
        raise HTTPException(400, f"璇玑地址校验失败：{exc}")
    return base


async def _xuanji_call(config: IntegrationConfig, procedure: str, input_data: dict | None = None):
    """调用璇玑的 tRPC 查询接口（superjson 格式，GET）。返回解包后的 data。

    出站走 guarded_request：重定向不自动跟随、每一跳重新校验解析地址，
    响应体缓冲有上限（SSRF 审计 F-04dff08c15）。
    """
    base = await _xuanji_base(config)
    url = f"{base}/api/trpc/{procedure}"
    params = {}
    if input_data is not None:
        params["input"] = json.dumps({"json": input_data}, ensure_ascii=False)
    headers = {}
    if config.xuanji_api_key:
        headers["Authorization"] = f"Bearer {config.xuanji_api_key}"
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await guarded_request(client, "GET", url, params=params, headers=headers)
    except UrlGuardError as exc:
        raise HTTPException(400, f"璇玑地址校验失败：{exc}")
    except httpx.HTTPError as exc:
        raise HTTPException(400, f"无法连接璇玑: {exc.__class__.__name__}")
    if resp.status_code in (401, 403):
        raise HTTPException(
            400,
            "璇玑拒绝了访问（401/403）。请检查 API Key 是否正确"
            "（在璇玑后台 → 智能助手/Agent 中创建 API Key，权限需包含读取）",
        )
    try:
        payload = resp.json()
    except ValueError:
        raise HTTPException(400, f"璇玑返回了无法解析的内容（HTTP {resp.status_code}），请确认地址指向璇玑站点")
    if resp.status_code >= 400 or "error" in payload:
        msg = ""
        try:
            msg = payload["error"]["json"]["message"]
        except (KeyError, TypeError):
            pass
        raise HTTPException(400, f"璇玑接口错误（HTTP {resp.status_code}）：{msg or '未知错误'}")
    # superjson 信封：{"result": {"data": {"json": ...}}}
    try:
        return payload["result"]["data"]["json"]
    except (KeyError, TypeError):
        raise HTTPException(400, "璇玑返回格式不符合预期（非 tRPC/superjson 响应）")


@router.post("/xuanji/test")
async def test_xuanji(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """璇玑连通性测试：ping 公共接口探活 + 带 Key 读知识库树验证权限。"""
    config = await _get_config(user, db)
    base = await _xuanji_base(config)
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await guarded_request(client, "GET", f"{base}/api/trpc/ping")
    except UrlGuardError as exc:
        raise HTTPException(400, f"璇玑地址校验失败：{exc}")
    except httpx.HTTPError as exc:
        raise HTTPException(400, f"无法连接璇玑: {exc.__class__.__name__}")
    if resp.status_code >= 400:
        raise HTTPException(400, f"璇玑不可达（HTTP {resp.status_code}），请检查地址")
    tree = await _xuanji_call(config, "kb.getTree")
    folders = tree.get("folders", []) if isinstance(tree, dict) else []
    docs = tree.get("documents", []) if isinstance(tree, dict) else []
    return {"ok": True, "message": f"连接成功：{len(folders)} 个文件夹、{len(docs)} 篇文档可读取"}


@router.get("/xuanji/tree")
async def xuanji_tree(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """读取璇玑知识库的文件夹与文档列表。"""
    config = await _get_config(user, db)
    tree = await _xuanji_call(config, "kb.getTree")
    if not isinstance(tree, dict):
        raise HTTPException(400, "璇玑返回格式异常")
    folders = [
        {"id": f.get("id"), "name": f.get("name"), "parentId": f.get("parentId"), "icon": f.get("icon")}
        for f in tree.get("folders", [])
    ]
    documents = [
        {
            "id": d.get("id"),
            "title": d.get("title"),
            "folderId": d.get("folderId"),
            "format": d.get("format"),
            "updatedAt": str(d.get("updatedAt") or ""),
        }
        for d in tree.get("documents", [])
    ]
    return {"folders": folders, "documents": documents}


@router.get("/xuanji/search")
async def xuanji_search(
    q: str = Query(min_length=1, max_length=100),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """按标题搜索璇玑文档。"""
    config = await _get_config(user, db)
    docs = await _xuanji_call(config, "kb.searchDocuments", {"query": q})
    return [
        {"id": d.get("id"), "title": d.get("title"), "folderId": d.get("folderId"), "updatedAt": str(d.get("updatedAt") or "")}
        for d in (docs or [])
    ]


async def _xuanji_mcp(config: IntegrationConfig, tool: str, args: dict):
    """调璇玑 MCP 工具（JSON-RPC over HTTP，POST /api/mcp）。

    写能力走这里（document_upsert/folder_create 等 MCP 工具），
    读取走 _xuanji_call（tRPC）。响应兼容纯 JSON 与 SSE（text/event-stream）。
    """
    base = await _xuanji_base(config)
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if config.xuanji_api_key:
        headers["Authorization"] = f"Bearer {config.xuanji_api_key}"
    payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}}
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await guarded_request(client, "POST", f"{base}/api/mcp", json=payload, headers=headers)
    except UrlGuardError as exc:
        raise HTTPException(400, f"璇玑地址校验失败：{exc}")
    except httpx.HTTPError as exc:
        raise HTTPException(400, f"无法连接璇玑: {exc.__class__.__name__}")
    if resp.status_code in (401, 403):
        raise HTTPException(400, "璇玑拒绝了访问（401/403）——写操作需要带 write 权限的 API Key")
    # SSE 响应：取最后一条 data: JSON
    body_text = resp.text
    if "text/event-stream" in resp.headers.get("content-type", ""):
        data_lines = [l[5:].strip() for l in body_text.splitlines() if l.startswith("data:")]
        if not data_lines:
            raise HTTPException(400, "璇玑 MCP 返回了空事件流")
        body_text = data_lines[-1]
    try:
        rpc = json.loads(body_text)
    except ValueError:
        raise HTTPException(400, f"璇玑 MCP 返回无法解析（HTTP {resp.status_code}）")
    if "error" in rpc:
        raise HTTPException(400, f"璇玑工具错误：{rpc['error'].get('message', '未知')}")
    # MCP 工具结果：result.content[0].text（JSON 字符串）
    try:
        text = rpc["result"]["content"][0]["text"]
        return json.loads(text)
    except (KeyError, IndexError, TypeError, ValueError):
        return rpc.get("result", {})


async def _xuanji_ensure_folder(config: IntegrationConfig, name: str):
    """按名找璇玑目录，找不到就建，返回 folder_id（失败返回 None）。"""
    if not name.strip():
        return None
    folders = await _xuanji_mcp(config, "folder_list", {})
    folder_list = folders.get("folders", folders) if isinstance(folders, dict) else folders
    if isinstance(folder_list, list):
        for f in folder_list:
            if isinstance(f, dict) and f.get("name") == name.strip():
                return f.get("id")
    created = await _xuanji_mcp(config, "folder_create", {"name": name.strip()})
    return created.get("id") if isinstance(created, dict) else None


@router.post("/xuanji/sync")
async def xuanji_sync(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """手动全对账（批E r4）：入方向（璇玑→北斗）+ dirty 批量兜底回写（北斗→璇玑）。

    持 ``xj_sync._SYNC_LOCK``（在 ``sync_all`` 内），与定时循环、resolve 强回写互斥——
    锁内完成「读 config → 改库 → commit」，绝不与另一轮对账交错（E2）。
    返回入方向 7 键 + ``{pushed, missing, push_failed}``。
    """
    from ..xj_sync import sync_all

    config = await _get_config(user, db)
    if not config.xuanji_url.strip():
        raise HTTPException(400, "请先在「账号设置 → 集成」里填写璇玑地址")
    if not config.xj_sync_folders.strip():
        raise HTTPException(400, "请先勾选要同步的璇玑文件夹（白名单）")
    return await sync_all(config, db)


class XuanjiUploadIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    content: str = Field(min_length=1, max_length=100000)
    folder_name: str = Field(default="", max_length=100)  # 给了就归档到该目录（不存在则创建）


@router.post("/xuanji/upload")
async def xuanji_upload(data: XuanjiUploadIn, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """往璇玑知识库上传文档（document_upsert 幂等：同标题覆盖更新不重复）。"""
    config = await _get_config(user, db)
    folder_id = await _xuanji_ensure_folder(config, data.folder_name)
    args: dict = {"title": data.title.strip(), "content": data.content}
    if folder_id is not None:
        args["folderId"] = folder_id
    result = await _xuanji_mcp(config, "document_upsert", args)
    return {"ok": True, "result": result}


@router.get("/xuanji/document/{doc_id}")
async def xuanji_document(doc_id: int, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """读取璇玑单篇文档全文。"""
    config = await _get_config(user, db)
    doc = await _xuanji_call(config, "kb.getDocument", {"id": doc_id})
    if not doc:
        raise HTTPException(404, "璇玑中不存在这篇文档")
    return {
        "id": doc.get("id"),
        "title": doc.get("title"),
        "content": doc.get("content") or "",
        "format": doc.get("format"),
    }


class XuanjiImportIn(BaseModel):
    document_id: int
    novel_id: int | None = None
    folder_id: int | None = None


@router.post("/xuanji/import")
async def xuanji_import(data: XuanjiImportIn, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """把璇玑文档导入为北斗资料库条目。"""
    from ..models import LibraryFolder, LibraryItem

    if data.novel_id is not None:
        from ..deps import get_owned_novel

        await get_owned_novel(data.novel_id, user, db)
    if data.folder_id is not None:
        folder = await db.get(LibraryFolder, data.folder_id)
        if folder is None or folder.novel_id != data.novel_id:
            raise HTTPException(400, "目录不存在")
    config = await _get_config(user, db)
    doc = await _xuanji_call(config, "kb.getDocument", {"id": data.document_id})
    if not doc:
        raise HTTPException(404, "璇玑中不存在这篇文档")
    item = LibraryItem(
        novel_id=data.novel_id,
        folder_id=data.folder_id,
        title=(doc.get("title") or "璇玑文档")[:200],
        content=doc.get("content") or "",
        tags="璇玑导入",
        source="xuanji",
    )
    db.add(item)
    await db.commit()
    await db.refresh(item)
    return {"ok": True, "id": item.id, "title": item.title}
