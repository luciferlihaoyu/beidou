"""开头/结尾钩子库路由（批次六 c5）：GET /api/hooks——素材库浏览/分类/搜索。

- 全库共享的只读素材：登录即可读（get_current_user），无归属概念、无写端点
  （种子由 init_db 幂等灌入，见 hook_seed.py）；
- ``?category=``：精确过滤 opening/cliffhanger/ending；非法值 400
  （与 snapshots.py 的 trigger 校验同款——宁可明确拒绝，不返回"看似正常的空表"）；
- ``?q=``：对 title/technique/example 三字段模糊搜（contains）；空串/纯空白视为未传；
- 每条附 ``insert_text``：由 hook_seed.format_hook_insert 生成（插入格式的后端单一
  来源），前端 HooksPanel 直接插入编辑器光标处，不在前端复刻一遍格式逻辑。
"""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_db
from ..deps import get_current_user
from ..hook_seed import CATEGORY_LABELS, format_hook_insert
from ..models import HookEntry, User

router = APIRouter(prefix="/api/hooks", tags=["hooks"])


class HookOut(BaseModel):
    id: int
    category: str
    category_label: str  # 分类中文名（开场钩/断章钩/结尾留扣），前端 tab 用
    title: str
    technique: str
    example: str
    adaptation_tips: str
    insert_text: str  # 插入光标处的纯文本（format_hook_insert 生成）


@router.get("", response_model=list[HookOut])
async def list_hooks(
    category: str | None = None,
    q: str | None = None,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """列出钩子素材。category 过滤 + q 模糊搜（title/technique/example），稳定排序。"""
    if category is not None and category not in CATEGORY_LABELS:
        raise HTTPException(400, f"category 仅支持 {'/'.join(CATEGORY_LABELS)}")
    query = select(HookEntry)
    if category is not None:
        query = query.where(HookEntry.category == category)
    keyword = (q or "").strip()
    if keyword:
        query = query.where(
            or_(
                # autoescape=True：% 与 _ 按字面匹配（否则用户搜 "50%" 会把 % 当通配符）
                HookEntry.title.contains(keyword, autoescape=True),
                HookEntry.technique.contains(keyword, autoescape=True),
                HookEntry.example.contains(keyword, autoescape=True),
            )
        )
    query = query.order_by(HookEntry.category, HookEntry.id)
    rows = (await db.execute(query)).scalars().all()
    return [
        HookOut(
            id=r.id,
            category=r.category,
            category_label=CATEGORY_LABELS.get(r.category, r.category),
            title=r.title,
            technique=r.technique,
            example=r.example,
            adaptation_tips=r.adaptation_tips,
            insert_text=format_hook_insert(r.category, r.technique, r.example),
        )
        for r in rows
    ]
