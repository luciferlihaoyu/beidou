# -*- coding: utf-8 -*-
"""t6-chapter-stages：章节内角色接力 + 断点续跑。单文件、零真实网络、零真实模型、<30 秒。

被钉死的行为契约（docs/批次二-章节分段与三路去AI味-计划.md §3）：
- 三档：off（默认，与改前逐字节一致）/ standard（写作→审校→修订）/ deep（六段全跑）。
- 每段产出**立刻**落盘 job.stage_json；中断重入跳过已完成段（断点续跑）。
- 段间只传上一段产出，不重传全量 context（open-skoob 的成本缺陷不学）。
- 结算段不调模型：产出喂给现有 _update_state_files。
- 迁移走 app/db.py 的 _ensure_column，幂等。

诚实口径：
- EXPECT_* 常量是**改动 nightly.py 之前**用探针抓的实拍（_off_expect_generated.py，
  AUTOMATIC PROBE OUTPUT），不是从实现现读——off 一致性天生绿，靠变异自证咬合。
- 断点续跑/段间传递判据：断言具体调用序列（fake 门解析「【段：X】」前缀），
  不只数调用次数。

运行：cd backend && PYTHONPATH=/data/dsh/北斗/.pydeps python -m pytest tests/test_chapter_stages.py -q
"""

import asyncio
import json
import re
from types import SimpleNamespace

import pytest
from sqlalchemy import text

import _off_expect_generated as EXPECT  # 同目录探针实拍常量（pytest 自动加 sys.path）
from app import nightly
from app.db import SessionLocal, init_db
from app.models import AiChapterJob, AiProject, User


# ---------------------------------------------------------------- 替身世界

def make_world(pipeline="off", target_words=None, plan_route=None, review_route=None):
    """与探针同形状的最小世界：p/novel/chapter/job/db 全是替身，零真库。"""
    p = SimpleNamespace(
        id=1,
        user_id=1,
        chapter_pipeline=pipeline,
        author_intent=EXPECT.FAKE_AUTHOR_INTENT,
        current_focus=EXPECT.FAKE_CURRENT_FOCUS,
        target_chapter_words=target_words,
        book_spec_json='{"genre": "仙侠"}',
        style_notes="",
        global_summary="",
        character_state="",
        plot_arcs="",
        tokens_prompt=0,
        tokens_completion=0,
        chapter_llm=None,
        summary_llm=None,
        outline_llm=plan_route,
        review_llm=review_route,
        context_recent_chapters=2,
        context_extra_chapters="[]",
        kb_query="",
    )
    novel = SimpleNamespace(id=5, title="断玉记")
    chapter = SimpleNamespace(id=77, title=EXPECT.FAKE_CHAPTER_TITLE, content="", word_count=0)
    job = SimpleNamespace(
        id=900,
        project_id=1,
        chapter_id=77,
        status="pending",
        outline=EXPECT.FAKE_OUTLINE,
        summary="",
        actual_words=0,
        attempt=0,
        started_at=None,
        last_error="",
        last_error_code="",
        stage_json="",
    )

    class StubDB:
        def __init__(self):
            self.commits = 0

        async def get(self, model, pk):
            return SimpleNamespace(id=1, role="user")

        async def commit(self):
            self.commits += 1

        async def execute(self, stmt):
            raise AssertionError("分段路径不应查库（_assemble_context 等已替）")

    return p, novel, chapter, job, StubDB()


class FakeGate:
    """假模型门：按脚本吐产出、可注入异常、记录每次收到的 prompt 与解析出的段名。

    段名识别靠段指令前缀「【段：X】」——这是对实现的硬约束：调用序列断言的具体性
    全靠它，不许退化成"数次数"。
    attempted = 发出过的全部调用（含抛异常的）；completed = 成功返回的调用。
    """

    def __init__(self, script):
        self.script = list(script)
        self.attempted: list[str] = []
        self.completed: list[str] = []
        self.prompts: list[str] = []
        self.systems: list[str] = []
        self.llms: list[object] = []

    async def __call__(self, llm, system, prompt, *, max_tokens=4000, usage_sink=None):
        self.systems.append(system)
        self.llms.append(llm)
        self.prompts.append(prompt)
        m = re.match(r"【段：(.+?)】", prompt)
        assert m is not None, f"分段 prompt 必须以【段：X】开头，实得前 30 字：{prompt[:30]!r}"
        self.attempted.append(m.group(1))
        action = self.script[len(self.attempted) - 1]
        if isinstance(action, Exception):
            raise action
        self.completed.append(m.group(1))
        return action


# 六段产出：每段带唯一标记串，供段间传递断言（第 4 段 prompt 只见第 3 段产出）
S_PLAN = "【规划产出标记·PLAN-MARK】本章目标：揭示断玉第二道刻痕的秘密。核心冲突：林昭逼问沈青梧。开场：石桌对峙。章末钩子：先看刻痕再开盒。"
S_OUTLINE = "【编排产出标记·OUTLINE-MARK】场景一：石桌前按玉对峙。场景二：沈青梧道出旧事。场景三：林昭转身下山，留一句叮嘱。"
S_WRITE = (
    "【写作产出标记·WRITE-MARK】林昭把断玉按在石桌上，指节泛白。"
    "「第二道刻痕，你早就知道。」沈青梧盯着雾气，半晌才开口：你爹当年也是这么问的。"
    "风从崖底卷上来，他忽然明白自己问了三年的问题，答案一直写在这张脸上。"
    "他转身下山，身后追来一句：玉合上之前，先看刻痕，再开盒。山道盘进林子，两个影子各自散了。"
)
S_REVIEW = "【审校产出标记·REVIEW-MARK】审校后全文：林昭把断玉按在石桌上。刻痕对月。「第二道刻痕，你早就知道。」沈青梧望着崖底：你爹当年也这么问。风卷上来，他不再问第三年。转身时身后追来一句——先看刻痕，再开盒。"
S_REVISE = "【修订产出标记·REVISE-MARK】终稿：断玉压着石桌，新刻的痕对着月光。林昭开口，声音压得极低：第二道刻痕，你早知道。沈青梧看向崖底，把三年前的旧事还给他。风停在他转身的那一刻，身后只剩一句叮嘱——先看刻痕，再开盒。"

DEEP_SCRIPT = [S_PLAN, S_OUTLINE, S_WRITE, S_REVIEW, S_REVISE]
DEEP_STAGE_NAMES = ["规划", "编排", "写作", "审校", "修订"]
STANDARD_SCRIPT = [S_WRITE, S_REVIEW, S_REVISE]
STANDARD_STAGE_NAMES = ["写作", "审校", "修订"]


class SettlementSpies:
    """结算替身：记录 _update_state_files 收到的正文、split/关系同步是否被触达。"""

    def __init__(self):
        self.state_files_texts: list[str] = []
        self.sync_texts: list[str] = []
        self.split_texts: list[str] = []
        self.summary_prompts: list[str] = []
        # A4 起有字数目标就会走字数补足轮，这条替身要能记录被调用（原先签名不对、
        # 只因 target=None 恒不触发才没暴露——本轮 A4 用例当场踩到 TypeError）。
        self.min_words_calls: list[int] = []

    def install(self, monkeypatch):
        async def fake_state_files(p, chapter, t, llm, db, include_particle=True):
            self.state_files_texts.append(t)
            return True

        async def fake_sync(p, novel, t, llm, db):
            self.sync_texts.append(t)

        async def fake_split(p, novel, job, chapter, t, db):
            self.split_texts.append(t)
            return 1

        async def fake_chat_text(llm, system, prompt, *, max_tokens=4000, usage_sink=None):
            self.summary_prompts.append(prompt)
            return "摘要桩：林昭与沈青梧决裂。"

        async def fake_sync_chapter(db, chapter_id):
            return None

        import app.chapter_stages as cs
        import app.search_fts as search_fts

        monkeypatch.setattr(cs, "_update_state_files", fake_state_files)
        monkeypatch.setattr(cs, "_sync_relations_from_chapter", fake_sync)
        monkeypatch.setattr(cs, "_maybe_split_chapter", fake_split)
        monkeypatch.setattr(cs, "_chat_text", fake_chat_text)

        async def fake_min_words(llm, system, text, target_words, max_tokens=16000, usage_sink=None):
            """字数补足替身：原样返回并记录目标字数（签名与真 _ensure_min_words 一致）。"""
            self.min_words_calls.append(target_words)
            return text

        monkeypatch.setattr(cs, "_ensure_min_words", fake_min_words)
        monkeypatch.setattr(search_fts, "sync_chapter", fake_sync_chapter)


def install_stage_context(monkeypatch, gate):
    """给 chapter_stages 装上其余替身：context / 配置 / detect。"""
    import app.chapter_stages as cs

    async def fake_assemble_context(p, novel, chapter, job, db, *a, **kw):
        return EXPECT.FAKE_CONTEXT

    async def fake_pick_config(user, db, route_field):
        return SimpleNamespace(
            id=9, name="fake", base_url="https://upstream.invalid", api_key="k",
            model="m", route=route_field,
        )

    def fake_detect(t):
        return {"score": 85, "issues": []}

    monkeypatch.setattr(cs, "_assemble_context", fake_assemble_context)
    monkeypatch.setattr(cs, "_pick_config", fake_pick_config)
    monkeypatch.setattr(cs, "detect", fake_detect)
    monkeypatch.setattr(cs, "_stage_chat", gate)


def routes_by_stage(gate):
    """把「每段用了哪个模型配置」提出来：{段名: route_field}。"""
    return {st: getattr(llm, "route", None) for st, llm in zip(gate.attempted, gate.llms)}


def run_staged(world, gate=None):
    """跑一次分段入口并返回 (result, gate)。"""
    import app.chapter_stages as chapter_stages

    p, novel, chapter, job, db = world
    gate = gate or FakeGate(DEEP_SCRIPT)
    result = asyncio.run(chapter_stages.run_staged_chapter(p, novel, job, chapter, 7, db))
    return result, gate


# ---------------------------------------------------------------- 1. 迁移（判据红）

def test_migration_columns_present_and_defaults():
    """init_db 后两表有新列，ORM 新行读回默认值 off / {}。"""

    async def main():
        await init_db()

    asyncio.run(main())

    async def cols(table):
        from app.db import engine

        async with engine.connect() as conn:
            rows = (await conn.execute(text(f"PRAGMA table_info({table})"))).fetchall()
        return [r[1] for r in rows]

    projects_cols = asyncio.run(cols("ai_projects"))
    jobs_cols = asyncio.run(cols("ai_chapter_jobs"))
    assert projects_cols.count("chapter_pipeline") == 1, f"ai_projects 缺 chapter_pipeline 列：{projects_cols}"
    assert jobs_cols.count("stage_json") == 1, f"ai_chapter_jobs 缺 stage_json 列：{jobs_cols}"

    async def insert_and_read():
        async with SessionLocal() as s:
            u = User(username="t6_mig_user", password_hash="x", role="admin")
            s.add(u)
            await s.flush()
            proj = AiProject(user_id=u.id, seed_prompt="迁移默认值验证")
            s.add(proj)
            await s.flush()
            job = AiChapterJob(project_id=proj.id)
            s.add(job)
            await s.flush()
            pid, jid = proj.id, job.id
            await s.commit()
        async with SessionLocal() as s:
            proj = await s.get(AiProject, pid)
            job = await s.get(AiChapterJob, jid)
            return proj.chapter_pipeline, job.stage_json

    pipeline, stage_json = asyncio.run(insert_and_read())
    assert pipeline == "off", f"chapter_pipeline 默认值应为 off，实得 {pipeline!r}"
    assert stage_json == "{}", f"stage_json 默认值应为 '{{}}'，实得 {stage_json!r}"


def test_migration_idempotent_run_twice():
    """连跑两次 init_db：不报错、列不重复加。"""

    async def main():
        await init_db()
        await init_db()

    asyncio.run(main())

    async def count_cols(table, column):
        from app.db import engine

        async with engine.connect() as conn:
            rows = (await conn.execute(text(f"PRAGMA table_info({table})"))).fetchall()
        return sum(1 for r in rows if r[1] == column)

    assert asyncio.run(count_cols("ai_projects", "chapter_pipeline")) == 1
    assert asyncio.run(count_cols("ai_chapter_jobs", "stage_json")) == 1


# ---------------------------------------------------------------- 2. off 逐字节一致（天生绿锚）

def _install_off_stubs(monkeypatch):
    """与探针完全同面的替身：context/配置/检测/拆分/状态文件/关系同步/FTS。"""
    captured = []

    async def fake_chat_text(config, system, prompt, *, max_tokens=4000, usage_sink=None, **kw):
        captured.append({"system": system, "prompt": prompt, "max_tokens": max_tokens})
        return EXPECT.FAKE_BODY

    async def fake_assemble_context(p, novel, chapter, job, db, *a, **kw):
        return EXPECT.FAKE_CONTEXT

    async def fake_pick_config(user, db, route_field):
        return SimpleNamespace(
            id=9, name="fake", base_url="https://upstream.invalid", api_key="k",
            model="m", route=route_field,
        )

    async def fake_split(p, novel, job, chapter, t, db):
        return 1

    async def fake_state_files(p, chapter, t, llm, db, include_particle=True):
        return True

    async def fake_sync(p, novel, t, llm, db):
        return 0

    def fake_detect(t):
        return {"score": 85, "issues": []}

    async def fake_sync_chapter(db, chapter_id):
        return None

    monkeypatch.setattr(nightly, "_chat_text", fake_chat_text)
    monkeypatch.setattr(nightly, "_assemble_context", fake_assemble_context)
    monkeypatch.setattr(nightly, "_pick_config", fake_pick_config)
    monkeypatch.setattr(nightly, "_maybe_split_chapter", fake_split)
    monkeypatch.setattr(nightly, "_update_state_files", fake_state_files)
    monkeypatch.setattr(nightly, "_sync_relations_from_chapter", fake_sync)
    monkeypatch.setattr(nightly, "detect", fake_detect)
    import app.search_fts as search_fts

    monkeypatch.setattr(search_fts, "sync_chapter", fake_sync_chapter)
    return captured


def test_off_prompt_byte_identical(monkeypatch):
    """off 时喂给模型的 system/prompt/预算与改动前探针实拍**逐字节**一致。

    判据来源：tests/_off_expect_generated.py = 改动 nightly.py 之前抓的实拍。
    本测试天生绿（它钉的是"现状不变"），咬合力靠变异靶③（off 分支污染）自证。
    """
    captured = _install_off_stubs(monkeypatch)
    p, novel, chapter, job, db = make_world(pipeline="off")
    result = asyncio.run(nightly._generate_chapter(p, novel, job, chapter, 7, db))

    assert len(captured) == 2, f"off 应恰好两笔模型调用（主生成+定稿摘要），实得 {len(captured)}"
    assert captured[0]["system"] == EXPECT.EXPECT_SYSTEM_MAIN, "off 主生成 system 与改前实拍不一致"
    assert captured[0]["prompt"] == EXPECT.EXPECT_PROMPT_MAIN, "off 主生成 prompt 与改前实拍不一致"
    assert captured[0]["max_tokens"] == EXPECT.EXPECT_MAIN_MAX_TOKENS
    assert captured[1]["system"] == EXPECT.EXPECT_SYSTEM_SUMMARY
    assert captured[1]["prompt"] == EXPECT.EXPECT_PROMPT_SUMMARY, "off 摘要 prompt 与改前实拍不一致"
    assert captured[1]["max_tokens"] == EXPECT.EXPECT_SUMMARY_MAX_TOKENS
    # 无分段标记：off prompt 里不得出现分段指令形状
    for c in captured:
        assert "【段：" not in c["prompt"] and "【段：" not in c["system"]
    # 战报同样逐字段钉死（探针实拍）
    assert result == EXPECT.EXPECT_RESULT_OFF, f"off 战报与改前实拍不一致：{result} vs {EXPECT.EXPECT_RESULT_OFF}"


def test_off_missing_attr_defaults_off(monkeypatch):
    """旧对象没有 chapter_pipeline 属性（getattr 兜底）也必须走原路。"""
    captured = _install_off_stubs(monkeypatch)
    p, novel, chapter, job, db = make_world(pipeline="off")
    del p.__dict__["chapter_pipeline"]  # 制造"旧形状"对象
    result = asyncio.run(nightly._generate_chapter(p, novel, job, chapter, 7, db))
    assert len(captured) == 2
    assert captured[0]["prompt"] == EXPECT.EXPECT_PROMPT_MAIN
    assert result == EXPECT.EXPECT_RESULT_OFF


def test_off_unknown_mode_walks_legacy_path(monkeypatch):
    """未知档位一律按 off 处理（保守降级），不得误入分段路径。"""
    captured = _install_off_stubs(monkeypatch)
    p, novel, chapter, job, db = make_world(pipeline="bogus")
    result = asyncio.run(nightly._generate_chapter(p, novel, job, chapter, 7, db))
    assert len(captured) == 2
    assert captured[0]["prompt"] == EXPECT.EXPECT_PROMPT_MAIN
    assert result == EXPECT.EXPECT_RESULT_OFF


# ---------------------------------------------------------------- 3. 断点续跑（核心证据）

def test_deep_full_run_calls_five_stages_and_settles(monkeypatch):
    """deep 完整跑：门调用序列恰为五段（具体序列断言），结算零模型调用，六键落盘。"""
    spies = SettlementSpies()
    spies.install(monkeypatch)
    gate = FakeGate(DEEP_SCRIPT)
    import app.chapter_stages as chapter_stages

    install_stage_context(monkeypatch, gate)
    p, novel, chapter, job, db = make_world(pipeline="deep")
    result = asyncio.run(chapter_stages.run_staged_chapter(p, novel, job, chapter, 7, db))

    assert gate.completed == DEEP_STAGE_NAMES, f"deep 完成段序列应为 {DEEP_STAGE_NAMES}，实得 {gate.completed}"
    assert gate.attempted == DEEP_STAGE_NAMES
    assert result["ok"] is True
    state = json.loads(job.stage_json)
    assert set(state.keys()) == {"规划", "编排", "写作", "审校", "修订", "结算"}, f"stage_json 六键：{set(state.keys())}"
    assert state["规划"]["text"] == S_PLAN and state["修订"]["text"] == S_REVISE
    assert state["规划"]["at"] and state["结算"]["at"], "每段产出须带时间戳"
    # 结算不调模型：门恰 5 笔；摘要（现有收尾）恰 1 笔
    assert len(gate.completed) == 5
    assert len(spies.summary_prompts) == 1
    # 结算产出喂给现有 _update_state_files 的正是最后一个 LLM 段（修订）产出
    assert spies.state_files_texts == [S_REVISE], "结算必须把最后一段产出喂给 _update_state_files"
    assert spies.sync_texts == [S_REVISE]
    assert job.status == "done" and result["state_updated"] is True


def test_resume_reentry_zero_calls_identical_result(monkeypatch):
    """跑完后的 job 重入：门调用 0 次，战报与第一次完全相同。"""
    spies = SettlementSpies()
    spies.install(monkeypatch)
    import app.chapter_stages as chapter_stages

    gate = FakeGate(DEEP_SCRIPT)
    install_stage_context(monkeypatch, gate)
    p, novel, chapter, job, db = make_world(pipeline="deep")
    r1 = asyncio.run(chapter_stages.run_staged_chapter(p, novel, job, chapter, 7, db))
    n_calls = len(gate.completed)

    r2 = asyncio.run(chapter_stages.run_staged_chapter(p, novel, job, chapter, 7, db))

    assert len(gate.completed) == n_calls, f"重入不得再调模型：第一次 {n_calls} 次，重入后 {len(gate.completed)} 次"
    assert r2 == r1, "重入战报必须与第一次完全一致"
    state = json.loads(job.stage_json)
    assert state["结算"]["text"] == json.dumps(r1, ensure_ascii=False)


def test_interrupt_at_stage3_resumes_from_exact_sequence(monkeypatch):
    """中断模拟：第 3 段抛异常 → 前 2 段已落盘；重入调用序列恰为第 3~5 段。"""
    spies = SettlementSpies()
    spies.install(monkeypatch)
    import app.chapter_stages as chapter_stages

    script = [S_PLAN, S_OUTLINE, RuntimeError("模拟第 3 段中断"), S_WRITE, S_REVIEW, S_REVISE]
    gate = FakeGate(script)
    install_stage_context(monkeypatch, gate)
    p, novel, chapter, job, db = make_world(pipeline="deep")

    # 第一次：第 3 段（写作）抛异常，异常向上冒
    with pytest.raises(RuntimeError, match="模拟第 3 段中断"):
        asyncio.run(chapter_stages.run_staged_chapter(p, novel, job, chapter, 7, db))

    assert gate.completed == ["规划", "编排"], f"中断前应恰跑完前 2 段，实得 {gate.completed}"
    assert gate.attempted == ["规划", "编排", "写作"], "第 3 段（写作）应尝试过并抛异常"
    state = json.loads(job.stage_json)
    assert list(state.keys()) == ["规划", "编排"], f"中断时已落盘的段：{list(state.keys())}"
    assert state["编排"]["text"] == S_OUTLINE
    assert db.commits >= 2, f"前 2 段产出必须各自 commit 落盘，实得 commits={db.commits}"

    # 重入：同一 gate（脚本按全局序号继续）+ 同一 job
    r2 = asyncio.run(chapter_stages.run_staged_chapter(p, novel, job, chapter, 7, db))
    # 断言具体续跑序列（不是"次数对"）：第 3 段尝试两次（第一次抛异常、重入成功），
    # completed 恰为五段全序列
    assert gate.attempted == ["规划", "编排", "写作", "写作", "审校", "修订"], (
        f"重入应恰从第 3 段续跑（写作尝试两次），实得 {gate.attempted}"
    )
    assert gate.completed == DEEP_STAGE_NAMES, f"重入后完成段序列应为 {DEEP_STAGE_NAMES}，实得 {gate.completed}"
    assert gate.completed.index("写作") == 2, "第 3 段（写作）必须从中断点续跑"
    assert r2["ok"] is True

    # 对照组：干净世界一次跑完 → 战报与五段产出逐字节一致
    gate_full = FakeGate(DEEP_SCRIPT)
    install_stage_context(monkeypatch, gate_full)
    p2, novel2, chapter2, job2, db2 = make_world(pipeline="deep")
    r_full = asyncio.run(chapter_stages.run_staged_chapter(p2, novel2, job2, chapter2, 7, db2))
    assert r2 == r_full, "中断续跑的战报必须与一次性完整跑完全一致"
    s_resume = json.loads(job.stage_json)
    s_full = json.loads(job2.stage_json)
    for key in DEEP_STAGE_NAMES + ["结算"]:
        assert s_resume[key]["text"] == s_full[key]["text"], f"段 {key} 产出与完整跑不一致"


def test_resume_reads_prev_output_from_disk_not_model(monkeypatch):
    """重入时第 3 段的输入必须取自落盘的上一段产出（OUTLINE-MARK），而非重新调模型。"""
    spies = SettlementSpies()
    spies.install(monkeypatch)
    import app.chapter_stages as chapter_stages

    script = [S_PLAN, S_OUTLINE, RuntimeError("boom"), S_WRITE, S_REVIEW, S_REVISE]
    gate = FakeGate(script)
    install_stage_context(monkeypatch, gate)
    p, novel, chapter, job, db = make_world(pipeline="deep")
    with pytest.raises(RuntimeError):
        asyncio.run(chapter_stages.run_staged_chapter(p, novel, job, chapter, 7, db))
    gate.prompts.clear()
    asyncio.run(chapter_stages.run_staged_chapter(p, novel, job, chapter, 7, db))
    resume_write_prompt = gate.prompts[0]
    assert "【段：写作】" in resume_write_prompt
    assert "OUTLINE-MARK" in resume_write_prompt, "续跑第 3 段必须以落盘的编排产出为输入"
    assert "PLAN-MARK" not in resume_write_prompt, "不得重传更早历史"


# ---------------------------------------------------------------- 4. 段间只传上一段产出

def test_stage4_prompt_carries_only_previous_stage(monkeypatch):
    """deep 第 4 段（审校）prompt：只含第 3 段产出，不含第 1/2 段产出、不含全量 context。"""
    spies = SettlementSpies()
    spies.install(monkeypatch)
    gate = FakeGate(DEEP_SCRIPT)
    import app.chapter_stages as chapter_stages

    install_stage_context(monkeypatch, gate)
    p, novel, chapter, job, db = make_world(pipeline="deep")
    asyncio.run(chapter_stages.run_staged_chapter(p, novel, job, chapter, 7, db))

    p4 = gate.prompts[3]
    assert "【段：审校】" in p4
    assert "WRITE-MARK" in p4, "第 4 段应以第 3 段（写作）产出为输入"
    assert "PLAN-MARK" not in p4, "第 4 段不得携带第 1 段产出（全量历史重传缺陷）"
    assert "OUTLINE-MARK" not in p4, "第 4 段不得携带第 2 段产出"
    assert "【测试上下文·固定桩】" not in p4, "第 4 段不得重传全量 context"
    assert "【上一环节产出】" in p4
    # 同理抽查第 5 段：只见第 4 段
    p5 = gate.prompts[4]
    assert "REVIEW-MARK" in p5 and "WRITE-MARK" not in p5 and "OUTLINE-MARK" not in p5


def test_standard_mode_three_stages_first_gets_full_context(monkeypatch):
    """standard：恰三段（写作→审校→修订）；写作是第 1 段，拿全量 context 原样。"""
    spies = SettlementSpies()
    spies.install(monkeypatch)
    gate = FakeGate(STANDARD_SCRIPT)
    import app.chapter_stages as chapter_stages

    install_stage_context(monkeypatch, gate)
    p, novel, chapter, job, db = make_world(pipeline="standard")
    result = asyncio.run(chapter_stages.run_staged_chapter(p, novel, job, chapter, 7, db))

    assert gate.completed == STANDARD_STAGE_NAMES, f"standard 完成段序列应为 {STANDARD_STAGE_NAMES}，实得 {gate.completed}"
    assert gate.prompts[0].endswith(EXPECT.FAKE_CONTEXT), "standard 第 1 段（写作）必须拿到全量 context 原样"
    assert result["ok"] is True
    state = json.loads(job.stage_json)
    assert set(state.keys()) == {"写作", "审校", "修订", "结算"}
    assert spies.state_files_texts == [S_REVISE]


def test_unknown_pipeline_value_is_rejected_by_executor(monkeypatch):
    """执行器对未知档位拒绝执行（分流层已兜底，这里钉第二道防线）。"""
    import app.chapter_stages as chapter_stages

    p, novel, chapter, job, db = make_world(pipeline="bogus")
    with pytest.raises(ValueError):
        asyncio.run(chapter_stages.run_staged_chapter(p, novel, job, chapter, 7, db))


# ---------------------------------------------------------------- 8. 中断的成本账（评审 A-1 major）


class UsageGate(FakeGate):
    """假模型门 + 真往 usage_sink 里填数——因为 usage_sink 是**实现与本模块的唯一记账通道**，
    不填它就没有成本证据（评审书 D1：期望值必须硬编码在测试侧）。"""

    def __init__(self, plan):
        super().__init__([item[0] if isinstance(item, tuple) else item for item in plan])
        self.plan = list(plan)
        self.spent = []

    async def __call__(self, llm, system, prompt, *, max_tokens=4000, usage_sink=None):
        item = self.plan[len(self.attempted)]  # 本次将执行的那一项
        stage = re.match(r"【段：(.+?)】", prompt).group(1)
        if isinstance(item, tuple) and not isinstance(item[0], Exception):
            text, pr, co = item
            if usage_sink is not None:
                usage_sink["prompt"] = pr
                usage_sink["completion"] = co
            self.spent.append((stage, pr, co))
            self.attempted.append(stage)
            self.completed.append(stage)
            self.prompts.append(prompt)
            return text
        # 🔴 天演复审指出：原替身"异常时根本不填 sink"**比真实现仁慈**。
        # 真 `_chat_text` 是 usage 帧先回填、随后空内容才抛（ai_factory.py:231-233）。
        # 不把这个形状搬进来，"先挂账后调用"的修复就永远测不到（14 passed 零覆盖）。
        self.attempted.append(stage)
        self.prompts.append(prompt)
        if isinstance(item, tuple):  # (exc, pr, co)：炸之前已知花掉了多少
            exc, pr, co = item
            if usage_sink is not None:
                usage_sink["prompt"] = pr
                usage_sink["completion"] = co
            raise exc
        raise item  # 炸在这一段


def test_interrupted_run_still_books_the_tokens_already_spent(monkeypatch):
    """🔴 评审 A-1 major：段产出落盘了，**同一段的成本账却随栈销毁**。

    机理：`sinks` 是 run_staged_chapter 的局部 list，异常一抛就没了，而记账只在
    结算区做——于是"中断后重入"的章，中断前那几段真花掉的钱**永久少记**
    （天演实测 1500 只记 1200，漏 300）。
    这条判据钉的是：**已花的钱必须先入账，再往上抛**。
    """
    import app.chapter_stages as cs

    world = make_world("deep")
    gate = UsageGate(
        [
            (S_PLAN, 100, 10),
            (S_OUTLINE, 200, 20),
            RuntimeError("第 3 段上游炸了"),
        ]
    )
    recorded: list[tuple[int, int]] = []
    monkeypatch.setattr(cs, "_record_usage", lambda p, pr, co: recorded.append((pr, co)))
    install_stage_context(monkeypatch, gate)

    with pytest.raises(RuntimeError, match="第 3 段上游炸了"):
        run_staged(world, gate=gate)

    # 🔴 契约变更 2026-11-14（天演 FIX 轮复审 ①②）：记账从"结算时一次合计"改为
    # **每段增量入账并与该段的 commit 配对**，所以这里是一笔一笔，不是一笔 300/30。
    # 判据也跟着升级：既验总额，也验**逐笔配对**（少一笔就红，混成一笔也红）。
    assert sum(x[0] for x in recorded) == 300, f"中断前两段的 prompt 成本没记全：{recorded}"
    assert sum(x[1] for x in recorded) == 30, f"completion 没记全：{recorded}"
    assert len(recorded) == 2, f"应按段增量记账（两段两笔），实得 {recorded}"


def test_resume_after_interrupt_does_not_double_book(monkeypatch):
    """重入时已落盘的段跳过（不发调用、不记账），只记续跑的那几段——
    两次相加正好等于全程成本，**不许重复记账**。"""
    import app.chapter_stages as cs

    world = make_world("deep")
    spied = SettlementSpies()
    spied.install(monkeypatch)
    recorded: list[tuple[int, int]] = []
    monkeypatch.setattr(cs, "_record_usage", lambda p, pr, co: recorded.append((pr, co)))

    gate1 = UsageGate([(S_PLAN, 100, 10), (S_OUTLINE, 200, 20), RuntimeError("炸")])
    install_stage_context(monkeypatch, gate1)
    p, novel, chapter, job, db = world
    with pytest.raises(RuntimeError):
        asyncio.run(cs.run_staged_chapter(p, novel, job, chapter, 7, db))
    first = list(recorded)

    gate2 = UsageGate([(S_WRITE, 300, 30), (S_REVIEW, 400, 40), (S_REVISE, 500, 50)])
    install_stage_context(monkeypatch, gate2)
    result, _ = run_staged(world, gate=gate2)
    second = recorded[len(first) :]

    assert sum(x[0] for x in first) == 300, f"第一次应只记已花的 300/30，实得 {first}"
    assert sum(v[0] for v in second) > 0, "续跑段也没记账 → 重入完全免费，假免费"
    # 🔴 天演补审 S4b 实锤：这条测试**名字叫"不许重复记账"，却从没断言过金额守恒**——
    # 它只验"第一次的 spy 计数 + 续跑段号 + 第二次和 > 0"，三样都管不住"多记"。
    # 她真库造了个合法错实现：重入时按估算给**已落盘段伪造历史 sink**（注释会写
    # "补齐前段账目更完整"）→ 总账虚增 +60%，而 18 条测试全绿。
    # feb880f 的增量水位修好了"少记"，同时给"多记"开了新窗口。
    # 元教训 2 第四次复发：判据钉住了"当前实现的形状"（不重发调用=不记账），
    # 没钉住"意图"（**总账必须等于实际花费**）。期望值取自本测试自设的每段用量，不从实现读。
    total_p = sum(x[0] for x in first) + sum(x[0] for x in second)
    total_c = sum(x[1] for x in first) + sum(x[1] for x in second)
    assert (total_p, total_c) == (1500, 150), (
        f"成本账必须等于实际花费：中断轮 {first} + 续跑轮 {second} = {total_p}/{total_c}，"
        f"应为 1500/150。多了=重复记账或伪造补齐，少了=漏账"
    )
    assert gate2.attempted == ["写作", "审校", "修订"], f"重入必须从第 3 段续，实得 {gate2.attempted}"
    assert result is not None


# ------------------------------------------------ 天演 FIX 轮复审 ①② 补漏判据


def test_corrupt_stage_json_restarts_from_scratch_without_crashing(monkeypatch):
    """🔴 天演复审实锤：碧霄写 A-3 留痕时把 `if state.get(SETTLE_STAGE):` **整行吞掉**，
    于是损坏的 stage_json 不再"从头重跑"，而是当场 KeyError 崩。
    真库形状：stage_json = '[]'（能解析成 list，不是 dict）。"""
    import app.chapter_stages as cs

    world = make_world("deep")
    p, novel, chapter, job, db = world
    job.stage_json = "[]"  # 合法 JSON，但读不出任何段
    gate = FakeGate(DEEP_SCRIPT)
    spies = SettlementSpies()
    spies.install(monkeypatch)
    install_stage_context(monkeypatch, gate)

    result = asyncio.run(cs.run_staged_chapter(p, novel, job, chapter, 7, db))

    assert gate.completed == DEEP_STAGE_NAMES, f"损坏存档应从头重跑五段，实得 {gate.completed}"
    assert "stage_json" in (job.last_error or ""), "损坏重入没留痕：用户看不见原因就多烧五倍钱"
    assert result and result["ok"], "损坏存档不该把整章生成搞成失败"


def test_completed_job_reentry_still_returns_zero_call_report(monkeypatch):
    """同一刀的另一面：早退分支被我吞掉后，"全部完成过的 job 重入零调用"这条
    只剩段跳过循环在撑。这里直接钉早退本身（stage_json 里有 SETTLE 即立刻返回）。"""
    import app.chapter_stages as cs

    world = make_world("deep")
    p, novel, chapter, job, db = world
    done = {name: {"text": t, "at": "x"} for name, t in zip(DEEP_STAGE_NAMES, DEEP_SCRIPT)}
    settle_key = cs.SETTLE_STAGE
    done[settle_key] = {"text": json.dumps({"title": "第七章", "ok": True, "archived": True}), "at": "x"}
    job.stage_json = json.dumps(done, ensure_ascii=False)
    gate = FakeGate(DEEP_SCRIPT)
    install_stage_context(monkeypatch, gate)

    result, _ = run_staged(world, gate=gate)
    assert gate.attempted == [], f"完成过的 job 重入一个调用都不该发，实得 {gate.attempted}"
    assert result.get("archived") is True, f"应返回存档战报，实得 {result}"


def test_tokens_spent_before_a_mid_stage_crash_are_booked(monkeypatch):
    """🔴 天演复审新发现 1（major）：真 `_chat_text` 会**先回填 usage 再抛异常**，
    而旧代码在调用成功后才 `sinks.append(sink)` → 断流那一段真花的钱永远不进账。
    这里替身按真实形状「炸之前已花 100/10」，期望总账 **200/20**（不是 100/10）。"""
    import app.chapter_stages as cs

    world = make_world("deep")
    recorded: list[tuple[int, int]] = []
    monkeypatch.setattr(cs, "_record_usage", lambda p, pr, co: recorded.append((pr, co)))
    gate = UsageGate([(S_PLAN, 100, 10), (RuntimeError("编排段断流"), 100, 10)])
    install_stage_context(monkeypatch, gate)
    p, novel, chapter, job, db = world

    # 🔴 碧霄自查（变异 R2 打空后补的牙）：上一版这里用 make_world 的 StubDB，
    # 于是「记账之后不 commit」的合法错实现 **18 passed 零覆盖**——
    # 天演批评的 spy 家族在我自己新写的测试里复发了一次。
    # 现在换成事件流 DB：既验金额，也验**最后一笔记账后面必须跟着一次 commit**。
    events: list[str] = []
    recorded.clear()

    class PairedDB:
        async def get(self, model, pk):
            return SimpleNamespace(id=1, username="u")

        async def commit(self):
            events.append("commit")

    monkeypatch.setattr(cs, "_record_usage", lambda pp, pr, co: (events.append("book"), recorded.append((pr, co))))

    with pytest.raises(RuntimeError, match="断流"):
        asyncio.run(cs.run_staged_chapter(p, novel, job, chapter, 7, PairedDB()))

    assert sum(x[0] for x in recorded) == 200, f"断流段的钱没入账：{recorded}"
    assert sum(x[1] for x in recorded) == 20, f"completion 同样漏记：{recorded}"
    assert events[-1] == "commit", f"最后一笔记账没被 commit 落地（进程一死账就没了）：{events}"


def test_every_booking_is_paired_with_a_commit(monkeypatch):
    """🔴 天演复审新发现 2（major）：`_record_usage` **自己不 commit**，
    旧修法靠 nightly 失败路径上恰好有一次 commit 才碰巧落盘。
    这里把 commit 顺序记进事件流，钉住**每次记账后面必须跟着一次 commit**，
    并且段循环之外（结算收尾区）抛异常时，前面的钱已经全部落盘。"""
    import app.chapter_stages as cs

    world = make_world("deep")
    p, novel, chapter, job, db = world
    events: list[str] = []
    recorded: list[tuple[int, int]] = []

    class PairedDB:
        async def get(self, model, pk):
            return SimpleNamespace(id=1, username="u")

        async def commit(self):
            events.append("commit")

    async def boom_state_files(*a, **k):
        events.append("settle-boom")
        raise RuntimeError("收尾管线炸了（段已全部成功）")

    monkeypatch.setattr(cs, "_record_usage", lambda pp, pr, co: (events.append("book"), recorded.append((pr, co))))
    monkeypatch.setattr(cs, "_update_state_files", boom_state_files)
    gate = UsageGate([(x, 100, 10) for x in DEEP_SCRIPT])
    install_stage_context(monkeypatch, gate)

    with pytest.raises(RuntimeError, match="收尾管线炸了"):
        asyncio.run(cs.run_staged_chapter(p, novel, job, chapter, 7, PairedDB()))  # 签名是 (p,novel,job,chapter,num,db)

    assert sum(x[0] for x in recorded) == 500, f"收尾区抛异常导致五段的钱没记全：{recorded}"
    # 每次 book 之后必须紧跟一次 commit（允许中间还有别的 commit，不许 book 完就抛）
    for i, e in enumerate(events):
        if e == "book":
            assert "commit" in events[i + 1 :], f"第 {i} 处记账后面没有 commit 落地：{events}"


# ── A4：细纲逐拍（deep + 有字数目标时才生效）─────────────────────────────
S_BEATS = (
    '```json\n[{"序号":1,"场景":"石桌对峙","地点":"山崖石桌","人物":"林昭、沈青梧",'
    '"冲突":"逼问刻痕","情绪":"压抑","钩子":"她说出你爹当年也这么问","字数":500},'
    '{"序号":2,"场景":"下山","地点":"山道","人物":"林昭","冲突":"决定不再追问","情绪":"冷",'
    '"钩子":"身后追来一句叮嘱","字数":500},'
    '{"序号":3,"场景":"林间","地点":"林子","人物":"林昭","冲突":"回望","情绪":"空",'
    '"钩子":"雾里人影分开","字数":1000}]\n```'
)
DEEP_BEATS_SCRIPT = [S_PLAN, S_OUTLINE, S_BEATS, S_WRITE, S_WRITE, S_WRITE, S_REVIEW, S_REVISE]


def test_deep_with_words_target_writes_one_call_per_beat(monkeypatch):
    """有字数目标时「写作」必须按拍逐次调用：每拍自己的拍号、配额与本拍拍面。"""
    world = make_world("deep", target_words=2000)
    SettlementSpies().install(monkeypatch)
    gate = FakeGate(DEEP_BEATS_SCRIPT)
    install_stage_context(monkeypatch, gate)
    result, _ = run_staged(world, gate)

    assert gate.completed == ["规划", "编排", "细纲", "写作", "写作", "写作", "审校", "修订"]
    write_prompts = [pr for st, pr in zip(gate.attempted, gate.prompts) if st == "写作"]
    assert len(write_prompts) == 3, "细纲给了 3 拍就必须 3 次调用，不能又合并成一整章"
    assert "第 1/3 拍" in write_prompts[0] and "山崖石桌" in write_prompts[0]
    assert "不少于 400 字" in write_prompts[0], "500 字配额的硬下限是 400"
    assert "第 3/3 拍" in write_prompts[2] and "不少于 800 字" in write_prompts[2], "2000-500-500=1000 字配额"
    assert "【上一拍结尾】" not in write_prompts[0], "第一拍没有上一拍，不能凭空造衔接"
    assert "写作产出标记" in write_prompts[1], "第二拍必须带上第一拍的尾巴做衔接"
    assert result.get("ok") is True
    # 三拍要先拼成整章再交给审校（假门的审校/修订各自吐固定文本，所以要看审校的输入）
    review_prompt = [pr for st, pr in zip(gate.attempted, gate.prompts) if st == "审校"][0]
    assert review_prompt.count("写作产出标记") == 3, "三拍都要拼进整章，不能丢拍"


def test_resume_after_one_beat_continues_from_the_next_beat(monkeypatch):
    """中断在第 1 拍之后重入：不能再重写第 1 拍，且必须仍走逐拍（不能退回整章一次写）。

    这条是回归位：细纲段已落盘时会整段跳过，若不在重入时补解析细纲，拍计划就丢了，
    于是「写作」会退化成一次整章调用——用户看到的就是"续跑后风格突变"。
    """
    world = make_world("deep", target_words=2000)
    SettlementSpies().install(monkeypatch)
    _, _, _, job, _ = world
    job.stage_json = json.dumps(
        {
            "规划": {"text": S_PLAN, "at": "2026-11-28T00:00:00+00:00"},
            "编排": {"text": S_OUTLINE, "at": "2026-11-28T00:00:01+00:00"},
            "细纲": {"text": S_BEATS, "at": "2026-11-28T00:00:02+00:00"},
            "写作#1": {"text": S_WRITE, "at": "2026-11-28T00:00:03+00:00"},
        },
        ensure_ascii=False,
    )
    gate = FakeGate([S_WRITE, S_WRITE, S_REVIEW, S_REVISE])
    install_stage_context(monkeypatch, gate)
    result, _ = run_staged(world, gate)

    assert gate.completed == ["写作", "写作", "审校", "修订"], "第 1 拍已落盘，只该补第 2、3 拍"
    resumed = [pr for st, pr in zip(gate.attempted, gate.prompts) if st == "写作"]
    assert "第 2/3 拍" in resumed[0], f"续跑必须接着第 2 拍写，实得：{resumed[0][:40]!r}"
    assert result.get("ok") is True


def test_broken_beats_json_falls_back_to_single_chapter_call(monkeypatch):
    """细纲格式坏了不能把整章判死：回退成一次整章生成，而不是报错。"""
    world = make_world("deep", target_words=2000)
    SettlementSpies().install(monkeypatch)
    gate = FakeGate([S_PLAN, S_OUTLINE, "这不是 JSON", S_WRITE, S_REVIEW, S_REVISE])
    install_stage_context(monkeypatch, gate)
    result, _ = run_staged(world, gate)

    assert gate.completed == ["规划", "编排", "细纲", "写作", "审校", "修订"], "细纲坏了 → 写作只该调一次"
    assert result.get("ok") is True


def test_off_and_standard_modes_stay_single_call_even_with_words_target(monkeypatch):
    """有字数目标也不该改变标准档的形状：拆拍只属于深度档，别让老档位悄悄变贵。"""
    world = make_world("standard", target_words=2000)
    SettlementSpies().install(monkeypatch)
    gate = FakeGate(STANDARD_SCRIPT)
    install_stage_context(monkeypatch, gate)
    result, _ = run_staged(world, gate)
    assert gate.completed == ["写作", "审校", "修订"]
    assert result.get("ok") is True


def test_outline_stage_prompt_carries_chapter_target(monkeypatch):
    """细纲段的提示词里必须有本章目标字数——没有它，模型会自己定每拍 1000 字。"""
    world = make_world("deep", target_words=2000)
    SettlementSpies().install(monkeypatch)
    gate = FakeGate(DEEP_BEATS_SCRIPT)
    install_stage_context(monkeypatch, gate)
    run_staged(world, gate)
    outline_prompt = [pr for st, pr in zip(gate.attempted, gate.prompts) if st == "细纲"][0]
    assert "本章目标" in outline_prompt and "2000 字" in outline_prompt


def test_oversized_outline_quotas_are_scaled_before_writing(monkeypatch):
    """细纲超发时必须先把配额压回章目标，再逐拍写（真机踩过：6×1000 写出了 8589 字）。"""
    fat_beats = (
        '```json\n[' + ",".join(
            '{"序号":%d,"场景":"第%d拍","地点":"某处","人物":"甲","冲突":"小","情绪":"平","钩子":"接","字数":1000}'
            % (i, i) for i in range(1, 7)
        ) + "]\n```"
    )
    world = make_world("deep", target_words=2000)
    SettlementSpies().install(monkeypatch)
    gate = FakeGate([S_PLAN, S_OUTLINE, fat_beats] + [S_WRITE] * 6 + [S_REVIEW, S_REVISE])
    install_stage_context(monkeypatch, gate)
    result, _ = run_staged(world, gate)

    write_prompts = [pr for st, pr in zip(gate.attempted, gate.prompts) if st == "写作"]
    assert len(write_prompts) == 6
    # 缩放后每拍 333 字左右（首拍吃掉取整残差），硬下限 80% ≈ 267 字
    lows = [int(m) for pr in write_prompts for m in re.findall(r"不少于 (\d+) 字", pr)]
    assert len(lows) == 6, lows
    assert all(260 <= n <= 280 for n in lows), f"每拍下限该在 267 上下，实得 {lows}"
    assert all(n <= 400 for n in lows), "不该再按细纲的 1000 字给配额"
    assert result.get("ok") is True


def test_review_and_revise_stages_are_told_the_chapter_target(monkeypatch):
    """收尾两段必须知道章目标：逐拍会写到目标的 1.4~1.6 倍（真机实测 3231 字对 2000 字），
    不给目标它们只做润色、压不下来（2789 字就是这么留下的）。"""
    world = make_world("deep", target_words=2000)
    SettlementSpies().install(monkeypatch)
    gate = FakeGate(DEEP_BEATS_SCRIPT)
    install_stage_context(monkeypatch, gate)
    run_staged(world, gate)

    for stage in ("审校", "修订"):
        prompt = [pr for st, pr in zip(gate.attempted, gate.prompts) if st == stage][0]
        assert "【本章目标】2000 字" in prompt, f"{stage} 段没拿到章目标"
        assert "1800～2200 字" in prompt, f"{stage} 段没拿到压缩区间"


def test_stages_route_to_their_own_model_tiers(monkeypatch):
    """A6 分档：计划三段走 outline_llm，写作走 chapter_llm，收尾两段走 review_llm。

    动机是真机 872 秒/章——三段"列计划"不必吃写作模型（思考型）的钱和时间。
    """
    world = make_world("deep", target_words=2000, plan_route="2@fast-plan", review_route="2@review")
    SettlementSpies().install(monkeypatch)
    gate = FakeGate(DEEP_BEATS_SCRIPT)
    install_stage_context(monkeypatch, gate)
    run_staged(world, gate)

    routes = routes_by_stage(gate)
    assert routes["规划"] == "2@fast-plan"
    assert routes["编排"] == "2@fast-plan"
    assert routes["细纲"] == "2@fast-plan"
    for beat_stage in [k for k in routes if k.startswith("写作#")]:
        assert routes[beat_stage] is None, f"{beat_stage} 该走写作模型（chapter_llm）"
    assert routes["审校"] == "2@review"
    assert routes["修订"] == "2@review"


def test_without_tier_fields_every_stage_uses_the_chapter_model(monkeypatch):
    """没设分档字段 → 全部退回写作模型，行为与分档前完全一致（老项目零影响）。"""
    world = make_world("deep", target_words=2000)
    SettlementSpies().install(monkeypatch)
    gate = FakeGate(DEEP_BEATS_SCRIPT)
    install_stage_context(monkeypatch, gate)
    run_staged(world, gate)

    assert all(route is None for route in routes_by_stage(gate).values())
