"""批次五 t1：伏笔数据模型升级——Foreshadowing 新增 4 列 + 存量库迁移幂等。

A 组（ORM 字段可读写）：仿 tests/test_u5_nightly_chapter_scope.py 的内存 SQLite +
异步 session fixture 模式。建 Novel + Chapter + Character + Foreshadowing，
写入 4 个新字段读回断言；nullable 字段留 None 也能建（存量老伏笔的形状）。

B 组（迁移幂等）：对临时文件 sqlite 建一张"旧版" foreshadowings 表（只有旧列），
直接调用 db._ensure_column（conn 形态，见 db.py 现有实现）补 planted_chapter_id，
断言 PRAGMA table_info 出现该列，且重复调用不报错（幂等）。
"""

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db import _ensure_column
from app.models import Base, Chapter, Character, Foreshadowing, Novel, User


@pytest_asyncio.fixture
async def sl():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


# ---------- A 组：ORM 字段可读写 ----------


@pytest.mark.asyncio
async def test_new_fields_roundtrip(sl):
    """4 个新字段写入读回一致；外键指向真实章节与人物。"""
    async with sl() as db:
        owner = User(username="b1-owner", password_hash="x")
        db.add(owner)
        await db.flush()
        novel = Novel(user_id=owner.id, title="[AI]B1伏笔测试书")
        db.add(novel)
        await db.flush()
        ch = Chapter(novel_id=novel.id, title="埋伏笔的章", content="", word_count=0)
        person = Character(novel_id=novel.id, name="林惊澜", role="主角")
        db.add_all([ch, person])
        await db.flush()
        fs = Foreshadowing(
            novel_id=novel.id,
            title="祖传玉佩",
            content="玉佩内侧刻着半个字",
            status="进行中",
            planted_chapter_id=ch.id,
            planted_chapter_no=7,
            resolution_note="第20章揭底：玉佩藏身世",
            linked_character_id=person.id,
        )
        db.add(fs)
        await db.commit()
        fs_id = fs.id

    async with sl() as db:
        fs = await db.get(Foreshadowing, fs_id)
        assert fs is not None
        assert fs.planted_chapter_id == ch.id
        assert fs.planted_chapter_no == 7
        assert fs.resolution_note == "第20章揭底：玉佩藏身世"
        assert fs.linked_character_id == person.id


@pytest.mark.asyncio
async def test_nullable_fields_default_to_none(sl):
    """nullable 字段留 None 也能建；resolution_note 缺省落 ""（模型 default）。"""
    async with sl() as db:
        owner = User(username="b1-owner2", password_hash="x")
        db.add(owner)
        await db.flush()
        novel = Novel(user_id=owner.id, title="[AI]B1书二")
        db.add(novel)
        await db.flush()
        fs = Foreshadowing(novel_id=novel.id, title="旧伏笔")
        db.add(fs)
        await db.commit()
        fs_id = fs.id

    async with sl() as db:
        fs = await db.get(Foreshadowing, fs_id)
        assert fs is not None
        assert fs.planted_chapter_id is None
        assert fs.planted_chapter_no is None
        assert fs.resolution_note == ""
        assert fs.linked_character_id is None


# ---------- B 组：迁移幂等 ----------


@pytest.mark.asyncio
async def test_ensure_column_adds_and_is_idempotent(tmp_path):
    """旧版 foreshadowings 表补 planted_chapter_id：加列成功 + 重复调用不炸。

    SQLite 的 ALTER TABLE ADD COLUMN 不支持外键子句，故迁移条目用普通类型
    （"INTEGER"），照 db.py 现有条目风格。
    """
    db_path = tmp_path / "legacy-foreshadow.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "CREATE TABLE foreshadowings ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "novel_id INTEGER NOT NULL, "
                "title VARCHAR(200) NOT NULL, "
                "content TEXT, "
                "status VARCHAR(20) NOT NULL, "
                "created_at DATETIME NOT NULL"
                ")"
            )
        )
    async with engine.begin() as conn:
        await _ensure_column(conn, "foreshadowings", "planted_chapter_id", "INTEGER")
        # 幂等：第二次调用必须安静通过（PRAGMA 探测到列已存在即跳过）
        await _ensure_column(conn, "foreshadowings", "planted_chapter_id", "INTEGER")
        rows = (await conn.execute(text("PRAGMA table_info(foreshadowings)"))).fetchall()
    await engine.dispose()

    names = [r[1] for r in rows]
    assert "planted_chapter_id" in names
    # 旧列一个不少（补列不破坏存量结构）
    for legacy in ("id", "novel_id", "title", "content", "status", "created_at"):
        assert legacy in names
