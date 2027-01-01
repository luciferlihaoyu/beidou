# PLAN-批次六-碧霄-v1（2027-01-01 L 已点单）

范围：7 任务全做。时间戳先免费 RFC-3161（接口可切换，留 tsa.cn 升级口）。
约定：任务编号 c1–c7；后端测试 `backend/tests/test_c{n}_*.py`；门禁脚本末尾追加批次六段。
执行纪律：每任务全新子代理实施 + 独立子代理评审（规格符合度→代码质量）+ 变异自检红；
只跑单文件测试（容器禁止全量套件）；推送攒节点（最终一次 push = 部署，push 前须 L 批准）。

## c1 编辑器历史版本（自动快照+对比+回滚）
- goal：保存章节自动留历史版本；可列表、预览、与当前版对比、一键回滚。
- 前置勘查：**仓库已有 chapter_snapshots 设施**（`backend/tests/test_snapshots.py`、docs/PLAN-beidou-snapshots.md 线索）——先读现有实现，扩展而非重建。
- files：backend/app/（models + 章节/快照 router，勘查后定位确切文件）、frontend 编辑器组件、backend/tests/test_c1_history_versions.py
- change：保存钩子自动快照（每章封顶 N=50，手动快照受保护不清理）；GET 列表 / GET 对比（任意两版+与当前） / POST 回滚（回滚本身也生成快照，可再回）。
- verify：`cd /data/dsh/北斗/beidou/backend && python -m pytest tests/test_c1_history_versions.py -q` 全绿；变异红；既有 test_snapshots.py 不红。

## c2 创作存证链（本地 hash 链，tier-1）
- goal：章节内容指纹按时间成链，本地可验"何时写的、之后改没改"。
- files：backend/app/（新模型 EvidenceChain + router）、backend/tests/test_c2_evidence_chain.py、前端存证面板
- change：表 evidence_chain(seq, novel_id, chapter_id, content_sha256, prev_hash, hash, created_at)；
  hash=sha256(prev_hash‖chapter_id‖content_sha256‖created_at)；章节保存时追加链接；
  GET 列表（升序全量）+ GET /verify 重算验链返回 {ok, broken_at}。
- 诚实边界：tier-1 只防"单行篡改"，不防整库替换（tier-2 外部盖章见 c4）。
- verify：pytest 全绿 + 篡改一行 → verify 红的用例 + 变异红。

## c3 一键排版
- goal：一键把章节整理成平台发布格式；先预览后应用。
- files：backend/app/ 纯函数 formatter + 章节 router 端点（POST dry_run/apply）、frontend 编辑器按钮+预览弹层、backend/tests/test_c3_formatter.py
- change：规则=全半角标点统一、段间空行规范、trim、段首空格清理；幂等（排两次=排一次）。
- verify：pytest 全绿 + 幂等用例 + 变异红。

## c4 外部可信时间戳（RFC-3161，可切换，依赖 c2）
- goal：把链锚点送 TSA 盖章，存 .tsr 令牌并可回验。**默认零外发，人工选择性盖章（L 2027-01-01 拍板）**——只有用户点"盖章"按钮才把锚点指纹发给 TSA（RFC-3161 只传指纹，永不传正文）。
- files：backend/app/（表 evidence_stamps + 端点 POST /api/novels/{id}/evidence/seal、GET stamps、POST verify）、TSA 客户端（RFC-3161 over http，URL 可配 env BEIDOU_TSA_URL，默认 freetsa；provider 字段留 tsa.cn）、backend/tests/test_c4_timestamp.py（用本地 mock TSA，**测试不打真网**）
- change：失败路径明确（TSA 超时/非200 → 422+清晰报错，不留半截状态）；测试覆盖成功/失败/回验。
- 诚实边界：免费 TSA 可用性不保证；盖章失败不影响本地链完整性。
- verify：pytest 全绿 + 失败路径用例 + 变异红。

## c5 开头/结尾钩子库
- goal：开场钩/断章钩/结尾留扣素材库，可浏览搜索，可插入正文。
- files：backend/app/（种子数据 JSON + GET 列表/分类/搜索端点）、frontend 面板（浏览+插入光标处）、backend/tests/test_c5_hooks.py
- change：种子 ≥30 条（三类均衡，含示例与改编要点）；插入为引用块格式。
- verify：pytest 全绿（种子加载/分类过滤/搜索/插入格式）+ 变异红。

## c6 专注模式（纯前端）
- goal：一键进入无干扰写作态。
- files：frontend/（专注开关+快捷键+localStorage 持久+最小退出钮），按现有前端 harness 补测试
- change：隐藏侧栏/顶栏/面板；快捷键与按钮双入口；状态持久，刷新不忘。
- verify：前端构建通过 + harness 测试绿 + L 界面手工验收（列为 UI 手工项）。

## c7 敏感词检测（先勘查再扩展）
- goal：发布前扫描敏感词，给位置/类别/替换建议；误报可控。
- 前置勘查：**已有 test_censor.py 与 censor 实现**——先读，扩展成"发布前检查"工作流，不重建。
- files：backend/app/（词库表+种子+CRUD+白名单；POST /api/novels/{id}/chapters/{cid}/censor-check）、frontend 高亮面板、backend/tests/test_c7_censor_check.py
- change：命中带位置+类别+建议词；白名单优先于词库；CRUD 管理。
- 诚实边界：词库需长期维护，首轮只给种子词，误报靠白名单+人工复核。
- verify：pytest 全绿（命中/白名单/CRUD/位置准确）+ 变异红。

## 收尾（全绿后）
1. 门禁脚本 `/data/dsh/北斗/验收-批次一.sh` 追加批次六段并全量跑绿（本容器一次）；
2. docs 实施记录 + 诚实边界；本地提交；
3. **请 L 批准后**才 push（push=自动部署）。
