from datetime import date, datetime, timedelta, timezone

from sqlalchemy import Date, ForeignKey, Index, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(256))
    role: Mapped[str] = mapped_column(String(16), default="author")  # admin / author
    # SSO 外部身份稳定标识（t2-sso-sub-binding）：天宫票的 sub。可空 = 本地密码
    # 账号（从未 SSO 登录）或存量老用户（首次 SSO 登录时回填）。同 username 的
    # 不同 sub 不得共用账号（401），本地账号身份只认 sub，不认 username 字符串。
    sso_sub: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class Novel(Base):
    __tablename__ = "novels"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(200))
    author: Mapped[str] = mapped_column(String(100), default="")
    description: Mapped[str] = mapped_column(Text, default="")
    genre: Mapped[str] = mapped_column(String(50), default="")
    status: Mapped[str] = mapped_column(String(20), default="连载中")  # 连载中 / 已完结 / 暂停
    cover_color: Mapped[str] = mapped_column(String(20), default="#004EFF")
    daily_goal: Mapped[int] = mapped_column(default=0)  # 每日码字目标（0 = 不设定）
    # 批次五 t7 创作总览仪表盘：完本目标（用户自填；NULL = 未填）。总览投影只对
    # 双目标齐全的书计算，绝不编造预计日期。存量库经 db._migrate 的 _ensure_column 补裸 INTEGER。
    planned_chapters: Mapped[int | None] = mapped_column(nullable=True)
    planned_words: Mapped[int | None] = mapped_column(nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)

    chapters: Mapped[list["Chapter"]] = relationship(
        back_populates="novel", cascade="all, delete-orphan", order_by="Chapter.sort_order"
    )


class Volume(Base):
    """分卷。卷内章节按 sort_order 排序；章节全局序号由显示顺序计算，不落库。"""

    __tablename__ = "volumes"

    id: Mapped[int] = mapped_column(primary_key=True)
    novel_id: Mapped[int] = mapped_column(ForeignKey("novels.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(200), default="")
    sort_order: Mapped[int] = mapped_column(default=0)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class Chapter(Base):
    __tablename__ = "chapters"

    id: Mapped[int] = mapped_column(primary_key=True)
    novel_id: Mapped[int] = mapped_column(ForeignKey("novels.id", ondelete="CASCADE"), index=True)
    volume_id: Mapped[int | None] = mapped_column(
        ForeignKey("volumes.id", ondelete="SET NULL"), nullable=True, index=True
    )
    # title 只存自定义名（如"夜探王府"），"第X章"序号前缀由系统按排序生成
    title: Mapped[str] = mapped_column(String(200), default="")
    content: Mapped[str] = mapped_column(Text, default="")  # HTML
    sort_order: Mapped[int] = mapped_column(default=0)
    word_count: Mapped[int] = mapped_column(default=0)
    # 章节状态：draft（草稿） / writing（写作中） / done（已完成）；默认 draft
    status: Mapped[str] = mapped_column(String(16), default="draft")
    # 章节标签：自由输入，存 JSON 数组字符串（SQLite 无原生数组）；默认 []
    tags: Mapped[str] = mapped_column(Text, default="[]")
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)

    novel: Mapped[Novel] = relationship(back_populates="chapters")


class Character(Base):
    __tablename__ = "characters"

    id: Mapped[int] = mapped_column(primary_key=True)
    novel_id: Mapped[int] = mapped_column(ForeignKey("novels.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(100))
    role: Mapped[str] = mapped_column(String(50), default="配角")  # 主角 / 配角 / 反派 ...
    tags: Mapped[str] = mapped_column(String(300), default="")  # 逗号分隔
    description: Mapped[str] = mapped_column(Text, default="")
    relations: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class WorldviewEntry(Base):
    __tablename__ = "worldview_entries"

    id: Mapped[int] = mapped_column(primary_key=True)
    novel_id: Mapped[int] = mapped_column(ForeignKey("novels.id", ondelete="CASCADE"), index=True)
    category: Mapped[str] = mapped_column(String(50), default="其他")  # 势力 / 地理 / 历史 / 规则 / 其他
    title: Mapped[str] = mapped_column(String(200))
    content: Mapped[str] = mapped_column(Text, default="")
    # 批次五 t6：年代（自由文本，如"太古三年""开朝300年"）；"" = 未标年代，大事时间轴排序用
    era: Mapped[str] = mapped_column(String(50), default="")
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class Foreshadowing(Base):
    __tablename__ = "foreshadowings"

    id: Mapped[int] = mapped_column(primary_key=True)
    novel_id: Mapped[int] = mapped_column(ForeignKey("novels.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(200))
    content: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(20), default="未回收")  # 未回收 / 进行中 / 已回收
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    # 批次五 t1 伏笔强化四列：埋设章节锚点 + 冗余章号 + 推进备注 + 关联人物，为面板与生成联动供数
    planted_chapter_id: Mapped[int | None] = mapped_column(
        ForeignKey("chapters.id", ondelete="SET NULL"), nullable=True
    )
    planted_chapter_no: Mapped[int | None] = mapped_column(nullable=True)  # 冗余章号（显示用，不设外键）
    resolution_note: Mapped[str] = mapped_column(Text, default="")  # 推进备注
    linked_character_id: Mapped[int | None] = mapped_column(
        ForeignKey("characters.id", ondelete="SET NULL"), nullable=True
    )


class RevisionItem(Base):
    """修订校勘清单（批次五 t8）：作者逐条记录"要改什么"，勾完即了。

    与 Foreshadowing 同款小表形态；新表由 db.init_db 的 create_all 自动建（存量库
    亦然——create_all 对每张表做存在性检查、缺才 CREATE TABLE），无需 _ensure_column。
    """

    __tablename__ = "revision_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    novel_id: Mapped[int] = mapped_column(ForeignKey("novels.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(200))  # 要改什么
    done: Mapped[bool] = mapped_column(default=False)  # 勾选完成
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class PublishPlan(Base):
    """连载排期（批次五 t9）：一书一份更新计划。

    - novel_id 列级 unique（一书一份计划），照 IntegrationConfig.user_id「每用户一行」
      的 unique=True 先例；新表由 db.init_db 的 create_all 自动建（与 RevisionItem 同口径，
      create_all 对 metadata 中每张表做存在性检查、缺才 CREATE TABLE），无需 _ensure_column。
    - weekdays 口径：date.weekday()+1（周一=1…周日=7），存规范化逗号串（去重升序，
      如 "3,6"）；解析/序列化是 routers/settings.py 模块级纯函数，测试可直接调。
    - check-date 纯函数式判定：date.weekday()+1 ∈ 该书 weekdays 集合。
    """

    __tablename__ = "publish_plans"

    id: Mapped[int] = mapped_column(primary_key=True)
    novel_id: Mapped[int] = mapped_column(
        ForeignKey("novels.id", ondelete="CASCADE"), unique=True, index=True
    )
    next_chapter_title: Mapped[str] = mapped_column(String(200))  # 下一章标题
    target_words: Mapped[int | None] = mapped_column(nullable=True)  # 单章目标字数；NULL=未填
    weekdays: Mapped[str] = mapped_column(String(30), default="")  # 规范化逗号串，如 "3,6"
    next_date: Mapped[date] = mapped_column(Date)  # 计划下次更新日
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class PublishSnapshot(Base):
    """发布数据快照（批次五 t10）：手动录入平台后台数字，记录成长轨迹。

    - 北斗不自动抓取平台数据，数字全部来自作者手动录入（诚实口径，绝不造假）。
    - (novel_id, recorded_date) 联合唯一：同书同日至多一行。复合唯一用
      UniqueConstraint（models.py 既有先例：WritingStat / WritingHourlyStat /
      AIConfig 的 __table_args__ 写法；PublishPlan 的列级 unique=True 只适用
      单列场景，复合场景无列级写法可用）。端点层在 add 之前查重给 422
      （友好文案），约束本身作最后防线兜底。
    - 新表由 db.init_db 的 create_all 自动建（与 t8 RevisionItem / t9 PublishPlan
      同口径，create_all 对 metadata 中每张表做存在性检查、缺才 CREATE TABLE），
      无需 _ensure_column。
    """

    __tablename__ = "publish_snapshots"
    __table_args__ = (
        UniqueConstraint("novel_id", "recorded_date", name="uq_publish_snapshot_novel_date"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    novel_id: Mapped[int] = mapped_column(ForeignKey("novels.id", ondelete="CASCADE"), index=True)
    recorded_date: Mapped[date] = mapped_column(Date)  # 记录哪天的数据
    reads: Mapped[int] = mapped_column(default=0)  # 阅读量 ≥0
    comments: Mapped[int] = mapped_column(default=0)  # 评论数 ≥0
    favorites: Mapped[int] = mapped_column(default=0)  # 收藏数 ≥0
    score: Mapped[float | None] = mapped_column(nullable=True)  # 评分；填了须 0~10
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class HookEntry(Base):
    """开头/结尾钩子库（批次六 c5）：开场钩/断章钩/结尾留扣的写作素材库。

    - 全库共享的只读素材（种子灌入，作者可查可搜），与小说/用户无外键关系；
    - category ∈ {opening, cliffhanger, ending}（中文映射见 hook_seed.CATEGORY_LABELS），
      灌库层 fail-fast 校验（hook_seed.seed_hooks），模型层不设枚举约束（SQLite 无原生枚举）；
    - 新表由 db.init_db 的 create_all 自动建（与 t8 RevisionItem / t9 PublishPlan /
      t10 PublishSnapshot 同口径，create_all 对每张表做存在性检查、缺才 CREATE TABLE），
      无需 _ensure_column。
    - 幂等灌库空表才全量灌（hook_seed.seed_hooks，与 FTS 首次导入同款语义）：
      重复启动不重复灌，非空表零覆盖。
    """

    __tablename__ = "hooks_library"

    id: Mapped[int] = mapped_column(primary_key=True)
    category: Mapped[str] = mapped_column(String(20), index=True)  # opening / cliffhanger / ending
    title: Mapped[str] = mapped_column(String(100))  # 钩子短名
    technique: Mapped[str] = mapped_column(Text)  # 手法说明
    example: Mapped[str] = mapped_column(Text)  # 网文示例（1-3 句）
    adaptation_tips: Mapped[str] = mapped_column(Text)  # 改编要点（怎么套到自己的书）


class NovelTerm(Base):
    """常用词/写作用语库：人名、地名、招式、法宝、口头禅等高频用词。

    编辑器「常用词」面板按 category 分组展示，点击词条插入到光标处。
    """

    __tablename__ = "novel_terms"

    id: Mapped[int] = mapped_column(primary_key=True)
    novel_id: Mapped[int] = mapped_column(ForeignKey("novels.id", ondelete="CASCADE"), index=True)
    category: Mapped[str] = mapped_column(String(50), default="其他")  # 人名 / 地名 / 招式 / 法宝 / 口头禅 / 其他
    name: Mapped[str] = mapped_column(String(100))  # 词本身
    note: Mapped[str] = mapped_column(String(500), default="")  # 备注 / 用法
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class OutlineNode(Base):
    __tablename__ = "outline_nodes"

    id: Mapped[int] = mapped_column(primary_key=True)
    novel_id: Mapped[int] = mapped_column(ForeignKey("novels.id", ondelete="CASCADE"), index=True)
    parent_id: Mapped[int | None] = mapped_column(
        ForeignKey("outline_nodes.id", ondelete="CASCADE"), nullable=True, index=True
    )
    title: Mapped[str] = mapped_column(String(200), default="")
    content: Mapped[str] = mapped_column(Text, default="")
    sort_order: Mapped[int] = mapped_column(default=0)


class AIConfig(Base):
    __tablename__ = "ai_configs"
    __table_args__ = (UniqueConstraint("user_id", "name", name="uq_ai_config_user_name"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(100))
    base_url: Mapped[str] = mapped_column(String(300), default="https://api.deepseek.com")
    api_key: Mapped[str] = mapped_column(String(300), default="")
    model: Mapped[str] = mapped_column(String(100), default="deepseek-chat")
    is_default: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class ChatMessage(Base):
    __tablename__ = "chat_messages"

    id: Mapped[int] = mapped_column(primary_key=True)
    novel_id: Mapped[int] = mapped_column(ForeignKey("novels.id", ondelete="CASCADE"), index=True)
    role: Mapped[str] = mapped_column(String(16))  # user / assistant
    content: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class WritingStat(Base):
    """每日码字统计：保存章节正文时按字数正增量累计（北京时间）。"""

    __tablename__ = "writing_stats"
    __table_args__ = (UniqueConstraint("novel_id", "date", name="uq_writing_stat_novel_date"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    novel_id: Mapped[int] = mapped_column(ForeignKey("novels.id", ondelete="CASCADE"), index=True)
    date: Mapped[str] = mapped_column(String(10))  # YYYY-MM-DD
    words: Mapped[int] = mapped_column(default=0)


class WritingHourlyStat(Base):
    """按时段（每小时 0-23）统计字数（P4-1 写作时段分析）。

    与 WritingStat 同步写：保存章节时 record_writing 同时累计日总和与时段。
    主键 (novel_id, date, hour) — 同一小时内多次写作累加在一行。
    """

    __tablename__ = "writing_hourly_stats"
    __table_args__ = (UniqueConstraint("novel_id", "date", "hour", name="uq_writing_hourly_stat_pk"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    novel_id: Mapped[int] = mapped_column(ForeignKey("novels.id", ondelete="CASCADE"), index=True)
    date: Mapped[str] = mapped_column(String(10))  # YYYY-MM-DD
    hour: Mapped[int] = mapped_column(default=0)  # 0-23
    words: Mapped[int] = mapped_column(default=0)


class PomoLog(Base):
    """番茄钟完成事件：用户点「完成番茄」时上报一行；多端/移动共享。

    - phase="write"：完成一个 25min 写作番茄（计入今日番茄数）
    - phase="break"：完成 5min 休息（v1 仅记录，不计入番茄数）
    - completed_at：UTC 时刻（前端按本地时区统计"今日"）
    """

    __tablename__ = "pomo_logs"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    novel_id: Mapped[int | None] = mapped_column(ForeignKey("novels.id", ondelete="SET NULL"), index=True, default=None)
    phase: Mapped[str] = mapped_column(String(10), default="write")  # write | break
    duration_min: Mapped[int] = mapped_column(default=25)
    completed_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(timezone.utc))


class RecycleBin(Base):
    """废纸篓（P4-2）：删除的实体（章节/人物/设定/伏笔）入档 30 天后自动清理。

    - kind: chapter | character | setting | foreshadow
    - payload: 原始字段 JSON 字符串（恢复时反序列化重建）
    - original_id: 实体原始 ID（恢复后不再是新 ID，是原 ID？v1 直接新建，丢掉原 ID）
    - expires_at: 默认 30 天后；后台启动 / 调用列表时 lazy 清理
    """

    __tablename__ = "recycle_bin"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    novel_id: Mapped[int | None] = mapped_column(ForeignKey("novels.id", ondelete="SET NULL"), index=True, default=None)
    kind: Mapped[str] = mapped_column(String(20), index=True)
    name: Mapped[str] = mapped_column(String(200), default="")  # 显示用：章节标题 / 人物名
    payload: Mapped[str] = mapped_column(Text)  # JSON 字符串
    deleted_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(timezone.utc), index=True)
    expires_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(timezone.utc) + timedelta(days=30), index=True)


class LibraryFolder(Base):
    """资料库目录。novel_id 为 NULL 表示公共库，否则为某本小说的专属库。"""

    __tablename__ = "library_folders"

    id: Mapped[int] = mapped_column(primary_key=True)
    novel_id: Mapped[int | None] = mapped_column(
        ForeignKey("novels.id", ondelete="CASCADE"), nullable=True, index=True
    )
    parent_id: Mapped[int | None] = mapped_column(
        ForeignKey("library_folders.id", ondelete="CASCADE"), nullable=True, index=True
    )
    name: Mapped[str] = mapped_column(String(100))
    sort_order: Mapped[int] = mapped_column(default=0)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class LibraryItem(Base):
    """资料库条目（文本资料）。novel_id 为 NULL 表示公共库。"""

    __tablename__ = "library_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    novel_id: Mapped[int | None] = mapped_column(
        ForeignKey("novels.id", ondelete="CASCADE"), nullable=True, index=True
    )
    folder_id: Mapped[int | None] = mapped_column(
        ForeignKey("library_items.id", ondelete="SET NULL"), nullable=True, index=True
    )
    title: Mapped[str] = mapped_column(String(200))
    content: Mapped[str] = mapped_column(Text, default="")
    tags: Mapped[str] = mapped_column(String(300), default="")  # 逗号分隔
    summary: Mapped[str] = mapped_column(String(500), default="")
    source: Mapped[str] = mapped_column(String(20), default="manual")  # manual / agent / import / xuanji
    # 璇玑双向同步锚点（批D）：xj_doc_id 为关联锚，基线时间戳判璇玑侧是否变更
    xj_doc_id: Mapped[str] = mapped_column(String(50), default="")  # 璇玑文档 id；空串=非同步条目
    xj_doc_updated_at: Mapped[str] = mapped_column(String(40), default="")  # 上次同步时的璇玑 updatedAt 基线
    xj_local_dirty: Mapped[bool] = mapped_column(default=False)  # 本地已改、尚未回写璇玑
    xj_conflict: Mapped[bool] = mapped_column(default=False)  # 两边都改，待人工裁决（两边暂不动）
    # t4-xjsync-owner：镜像锚点属主 = 入站镜像创建时那份 IntegrationConfig 的 user_id。
    # 可空 = 历史存量未认领（出方向 fail-closed：不推、不清 dirty，入站命中锚点后认领）。
    # 故意不建 FK：SQLite 存量库靠 db._ensure_column 追加列，与既有 xj_* 列同口径。
    xj_owner_user_id: Mapped[int | None] = mapped_column(nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)


class IntegrationConfig(Base):
    """第三方集成配置（每用户一行）：AList 备份 / 璇玑知识库对接。"""

    __tablename__ = "integration_configs"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), unique=True, index=True)
    alist_url: Mapped[str] = mapped_column(String(300), default="")
    alist_username: Mapped[str] = mapped_column(String(100), default="")
    alist_password: Mapped[str] = mapped_column(String(300), default="")
    alist_root: Mapped[str] = mapped_column(String(200), default="/beidou")
    xuanji_url: Mapped[str] = mapped_column(String(300), default="")
    xuanji_api_key: Mapped[str] = mapped_column(String(300), default="")
    auto_backup_enabled: Mapped[bool] = mapped_column(default=False)  # 每日自动备份到 AList
    last_backup_at: Mapped[str] = mapped_column(String(20), default="")  # ISO 日期串，判重
    # 璇玑资料库双向同步（批D 数据面）：开关 / 文件夹白名单 / 间隔 / 上次执行时刻
    xj_sync_enabled: Mapped[bool] = mapped_column(default=False)  # 是否启用定时同步循环
    xj_sync_folders: Mapped[str] = mapped_column(String(500), default="")  # 逗号分隔的璇玑文件夹名（白名单）
    xj_sync_interval_min: Mapped[int] = mapped_column(default=10)  # 同步间隔（分钟），调度判定粒度 1 分钟
    xj_sync_last_at: Mapped[str] = mapped_column(String(40), default="")  # 上次同步完成时刻（UTC ISO），判间隔
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)


class ChapterSnapshot(Base):
    """章节快照/存稿点：单章节粒度的内容存档。

    - content 存原始 HTML（编辑器内容）
    - content_text 派生的纯文本，用于 diff 渲染（避免 HTML 标签噪声）
    - content_hash: sha256(chapter.content)，去重用
    - trigger: auto / manual / pre_rollback / ai_rewrite
    """

    __tablename__ = "chapter_snapshots"
    __table_args__ = (
        Index("ix_snap_chapter_created", "chapter_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    chapter_id: Mapped[int] = mapped_column(
        ForeignKey("chapters.id", ondelete="CASCADE"), index=True
    )
    content: Mapped[str] = mapped_column(Text)  # HTML
    content_text: Mapped[str] = mapped_column(Text)  # 纯文本，diff 用
    word_count: Mapped[int] = mapped_column(default=0)
    content_hash: Mapped[str] = mapped_column(String(64), index=True)  # sha256 hex
    label: Mapped[str] = mapped_column(String(100), default="")  # manual 存稿点名
    trigger: Mapped[str] = mapped_column(String(16))  # auto / manual / pre_rollback / ai_rewrite
    created_at: Mapped[datetime] = mapped_column(default=utcnow, index=True)


class AiProject(Base):
    """AI 工厂项目：从立项到正文的自动化写作流水线（与人工写作并行的第二体系）。

    状态机：draft → setup → outline → writing → reviewing → done（failed 可回退）
    生成物落到关联的 Novel（标题带 [AI] 前缀），章节进现有 chapters 表。

    长程一致性 = 状态文件四分（AI_NovelGenerator 实证）：
    global_summary（滚动摘要）/ character_state（角色状态表 JSON）/
    plot_arcs（伏笔台账 JSON）/ 另加 FTS 向量召回——每章定稿后 AI 增量更新前三件。
    """

    __tablename__ = "ai_projects"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    novel_id: Mapped[int | None] = mapped_column(
        ForeignKey("novels.id", ondelete="SET NULL"), nullable=True, index=True
    )
    status: Mapped[str] = mapped_column(String(20), default="draft")
    seed_prompt: Mapped[str] = mapped_column(Text)  # 用户一句话创意
    book_spec_json: Mapped[str] = mapped_column(Text, default="")  # 立项八字段 JSON
    genre: Mapped[str] = mapped_column(String(50), default="")
    style_notes: Mapped[str] = mapped_column(Text, default="")
    # 字数目标（全部可选，软约束：prompt 注入 + 进度展示，绝不硬截断）
    target_total_words: Mapped[int | None] = mapped_column(nullable=True)
    target_volume_words: Mapped[int | None] = mapped_column(nullable=True)
    target_chapter_words: Mapped[int | None] = mapped_column(nullable=True)
    target_volumes: Mapped[int | None] = mapped_column(nullable=True)
    target_chapters: Mapped[int | None] = mapped_column(nullable=True)
    outline_json: Mapped[str] = mapped_column(Text, default="")  # AI 大纲快照
    # 状态文件四分
    global_summary: Mapped[str] = mapped_column(Text, default="")
    character_state: Mapped[str] = mapped_column(Text, default="")  # JSON
    plot_arcs: Mapped[str] = mapped_column(Text, default="")  # JSON
    # 多模型任务路由（None = 用默认 AIConfig；格式为 AIConfig.id 的字符串）
    setup_llm: Mapped[str | None] = mapped_column(String(20), nullable=True)
    outline_llm: Mapped[str | None] = mapped_column(String(20), nullable=True)
    chapter_llm: Mapped[str | None] = mapped_column(String(20), nullable=True)
    summary_llm: Mapped[str | None] = mapped_column(String(20), nullable=True)
    review_llm: Mapped[str | None] = mapped_column(String(20), nullable=True)
    # 上下文控制
    context_recent_chapters: Mapped[int] = mapped_column(default=2)
    context_extra_chapters: Mapped[str] = mapped_column(Text, default="[]")  # chapter id JSON
    auto_mode: Mapped[bool] = mapped_column(default=False)  # 全自动（默认关，每章人工确认）
    # 控制面（M3，借鉴 webnovel-master/inkos 的输入治理：意图先编译再写作）
    author_intent: Mapped[str] = mapped_column(Text, default="")  # 长期作者意图：主题/风格定位/禁忌
    current_focus: Mapped[str] = mapped_column(Text, default="")  # 当前阶段焦点：近几章重点/避免倾向
    # 真相文件扩展（M3，7 真相文件思想的北斗裁剪版）
    particle_ledger: Mapped[str] = mapped_column(Text, default="")  # 资源账本：金钱/物品/等级数值
    # M5
    synopsis_json: Mapped[str] = mapped_column(Text, default="")  # 多版本简介 {short,standard,promotion,douyin}
    market_json: Mapped[str] = mapped_column(Text, default="")  # 市场调研报告（选题用）
    reference_json: Mapped[str] = mapped_column(Text, default="")  # 拆书学习范式笔记（可编辑，注入立项/设定）
    # 拆书步骤暂存（M14.1）：上传的原文 + 未保存的范式草稿。用户要求「刷新后还在」——
    # 上传一本书是重活，拆到一半刷新全丢等于白干。reference_json 仍是「已确认挂载」
    # 的唯一口径；这三列只是断点续传的中间态，保存范式时草稿即清空。
    deconstruct_text: Mapped[str] = mapped_column(Text, default="")  # 待拆/已拆原文（首尾裁剪后）
    deconstruct_hint: Mapped[str] = mapped_column(String(200), default="")  # 书名/题材提示
    deconstruct_draft_json: Mapped[str] = mapped_column(Text, default="")  # 范式草稿 JSON（保存前中间态）
    cover_prompt: Mapped[str] = mapped_column(Text, default="")  # 封面绘图 prompt（中文描述+英文 prompt）
    kb_query: Mapped[str] = mapped_column(String(200), default="")  # 璇玑知识源检索词（空=不启用）
    platform: Mapped[str] = mapped_column(String(20), default="")  # 目标平台（敏感词词库分档）
    custom_words: Mapped[str] = mapped_column(String(500), default="")  # 自定义敏感词（逗号分隔）
    tokens_prompt: Mapped[int] = mapped_column(default=0)  # 累计 prompt tokens（成本账本）
    tokens_completion: Mapped[int] = mapped_column(default=0)  # 累计 completion tokens
    nightly_enabled: Mapped[bool] = mapped_column(default=False)  # 夜间定时连跑开关
    nightly_chapters: Mapped[int] = mapped_column(default=3)  # 每晚连跑章数（1-10）
    nightly_last_run: Mapped[str] = mapped_column(String(300), default="")  # JSON：{date, done, errors}
    subplot_board: Mapped[str] = mapped_column(Text, default="")  # 支线进度板：A/B/C 线状态
    # 璇玑知识库同步（KB 写方向自动化）
    last_kb_sync_at: Mapped[str] = mapped_column(String(40), default="")  # 最近一次成功同步的 UTC ISO 串
    auto_kb_sync: Mapped[bool] = mapped_column(default=True)  # 定稿后自动同步璇玑（默认开）
    # 技能卡注入实况（t3-wire-observe，D1）：按节点归并的字典 JSON，同节点重跑覆盖；
    # 只存计数与卡名，绝不存 prompt 正文（防止几百章的 prompt 堆进项目表）
    skill_wire_json: Mapped[str] = mapped_column(Text, default="")
    # 章节分段流水线档位（t6-chapter-stages）：off（默认，与单段生成行为逐字节一致）/
    # standard（写作→审校→修订）/ deep（规划→编排→写作→审校→修订→结算）
    chapter_pipeline: Mapped[str] = mapped_column(Text, default="off")
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)


class AiChapterJob(Base):
    """AI 工厂单章任务：生成/审校/定稿的状态与产物快照。"""

    __tablename__ = "ai_chapter_jobs"

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(
        ForeignKey("ai_projects.id", ondelete="CASCADE"), index=True
    )
    chapter_id: Mapped[int | None] = mapped_column(
        ForeignKey("chapters.id", ondelete="SET NULL"), nullable=True, index=True
    )
    status: Mapped[str] = mapped_column(String(20), default="pending")
    # pending|writing|reviewing|needs_fix|done|failed
    outline: Mapped[str] = mapped_column(Text, default="")  # 本章大纲快照
    summary: Mapped[str] = mapped_column(Text, default="")  # 本章 200 字摘要（汇入滚动摘要）
    review_issues: Mapped[str] = mapped_column(Text, default="")  # 审校 issues JSON
    review_score: Mapped[int | None] = mapped_column(nullable=True)  # 28 维审校总分（M3）
    retention_json: Mapped[str] = mapped_column(Text, default="")  # 追读力提取 JSON：hooks/cool_points（M3）
    actual_words: Mapped[int] = mapped_column(default=0)
    attempt: Mapped[int] = mapped_column(default=0)
    # 最近一次失败原因（原始错误 + 分类码），供前端显示可操作的提示；
    # 此前只存 status="failed"，失败原因随进程丢失，用户只看到「失败」两个字
    last_error: Mapped[str] = mapped_column(Text, default="")
    last_error_code: Mapped[str] = mapped_column(String(30), default="")
    # 进入 writing 的时刻：用于判定任务是否「卡死」（中断的生成此前永远停在
    # writing，界面一直转圈且无法解锁，用户既停不掉也看不到原因）
    started_at: Mapped[datetime | None] = mapped_column(nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(nullable=True)
    # FIX-7 未定稿草稿：前台逐章生成的正文过去只存在浏览器内存里，关弹窗/刷新即丢。
    # 现在服务端在流包装层累积「已发给客户端的正文」，三种收尾路径（正常结束/
    # 客户端中断/报错退出）只要累积非空就覆盖写这里；finalize 成功后清空。
    draft_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    draft_updated_at: Mapped[datetime | None] = mapped_column(nullable=True)  # 草稿最近一次落库时刻
    # 技能卡注入实况（t3-wire-observe，D2）：本章各次注入的 record 列表 JSON（键序即注入次序）；
    # 只存计数与卡名，绝不存 prompt/正文
    skill_wire_json: Mapped[str] = mapped_column(Text, default="")
    # 章节分段流水线的段落产出快照（t6-chapter-stages）：
    # {"规划": {"text": "...", "at": "..."}, ...}——每段产出**立刻**覆盖写全量 JSON 并 commit，
    # 中断重入时已有键的段直接跳过（断点续跑），"结算" 键里存最终战报快照
    stage_json: Mapped[str] = mapped_column(Text, default="{}")


class CharacterRelation(Base):
    """人物关系（C 级：人物关系图）。

    - 一条记录表示 from_character → to_character 的一条有向关系
    - relation：关系名（如"师徒"/"仇敌"/"兄妹"）；description：补充说明
    - source：manual（手动添加） / ai（AI 从正文+角色卡抽取）
    """

    __tablename__ = "character_relations"

    id: Mapped[int] = mapped_column(primary_key=True)
    novel_id: Mapped[int] = mapped_column(ForeignKey("novels.id", ondelete="CASCADE"), index=True)
    from_character_id: Mapped[int] = mapped_column(
        ForeignKey("characters.id", ondelete="CASCADE"), index=True
    )
    to_character_id: Mapped[int] = mapped_column(
        ForeignKey("characters.id", ondelete="CASCADE"), index=True
    )
    relation: Mapped[str] = mapped_column(String(50))
    description: Mapped[str] = mapped_column(String(300), default="")
    source: Mapped[str] = mapped_column(String(10), default="manual")  # manual / ai
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class EvidenceChain(Base):
    """创作存证链（批次六 c2，tier-1）：章节内容指纹按时间成链。

    - hash = sha256( prev_hash ‖ chapter_id ‖ content_sha256 ‖ created_at )，
      拼接格式写死在 evidence_service.py 常量（GENESIS_PREV_HASH / HASH_FIELD_SEP /
      created_at_str 归一化）并由 tests/test_c2_evidence_chain.py 钉死；链的起点
      prev_hash 用固定 genesis（64 个 0），每书一条链、seq 从 1 连续递增。
    - chapter_id **故意不建外键**：链行必须在章节删除后仍存活——删章即销毁证据与
      存证目的相悖（照 library_items.xj_owner_user_id 的"故意不建 FK"先例）。
      novel_id 保留 FK CASCADE：书的证据随书生灭。
    - 挂接点在 chapters.update_chapter 的**内容实际变化**路径；verify 由服务端重算
      整条链逐环比对（prev_hash 衔接 + seq 连续 + hash 重算）。
    - 诚实边界（tier-1）：只防"单行篡改/误改"，不防"整库替换"（攻击者整库重写
      可造新链）；**链尾截断不可检出**（删掉最后几环，剩下的链依然自洽）；
      novel_id 不参与 hash（同用户两本书之间整链搬运后 verify 仍 ok）；
      tier-2 外部可信时间戳在批次六 c4。
    - 并发边界：append_link 无事务级锁，靠 (novel_id, seq) 唯一约束 fail-closed——
      两个并发保存抢同一 seq 时后到者撞约束、rollback 重试（重读尾环），仍失败则
      只丢这一环，**不会把链撞成重复 seq 的永久坏链**。
    - 新表由 db.init_db 的 create_all 自动建（t8 RevisionItem / t9 PublishPlan /
      t10 PublishSnapshot 同口径，无需 _ensure_column）。
    """

    __tablename__ = "evidence_chain"

    id: Mapped[int] = mapped_column(primary_key=True)
    novel_id: Mapped[int] = mapped_column(ForeignKey("novels.id", ondelete="CASCADE"), index=True)
    # 故意不建 FK（见类注释）：章节删除后链行仍留存，历史证据不可随章销毁
    chapter_id: Mapped[int] = mapped_column(index=True)
    seq: Mapped[int]  # 链内序号，从 1 连续递增（verify 会校验连续性）
    content_sha256: Mapped[str] = mapped_column(String(64))  # 章节正文 HTML 的 sha256 hex
    prev_hash: Mapped[str] = mapped_column(String(64))  # 上一环 hash；首环 = genesis（64 个 0）
    hash: Mapped[str] = mapped_column(String(64), index=True)  # 本环指纹
    created_at: Mapped[datetime] = mapped_column(default=utcnow)  # 参与哈希（经 created_at_str 归一化）

    # (novel_id, seq) 唯一：并发 append_link 抢同一个 seq 时，后到者 IntegrityError
    # （append_link 捕获后 rollback 重读尾环重试）——把"重复 seq 毁链"降级为"丢一环"
    # （fail-closed）。同一条约束顺带提供 (novel_id, seq) 复合索引（verify/append 的
    # ORDER BY seq 走它）。注意：SQLite 上 create_all 不会给已存在的旧表补约束，
    # 本表在批次六首次部署才建，无历史表。
    __table_args__ = (UniqueConstraint("novel_id", "seq", name="uq_evidence_chain_novel_seq"),)


class EvidenceStamp(Base):
    """外部可信时间戳盖章记录（批次六 c4，tier-2）：RFC-3161 手动选择性盖章。

    - 每行 = 一次"把当前存证链锚点指纹送 TSA 盖章"的结果（L 2027-01-01 拍板手动
      选择性盖章，**绝无自动/定时盖章**）；anchor_hash = sha256( 全链各环 hash 依序
      + "|" + 总环数 )（格式写死在 evidence_stamp_service.ANCHOR_FIELD_SEP）。
    - tsr_b64 存 TSA 返回的原始 TimeStampToken（base64）：回验时校验"可解析且
      messageImprint 与 anchor_hash 一致"——**不校验 TSA 签名链/证书链**（未做），
      gen_time 的可信度来自 TSA 背书。
    - 免费公共 TSA 可用性不保证；盖章失败不落任何行（无半截状态），本地存证链不受影响；
      只把 anchor_hash 这一个指纹发给 TSA，正文任何内容不出服务器。
    - 新表由 db.init_db 的 create_all 自动建（evidence_chain / t8-t10 同口径，
      无需 _ensure_column）。novel_id 保留 FK CASCADE：书的证据随书生灭。
    """

    __tablename__ = "evidence_stamps"

    id: Mapped[int] = mapped_column(primary_key=True)
    novel_id: Mapped[int] = mapped_column(ForeignKey("novels.id", ondelete="CASCADE"), index=True)
    anchor_hash: Mapped[str] = mapped_column(String(64))  # 盖章时的链锚点指纹（sha256 hex）
    tsa_url: Mapped[str] = mapped_column(String(500))  # 本次实际调用的 TSA 地址（settings.beidou_tsa_url）
    provider: Mapped[str] = mapped_column(String(32), default="rfc3161")  # 协议标识
    tsr_b64: Mapped[str] = mapped_column(Text)  # 原始 TimeStampToken 的 base64（列表接口不外泄）
    gen_time: Mapped[datetime] = mapped_column()  # TSA 回的时间（UTC；可信度来自 TSA 背书）
    created_at: Mapped[datetime] = mapped_column(default=utcnow)  # 本机盖章落库时刻


class CensorWord(Base):
    """发布前敏感词自检的**词库行**（批次六 c7）：自定义词 + 内置词的启停开关。

    语义（两条，写死在 censor_check.build_hits 的调用方）：
    - `word` 命中内置词库（censor.RULES 里任一词）→ 本行是**该内置词的开关**：
      enabled=False 时该词不报（`censor.check(exclude_words=…)`），enabled=True 即默认行为；
    - `word` 不在内置词库 → 本行是**自定义词**：enabled=True 时按 `category` 参与检测
      （category="自定义" 走 censor.check(custom_words=…) 的既有档位 fix）。
    种子词（censor_seed.py）就是一批内置词，预先灌成 enabled=True 的行，供作者逐词启停。

    - 按书隔离（novel_id FK CASCADE）：词库/白名单是「这本书的口径」，跨书共用会互相污染；
      CRUD 鉴权随 get_owned_novel（未登录 401 / 别书 404）。
    - (novel_id, word) 唯一：重复加词返回 409，绝不静默复用旧行（重复行会让启停出现二义）。
    - 新表由 db.init_db 的 create_all 自动建（evidence_chain / censor_whitelist 同口径）。
    - 诚实边界：**词库不是平台确切屏蔽词表**，需长期维护；首轮只给种子词。
    """

    __tablename__ = "censor_words"

    id: Mapped[int] = mapped_column(primary_key=True)
    novel_id: Mapped[int] = mapped_column(ForeignKey("novels.id", ondelete="CASCADE"), index=True)
    word: Mapped[str] = mapped_column(String(100))
    # 内置词的类别由内置词库钉死（写入时校验）；自定义词默认「自定义」
    category: Mapped[str] = mapped_column(String(50), default="自定义")
    enabled: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    __table_args__ = (UniqueConstraint("novel_id", "word", name="uq_censor_words_novel_word"),)


class CensorWhitelist(Base):
    """发布前敏感词自检的**白名单**（批次六 c7）：整词豁免，优先于词库与内置词库。

    - 命中白名单的词**一律不报**（无论来自内置词库、自定义词还是模式规则的命中片段）。
    - 只做**整词**豁免，不做上下文/子串豁免：上下文误报由 censor.SAFE_COMPOUNDS 内置处理。
    - 按书隔离（novel_id FK CASCADE）；(novel_id, word) 唯一，重复加 409。
    - 新表由 db.init_db 的 create_all 自动建。
    """

    __tablename__ = "censor_whitelist"

    id: Mapped[int] = mapped_column(primary_key=True)
    novel_id: Mapped[int] = mapped_column(ForeignKey("novels.id", ondelete="CASCADE"), index=True)
    word: Mapped[str] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    __table_args__ = (UniqueConstraint("novel_id", "word", name="uq_censor_whitelist_novel_word"),)
