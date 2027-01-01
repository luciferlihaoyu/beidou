"""发布前敏感词自检（批次六 c7）：把 censor.check 的结果变成「能定位的命中列表」。

分工（**只加一层，不重建引擎**）：
- 检测规则/分级/误报规避/合规改法全部复用既有 ``app/censor.py``（496 行那份引擎，
  textlint 与生成报告早就在用）；
- 本模块只做四件它没做的事：
  1. **位置**：把 issue.index 变成「纯文本偏移 + 长度 + 前后各约 10 字的片段」，
     供前端点击定位（pos/length 是 ``utils.strip_html`` 纯文本口径，不是 HTML 偏移）；
  2. **词库**：按书加载自定义词（enabled）与内置词的停用（enabled=False →
     ``censor.check(exclude_words=…)``）；
  3. **白名单**：命中词整词豁免（优先于词库与内置词库），不做上下文/子串豁免；
  4. **改写建议**：非红线档尽力给一句可直接替换的表达，红线档一律 null。

诚实边界（必须与前端文案一致）：
- 工具用途是**作者发书前自检**，**不是内容审查**，也不保证平台过审；
- 各平台确切屏蔽词库是内部机密且动态更新，本检测**不是任何平台的确切词库**；
- 误报靠白名单 + 人工复核，词库需长期维护；首轮只给 50–100 条种子词；
- **红线档不给替代写法**（suggestion=null）——对齐 censor.py「不提供绕过审核的写法」；
- 无位置的问题（如「重复填充」没有 index）pos=null，不编造位置。
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from . import censor
from .models import CensorWhitelist, CensorWord

#: 命中片段前后各取的字符数（「前后各约 10 字」）
SNIPPET_CONTEXT = 10

#: 非红线档的**可直接替换**表达（尽力而为：不在表里就是 null，不硬编）。
#: 只收「换了就合规、且不改变情节功能」的表达——红线词一律不收（见模块注释）。
SAFE_REPLACEMENTS: dict[str, str] = {
    # 现实品牌 → 泛化/虚构名
    "可口可乐": "某汽水",
    "百事可乐": "某汽水",
    "麦当劳": "某快餐店",
    "肯德基": "某快餐店",
    "星巴克": "某咖啡馆",
    "茅台": "某白酒",
    "老干妈": "某辣酱",
    "淘宝": "某购物网站",
    "支付宝": "某支付工具",
    "拼多多": "某购物平台",
    "美团": "某外卖平台",
    "滴滴出行": "某打车软件",
    "王者荣耀": "某款手游",
    "特斯拉": "某电动车",
    "奔驰": "某轿车",
    "宝马": "某轿车",
    "耐克": "某运动品牌",
    "阿迪达斯": "某运动品牌",
    # 脏话低俗 → 用叙述带过
    "他妈的": "他骂了句粗话",
    "妈的": "他骂了句粗话",
    "傻逼": "他骂了句粗话",
    "傻B": "他骂了句粗话",
    "煞笔": "他骂了句粗话",
    "贱人": "他骂了句粗话",
    "婊子": "他骂了句粗话",
    "王八蛋": "他骂了句粗话",
    "去死吧": "他咒了一句",
    # 正文作者话 → 移到平台「作者有话说」
    "求收藏": "（移到「作者有话说」栏）",
    "求推荐票": "（移到「作者有话说」栏）",
    "求月票": "（移到「作者有话说」栏）",
    "求订阅": "（移到「作者有话说」栏）",
    "求打赏": "（移到「作者有话说」栏）",
    "求票": "（移到「作者有话说」栏）",
    "作者有话说": "（这是平台栏目，不写进正文）",
    "请假条": "（移到「作者有话说」栏）",
    "断更": "（移到「作者有话说」栏）",
    # 引流联系方式 → 删除
    "微信号": "（删除，互动请走「作者有话说」）",
    "QQ群": "（删除，互动请走「作者有话说」）",
    "加我微信": "（删除，互动请走「作者有话说」）",
    "加我QQ": "（删除，互动请走「作者有话说」）",
    "二维码": "（删除，正文不放任何码）",
    "扫一扫": "（删除，正文不放任何码）",
}

#: 响应里带的边界声明（前端直接展示，避免各处自写一份口径）
NOTE = (
    "本检测只用于发书前自检，不是内容审查，也不保证平台过审；"
    "各平台确切屏蔽词库是内部机密且动态更新，这里不是任何平台的确切词库。"
    "位置按去标签后的正文（纯文本）计算；误报请用白名单豁免或人工复核。"
)


def _suggestion(issue: dict, match: str | None) -> str | None:
    """改写建议：红线档一律 null（不提供绕审写法），其余查替换表，查不到就 null。"""
    if issue.get("level") == "block":
        return None
    if not match:
        return None
    return SAFE_REPLACEMENTS.get(match)


def build_hits(plain: str, issues: list[dict], whitelist: set[str] | None = None) -> list[dict]:
    """censor.check 的 issues → 可定位的命中列表。

    保持 issues 的原有顺序（censor 已按「红线优先、再按位置」排好），一个不增不减，
    只做：白名单整词豁免、index→(pos,length)、切上下文片段、补建议。
    """
    wl = whitelist or set()
    hits: list[dict] = []
    for issue in issues:
        match = issue.get("match")
        if match and match in wl:
            continue  # 白名单整词豁免（优先于词库与内置词库）
        index = issue.get("index", -1)
        pos = index if isinstance(index, int) and index >= 0 else None
        word = match or None
        length = len(word) if word else 0
        snippet = ""
        if pos is not None:
            snippet = plain[max(0, pos - SNIPPET_CONTEXT) : pos + length + SNIPPET_CONTEXT]
        hits.append(
            {
                "pos": pos,
                "length": length,
                "snippet": snippet,
                "word": word,
                "category": issue.get("category", ""),
                "level": issue.get("level", "review"),
                "suggestion": _suggestion(issue, word),
                "advice": issue.get("suggestion", ""),  # 类别级合规改法（censor 既有口径）
            }
        )
    return hits


async def load_library(
    db: AsyncSession, novel_id: int
) -> tuple[dict[str, list[str]], list[str], set[str], set[str]]:
    """按书加载词库与白名单 → (extra_rules, custom_words, exclude_words, whitelist)。

    - 内置词库里的词：enabled=False → exclude_words（停用）；enabled=True 即默认行为；
    - 非内置词：enabled=True 才参与检测（category="自定义" 走 custom_words，其余按类别并入
      extra_rules）；enabled=False 等于暂时不报但保留记录。
    """
    builtin: set[str] = {w for words in censor.RULES.values() for w in words}
    rows = (
        (
            await db.execute(
                select(CensorWord).where(CensorWord.novel_id == novel_id).order_by(CensorWord.id)
            )
        )
        .scalars()
        .all()
    )
    extra_rules: dict[str, list[str]] = {}
    custom_words: list[str] = []
    exclude_words: set[str] = set()
    for row in rows:
        if row.word in builtin:
            if not row.enabled:
                exclude_words.add(row.word)
            continue
        if not row.enabled:
            continue
        if row.category == "自定义":
            custom_words.append(row.word)
        else:
            extra_rules.setdefault(row.category, []).append(row.word)
    wl_rows = (
        (await db.execute(select(CensorWhitelist.word).where(CensorWhitelist.novel_id == novel_id)))
        .scalars()
        .all()
    )
    return extra_rules, custom_words, exclude_words, set(wl_rows)


async def check_chapter(db: AsyncSession, novel_id: int, plain: str) -> dict:
    """发布前自检：对纯文本跑 censor.check（叠加本书词库/白名单）并返回命中列表。"""
    extra_rules, custom_words, exclude_words, whitelist = await load_library(db, novel_id)
    issues = censor.check(
        plain,
        custom_words=custom_words or None,
        extra_rules=extra_rules or None,
        exclude_words=exclude_words or None,
    )
    hits = build_hits(plain, issues, whitelist=whitelist)
    summary = {"block": 0, "fix": 0, "review": 0}
    for hit in hits:
        summary[hit["level"]] = summary.get(hit["level"], 0) + 1
    return {"hits": hits, "total": len(hits), "summary": summary, "note": NOTE}
