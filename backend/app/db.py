import logging

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from .config import settings

logger = logging.getLogger(__name__)

#: 等锁上限（秒）。SQLite 驱动默认 5s：夜间生成占着写锁时，用户在页面上保存设置会直接 500。
#: 写锁只在**提交瞬间**持有，30s 足够覆盖排队；真正的并发修法是 WAL（见 _apply_sqlite_pragmas）。
DB_LOCK_TIMEOUT_S = 30


class Base(DeclarativeBase):
    pass


def _make_engine(url: str):
    """按统一口径造引擎。测试也用这个函数——避免"测试引擎参数与生产不同"造成误绿。"""
    return create_async_engine(url, echo=False, connect_args={"timeout": DB_LOCK_TIMEOUT_S})


engine = _make_engine(settings.db_url)
SessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def _apply_sqlite_pragmas(target_engine) -> dict:
    """把库切到 WAL 并核对等锁时长，**返回实测值**（供启动自检，不猜）。

    为什么必须 WAL：本项目原来的日志模式是 ``delete``（回滚日志），**同一时刻只允许一个写入者**，
    写入期间连读都被挡。夜间生成实测单段 13~120s，那段时间用户保存设置就撞锁——
    2026-11-26 一小时日志实测 5 次 500（``database is locked``，如 ``PUT /api/ai/configs/2``）。
    WAL 让读不挡写、写不挡读，残留的短时竞争由 ``busy_timeout`` 兜。

    ⚠️ 这是**持久属性**（写进库文件头），设一次即可；每次启动再设只是幂等确认。
    ⚠️ 不改 ``synchronous``：WAL 下默认仍是 FULL，掉电安全性不降级（换速度的取舍留给以后）。
    """
    async with target_engine.connect() as conn:
        mode = (await conn.exec_driver_sql("PRAGMA journal_mode=WAL")).scalar()
        busy = (await conn.exec_driver_sql("PRAGMA busy_timeout=30000")).scalar()
    return {"journal_mode": mode, "busy_timeout": busy}


async def get_db():
    async with SessionLocal() as session:
        yield session


def _log_sqlite_pragmas(pragmas: dict) -> None:
    """把并发设置的上报**单独成函数**，好让"失败必须可见"这条被测试咬住。

    本仓没有配置 application logger 的级别（默认 WARNING），所以 ``logger.info`` 平时
    在 `docker logs` 里看不到——成功时不可见没关系，**失败时不可见就是灾难**：
    库会静默退回"同一时刻只允许一个写入者"，夜间生成期间保存设置继续 500。
    因此切换失败一律走 ``logger.warning``。
    """
    mode = str((pragmas or {}).get("journal_mode", "")).strip().lower()
    if mode != "wal":
        logger.warning(
            "SQLite 未能切到 WAL（实测 journal_mode=%r）：并发写入退化为单写者，"
            "生成期间保存设置仍可能 500；请核对库文件权限与是否有长事务占用",
            mode,
        )
    else:
        logger.info(
            "sqlite 并发设置：journal_mode=%s busy_timeout=%sms（等锁上限 %ss）",
            mode, (pragmas or {}).get("busy_timeout"), DB_LOCK_TIMEOUT_S,
        )


async def init_db():
    from . import models  # noqa: F401  确保模型已注册
    from .security import hash_password

    # A1：并发设置先落地（WAL 是持久属性，必须在别的连接开始长事务之前设）
    _log_sqlite_pragmas(await _apply_sqlite_pragmas(engine))

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        # 幂等补字段：SQLite 上 SQLAlchemy 不会自动 emit ALTER，所以手工 PRAGMA + ADD COLUMN
        # 仅对存量表生效；新表会在 create_all 阶段拿到新列
        await _ensure_column(conn, "chapters", "status", "TEXT NOT NULL DEFAULT 'draft'")
        await _ensure_column(conn, "chapters", "tags", "TEXT NOT NULL DEFAULT '[]'")
        # AI 工厂 M3：控制面 + 真相文件扩展 + 审校评分/追读力
        await _ensure_column(conn, "ai_projects", "author_intent", "TEXT NOT NULL DEFAULT ''")
        await _ensure_column(conn, "ai_projects", "current_focus", "TEXT NOT NULL DEFAULT ''")
        await _ensure_column(conn, "ai_projects", "particle_ledger", "TEXT NOT NULL DEFAULT ''")
        await _ensure_column(conn, "ai_projects", "subplot_board", "TEXT NOT NULL DEFAULT ''")
        await _ensure_column(conn, "ai_chapter_jobs", "review_score", "INTEGER")
        await _ensure_column(conn, "ai_chapter_jobs", "retention_json", "TEXT NOT NULL DEFAULT ''")
        await _ensure_column(conn, "integration_configs", "auto_backup_enabled", "BOOLEAN NOT NULL DEFAULT 0")
        await _ensure_column(conn, "integration_configs", "last_backup_at", "TEXT NOT NULL DEFAULT ''")
        # AI 工厂 M5：简介/市场雷达/封面
        await _ensure_column(conn, "ai_projects", "synopsis_json", "TEXT NOT NULL DEFAULT ''")
        await _ensure_column(conn, "ai_projects", "market_json", "TEXT NOT NULL DEFAULT ''")
        await _ensure_column(conn, "ai_projects", "reference_json", "TEXT NOT NULL DEFAULT ''")
        # M15：章节任务失败原因（此前只存 status=failed，原因随进程丢失）
        await _ensure_column(conn, "ai_chapter_jobs", "started_at", "DATETIME")
        await _ensure_column(conn, "ai_chapter_jobs", "last_error", "TEXT NOT NULL DEFAULT ''")
        await _ensure_column(conn, "ai_chapter_jobs", "last_error_code", "VARCHAR(30) NOT NULL DEFAULT ''")
        await _ensure_column(conn, "ai_projects", "cover_prompt", "TEXT NOT NULL DEFAULT ''")
        await _ensure_column(conn, "ai_projects", "kb_query", "TEXT NOT NULL DEFAULT ''")
        await _ensure_column(conn, "ai_projects", "platform", "TEXT NOT NULL DEFAULT ''")
        await _ensure_column(conn, "ai_projects", "custom_words", "TEXT NOT NULL DEFAULT ''")
        await _ensure_column(conn, "ai_projects", "tokens_prompt", "INTEGER NOT NULL DEFAULT 0")
        await _ensure_column(conn, "ai_projects", "tokens_completion", "INTEGER NOT NULL DEFAULT 0")
        await _ensure_column(conn, "ai_projects", "nightly_enabled", "BOOLEAN NOT NULL DEFAULT 0")
        await _ensure_column(conn, "ai_projects", "nightly_chapters", "INTEGER NOT NULL DEFAULT 3")
        await _ensure_column(conn, "ai_projects", "nightly_last_run", "TEXT NOT NULL DEFAULT ''")
        # KB 写方向自动化：同步留痕 + 定稿后自动同步开关
        await _ensure_column(conn, "ai_projects", "last_kb_sync_at", "TEXT NOT NULL DEFAULT ''")
        await _ensure_column(conn, "ai_projects", "auto_kb_sync", "BOOLEAN NOT NULL DEFAULT 1")
        # FIX-7 未定稿草稿：服务端兜住「正文只在浏览器内存里」的丢稿风险
        await _ensure_column(conn, "ai_chapter_jobs", "draft_text", "TEXT")
        await _ensure_column(conn, "ai_chapter_jobs", "draft_updated_at", "DATETIME")
        # 技能卡注入实况（t3-wire-observe）：项目级按节点归并 / 章级列表，默认空串
        await _ensure_column(conn, "ai_projects", "skill_wire_json", "TEXT NOT NULL DEFAULT ''")
        await _ensure_column(conn, "ai_chapter_jobs", "skill_wire_json", "TEXT NOT NULL DEFAULT ''")
        # 章节分段流水线（t6-chapter-stages）：项目档位（默认 off）+ 章任务段落产出快照（默认空对象）
        await _ensure_column(conn, "ai_projects", "chapter_pipeline", "TEXT NOT NULL DEFAULT 'off'")
        await _ensure_column(conn, "ai_chapter_jobs", "stage_json", "TEXT NOT NULL DEFAULT '{}'")
        # 批D 资料库双向同步数据面：集成配置四项 + 资料条目四项（默认值与 models.py 一致）
        await _ensure_column(conn, "integration_configs", "xj_sync_enabled", "BOOLEAN NOT NULL DEFAULT 0")
        await _ensure_column(conn, "integration_configs", "xj_sync_folders", "VARCHAR(500) NOT NULL DEFAULT ''")
        await _ensure_column(conn, "integration_configs", "xj_sync_interval_min", "INTEGER NOT NULL DEFAULT 10")
        await _ensure_column(conn, "integration_configs", "xj_sync_last_at", "VARCHAR(40) NOT NULL DEFAULT ''")
        await _ensure_column(conn, "library_items", "xj_doc_id", "VARCHAR(50) NOT NULL DEFAULT ''")
        await _ensure_column(conn, "library_items", "xj_doc_updated_at", "VARCHAR(40) NOT NULL DEFAULT ''")
        await _ensure_column(conn, "library_items", "xj_local_dirty", "BOOLEAN NOT NULL DEFAULT 0")
        await _ensure_column(conn, "library_items", "xj_conflict", "BOOLEAN NOT NULL DEFAULT 0")
        # t4-xjsync-owner：镜像锚点属主。可空 = 历史存量未认领（出方向 fail-closed 不推，
        # 待入站同步按「首个命中的配置属主」回填）；新库由 create_all 直接带列。
        await _ensure_column(conn, "library_items", "xj_owner_user_id", "INTEGER")
        # t2-sso-sub-binding：SSO 外部身份稳定绑定。存量 users 补可空 sso_sub
        # （全 NULL = 老用户待首登回填）；新库由 create_all 直接带列。
        await _ensure_column(conn, "users", "sso_sub", "VARCHAR(64)")

    await _migrate()

    # 首次启动创建默认管理员
    from sqlalchemy import select

    async with SessionLocal() as session:
        result = await session.execute(select(models.User).limit(1))
        if result.scalar_one_or_none() is None:
            session.add(
                models.User(
                    username=settings.admin_username,
                    password_hash=hash_password(settings.admin_password),
                    role="admin",
                )
            )
            await session.commit()

    # 批次六 c5 钩子库种子：空表才全量灌（与 FTS 首次导入同款语义），幂等——
    # 重复启动不重复灌，非空表零覆盖（语义见 hook_seed.seed_hooks）
    from .hook_seed import seed_hooks

    async with SessionLocal() as session:
        added = await seed_hooks(session)
        if added:
            logging.getLogger("beidou.db").info(
                "钩子库种子：新增 %s 条", added
            )


async def _ensure_column(conn, table: str, column: str, definition: str) -> None:
    """若表缺少指定列则 ALTER TABLE ADD COLUMN。幂等：每次启动都跑安全。

    SQLite 限制：ADD COLUMN 不支持外键约束（与本章无关）；NOT NULL 必须给 DEFAULT。
    conn 是 AsyncConnection（来自 ``async with engine.begin()``）。
    """
    from sqlalchemy import text

    rows = (await conn.execute(text(f"PRAGMA table_info({table})"))).fetchall()
    if not any(r[1] == column for r in rows):
        await conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {definition}"))


async def _migrate():
    """轻量迁移（SQLite 无 Alembic）：

    1. chapters 表补 volume_id 列（分卷）
    2. 剥离旧章节标题中的"第X章"前缀（序号改为系统按排序生成）
    3. novels 表补 daily_goal 列（每日码字目标）
    4. chapter_snapshots 章节快照/存稿点表（CREATE TABLE IF NOT EXISTS 幂等）
    5. chapter_fts FTS5 虚拟表（P3-1 全文搜索）
    6. 首次启动：把存量章节灌进 FTS（空表时全量；非空跳过）
    以上操作都是幂等的，每次启动执行。
    """
    from sqlalchemy import text

    from .utils import strip_chapter_prefix

    async with engine.begin() as conn:
        cols = (await conn.execute(text("PRAGMA table_info(chapters)"))).fetchall()
        if cols and not any(c[1] == "volume_id" for c in cols):
            await conn.execute(text("ALTER TABLE chapters ADD COLUMN volume_id INTEGER REFERENCES volumes(id) ON DELETE SET NULL"))
            await conn.execute(text("CREATE INDEX IF NOT EXISTS ix_chapters_volume_id ON chapters (volume_id)"))
        novel_cols = (await conn.execute(text("PRAGMA table_info(novels)"))).fetchall()
        if novel_cols and not any(c[1] == "daily_goal" for c in novel_cols):
            await conn.execute(text("ALTER TABLE novels ADD COLUMN daily_goal INTEGER NOT NULL DEFAULT 0"))
        # ai_projects 拆书步骤暂存（M14.1：刷新断点续传）
        await _ensure_column(conn, "ai_projects", "deconstruct_text", "TEXT NOT NULL DEFAULT ''")
        await _ensure_column(conn, "ai_projects", "deconstruct_hint", "VARCHAR(200) NOT NULL DEFAULT ''")
        await _ensure_column(conn, "ai_projects", "deconstruct_draft_json", "TEXT NOT NULL DEFAULT ''")
        # 批次五 t1 伏笔强化：foreshadowings 补 4 列（模型层外键由 create_all 建表自带；
        # 存量库 ALTER TABLE ADD COLUMN 不支持外键子句，用普通类型——可空列裸 INTEGER，
        # NOT NULL 列照现有条目带 DEFAULT，与 models.py 对齐）
        await _ensure_column(conn, "foreshadowings", "planted_chapter_id", "INTEGER")
        await _ensure_column(conn, "foreshadowings", "planted_chapter_no", "INTEGER")
        await _ensure_column(conn, "foreshadowings", "resolution_note", "TEXT NOT NULL DEFAULT ''")
        await _ensure_column(conn, "foreshadowings", "linked_character_id", "INTEGER")
        # 批次五 t6 世界观年代：worldview_entries 补 era 列（自由文本年代，"" = 未标年代）
        await _ensure_column(conn, "worldview_entries", "era", "TEXT NOT NULL DEFAULT ''")
        # 批次五 t7 创作总览仪表盘：novels 补完本目标两列（可空裸 INTEGER，NULL = 未填；
        # ALTER TABLE ADD COLUMN 不支持外键子句且可空列无需 DEFAULT，与 t1 foreshadowings 口径一致）
        await _ensure_column(conn, "novels", "planned_chapters", "INTEGER")
        await _ensure_column(conn, "novels", "planned_words", "INTEGER")
        # 章节快照/存稿点表（t4-snapshots）。CREATE TABLE IF NOT EXISTS 自身幂等。
        await conn.execute(
            text(
                "CREATE TABLE IF NOT EXISTS chapter_snapshots ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "chapter_id INTEGER NOT NULL REFERENCES chapters(id) ON DELETE CASCADE, "
                "content TEXT NOT NULL, "
                "content_text TEXT NOT NULL, "
                "word_count INTEGER NOT NULL DEFAULT 0, "
                "content_hash VARCHAR(64) NOT NULL, "
                "label VARCHAR(100) NOT NULL DEFAULT '', "
                "trigger VARCHAR(16) NOT NULL, "
                "created_at DATETIME NOT NULL"
                ")"
            )
        )
        # 索引 IF NOT EXISTS 也幂等
        await conn.execute(
            text("CREATE INDEX IF NOT EXISTS ix_chapter_snapshots_chapter_id ON chapter_snapshots (chapter_id)")
        )
        await conn.execute(
            text("CREATE INDEX IF NOT EXISTS ix_chapter_snapshots_content_hash ON chapter_snapshots (content_hash)")
        )
        await conn.execute(
            text("CREATE INDEX IF NOT EXISTS ix_chapter_snapshots_created_at ON chapter_snapshots (created_at)")
        )
        await conn.execute(
            text("CREATE INDEX IF NOT EXISTS ix_snap_chapter_created ON chapter_snapshots (chapter_id, created_at)")
        )
        # 批次六 c2 存证链：(novel_id, seq) 唯一索引兜底。create_all 只给新表带约束，
        # 不会给"已存在但缺约束"的旧表补——这句幂等补上（表由 create_all 先建，必存在）。
        # 建索引前先预检重复行：老库若已有重复 (novel_id, seq)（返工前并发 bug 的形状），
        # CREATE UNIQUE INDEX 会抛 IntegrityError 冒泡到 init_db → **应用起不来**。
        # 这里降级为"跳过 + 告警"，绝不自动删数据（去重是人工决策）；处理完重启即自动补建。
        dup_rows = (
            await conn.execute(
                text(
                    "SELECT novel_id, seq, COUNT(*) AS c FROM evidence_chain "
                    "GROUP BY novel_id, seq HAVING c > 1"
                )
            )
        ).all()
        if dup_rows:
            logger.warning(
                "evidence_chain 有 %s 组重复 (novel_id, seq)，跳过唯一索引 "
                "uq_evidence_chain_novel_seq（未删任何数据，需人工去重后重启自动补建）",
                len(dup_rows),
            )
        else:
            await conn.execute(
                text("CREATE UNIQUE INDEX IF NOT EXISTS uq_evidence_chain_novel_seq ON evidence_chain (novel_id, seq)")
            )

        # FTS5 全文搜索虚拟表（P3-1）
        from .search_fts import ensure_fts

        await ensure_fts(conn)

    from sqlalchemy import select

    from .models import Chapter, Novel

    async with SessionLocal() as session:
        chapters = (await session.execute(select(Chapter))).scalars().all()
        changed = False
        for c in chapters:
            stripped = strip_chapter_prefix(c.title)
            if stripped != c.title.strip():
                c.title = stripped
                changed = True
        if changed:
            await session.commit()

    # FTS 首次全量导入（仅当 chapter_fts 为空时执行——后续章节写入走 sync_chapter 钩子）
    async with SessionLocal() as session:
        from .search_fts import rebuild_fts_for_novel

        fts_count = (
            await session.execute(text("SELECT COUNT(*) FROM chapter_fts"))
        ).scalar_one()
        if fts_count == 0:
            novels = (await session.execute(select(Novel))).scalars().all()
            for n in novels:
                try:
                    n_chapters = await rebuild_fts_for_novel(session, n.id)
                    if n_chapters:
                        import logging

                        logging.getLogger("beidou.db").info(
                            "FTS 初始化：novel_id=%s 导入 %s 章", n.id, n_chapters
                        )
                except Exception:  # noqa: BLE001  重建失败不影响启动
                    pass

    # B2 资料库 FTS 首次全量导入（仅当 library_items_fts 为空且有条目时）
    async with SessionLocal() as session:
        from .search_fts import rebuild_fts_for_library

        try:
            lib_fts_count = (
                await session.execute(text("SELECT COUNT(*) FROM library_items_fts"))
            ).scalar_one()
            if lib_fts_count == 0:
                n_items = await rebuild_fts_for_library(session)
                if n_items:
                    import logging

                    logging.getLogger("beidou.db").info(
                        "资料库 FTS 初始化：导入 %s 条目", n_items
                    )
        except Exception:  # noqa: BLE001  重建失败不影响启动
            pass
