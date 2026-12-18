"""t4-xjsync-owner：璇玑共享镜像条目的属主校验（审计 F-1d8ad008c3 / X-a05e7334aa）。

修复前的形状：共享镜像条目没有属主——同租户任何人编辑它都会置 ``xj_local_dirty`` 并排
``push_after_save``，出方向再按「带锚 + dirty」把正文推到**配置属主**的璇玑知识库；
保存钩子还拿编辑者自己的配置去翻 ``xj_conflict``/基线。
修复后的形状：入站镜像创建时记录 ``xj_owner_user_id``；脏标记、批量兜底回写、保存即回写、
冲突裁决一律只认属主。属主未知（NULL，历史存量）一律 fail-closed：不推、不清 dirty。

本文件钉住的判据：

(a) 同租户 B 编辑 A 的镜像条目：正文照常保存（公共库共享，本次只断回写路径），但
    **不置 dirty、不排回写**；B 的配置跑 ``push_dirty_batch`` 不推 A 的条目，哪怕该条目
    历史上已经是 dirty 也不清 dirty；``push_item_to_xuanji`` 这层纵深防御同样拒绝。
(b) A（属主）自己编辑 / 保存即回写 / 批量兜底照常工作——属主未被误伤（反向对照）。
(c) 入站镜像按「镜像动作的配置属主」写入 ``xj_owner_user_id``；已有属主不被别的配置抢走，
    别的配置的入站同步也不得覆盖/置冲突属主的镜像；历史 NULL 条目任何配置都不推，
    入站同步命中锚点后由首个配置属主认领。
(d) 非属主 resolve 冲突裁决 → 403，不写璇玑、不改两个旗。
(e) 迁移：缺 ``xj_owner_user_id`` 列的老库经 ``init_db`` 补列，旧行保留且新列为 NULL。

风格照 tests/test_sso_disarm.py：**不用 pytest_asyncio**（用例内 asyncio.run），
测试工具自建表（``Base.metadata.create_all``），零网络（``_xuanji_call`` / ``_xuanji_mcp``
全部打桩）。

⚠️ 本容器（dsh-lingxiao）无 fastapi/jwt/pytest：本文件留待 beidou 镜像内
``pytest backend/tests/test_xj_sync_ownership.py`` 验证；本机提交证据是 py_compile。
"""

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import BackgroundTasks, HTTPException
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

import app.db as db_mod
import app.routers.integrations as integ_mod
import app.routers.library as library_mod
from app import xj_sync
from app.models import Base, IntegrationConfig, LibraryItem, User

#: 与 test_xj_sync 同一套基线时间戳（ISO 8601，字典序 == 时间序）
_ISO1 = "2026-10-01T10:00:00.000Z"


def _engine(path):
    """NullPool：同一用例里多处 ``asyncio.run`` 各用各的 loop，连接池会把上一个
    loop 的 aiosqlite 连接带进下一个 loop；NullPool 每次取连接都新建、用完即关。"""
    return create_async_engine(f"sqlite+aiosqlite:///{path}", poolclass=NullPool)


@pytest.fixture
def sl(tmp_path):
    """独立文件库（每个用例一份）。Base.metadata.create_all 直接带 xj_owner_user_id。"""
    engine = _engine(tmp_path / "xj_owner.db")

    async def _init():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    asyncio.run(_init())
    yield async_sessionmaker(engine, expire_on_commit=False)
    asyncio.run(engine.dispose())


def _patch_xuanji(monkeypatch, *, documents=None, docs=None):
    """打桩璇玑双通道（零网络）：

    - 读通道 ``_xuanji_call``：getTree 回预设树（一个白名单目录「设定集」）；
      getDocument 按 int id 返回全文；未知 id 返回 None（与实测「json:null」一致）。
    - 写通道 ``_xuanji_mcp``：记录 ``(tool, args)`` 到 ``recorded["upserts"]``。
    """
    recorded: dict = {"calls": [], "upserts": []}
    tree = {
        "folders": [{"id": 1, "name": "设定集", "parentId": None, "icon": None}],
        "documents": list(documents or []),
    }
    fulls = dict(docs or {})

    async def fake_call(config, procedure, input_data=None):
        recorded["calls"].append(procedure)
        if procedure == "kb.getTree":
            return tree
        if procedure == "kb.getDocument":
            return fulls.get((input_data or {}).get("id"))
        return None

    async def fake_mcp(config, tool, args):
        recorded["upserts"].append((tool, args))
        return {"id": 101, "action": "updated"}

    monkeypatch.setattr(integ_mod, "_xuanji_call", fake_call)
    monkeypatch.setattr(integ_mod, "_xuanji_mcp", fake_mcp)
    return recorded


async def _seed(sl):
    """建两个同租户用户 A（属主）/ B（他人），各带一份启用同步的配置。"""
    async with sl() as db:
        a = User(username="xj-owner-a", password_hash="x")
        b = User(username="xj-other-b", password_hash="x")
        db.add_all([a, b])
        await db.flush()
        ca = IntegrationConfig(
            user_id=a.id,
            xuanji_url="https://xj-a.invalid",
            xj_sync_enabled=True,
            xj_sync_folders="设定集",
        )
        cb = IntegrationConfig(
            user_id=b.id,
            xuanji_url="https://xj-b.invalid",
            xj_sync_enabled=True,
            xj_sync_folders="设定集",
        )
        db.add_all([ca, cb])
        await db.commit()
        return SimpleNamespace(a_id=a.id, b_id=b.id, a_cfg_id=ca.id, b_cfg_id=cb.id)


async def _make_item(sl, *, owner_id, **kw) -> LibraryItem:
    """造一条带锚的镜像条目；owner_id=None 模拟历史存量（属主未知）。"""
    fields = {
        "novel_id": None,
        "folder_id": None,
        "title": "世界观",
        "content": "A 的镜像正文",
        "tags": "璇玑同步",
        "source": "xuanji",
        "xj_doc_id": "101",
        "xj_doc_updated_at": _ISO1,
        "xj_owner_user_id": owner_id,
        "xj_local_dirty": False,
    }
    fields.update(kw)
    async with sl() as db:
        item = LibraryItem(**fields)
        db.add(item)
        await db.commit()
        await db.refresh(item)
        return item


# ---------- (a) 同租户 B 编辑 A 的镜像条目 ----------


def test_non_owner_edit_neither_dirties_nor_pushes_owner_item(sl, monkeypatch):
    """(a) B 编辑 A 的镜像：不置 dirty、不排回写；B 的配置与直调回写都推不动 A 的条目。"""
    recorded = _patch_xuanji(
        monkeypatch,
        docs={
            101: {"id": 101, "title": "世界观", "content": "璇玑版", "folderId": 1, "updatedAt": _ISO1},
            102: {"id": 102, "title": "人物卡", "content": "璇玑版二", "folderId": 1, "updatedAt": _ISO1},
        },
    )
    monkeypatch.setattr(db_mod, "SessionLocal", sl)

    async def _run():
        ids = await _seed(sl)
        item = await _make_item(sl, owner_id=ids.a_id)

        bt = BackgroundTasks()
        async with sl() as db:
            b = await db.get(User, ids.b_id)
            await library_mod.update_item(
                item.id,
                library_mod.ItemIn(title="B 的别名", content="B 改过的正文"),
                bt,
                b,
                db,
            )

        assert bt.tasks == [], "非属主编辑不得排 push_after_save"
        async with sl() as db:
            fresh = await db.get(LibraryItem, item.id)
            assert fresh.content == "B 改过的正文", "正文照常保存（公共库共享，本次只断回写路径）"
            assert fresh.xj_local_dirty is False, "非属主编辑不得置 dirty（F-1d8ad008c3 根因）"
            assert fresh.xj_owner_user_id == ids.a_id, "保存链路不得改属主"

        # 同租户 B 用自己的配置跑批量兜底：A 的条目一条都不许推
        async with sl() as db:
            cb = await db.get(IntegrationConfig, ids.b_cfg_id)
            out = await xj_sync.push_dirty_batch(cb, db)
        assert out == {"pushed": 0, "missing": 0, "failed": 0, "kept_dirty": 0}
        assert recorded["upserts"] == [], "B 的配置不得回写 A 的镜像条目"

        # 纵深防御：即便绕过批量选择直调 push_item_to_xuanji，属主不符也必须拒绝
        async with sl() as db:
            outcome = await xj_sync.push_item_to_xuanji(
                await db.get(LibraryItem, item.id),
                await db.get(IntegrationConfig, ids.b_cfg_id),
                db,
            )
        assert outcome == "failed", "属主不符时 push_item_to_xuanji 必须拒绝（纵深防御）"
        assert recorded["upserts"] == []

        # 历史遗留：条目偏偏是 dirty（旧版本或旧数据置的）——非属主配置照样不推、也不清 dirty
        stale = await _make_item(
            sl, owner_id=ids.a_id, xj_doc_id="102", content="A 的旧改动", xj_local_dirty=True
        )
        async with sl() as db:
            cb = await db.get(IntegrationConfig, ids.b_cfg_id)
            out2 = await xj_sync.push_dirty_batch(cb, db)
        assert out2 == {"pushed": 0, "missing": 0, "failed": 0, "kept_dirty": 0}
        async with sl() as db:
            still = await db.get(LibraryItem, stale.id)
            assert still.xj_local_dirty is True, "跳过时不许清 dirty（留给属主自己的配置）"
        assert recorded["upserts"] == []

        # 保存后回写入口也认属主：B 触发 push_after_save(A 的条目) 直接返回
        await xj_sync.push_after_save(item.id, ids.b_id)
        assert recorded["upserts"] == [], "非属主触发的 push_after_save 不得回写"

    asyncio.run(_run())


# ---------- (b) A（属主）自己编辑/回写照常 ----------


def test_owner_edit_pushes_normally(sl, monkeypatch):
    """(b) 反向对照：属主编自己的镜像 → 照常置 dirty、排回写、批量兜底也照常推。"""
    recorded = _patch_xuanji(
        monkeypatch,
        docs={
            101: {"id": 101, "title": "世界观", "content": "璇玑版", "folderId": 1, "updatedAt": _ISO1},
            102: {"id": 102, "title": "人物卡", "content": "璇玑版二", "folderId": 1, "updatedAt": _ISO1},
        },
    )
    monkeypatch.setattr(db_mod, "SessionLocal", sl)

    async def _run():
        ids = await _seed(sl)
        item = await _make_item(sl, owner_id=ids.a_id)

        bt = BackgroundTasks()
        async with sl() as db:
            a = await db.get(User, ids.a_id)
            await library_mod.update_item(
                item.id,
                library_mod.ItemIn(title="我的别名", content="A 本地新正文"),
                bt,
                a,
                db,
            )

        async with sl() as db:
            fresh = await db.get(LibraryItem, item.id)
            assert fresh.xj_local_dirty is True, "属主编辑照常置 dirty（不能一刀切）"
        assert [t.func for t in bt.tasks] == [xj_sync.push_after_save]
        assert bt.tasks[0].args == (item.id, ids.a_id)

        await xj_sync.push_after_save(item.id, ids.a_id)
        assert [args["content"] for _, args in recorded["upserts"]] == ["A 本地新正文"], (
            "属主保存即回写照常"
        )
        async with sl() as db:
            fresh = await db.get(LibraryItem, item.id)
            assert (fresh.xj_local_dirty, fresh.xj_conflict) == (False, False)

        second = await _make_item(
            sl, owner_id=ids.a_id, xj_doc_id="102", content="A 的批量改动", xj_local_dirty=True
        )
        async with sl() as db:
            ca = await db.get(IntegrationConfig, ids.a_cfg_id)
            out = await xj_sync.push_dirty_batch(ca, db)
        assert out == {"pushed": 1, "missing": 0, "failed": 0, "kept_dirty": 0}
        assert [args["content"] for _, args in recorded["upserts"]] == [
            "A 本地新正文",
            "A 的批量改动",
        ], "属主自己的批量兜底照常推"
        async with sl() as db:
            second_fresh = await db.get(LibraryItem, second.id)
            assert second_fresh.xj_local_dirty is False

    asyncio.run(_run())


# ---------- (c) 入站镜像写入属主 / 历史 NULL 认领 ----------


def test_inbound_mirror_records_config_owner_and_is_not_stolen(sl, monkeypatch):
    """(c-a) 入站新增镜像记属主；别的配置再同步同一锚点，不重复插也不抢归属。"""
    _patch_xuanji(
        monkeypatch,
        documents=[{"id": 101, "title": "世界观", "folderId": 1, "updatedAt": _ISO1}],
        docs={101: {"id": 101, "title": "世界观", "content": "璇玑正文"}},
    )

    async def _run():
        ids = await _seed(sl)
        async with sl() as db:
            ca = await db.get(IntegrationConfig, ids.a_cfg_id)
            out = await xj_sync.sync_from_xuanji(ca, db)
        assert out["added"] == 1
        async with sl() as db:
            rows = (await db.execute(select(LibraryItem))).scalars().all()
            assert len(rows) == 1
            assert rows[0].xj_owner_user_id == ids.a_id, "入站镜像必须记录镜像动作的配置属主"

        # B 用自己配置同步同一个 doc_id：不得重复插镜像，也不得抢走 A 的属主
        async with sl() as db:
            cb = await db.get(IntegrationConfig, ids.b_cfg_id)
            out2 = await xj_sync.sync_from_xuanji(cb, db)
        assert out2["added"] == 0
        async with sl() as db:
            rows = (await db.execute(select(LibraryItem))).scalars().all()
            assert len(rows) == 1
            assert rows[0].xj_owner_user_id == ids.a_id, "已归属的镜像不得被别的配置抢走"

    asyncio.run(_run())


def test_non_owner_sync_cannot_overwrite_or_flag_owner_item(sl, monkeypatch):
    """(c-b) 入方向也按属主收敛：B 的配置同步到同名锚点（璇玑已变）不得覆盖/置冲突 A 的镜像。"""
    _patch_xuanji(
        monkeypatch,
        documents=[
            {"id": 101, "title": "世界观 v2", "folderId": 1, "updatedAt": "2026-10-05T10:00:00.000Z"}
        ],
        docs={101: {"id": 101, "title": "世界观 v2", "content": "璇玑新版正文"}},
    )

    async def _run():
        ids = await _seed(sl)
        item = await _make_item(sl, owner_id=ids.a_id, content="A 的镜像正文", xj_doc_updated_at=_ISO1)

        async with sl() as db:
            cb = await db.get(IntegrationConfig, ids.b_cfg_id)
            out = await xj_sync.sync_from_xuanji(cb, db)
        assert (out["updated"], out["conflicts"], out["protected"], out["skipped"]) == (0, 0, 0, 1)
        async with sl() as db:
            fresh = await db.get(LibraryItem, item.id)
            assert fresh.content == "A 的镜像正文", "B 的配置不得改 A 的镜像正文"
            assert fresh.xj_conflict is False
            assert fresh.xj_doc_updated_at == _ISO1, "基线也不许被非属主配置前移"
            assert fresh.xj_owner_user_id == ids.a_id

        # 反向对照：属主 A 自己的配置同步到同一变更，照常覆盖并刷新基线
        async with sl() as db:
            ca = await db.get(IntegrationConfig, ids.a_cfg_id)
            out2 = await xj_sync.sync_from_xuanji(ca, db)
        assert out2["updated"] == 1
        async with sl() as db:
            fresh = await db.get(LibraryItem, item.id)
            assert fresh.content == "璇玑新版正文"
            assert fresh.xj_doc_updated_at == "2026-10-05T10:00:00.000Z"

    asyncio.run(_run())


def test_legacy_null_owner_is_fail_closed_then_adopted_by_first_config(sl, monkeypatch):
    """(c-c) 历史 NULL 属主：任何配置都不推、不清 dirty；入站命中后被首个配置属主认领。"""
    recorded = _patch_xuanji(
        monkeypatch,
        documents=[{"id": 101, "title": "世界观", "folderId": 1, "updatedAt": _ISO1}],
        docs={101: {"id": 101, "title": "世界观", "content": "璇玑正文"}},
    )
    monkeypatch.setattr(db_mod, "SessionLocal", sl)

    async def _run():
        ids = await _seed(sl)
        legacy = await _make_item(sl, owner_id=None, content="历史镜像正文", xj_local_dirty=True)

        # 属主未知（NULL）的历史脏条目：任何配置都不推（fail-closed），dirty 不清
        async with sl() as db:
            ca = await db.get(IntegrationConfig, ids.a_cfg_id)
            out = await xj_sync.push_dirty_batch(ca, db)
        assert out == {"pushed": 0, "missing": 0, "failed": 0, "kept_dirty": 0}
        assert recorded["upserts"] == [], "属主未知（NULL）的条目一律不推"
        async with sl() as db:
            fresh = await db.get(LibraryItem, legacy.id)
            assert fresh.xj_local_dirty is True

        # 保存即回写入口对 NULL 属主同样拒绝
        await xj_sync.push_after_save(legacy.id, ids.a_id)
        assert recorded["upserts"] == []

        # 入站同步命中锚点 → 由当前配置属主认领（首个配置属主规则）
        async with sl() as db:
            ca = await db.get(IntegrationConfig, ids.a_cfg_id)
            await xj_sync.sync_from_xuanji(ca, db)
        async with sl() as db:
            fresh = await db.get(LibraryItem, legacy.id)
            assert fresh.xj_owner_user_id == ids.a_id, "历史 NULL 条目应由首个命中它的配置认领"

        # 认领后属主自己的批量回写恢复
        async with sl() as db:
            ca = await db.get(IntegrationConfig, ids.a_cfg_id)
            out2 = await xj_sync.push_dirty_batch(ca, db)
        assert out2 == {"pushed": 1, "missing": 0, "failed": 0, "kept_dirty": 0}
        assert len(recorded["upserts"]) == 1

    asyncio.run(_run())


# ---------- (d) 非属主 resolve 裁决拒绝 ----------


def test_non_owner_resolve_rejected(sl, monkeypatch):
    """(d) 同租户 B 对 A 的冲突镜像发 resolve：403，不写璇玑、不改两个旗。"""
    recorded = _patch_xuanji(
        monkeypatch,
        docs={101: {"id": 101, "title": "世界观", "content": "璇玑版", "folderId": 1, "updatedAt": _ISO1}},
    )

    async def _run():
        ids = await _seed(sl)
        item = await _make_item(
            sl, owner_id=ids.a_id, content="A 待裁正文", xj_local_dirty=True, xj_conflict=True
        )
        async with sl() as db:
            b = await db.get(User, ids.b_id)
            with pytest.raises(HTTPException) as exc:
                await library_mod.resolve_item(
                    item.id, library_mod.ResolveIn(action="keep_local"), b, db
                )
        assert exc.value.status_code == 403
        assert recorded["upserts"] == [], "非属主裁决不得把 A 的条目推到 B 的璇玑"
        async with sl() as db:
            fresh = await db.get(LibraryItem, item.id)
            assert (fresh.xj_conflict, fresh.xj_local_dirty) == (True, True), "被拒的裁决不得改旗"

    asyncio.run(_run())


# ---------- (e) 旧库迁移 ----------


def test_legacy_db_gains_owner_column_via_init_db(tmp_path, monkeypatch):
    """(e) 缺列旧库（已存镜像行）经 init_db 补 xj_owner_user_id；旧行保留、新列 NULL。"""
    engine = _engine(tmp_path / "legacy-owner.db")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(db_mod, "SessionLocal", maker)

    async def _run():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with maker() as s:
            s.add(User(id=1, username="legacy-owner", password_hash="x", role="admin"))
            s.add(LibraryItem(id=1, title="旧镜像", source="xuanji", xj_doc_id="101"))
            await s.commit()
        async with engine.begin() as conn:
            # 复现旧版本：列还不存在（数据行已在）
            await conn.execute(text("ALTER TABLE library_items DROP COLUMN xj_owner_user_id"))
            cols = [r[1] for r in (await conn.execute(text("PRAGMA table_info(library_items)"))).fetchall()]
            assert "xj_owner_user_id" not in cols, "夹具没造出缺列旧库（DROP COLUMN 没生效）"

        await db_mod.init_db()

        async with engine.connect() as conn:
            cols = [r[1] for r in (await conn.execute(text("PRAGMA table_info(library_items)"))).fetchall()]
        assert "xj_owner_user_id" in cols, "init_db 没给 library_items 补 xj_owner_user_id"
        async with maker() as s:
            old = await s.get(LibraryItem, 1)
            assert old is not None and old.xj_doc_id == "101"
            assert old.xj_owner_user_id is None, "历史镜像无属主信息 → NULL（fail-closed，待入站认领）"
        await engine.dispose()

    asyncio.run(_run())
