"""用户级 AList 备份范围测试（审计修复：原 integrations.py:181 全库外泄）。

核心断言（两用户场景）：user1 触发备份，上传到 AList 的 zip 产物里——
- beidou.db 只含 user1 自己的数据行（novels/chapters/快照/AI 任务/统计/番茄钟/废纸篓）；
- user2 的任何行（正文、配置、凭据）一行都不进；
- 明文第三方凭据（integration_configs.alist_password / xuanji_api_key、
  ai_configs.api_key）不进产物——字节层扫描 + 表行数双重断言，本人凭据也不进；
- library_folders / library_items 的 novel_id=NULL 公共库行（全用户共享）不进；
- zip 布局与旧版兼容：beidou.db + manifest.json，manifest 仍为
  app=beidou / format=sqlite-zip（新增 scope=user），beidou.db 可被 sqlite3 直接打开。

不启动 FastAPI、不碰网络（AlistClient 用捕获上传字节的假客户端打桩，
走完整 backup_to_alist → _do_backup 链路）；测试库为独立临时 SQLite 文件，
schema 用 app.models 的真实 Base.metadata 建。

异步执行循仓库既有惯例（test_sso_binding.py 4a1fe42 同款）：测试函数保持
同步、协程经 ``asyncio.run()`` 包裹——**不依赖 pytest_asyncio**（beidou 运行
镜像未装该包，裸 async def test_ 收集即被跳过）。

⚠️ 本机（凌霄容器）无 fastapi/sqlalchemy/pytest 依赖，本文件**留待 beidou
镜像内验证**（conftest.py 环境准备已就绪，单文件 pytest 即可跑）。
"""

import asyncio
import io
import json
import os
import sqlite3
import tempfile
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.routers.integrations as integ
from app.db import Base
from app.models import (
    AiChapterJob,
    AIConfig,  # 注意：models.py 里是大写 AI（与 AiProject/AiChapterJob 的 Ai 前缀不一致）
    AiProject,
    Chapter,
    ChapterSnapshot,
    IntegrationConfig,
    LibraryFolder,
    LibraryItem,
    Novel,
    PomoLog,
    RecycleBin,
    User,
    Volume,
    WorldviewEntry,
)

# 唯一标记串：字节层扫描用（"U2-"/"-SECRET" 结尾的串一律不允许出现在产物库 bytes 中）
U1_CHAPTER = "U1-CHAPTER-CONTENT"
U2_CHAPTER = "U2-CHAPTER-CONTENT-MUST-NOT-LEAK"
U2_SNAPSHOT = "U2-SNAPSHOT-MUST-NOT-LEAK"
U2_SEED = "U2-SEED-MUST-NOT-LEAK"
U2_JOB = "U2-JOB-ERROR-MUST-NOT-LEAK"
U2_AI_KEY = "sk-U2-SECRET-MUST-NOT-LEAK"
U2_ALIST_PASS = "pw-U2-SECRET-MUST-NOT-LEAK"
U2_XJ_KEY = "xj-U2-SECRET-MUST-NOT-LEAK"
U1_ALIST_PASS = "pw-U1-SECRET"
U1_XJ_KEY = "xj-U1-SECRET"
U1_AI_KEY = "sk-U1-SECRET"
U2_PUB_LIB = "U2-PUBLIC-LIBRARY-MUST-NOT-LEAK"


class _CaptureClient:
    """假 AlistClient：捕获上传的 path 与字节，其他操作吞掉。"""

    captured: dict = {}

    def __init__(self, base_url, username, password, transport=None):
        pass

    async def ensure_dirs(self, path):
        pass

    async def put(self, path, data, content_type):
        _CaptureClient.captured = {"path": path, "data": data}


def _scoped_db_bytes_of(zip_bytes: bytes) -> tuple[bytes, dict]:
    """解开备份 zip，返回 (beidou.db 字节, manifest 字典)，并断言布局兼容。"""
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        assert sorted(zf.namelist()) == ["beidou.db", "manifest.json"]
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        return zf.read("beidou.db"), manifest


def _rows(blob: bytes, sql: str) -> list[tuple]:
    """对产物 beidou.db 字节执行只读查询（sqlite3 需文件路径，落匿名临时文件后删）。"""
    fd, path = tempfile.mkstemp(suffix=".db")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(blob)
        conn = sqlite3.connect(path)
        try:
            return conn.execute(sql).fetchall()
        finally:
            conn.close()
    finally:
        os.unlink(path)


async def _seed_two_users_and_backup(monkeypatch) -> tuple[bytes, dict]:
    """建两用户的完整数据，以 user1 身份触发手动备份，返回 (zip字节, manifest)。"""
    tmp = tempfile.TemporaryDirectory()
    try:
        engine = create_async_engine(f"sqlite+aiosqlite:///{Path(tmp.name)}/scope.db")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        SL = async_sessionmaker(engine, expire_on_commit=False)

        async with SL() as db:
            db.add_all(
                [
                    User(id=1, username="u1", password_hash="h1"),
                    User(id=2, username="u2", password_hash="h2"),
                    Novel(id=11, user_id=1, title="U1-NOVEL"),
                    Novel(id=22, user_id=2, title="U2-NOVEL-MUST-NOT-LEAK"),
                    Volume(id=111, novel_id=11, title="U1-VOL"),
                    Chapter(id=1111, novel_id=11, content=U1_CHAPTER),
                    Chapter(id=2222, novel_id=22, content=U2_CHAPTER),
                    ChapterSnapshot(chapter_id=1111, content=U1_CHAPTER, content_text=U1_CHAPTER, content_hash="h-1111", trigger="manual"),
                    ChapterSnapshot(chapter_id=2222, content=U2_SNAPSHOT, content_text=U2_SNAPSHOT, content_hash="h-2222", trigger="manual"),
                    WorldviewEntry(novel_id=22, title="U2-WORLDVIEW-MUST-NOT-LEAK"),
                    AiProject(id=51, user_id=1, seed_prompt="U1-SEED"),
                    AiProject(id=52, user_id=2, seed_prompt=U2_SEED),
                    AiChapterJob(project_id=51),
                    AiChapterJob(project_id=52, last_error=U2_JOB),
                    AIConfig(user_id=1, name="c1", api_key=U1_AI_KEY),
                    AIConfig(user_id=2, name="c2", api_key=U2_AI_KEY),
                    IntegrationConfig(
                        user_id=1,
                        alist_url="https://alist.example.com",
                        alist_username="u1",
                        alist_password=U1_ALIST_PASS,
                        xuanji_api_key=U1_XJ_KEY,
                    ),
                    IntegrationConfig(user_id=2, alist_password=U2_ALIST_PASS, xuanji_api_key=U2_XJ_KEY),
                    LibraryFolder(novel_id=None, name=U2_PUB_LIB),  # 公共库（全用户共享）
                    LibraryFolder(novel_id=11, name="U1-FOLDER"),
                    LibraryItem(novel_id=None, title=U2_PUB_LIB),  # 公共库条目
                    LibraryItem(novel_id=11, title="U1-LIB"),
                    PomoLog(user_id=2),  # u2 的番茄钟行
                    RecycleBin(user_id=2, kind="chapter", payload="U2-RECYCLE-MUST-NOT-LEAK"),
                ]
            )
            await db.commit()

            # 完整链路：手动备份端点（_get_config 真查 ic1，AlistClient 打桩捕获上传）
            monkeypatch.setattr(integ, "AlistClient", _CaptureClient)
            result = await integ.backup_to_alist(user=SimpleNamespace(id=1), db=db)

        await engine.dispose()

        assert result["ok"] is True
        zip_bytes = _CaptureClient.captured["data"]
        assert _CaptureClient.captured["path"].startswith("beidou/backup/beidou-")  # 上传路径不变
        blob, manifest = _scoped_db_bytes_of(zip_bytes)
        assert manifest["app"] == "beidou" and manifest["format"] == "sqlite-zip"
        assert manifest["scope"] == "user"  # 新增字段：标识用户级导出
        return blob, manifest
    finally:
        tmp.cleanup()


def _run(coro):
    return asyncio.run(coro)


def test_backup_zip_contains_only_own_rows(monkeypatch):
    """两用户场景：user1 的备份只含 user1 的数据行，user2 的行与凭据一概不在。"""
    blob, _ = _run(_seed_two_users_and_backup(monkeypatch))

    # 字节层扫描：所有 user2 标记串（正文/快照/种子/任务/凭据/公共库/废纸篓）不得出现
    for mark in (
        U2_CHAPTER,
        U2_SNAPSHOT,
        U2_SEED,
        U2_JOB,
        U2_AI_KEY,
        U2_ALIST_PASS,
        U2_XJ_KEY,
        U2_PUB_LIB,
        "U2-NOVEL-MUST-NOT-LEAK",
        "U2-WORLDVIEW-MUST-NOT-LEAK",
        "U2-RECYCLE-MUST-NOT-LEAK",
    ):
        assert mark.encode("utf-8") not in blob, f"他人内容泄漏进备份产物：{mark}"

    # 表行数断言：凭据整表排除、他人行不进
    assert _rows(blob, "SELECT COUNT(*) FROM integration_configs")[0][0] == 0
    assert _rows(blob, "SELECT COUNT(*) FROM ai_configs")[0][0] == 0
    assert _rows(blob, "SELECT COUNT(*) FROM users WHERE id != 1")[0][0] == 0
    assert _rows(blob, "SELECT id, title FROM novels") == [(11, "U1-NOVEL")]
    assert _rows(blob, "SELECT id, content FROM chapters") == [(1111, U1_CHAPTER)]
    assert _rows(blob, "SELECT chapter_id FROM chapter_snapshots") == [(1111,)]
    assert _rows(blob, "SELECT project_id FROM ai_chapter_jobs") == [(51,)]
    assert _rows(blob, "SELECT COUNT(*) FROM library_folders WHERE novel_id IS NULL")[0][0] == 0
    assert _rows(blob, "SELECT name FROM library_folders") == [("U1-FOLDER",)]
    assert _rows(blob, "SELECT COUNT(*) FROM pomo_logs")[0][0] == 0  # 只有 u2 有番茄钟行
    assert _rows(blob, "SELECT COUNT(*) FROM recycle_bin")[0][0] == 0  # 只有 u2 有废纸篓行

    # 本人行的跨表引用 id 原样保留（恢复后引用关系不断）
    assert _rows(blob, "SELECT id FROM users") == [(1,)]


def test_backup_excludes_own_credentials_too(monkeypatch):
    """本人明文第三方凭据也不进产物（审计口径：凭据一概排除，恢复后重填）。"""
    blob, _ = _run(_seed_two_users_and_backup(monkeypatch))
    for mark in (U1_ALIST_PASS, U1_XJ_KEY, U1_AI_KEY):
        assert mark.encode("utf-8") not in blob, f"第三方凭据泄漏进备份产物：{mark}"
