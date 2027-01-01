"""发布前敏感词自检的种子词库（批次六 c7）：读取校验 + 幂等灌库。

三件事，全为单一来源：

1. ``load_censor_seed()``：读 ``app/data/censor_seed.json``（随 app 包走，打镜像必带上），
   做结构校验后返回 [{word, category}]。坏种子宁可炸在导入期也不静默入库。
2. ``seed_censor_words(db, novel_id)``：把种子灌进**这本书**的 ``censor_words``。
   只补缺、不覆盖：已存在的词（含用户停用的）零改动——重复调用幂等，绝不把用户
   逐词做的启停决定冲掉。
3. 种子口径：**只收明确的平台风险类词**（硬红线/平台秩序两类里最容易踩的词），
   全部取自既有内置词库 ``censor.RULES`` 且类别一致——种子的用途是给作者一份
   「可逐词启停」的清单（内置词库本身永远在跑，不依赖种子是否灌过）。

诚实边界：各平台的确切屏蔽词库是内部机密且动态更新，这份种子**不是任何平台的
词表**；工具用途是作者**发书前自检**，不是内容审查。
"""

from __future__ import annotations

import json
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from . import censor
from .models import CensorWord

_SEED_PATH = Path(__file__).resolve().parent / "data" / "censor_seed.json"

#: 种子条目必备字段
_REQUIRED_FIELDS = ("word", "category")


def load_censor_seed() -> list[dict]:
    """读取并校验种子数据。结构/词表对不上直接抛异常——坏种子不静默。"""
    data = json.loads(_SEED_PATH.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError(f"敏感词种子应为数组，实际 {type(data).__name__}")
    owner: dict[str, str] = {}
    for cat, words in censor.RULES.items():
        for w in words:
            owner[w] = cat
    seen: set[str] = set()
    for item in data:
        missing = [k for k in _REQUIRED_FIELDS if k not in item]
        if missing:
            raise ValueError(f"敏感词种子条目缺字段 {missing}：{item}")
        word, cat = item["word"], item["category"]
        if not isinstance(word, str) or not word.strip() or word.strip() != word:
            raise ValueError(f"敏感词种子条目 word 非法：{item!r}")
        if word in seen:
            raise ValueError(f"敏感词种子词重复：{word!r}")
        seen.add(word)
        # 种子必须是内置词库里的真词，且类别一致——否则「启停」控制不到任何东西
        if word not in owner:
            raise ValueError(f"敏感词种子词不在内置词库：{word!r}")
        if owner[word] != cat:
            raise ValueError(f"敏感词种子类别与内置词库不一致：{word!r}（{cat} vs {owner[word]}）")
    return data


async def seed_censor_words(db: AsyncSession, novel_id: int) -> int:
    """把种子词补进这本书的词库，返回新增条数。幂等：只补缺、不覆盖已有行。"""
    existing = set(
        (
            await db.execute(select(CensorWord.word).where(CensorWord.novel_id == novel_id))
        )
        .scalars()
        .all()
    )
    added = 0
    for item in load_censor_seed():
        if item["word"] in existing:
            continue
        db.add(
            CensorWord(
                novel_id=novel_id,
                word=item["word"],
                category=item["category"],
                enabled=True,
            )
        )
        added += 1
    if added:
        # 并发双击「载入种子词库」：两个请求看到同一份 existing 都去 add → 撞
        # uq_censor_words_novel_word。这里按"撞了就重算"收口（与 add_word 捕
        # IntegrityError 回 409 同族），不让一次并发变成 500。
        from sqlalchemy.exc import IntegrityError

        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            total = (
                await db.execute(select(func.count()).select_from(CensorWord).where(
                    CensorWord.novel_id == novel_id
                ))
            ).scalar_one()
            return max(total - len(existing), 0)
    return added
