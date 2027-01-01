"""开头/结尾钩子库（批次六 c5）：种子加载、幂等灌库与插入文本格式化。

三件事，全为单一来源：

1. ``load_hooks_seed()``：读 ``app/data/hooks_seed.json``（随 app 包走，打镜像必带上），
   做结构校验后返回字典列表。坏种子宁可启动失败也不静默入库。
2. ``seed_hooks(session)``：幂等灌库。空表才全量灌、非空表一律不动——重复启动
   不重复灌，已有数据（含将来可能出现的作者数据）零覆盖。语义与 FTS 首次全量
   导入同款（db._migrate：fts_count == 0 才灌）。在 db.init_db 里于默认管理员
   创建之后调用。
3. ``format_hook_insert(category, technique, example)``：生成插到编辑器光标处的纯文本。
   插入格式只有这一个出处（前端 ``HooksPanel`` 直接用 API 返回的 ``insert_text`` 字段，
   不自行拼接），格式改动只需改这里 + 对应单测。

插入文本格式（两行，纯文本，Tiptap 的 insertAtCursor 按换行分段、每段可编辑）::

    【钩子·开场钩】第一句就把主角丢进生死关头，背景信息全部后置
    刀锋贴着脖颈掠过时，陈默终于确认了一件事：……
"""

import json
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .models import HookEntry

#: 分类 → 中文名（前端 tab 文案与插入提示行共用此映射）
CATEGORY_LABELS: dict[str, str] = {
    "opening": "开场钩",
    "cliffhanger": "断章钩",
    "ending": "结尾留扣",
}

#: 种子条目必备字段
_REQUIRED_FIELDS = ("category", "title", "technique", "example", "adaptation_tips")

_SEED_PATH = Path(__file__).resolve().parent / "data" / "hooks_seed.json"


def load_hooks_seed() -> list[dict]:
    """读取并校验种子数据。结构不对直接抛异常——坏种子宁可炸在启动期，不静默。"""
    data = json.loads(_SEED_PATH.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError(f"钩子种子应为数组，实际 {type(data).__name__}")
    for item in data:
        missing = [k for k in _REQUIRED_FIELDS if k not in item]
        if missing:
            raise ValueError(f"钩子种子条目缺字段 {missing}：{item.get('title', '?')}")
        if item["category"] not in CATEGORY_LABELS:
            raise ValueError(
                f"钩子种子条目 {item['title']!r} 的 category={item['category']!r} "
                f"不在 {sorted(CATEGORY_LABELS)} 中"
            )
        for k in _REQUIRED_FIELDS:
            if not str(item[k]).strip():
                raise ValueError(f"钩子种子条目 {item['title']!r} 的 {k} 为空")
    return data


def format_hook_insert(category: str, technique: str, example: str) -> str:
    """插入正文格式化（纯函数，有单测）：提示行 + 示例，两行纯文本。

    - 提示行 ``【钩子·<分类中文名>】<technique>``：让作者在正文里一眼认出这是
      插进来的素材，改稿时好整段删；
    - example 原样保留（自带换行也不动）——前端 insertAtCursor 按换行切段，
      每段都是可编辑纯文本。
    """
    label = CATEGORY_LABELS.get(category, category)
    return f"【钩子·{label}】{technique}\n{example}"


async def seed_hooks(session: AsyncSession, extra: list[dict] | None = None) -> int:
    """幂等灌库：空表才全量灌，非空表一律不动，返回本次新增条数。

    - 判空走 ``scalar_one_or_none()``——init_db 的桩测试（如 test_fix7_draft 的
      FakeSession）只备这一个结果方法，本函数不给既有桩添新查询形状；
    - 语义与 FTS 首次全量导入同款（db._migrate：fts_count == 0 才灌）：表里已有
      任何条目（上轮灌的、或将来开放管理后的作者数据）都视为"已初始化"，
      重复启动不重复灌、已有数据零覆盖；
    - ``extra`` 供测试注入坏数据验证 fail-fast（category 非法 → ValueError；
      校验在插前逐条做，坏条目绝不静默入库）。
    """
    from sqlalchemy import func

    total = (
        await session.execute(select(func.count()).select_from(HookEntry))
    ).scalar_one_or_none()
    if total:
        return 0
    items = list(extra) if extra else load_hooks_seed()
    # 两遍走：先把全部条目校验完再 add——单遍"边校验边 add"在混合批次里
    # （前几条合法、后面一条坏）会留下已 pending 的对象，调用方若接着 commit
    # 就把半截数据带进库（fail-fast 变成"半截入库"）。
    for item in items:
        if item["category"] not in CATEGORY_LABELS:
            raise ValueError(f"category={item['category']!r} 不在 {sorted(CATEGORY_LABELS)} 中")
        if not str(item.get("title", "")).strip():
            raise ValueError("钩子种子条目 title 为空")
    for item in items:
        session.add(
            HookEntry(
                category=item["category"],
                title=item["title"],
                technique=item["technique"],
                example=item["example"],
                adaptation_tips=item["adaptation_tips"],
            )
        )
    if items:
        await session.commit()
    return len(items)
