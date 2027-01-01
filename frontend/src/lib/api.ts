const TOKEN_KEY = "beidou_token";

export function getToken() {
  return localStorage.getItem(TOKEN_KEY);
}
export function setToken(token: string | null) {
  if (token) localStorage.setItem(TOKEN_KEY, token);
  else localStorage.removeItem(TOKEN_KEY);
}

export class ApiError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

async function request<T>(path: string, options: RequestInit = {}): Promise<T> {
  const headers: Record<string, string> = {
    ...(options.headers as Record<string, string>),
  };
  if (options.body) headers["Content-Type"] = "application/json";
  const token = getToken();
  if (token) headers["Authorization"] = `Bearer ${token}`;

  const resp = await fetch(path, { ...options, headers });
  if (!resp.ok) {
    let message = `请求失败 (${resp.status})`;
    try {
      const data = await resp.json();
      if (typeof data.detail === "string") message = data.detail;
    } catch {
      /* ignore */
    }
    if (resp.status === 401) setToken(null);
    throw new ApiError(resp.status, message);
  }
  return resp.json() as Promise<T>;
}

export const api = {
  get: <T>(path: string) => request<T>(path),
  post: <T>(path: string, body?: unknown) =>
    request<T>(path, { method: "POST", body: body ? JSON.stringify(body) : undefined }),
  put: <T>(path: string, body: unknown) =>
    request<T>(path, { method: "PUT", body: JSON.stringify(body) }),
  delete: <T>(path: string) => request<T>(path, { method: "DELETE" }),
  /** multipart 文件上传（不设置 Content-Type，交给浏览器生成 boundary） */
  upload: <T>(path: string, files: File[]) => {
    const form = new FormData();
    for (const f of files) form.append("files", f);
    const token = getToken();
    return fetch(path, {
      method: "POST",
      headers: token ? { Authorization: `Bearer ${token}` } : {},
      body: form,
    }).then(async (resp) => {
      if (!resp.ok) {
        let message = `上传失败 (${resp.status})`;
        try {
          const data = await resp.json();
          if (typeof data.detail === "string") message = data.detail;
        } catch {
          /* ignore */
        }
        throw new ApiError(resp.status, message);
      }
      return resp.json() as Promise<T>;
    });
  },
};

/** SSE 流式请求（POST），逐段回调文本。
 *
 * onStage：收到后端的阶段事件时回调（目前是 {"stage":"connected"}）。
 *
 * 为什么要在结束时做「零内容」判定：用户报过「点生成，过一会儿什么都没出来」。
 * 那种情况下连接是**干净结束**的——既没有正文，也没有错误事件；前端若只等 onChunk，
 * 就会安静收工，用户根本不知道发生了什么。这里把响应元信息（状态码、content-type、
 * 收到多少字节）带进错误文案，下一句就能区分三种完全不同的原因：
 *   1. 请求没走到生成接口（content-type 不是 SSE）
 *   2. 连接在等到首字前就被掐断（SSE、0 字节）——网关把安静长连接当空闲连接处理
 *   3. 后端确实发了事件但一个字正文都没有（推理模型只回思考内容等）
 */
export async function streamPost(
  path: string,
  body: unknown,
  onChunk: (text: string) => void,
  signal?: AbortSignal,
  onStage?: (stage: string) => void
): Promise<void> {
  const token = getToken();
  const resp = await fetch(path, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
    },
    body: JSON.stringify(body),
    signal,
  });
  if (!resp.ok || !resp.body) {
    let message = `请求失败 (${resp.status})`;
    try {
      const data = await resp.json();
      if (typeof data.detail === "string") message = data.detail;
    } catch {
      /* ignore */
    }
    throw new ApiError(resp.status, message);
  }
  const contentType = resp.headers.get("content-type") ?? "";
  const reader = resp.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let rawBytes = 0;
  let contentChars = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    rawBytes += value?.byteLength ?? 0;
    buffer += decoder.decode(value, { stream: true });
    const events = buffer.split("\n\n");
    buffer = events.pop() ?? "";
    for (const event of events) {
      const line = event.split("\n").find((l) => l.startsWith("data:"));
      if (!line) continue;
      try {
        const payload = JSON.parse(line.slice(5).trim());
        if (payload.error) throw new ApiError(500, payload.error);
        if (payload.stage && onStage) onStage(payload.stage);
        if (payload.content) {
          contentChars += payload.content.length;
          onChunk(payload.content);
        }
      } catch (e) {
        if (e instanceof ApiError) throw e;
      }
    }
  }
  if (contentChars === 0) {
    const isSse = contentType.includes("text/event-stream");
    const meta = `HTTP ${resp.status}，content-type ${contentType || "（无）"}，收到 ${rawBytes} 字节`;
    if (!isSse) {
      throw new ApiError(
        resp.status,
        `这次请求没有走到生成接口（${meta}）。通常是登录态失效或网关拦截——刷新页面重新登录后再试；若反复出现请把这条信息发我。`
      );
    }
    if (rawBytes === 0) {
      throw new ApiError(
        resp.status,
        `连接在模型返回第一个字之前被切断了（${meta}）。常见原因是网关/代理把「等待期间一直安静」的长连接按空闲连接掐掉——多为模型首字太慢。请重试一次；若反复出现，建议到「模型路由」把正文换成一个更快的模型。`
      );
    }
    throw new ApiError(
      resp.status,
      `服务端发来了事件但没有一个字正文（${meta}）。可能是生成中途被切断，或该模型只输出推理过程、不输出正文。请重试；反复出现请换一个模型。`
    );
  }
}

// ---------- 类型 ----------

export interface User {
  id: number;
  username: string;
  role: string;
}

export interface Novel {
  id: number;
  title: string;
  author: string;
  description: string;
  genre: string;
  status: string;
  cover_color: string;
  daily_goal: number;
  /** 完本目标（t7 创作总览；null = 未填）。⚠️ PUT /api/novels/{id} 是全字段覆盖
   * 语义——保存目标必须先 GET 全量再合并，绝不能只发这两个字段。 */
  planned_chapters?: number | null;
  planned_words?: number | null;
  chapter_count: number;
  total_words: number;
  updated_at: string;
  /** AI 工厂项目 id（非空 = AI 工厂生成的小说） */
  ai_project_id?: number | null;
}

export interface DailyStat {
  date: string; // YYYY-MM-DD
  words: number;
}

/** 完本预计（t7 创作总览）。仅当计划章数/字数都已填且近 7 天日均 > 0 时后端才计算。 */
export interface OverviewProjection {
  remaining_words: number;
  days: number;
  finish_date: string; // YYYY-MM-DD
}

/** GET /api/novels/{id}/stats/overview 响应（t7 创作总览仪表盘）。
 * projection 为 null 时 projection_hint 说明原因（"数据积累中" / "日均字速不足"）。 */
export interface OverviewStats {
  status_groups: Record<string, number>;
  total_words: number;
  daily_avg_7d: number;
  projection: OverviewProjection | null;
  projection_hint: string | null;
}

/** 创作总览仪表盘数据（t7）。拉取失败静默降级（组件显示 "--"）。 */
export function fetchOverviewStats(novelId: number): Promise<OverviewStats> {
  return api.get<OverviewStats>(`/api/novels/${novelId}/stats/overview`);
}


export interface SearchResult {
  chapter_id: number;
  display_title: string;
  count: number;
}

export type ChapterStatus = "draft" | "writing" | "done";

/** 中英双口径字数：中文（汉字/假名/谚文字符数）、English（英文单词数）、总计（去空白所有字符）。
 * 与后端 deps.count_words_split 口径一致。 */
export interface WordCountSplit {
  cjk: number;
  en: number;
  total: number;
}

export interface Chapter {
  id: number;
  volume_id: number | null;
  number: number;
  title: string;
  display_title: string;
  sort_order: number;
  word_count: number;
  word_count_split?: WordCountSplit;  // 后端 _out 实时计算，老数据可缺失
  updated_at: string;
  status: ChapterStatus;
  tags: string[];
  content?: string;
}

export interface Volume {
  id: number;
  title: string;
  sort_order: number;
  chapter_count: number;
  word_count: number;
}

export interface Character {
  id: number;
  name: string;
  role: string;
  tags: string;
  description: string;
  relations: string;
}

/** 人物关系（C 级：人物关系图）。from_name/to_name 为后端联表带出的角色名 */
export interface CharacterRelation {
  id: number;
  from_character_id: number;
  to_character_id: number;
  from_name: string;
  to_name: string;
  relation: string;
  description: string;
  source: string; // manual / ai
}

export interface WorldviewEntry {
  id: number;
  category: string;
  title: string;
  content: string;
  /** 批次五 t6：年代（自由文本，如"太古三年"）；"" = 未标年代（时间轴排最后） */
  era: string;
}

export interface Foreshadowing {
  id: number;
  title: string;
  content: string;
  status: string;
  /** 批次五 t2：埋设章节锚点（章节 id；null = 未挂章） */
  planted_chapter_id: number | null;
  /** 冗余章号（显示/排序用；口径 = Chapter.number 全书连续序号，选中章节时前端写入） */
  planted_chapter_no: number | null;
  /** 推进备注 */
  resolution_note: string;
  /** 关联人物 id（null = 不关联） */
  linked_character_id: number | null;
}

/** 修订校勘清单（批次五 t8）：作者逐条记录"要改什么"，勾完即了。
 *  列表后端已按未完成在前（id 升序）、已完成沉底排序；进度 total/done 前端本地算。 */
export interface RevisionItem {
  id: number;
  title: string;
  done: boolean;
}

/** 修订清单增改请求体：POST 只收 title（done 恒 False）；PUT 局部更新（只传要改的字段） */
export interface RevisionItemIn {
  title: string;
}
export interface RevisionItemPut {
  title?: string;
  done?: boolean;
}

export const revisionApi = {
  list: (novelId: number) =>
    api.get<RevisionItem[]>(`/api/novels/${novelId}/settings/revision-items`),
  create: (novelId: number, data: RevisionItemIn) =>
    api.post<RevisionItem>(`/api/novels/${novelId}/settings/revision-items`, data),
  update: (novelId: number, id: number, data: RevisionItemPut) =>
    api.put<RevisionItem>(`/api/novels/${novelId}/settings/revision-items/${id}`, data),
  remove: (novelId: number, id: number) =>
    api.delete<{ ok: boolean }>(`/api/novels/${novelId}/settings/revision-items/${id}`),
};

// ---------- 连载排期（批次五 t9） ----------

/** 连载排期：一书一份更新计划（PUT 为 upsert，没有 id 也能建/改）。
 *  weekdays 口径与后端一致：date.weekday()+1，周一=1…周日=7；存规范化逗号串（去重升序）。 */
export interface PublishPlan {
  id: number;
  next_chapter_title: string;
  /** 单章目标字数（null = 未填） */
  target_words: number | null;
  /** 如 "3,6" = 每周三、周六（去重升序的规范化串） */
  weekdays: string;
  /** 计划下次更新日（YYYY-MM-DD） */
  next_date: string;
}

export interface PublishPlanIn {
  next_chapter_title: string;
  target_words?: number | null;
  weekdays: string;
  next_date: string;
}

/** GET /publish-plan/check-date?date=…：纯函数式判定所选日期是否命中更新日 */
export interface PublishDateCheck {
  ok: boolean;
  /** date.weekday()+1 口径：周一=1…周日=7 */
  weekday_no: number;
  weekday_name: string;
}

export const publishPlanApi = {
  /** 未设置过返回 null（前端据此区分「未设置」与「出错」） */
  get: (novelId: number) =>
    api.get<PublishPlan | null>(`/api/novels/${novelId}/settings/publish-plan`),
  save: (novelId: number, data: PublishPlanIn) =>
    api.put<PublishPlan>(`/api/novels/${novelId}/settings/publish-plan`, data),
  checkDate: (novelId: number, date: string) =>
    api.get<PublishDateCheck>(
      `/api/novels/${novelId}/settings/publish-plan/check-date?date=${encodeURIComponent(date)}`
    ),
};

// ---------- 发布数据快照（批次五 t10） ----------

/** 发布数据快照：手动录入平台后台数字，记录成长轨迹。
 *  北斗不自动抓取平台数据（诚实口径）；列表后端已按 recorded_date 升序（旧→新），
 *  环比增量前端相邻相减。 */
export interface PublishSnapshot {
  id: number;
  /** 记录哪天的数据（YYYY-MM-DD） */
  recorded_date: string;
  /** 阅读量 ≥0 */
  reads: number;
  /** 评论数 ≥0 */
  comments: number;
  /** 收藏数 ≥0 */
  favorites: number;
  /** 评分（null = 未填；填了 0~10） */
  score: number | null;
}

export interface PublishSnapshotIn {
  recorded_date: string;
  reads: number;
  comments: number;
  favorites: number;
  score?: number | null;
}

/** 局部更新（PUT 只传要改的字段）；score 显式传 null = 清空评分 */
export interface PublishSnapshotPut {
  recorded_date?: string;
  reads?: number;
  comments?: number;
  favorites?: number;
  score?: number | null;
}

export const publishSnapshotApi = {
  list: (novelId: number) =>
    api.get<PublishSnapshot[]>(`/api/novels/${novelId}/settings/publish-snapshots`),
  create: (novelId: number, data: PublishSnapshotIn) =>
    api.post<PublishSnapshot>(`/api/novels/${novelId}/settings/publish-snapshots`, data),
  update: (novelId: number, id: number, data: PublishSnapshotPut) =>
    api.put<PublishSnapshot>(`/api/novels/${novelId}/settings/publish-snapshots/${id}`, data),
  remove: (novelId: number, id: number) =>
    api.delete<{ ok: boolean }>(`/api/novels/${novelId}/settings/publish-snapshots/${id}`),
};

/** 单章生成请求体（POST /api/ai-factory/projects/{id}/jobs/{id}/generate）。
 * 批次五 t4：resolve_foreshadowing_ids = 本章必收伏笔（设定页勾选），
 * 仅在非空时附带；缺省/空 = 后端行为与从前完全一致。 */
export interface ChapterGenRequestBody {
  instruction?: string;
  resolve_foreshadowing_ids?: number[];
}

export interface OutlineNode {
  id: number;
  parent_id: number | null;
  title: string;
  content: string;
  sort_order: number;
}

/** 常用词（写作用语库）：人名/地名/招式/法宝/口头禅等，编辑器一键插入 */
export interface NovelTerm {
  id: number;
  category: string;
  name: string;
  note: string;
}

export interface NovelTermIn {
  category: string;
  name: string;
  note?: string;
}

export const termsApi = {
  list: (novelId: number, category?: string) =>
    api.get<NovelTerm[]>(
      `/api/novels/${novelId}/settings/terms${category ? `?category=${encodeURIComponent(category)}` : ""}`
    ),
  create: (novelId: number, data: NovelTermIn) =>
    api.post<NovelTerm>(`/api/novels/${novelId}/settings/terms`, data),
  update: (novelId: number, id: number, data: NovelTermIn) =>
    api.put<NovelTerm>(`/api/novels/${novelId}/settings/terms/${id}`, data),
  remove: (novelId: number, id: number) =>
    api.delete<{ ok: boolean }>(`/api/novels/${novelId}/settings/terms/${id}`),
};

/** 开头/结尾钩子库条目（批次六 c5）：insert_text 由后端 format_hook_insert 生成，
 *  前端直接插入编辑器光标处，不在前端复刻格式逻辑 */
export interface HookEntry {
  id: number;
  category: "opening" | "cliffhanger" | "ending";
  category_label: string;
  title: string;
  technique: string;
  example: string;
  adaptation_tips: string;
  insert_text: string;
}

export const hooksApi = {
  list: (category?: string, q?: string) => {
    const params = new URLSearchParams();
    if (category) params.set("category", category);
    if (q && q.trim()) params.set("q", q.trim());
    const qs = params.toString();
    return api.get<HookEntry[]>(`/api/hooks${qs ? `?${qs}` : ""}`);
  },
};

/** 发布前敏感词自检（批次六 c7）命中项：pos/length 是**去标签后正文（纯文本）**的偏移，
 *  pos=null 表示该问题没有可定位的位置（如「重复填充」）。 */
export interface CensorHit {
  pos: number | null;
  length: number;
  snippet: string;
  word: string | null;
  category: string;
  level: "block" | "fix" | "review";
  /** 可直接替换的表达；红线档一律 null（本模块不给绕审写法） */
  suggestion: string | null;
  /** 类别级合规改法（censor.py 的 why/how 口径） */
  advice: string;
}

export interface CensorCheckResult {
  hits: CensorHit[];
  total: number;
  summary: { block: number; fix: number; review: number };
  /** 诚实边界声明（后端单一来源，前端直接展示） */
  note: string;
}

export interface CensorWord {
  id: number;
  word: string;
  category: string;
  enabled: boolean;
  /** true = 内置词库里的词（这一行是它的启停开关，不是新增词） */
  builtin: boolean;
  created_at: string;
}

export interface CensorWhitelistItem {
  id: number;
  word: string;
  created_at: string;
}

/** 敏感词自检：检测 + 词库/白名单管理（批次六 c7，端点随 settings 路由惯例） */
export const censorApi = {
  check: (novelId: number, chapterId: number) =>
    api.post<CensorCheckResult>(
      `/api/novels/${novelId}/chapters/${chapterId}/censor-check`
    ),
  words: (novelId: number) =>
    api.get<CensorWord[]>(`/api/novels/${novelId}/settings/censor/words`),
  addWord: (novelId: number, data: { word: string; category?: string; enabled?: boolean }) =>
    api.post<CensorWord>(`/api/novels/${novelId}/settings/censor/words`, data),
  updateWord: (novelId: number, id: number, data: { enabled?: boolean; category?: string }) =>
    api.put<CensorWord>(`/api/novels/${novelId}/settings/censor/words/${id}`, data),
  removeWord: (novelId: number, id: number) =>
    api.delete<{ ok: boolean }>(`/api/novels/${novelId}/settings/censor/words/${id}`),
  seedWords: (novelId: number) =>
    api.post<{ added: number; total: number; seed_total: number }>(
      `/api/novels/${novelId}/settings/censor/words/seed`
    ),
  whitelist: (novelId: number) =>
    api.get<CensorWhitelistItem[]>(`/api/novels/${novelId}/settings/censor/whitelist`),
  addWhitelist: (novelId: number, word: string) =>
    api.post<CensorWhitelistItem>(`/api/novels/${novelId}/settings/censor/whitelist`, { word }),
  removeWhitelist: (novelId: number, id: number) =>
    api.delete<{ ok: boolean }>(`/api/novels/${novelId}/settings/censor/whitelist/${id}`),
};

export interface AIConfig {
  id: number;
  name: string;
  base_url: string;
  model: string;
  is_default: boolean;
  has_key: boolean;
}

/** 技能卡包内的参考文件（references/assets 会注入 prompt，scripts 在当前环境不可执行） */
export interface SkillDoc {
  rel: string;
  title: string;
  kind: "references" | "assets" | "scripts";
  chars: number;
  executable: boolean | null;
}

export interface SkillCard {
  slug: string;
  name: string;
  category: "create" | "check";
  category_label: string;
  brief: string;
  description: string;
  docs?: SkillDoc[];
  /** 卡手册里声明「必须加载」的文件，用户不能取消 */
  core_docs?: string[];
}

export interface LibraryFolder {
  id: number;
  novel_id: number | null;
  parent_id: number | null;
  name: string;
  sort_order: number;
}

export interface LibraryItem {
  id: number;
  novel_id: number | null;
  folder_id: number | null;
  title: string;
  content: string;
  tags: string;
  summary: string;
  source: string;
  created_at: string;
  updated_at: string;
  /** B2 全文搜索命中摘要（含 <mark> 高亮），仅 /api/library/search 返回 */
  snippet?: string;
  /** M2（批F）：璇玑文档锚（空串 = 非同步条目，不画徽标） */
  xj_doc_id: string;
  /** M2：本地已改、尚未回写璇玑 → 徽标「⟳ 待回写」 */
  xj_local_dirty: boolean;
  /** M2：两边都改过，待人工裁决 → 徽标「⚠ 冲突」（优先级最高） */
  xj_conflict: boolean;
  /** M2：上次同步时璇玑侧 updatedAt 基线，用于「源：璇玑·N 分钟前」 */
  xj_doc_updated_at: string;
}

export interface OrganizeSuggestion {
  summary: string;
  tags: string[];
  suggested_folder: string;
  reason: string;
}

export interface IntegrationState {
  alist_url: string;
  alist_username: string;
  alist_root: string;
  has_alist_password: boolean;
  xuanji_url: string;
  has_xuanji_key: boolean;
  auto_backup_enabled: boolean;
  last_backup_at: string;
  /** 批F：资料库反向同步开关（与 AList 备份无关，独立一档） */
  xj_sync_enabled: boolean;
  /** 批F：白名单（逗号分隔；后端解析期兼容全角逗号，前端统一回传半角） */
  xj_sync_folders: string;
  /** 批F：自动同步间隔（分钟，后端钳位 5..1440） */
  xj_sync_interval_min: number;
  /** 批F：**只读**留痕（ISO +00:00）；空串 = 从未同步过 */
  xj_sync_last_at: string;
}

/** 璇玑知识库目录树（GET /api/integrations/xuanji/tree）：folders 与 documents 平铺返回，
 *  文档数由前端按 folderId 聚合（后端不下发计数）。 */
export interface XuanjiFolderNode {
  id: number;
  name: string;
  parentId: number | null;
  icon?: string | null;
}

export interface XuanjiDocNode {
  id: number;
  title: string;
  folderId: number | null;
  format?: string | null;
  updatedAt: string;
}

export interface XuanjiTree {
  folders: XuanjiFolderNode[];
  documents: XuanjiDocNode[];
}

/** POST /api/integrations/xuanji/sync 回执（10 键）：入方向 7 键 + 出方向 3 键。
 *
 *  `folders` 是**白名单命中目录的逐目录统计**（同名不同父各占一行），不是数字。 */
export interface XuanjiSyncResult {
  added: number;
  updated: number;
  /** 本地已改、璇玑未变 → 保护不覆盖（等出方向回写） */
  protected: number;
  /** 两边都改过 → 标冲突待人工裁决（= UI 上的「待人工 N」） */
  conflicts: number;
  skipped: number;
  /** 入方向单篇读取失败数 */
  failed: number;
  folders: { id: number; name: string; docs: number }[];
  pushed: number;
  /** 出方向断锚（璇玑侧文档已不存在） */
  missing: number;
  /** 出方向写失败（dirty 保留，下轮自动重推） */
  push_failed: number;
}

/** POST /api/library/items/{id}/resolve 回执（成功一律 200）。
 *
 *  ⚠️ `outcome` 为 `failed` **不是错误**：读/写通道只是这一趟没成，dirty 已保留、
 *  下一轮自动重推，前端按黄色「稍后自动重试」提示，不要报红。 */
export interface XuanjiResolveResult {
  action: "keep_local" | "take_xuanji";
  outcome: "pushed" | "failed" | "taken";
  item_id: number;
}

// ---------- 章节快照 ----------

/** 列表端：不含 content；详情端在此基础上加 content 字段（见 SnapshotDetail） */
export interface Snapshot {
  id: number;
  created_at: string;
  label: string;
  trigger: "auto" | "manual" | "pre_rollback" | "ai_rewrite";
  word_count: number;
  content_hash: string;
}

export interface SnapshotDetail extends Snapshot {
  content: string;
  /** 后端从章节 HTML 派生的纯文本（只读预览/diff 用，绝不当 HTML 注入） */
  content_text: string;
}

export interface SnapshotRestoreResult {
  ok: boolean;
  pre_rollback_id: number;
  restored_snapshot: SnapshotDetail;
}

/** 行级差异摘要（批次六 c1）：增/删/改行数与片段。
 * 片段各最多 20 条、单行截 120 字；计数是真实行数，不截断。 */
export interface SnapshotDiffSummary {
  added: number;
  removed: number;
  changed: number;
  added_lines: string[];
  removed_lines: string[];
  changed_pairs: { old: string; new: string }[];
}

/** diff 端点：a 为快照 id，b 传 `current` 表示当前章节正文，也可传另一快照 id */
export interface SnapshotDiffResult {
  html: string;
  summary: SnapshotDiffSummary;
}

// ---------- 章节 API 助手 ----------

/** listChapters 查询参数：status 精确匹配，tag 数组表示「任一命中」并集 */
export interface ListChaptersQuery {
  status?: ChapterStatus;
  tag?: string[];
}

/**
 * 拉取某小说的全部章节。
 * - status 过滤：单值精确匹配
 * - tag 过滤：多值并集（任一命中），FastAPI 多值参数通过 `?tag=a&tag=b` 重复键传
 */
export function listChapters(
  novelId: number,
  query: ListChaptersQuery = {}
): Promise<Chapter[]> {
  const params = new URLSearchParams();
  if (query.status) params.set("status", query.status);
  if (query.tag && query.tag.length > 0) {
    // URLSearchParams.append 重复键生成 ?tag=a&tag=b，与 FastAPI list[str] 对齐
    for (const t of query.tag) params.append("tag", t);
  }
  const qs = params.toString();
  const path = `/api/novels/${novelId}/chapters${qs ? `?${qs}` : ""}`;
  return api.get<Chapter[]>(path);
}

/** updateChapter 可选字段：未指定则服务端不修改该字段 */
export interface ChapterUpdate {
  title?: string;
  content?: string;
  volume_id?: number | null;
  status?: ChapterStatus;
  tags?: string[];
}

/** 更新章节元数据或正文。返回服务端落盘后的完整章节对象。 */
export function updateChapter(
  novelId: number,
  chapterId: number,
  data: ChapterUpdate
): Promise<Chapter> {
  return api.put<Chapter>(`/api/novels/${novelId}/chapters/${chapterId}`, data);
}

// ---------- AI 工厂（M1） ----------

export interface AiBookSpec {
  titles?: string[];
  genre?: string;
  time?: string;
  place?: string;
  theme?: string;
  tone?: string;
  pov?: string;
  characters?: { name: string; role: string; brief: string }[];
  premise?: string;
}

export interface AiOutlineChapter {
  title: string;
  outline: string;
}

export interface AiOutlineVolume {
  title: string;
  summary: string;
  chapters: AiOutlineChapter[];
}

export interface AiProject {
  id: number;
  novel_id: number | null;
  novel_title: string | null;
  status: string; // draft|setup|outline|writing|reviewing|done|failed
  seed_prompt: string;
  book_spec: AiBookSpec | null;
  genre: string;
  style_notes: string;
  target_total_words: number | null;
  target_volume_words: number | null;
  target_chapter_words: number | null;
  target_volumes: number | null;
  target_chapters: number | null;
  /** FIX-8C：推导章数（显式章数优先，否则 ceil(总字数÷每章字数)；两者缺一即 null） */
  derived_target_chapters: number | null;
  outline: { volumes?: AiOutlineVolume[] } | null;
  global_summary: string;
  auto_mode: boolean;
  setup_llm: string | null;
  outline_llm: string | null;
  chapter_llm: string | null;
  /** 章节分段流水线档位（u1）：off=整章一次调用；standard=写作/审校/修订；deep=规划/编排/写作/审校/修订 */
  chapter_pipeline: "off" | "standard" | "deep";
  summary_llm: string | null;
  review_llm: string | null;
  author_intent: string;
  current_focus: string;
  particle_ledger: string;
  subplot_board: string;
  synopsis: AiSynopsis | null;
  reference: ReferenceNote | null;
  /** 拆书断点续传：上传的原文（裁剪后）+ 书名提示 + 未保存的范式草稿。
   *  reference 仍是「已确认挂载」的口径，草稿只在保存前存在。 */
  deconstruct_text: string;
  deconstruct_hint: string;
  deconstruct_draft: ReferenceNote | null;
  market: AiMarketReport | null;
  cover_prompt: AiCoverPrompt | null;
  kb_query: string;
  last_kb_sync_at: string;
  auto_kb_sync: boolean;
  platform: string;
  custom_words: string;
  tokens_prompt: number;
  tokens_completion: number;
  nightly_enabled: boolean;
  nightly_chapters: number;
  nightly_last_run: {
    date: string;
    done: number;
    total: number;
    chapters: { title: string; words: number; deai_score: number }[];
    errors: { title?: string; error: string }[];
  } | null;
  chapter_count: number;
  created_at: string;
  updated_at: string;
}

export interface AiProjectCreate {
  seed_prompt: string;
  genre?: string;
  style_notes?: string;
  target_total_words?: number | null;
  target_volumes?: number | null;
  target_chapters?: number | null;
  target_volume_words?: number | null;
  target_chapter_words?: number | null;
}

export const aiFactoryApi = {
  list: () => api.get<AiProject[]>("/api/ai-factory/projects"),
  get: (id: number) => api.get<AiProject>(`/api/ai-factory/projects/${id}`),
  create: (data: AiProjectCreate) => api.post<AiProject>("/api/ai-factory/projects", data),
  remove: (id: number, deleteNovel = false) =>
    api.delete<{ ok: boolean }>(`/api/ai-factory/projects/${id}${deleteNovel ? "?delete_novel=true" : ""}`),
  saveBookSpecDraft: (id: number, bookSpec: Record<string, unknown>, title: string) =>
    api.put<{ ok: boolean; saved_at: string }>(`/api/ai-factory/projects/${id}/book-spec-draft`, {
      book_spec: bookSpec,
      title,
    }),
  init: (id: number, existingSpec?: Record<string, unknown>) =>
    api.post<AiProject>(`/api/ai-factory/projects/${id}/init`, existingSpec ? { existing_spec: existingSpec } : {}),
  confirmBookSpec: (id: number, title: string, bookSpec: AiBookSpec) =>
    api.put<AiProject>(`/api/ai-factory/projects/${id}/book-spec`, { title, book_spec: bookSpec }),
  setup: (id: number) => api.post<AiProject>(`/api/ai-factory/projects/${id}/setup`),
  outline: (id: number) => api.post<AiProject>(`/api/ai-factory/projects/${id}/outline`),
};

// ---------- AI 工厂 M2：逐章生成 ----------

export interface AiChapterJob {
  id: number;
  chapter_id: number | null;
  /** 本书内真实章号（后端 order_chapters 后的位置），**不是**主键；下载报告文件名的"第 N 章"用它。
   * 旧数据可能没有该字段，缺省时调用方退回 chapter_id（那会显示错的数字，故仅作兜底）。 */
  chapter_no?: number;
  chapter_title: string;
  status: string; // pending|writing|reviewing|needs_fix|done|failed
  outline: string;
  actual_words: number;
  attempt: number;
  review_issues: { type?: string; severity?: string; issue?: string; suggestion?: string }[] | null;
  review_score: number | null;
  summary: string;
  finished_at: string | null;
  last_error?: string;
  last_error_code?: string;
  /** 停在「生成中」过久（停止/关页面/重启导致），需要解锁 */
  stuck?: boolean;
  stuck_minutes?: number;
  /** 服务端已存的未定稿草稿（FIX-7）：生成中断/关页面后可恢复定稿 */
  has_draft?: boolean;
  /** 草稿字数（列表只带计数，全文走 /draft 端点） */
  draft_chars?: number;
}

export const aiFactoryM2 = {
  jobs: (projectId: number) => api.get<AiChapterJob[]>(`/api/ai-factory/projects/${projectId}/jobs`),
  finalize: (projectId: number, jobId: number, contentText: string) =>
    api.post<{ ok: boolean; word_count: number; state_updated: boolean; split_into?: number }>(
      `/api/ai-factory/projects/${projectId}/jobs/${jobId}/finalize`,
      { content_text: contentText }
    ),
  /** 未定稿草稿（FIX-7）：无草稿返回空串 + null，不报错 */
  draft: (projectId: number, jobId: number) =>
    api.get<{ text: string; updated_at: string | null }>(
      `/api/ai-factory/projects/${projectId}/jobs/${jobId}/draft`
    ),
  review: (projectId: number, jobId: number) =>
    api.post<{ issues: NonNullable<AiChapterJob["review_issues"]>; has_high: boolean }>(
      `/api/ai-factory/projects/${projectId}/jobs/${jobId}/review`
    ),
  updateProject: (projectId: number, data: Record<string, unknown>) =>
    api.put<AiProject>(`/api/ai-factory/projects/${projectId}`, data),
};

/** FIX-8D：大纲自动续写一批（目标章数 = min(剩余, 30)；已达标 400 / 防重入 409） */
export function outlineContinue(projectId: number) {
  return api.post<{
    ok: boolean;
    added_volumes: number;
    added_chapters: number;
    chapter_range: [number, number];
    message: string;
  }>(`/api/ai-factory/projects/${projectId}/outline/continue`, {});
}

// ---------- AI 工厂 M3：批量连跑 / 增强审校 / 追读力 ----------

export interface RetentionDashboard {
  chapters_done: number;
  hooks: { job_id: number; type?: string; desc?: string }[];
  cool_points: { job_id: number; type?: string; desc?: string }[];
  hook_score: number;
  cool_score: number;
  retention_score: number;
}

export type BatchEvent =
  | { event: "start"; total: number }
  | { event: "chapter_start"; job_id: number; title: string; index: number; total: number }
  | { event: "content"; job_id: number; text: string }
  | { event: "deai"; job_id: number; score: number; rewritten?: boolean }
  | { event: "rewrite"; job_id: number; score: number }
  | { event: "chapter_done"; job_id: number; title: string; words: number; state_updated: boolean; done: number; total: number }
  | { event: "quality_warn"; job_id: number; title: string; score: number; streak: number }
  | { event: "paused"; reason: string; done: number; total: number }
  | { event: "error"; message: string; job_id?: number; title?: string }
  | { event: "done"; completed: number; total: number };

/** SSE 事件流（结构化事件版 streamPost，用于批量连跑） */
export async function streamPostEvents(
  path: string,
  body: unknown,
  onEvent: (ev: BatchEvent) => void,
  signal?: AbortSignal
): Promise<void> {
  const token = getToken();
  const resp = await fetch(path, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
    },
    body: JSON.stringify(body),
    signal,
  });
  if (!resp.ok || !resp.body) {
    let message = `请求失败 (${resp.status})`;
    try {
      const data = await resp.json();
      if (typeof data.detail === "string") message = data.detail;
    } catch {
      /* ignore */
    }
    throw new ApiError(resp.status, message);
  }
  const reader = resp.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const events = buffer.split("\n\n");
    buffer = events.pop() ?? "";
    for (const event of events) {
      const line = event.split("\n").find((l) => l.startsWith("data:"));
      if (!line) continue;
      try {
        const payload = JSON.parse(line.slice(5).trim());
        if (payload.event) onEvent(payload as BatchEvent);
      } catch {
        /* ignore malformed line */
      }
    }
  }
}

export const aiFactoryM3 = {
  reviewFull: (projectId: number, jobId: number) =>
    api.post<{
      score: number | null;
      issues: NonNullable<AiChapterJob["review_issues"]>;
      has_high: boolean;
      deai_score: number;
      lint_score?: number;
      retention: { hooks?: { type?: string; desc?: string }[]; cool_points?: { type?: string; desc?: string }[] } | null;
    }>(`/api/ai-factory/projects/${projectId}/jobs/${jobId}/review-full`),
  retention: (projectId: number) =>
    api.get<RetentionDashboard>(`/api/ai-factory/projects/${projectId}/retention`),
  batchRun: (projectId: number, count: number, onEvent: (ev: BatchEvent) => void, signal?: AbortSignal) =>
    streamPostEvents(`/api/ai-factory/projects/${projectId}/batch-run?count=${count}`, {}, onEvent, signal),
};

// ---------- AI 配置模型清单（供 AI 工厂路由手动切换） ----------
export const aiConfigApi = {
  list: () => api.get<AIConfig[]>("/api/ai/configs"),
  /** 从配置指向的端点（天枢等 OpenAI 兼容端点）拉 /models 清单 */
  models: (configId: number) =>
    api.get<{ models: string[]; error?: string }>(`/api/ai/configs/${configId}/models`),
};

// ---------- 人工写作 AI 助手（编辑器内续写 / 润色 / 头脑风暴，SSE 流式） ----------
export type AiAssistAction = "continue" | "polish" | "brainstorm";
export interface AiAssistRequest {
  action: AiAssistAction;
  selected_text?: string;
  instruction?: string;
  chapter_id?: number | null;
}
/** 编辑器 AI 助手统一入口：逐段回调文本，{done}/{error} 由 streamPost 消化 */
export function aiAssist(
  novelId: number,
  body: AiAssistRequest,
  onChunk: (text: string) => void,
  signal?: AbortSignal
): Promise<void> {
  return streamPost(`/api/novels/${novelId}/ai-assist`, body, onChunk, signal);
}

// ---------- AI 工厂 M4：导入续写 ----------

export type ImportEvent =
  | { event: "split"; project_id: number; chapters: number; total_words: number }
  | { event: "extract"; batch: number; total_batches: number }
  | { event: "extract_warn"; batch: number; message: string }
  | { event: "merge" }
  | { event: "merge_warn"; message: string }
  | { event: "done"; project_id: number; chapters: number; total_words: number; characters: number; worldview: number }
  | { event: "error"; message: string };

export async function importNovel(
  data: { title: string; genre?: string; style_notes?: string; text: string; target_chapter_words?: number | null },
  onEvent: (ev: ImportEvent) => void,
  signal?: AbortSignal
): Promise<void> {
  const token = getToken();
  const resp = await fetch("/api/ai-factory/projects/import", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
    },
    body: JSON.stringify(data),
    signal,
  });
  if (!resp.ok || !resp.body) {
    let message = `请求失败 (${resp.status})`;
    try {
      const d = await resp.json();
      if (typeof d.detail === "string") message = d.detail;
    } catch {
      /* ignore */
    }
    throw new ApiError(resp.status, message);
  }
  const reader = resp.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const events = buffer.split("\n\n");
    buffer = events.pop() ?? "";
    for (const event of events) {
      const line = event.split("\n").find((l) => l.startsWith("data:"));
      if (!line) continue;
      try {
        const payload = JSON.parse(line.slice(5).trim());
        if (payload.event) onEvent(payload as ImportEvent);
      } catch {
        /* ignore */
      }
    }
  }
}

// ---------- AI 工厂 M5：简介 / 市场雷达 / 封面 ----------

export interface AiSynopsis {
  short?: string;
  standard?: string;
  promotion?: string;
  douyin?: string;
}

export interface AiMarketReport {
  genre_heat?: string;
  trending_elements?: string[];
  hot_hooks?: string[];
  cool_point_trends?: string[];
  reader_profile?: string;
  update_advice?: string;
  differentiation?: string;
  verdict?: string;
}

export interface AiCoverPrompt {
  concept?: string;
  prompt_en?: string;
  negative?: string;
  tiangong_task?: { ref: string; status: string } | null;
}

export const aiFactoryM5 = {
  synopsis: (projectId: number) =>
    api.post<AiSynopsis>(`/api/ai-factory/projects/${projectId}/synopsis`),
  marketScan: (projectId: number) =>
    api.post<AiMarketReport>(`/api/ai-factory/projects/${projectId}/market-scan`),
  coverPrompt: (projectId: number, style: string) =>
    api.post<AiCoverPrompt>(`/api/ai-factory/projects/${projectId}/cover-prompt`, { style }),
};

// ---------- AI 工厂 M6：修订闭环 + 局部重写 ----------
export const aiFactoryM6 = {
  /** 一键按审校意见修订全文 */
  revise: (projectId: number, jobId: number) =>
    api.post<{ word_count: number; deai_score: number; fixed_issues: number }>(
      `/api/ai-factory/projects/${projectId}/jobs/${jobId}/revise`
    ),
  /** 局部重写摘段 */
  rewritePartial: (projectId: number, jobId: number, excerpt: string, instruction: string) =>
    api.post<{ word_count: number; new_excerpt: string; deai_score: number }>(
      `/api/ai-factory/projects/${projectId}/jobs/${jobId}/rewrite-partial`,
      { excerpt, instruction }
    ),
};

// ---------- 伏笔提醒 + 文本规范检测 ----------

export interface HookAlert {
  title: string;
  status: string;
  note: string;
  planted_chapter: number;
  age: number;
  level: "aging" | "overdue";
}

export const aiFactoryM7 = {
  hookAlerts: (projectId: number) =>
    api.get<{
      done_chapters: number;
      alerts: HookAlert[];
      aging_count: number;
      overdue_count: number;
    }>(`/api/ai-factory/projects/${projectId}/hook-alerts`),
  lint: (projectId: number, text: string) =>
    api.post<{ score: number; issues: { type: string; severity: string; detail: string }[] }>(
      `/api/ai-factory/projects/${projectId}/lint`,
      { text }
    ),
};

// ---------- 璇玑知识库联动 ----------
export const xuanjiApi = {
  upload: (title: string, content: string, folderName = "") =>
    api.post<{ ok: boolean; result: unknown }>("/api/integrations/xuanji/upload", {
      title,
      content,
      folder_name: folderName,
    }),
  kbSync: (projectId: number) =>
    api.post<{ ok: boolean; title: string; chars: number }>(
      `/api/ai-factory/projects/${projectId}/kb-sync`
    ),
  /** 璇玑目录树：集成页「资料库反向同步」的文件夹多选数据源（documents 供数文档数） */
  tree: () => api.get<XuanjiTree>("/api/integrations/xuanji/tree"),
  /** 手动全量对账（入方向 + dirty 批量兜底回写）。
   *
   *  **阻塞式**：后端持全局同步锁跑完一整轮才回包，几十秒是常态——故这里刻意不给
   *  超时（`request` 本就不设 signal/timeout，fetch 默认无超时），让它跑完。
   *  未配地址 / 未勾文件夹 → 400（detail 为中文提示，直接红 toast 展示）。 */
  syncNow: () => api.post<XuanjiSyncResult>("/api/integrations/xuanji/sync"),
  /** 人工裁决一条同步冲突：keep_local = 保住本地版强推璇玑；take_xuanji = 拉璇玑版覆盖本地。
   *
   *  三口径：成功 → 200（keep_local 的 outcome 可能是 `failed`，**那不是错误**）；
   *  断锚 / 非冲突条目 / 非法 action / 未配地址 → 400；take_xuanji 读通道故障 → 503。 */
  resolveItem: (id: number, action: "keep_local" | "take_xuanji") =>
    api.post<XuanjiResolveResult>(`/api/library/items/${id}/resolve`, { action }),
};

// ---------- 平台敏感词 + 去AI味 ----------
/** 平台清单。harden = 该平台额外加严的类别（同一处证据在这类平台上升档处置），
 *  与后端 app/textlint.py 的 escalate 声明保持一致，供作者在界面上看到检查范围。 */
export const PLATFORM_CHOICES: { key: string; name: string; harden?: string[] }[] = [
  { key: "", name: "通用（不指定平台）" },
  { key: "qidian", name: "起点中文网", harden: ["涉政与影射现实从严"] },
  {
    key: "fanqie",
    name: "番茄小说",
    harden: ["暴力血腥升为必改", "擦边描写升档", "涉黑违法升档", "引流最严", "未成年零容忍"],
  },
  { key: "qimao", name: "七猫小说", harden: ["暴力血腥升档", "擦边描写升档"] },
  { key: "jjwxc", name: "晋江文学城", harden: ["擦边描写升为必改", "情欲描写从严"] },
  { key: "feilu", name: "飞卢小说", harden: ["暴力血腥升档"] },
  { key: "qunxiang", name: "QQ阅读/阅文系", harden: ["涉政从严", "引流从严"] },
];

export interface DeflavorResult {
  saved: boolean;
  before_score: number;
  after_score: number;
  word_count?: number;
  before_issues?: string[];
  after_issues?: string[];
  message?: string;
}

export const aiFactoryM9 = {
  deflavor: (projectId: number, jobId: number) =>
    api.post<DeflavorResult>(`/api/ai-factory/projects/${projectId}/jobs/${jobId}/deflavor`),
};

// ---------- AI 工厂：投稿导出包 ----------

/** 触发浏览器下载投稿包 zip（GET /api/ai-factory/projects/{id}/export-pack）。 */
export async function downloadExportPack(projectId: number): Promise<void> {
  const token = getToken();
  const resp = await fetch(`/api/ai-factory/projects/${projectId}/export-pack`, {
    headers: token ? { Authorization: `Bearer ${token}` } : {},
  });
  if (!resp.ok) {
    let message = `导出失败 (${resp.status})`;
    try {
      const data = await resp.json();
      if (typeof data.detail === "string") message = data.detail;
    } catch {
      /* ignore */
    }
    throw new ApiError(resp.status, message);
  }
  const blob = await resp.blob();
  // 优先用服务端 RFC 5987 文件名（投稿包_书名_日期.zip），拿不到再用兜底名
  let filename = `投稿包_${projectId}.zip`;
  const cd = resp.headers.get("Content-Disposition") ?? "";
  const m = cd.match(/filename\*=UTF-8''([^;]+)/i);
  if (m) {
    try {
      filename = decodeURIComponent(m[1]);
    } catch {
      /* ignore */
    }
  }
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  a.click();
  URL.revokeObjectURL(url);
}

// ---------- AI 工厂：单章 AI 味检测报告 ----------

/** 触发浏览器下载单章 AI 味检测报告 HTML（GET /api/ai-factory/projects/{id}/deai-report）。
 *
 * 为什么必须走 fetch 而不是给个 <a href>：后端 `get_current_user` 要 Authorization 头，
 * 浏览器地址栏直开不带该头 → 401。此契约由 backend/tests/test_deai_report.py 的
 * 「无 Authorization → 401」用例钉住。
 */
export async function downloadDeaiReport(
  projectId: number,
  chapterId: number,
  opts?: {
    withReviewer?: boolean;
    probeLogprobs?: boolean;
    /** 章号（后端 chapter.sort_order，与报告标题/文件名同一口径）。缺省时退回 chapterId，见下方文件名注释 */
    chapterNo?: number;
  },
): Promise<void> {
  const token = getToken();
  // 两个开关只在为 true 时带上：保持 URL 简短，也便于将来加参数
  const qs = new URLSearchParams({ chapter_id: String(chapterId) });
  if (opts?.withReviewer) qs.set("with_reviewer", "true");
  if (opts?.probeLogprobs) qs.set("probe_logprobs", "true");
  const resp = await fetch(`/api/ai-factory/projects/${projectId}/deai-report?${qs.toString()}`, {
    headers: token ? { Authorization: `Bearer ${token}` } : {},
  });
  if (!resp.ok) {
    let message = `报告生成失败 (${resp.status})`;
    try {
      const data = await resp.json();
      if (typeof data.detail === "string") message = data.detail;
    } catch {
      /* ignore */
    }
    throw new ApiError(resp.status, message);
  }
  const blob = await resp.blob();
  // u6-项二：文件名优先用章号 chapter.sort_order（与后端
  // backend/app/routers/ai_extras.py:629 `"chapter_no": chapter.sort_order`、629/638 行同口径）。
  // 不再直接拿 chapterId：那是数据库主键，章号 3 的主键可能是 47，
  // 会把文件叫成「第47章」。为什么还保留回退：现有调用点
  // ChapterGenPanel 手上只有 AiChapterJob（字段 chapter_id/chapter_title），
  // 未加载 Chapter[]、拿不到 sort_order；在它补上章号前不能直接抛错，
  // 只能退回主键保命——退回时这个数字不是章号，不要当章号读。
  // 章节标题不参与命名：可能含 / \ : 等 Windows 非法字符，且含用户输入
  const chapterLabel = typeof opts?.chapterNo === "number" ? opts.chapterNo : chapterId;
  const filename = `去AI味报告-第${chapterLabel}章.html`;
  // u6-项一：临时 URL 必须在 finally 里撤销——a.click() 或后续任何一步抛错都不能漏掉 revoke，
  // 否则 blob URL 泄漏。url 在 try 之前创建，finally 里能安全引用。
  const url = URL.createObjectURL(blob);
  try {
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    a.click();
  } finally {
    URL.revokeObjectURL(url);
  }
}

// ---------- 后台批量连跑（窗口可关） ----------
export interface BgBatchStatus {
  running: boolean;
  done: number;
  total: number;
  current: string;
  results: { title?: string; ok: boolean; words?: number; deai_score?: number; error?: string }[];
  error: string;
  started_at?: string;
  finished_at?: string;
}

export const aiFactoryBg = {
  start: (projectId: number, count: number, jobIds?: number[]) =>
    // 批次病根修复④：queued = 后端按真实待跑任务算的排队数（用户填的数字会被
    // ≤10 截断、被 pending 过滤削减——前端不再复读用户输入）
    api.post<{ ok: boolean; queued?: number }>(`/api/ai-factory/projects/${projectId}/batch-bg/start`, {
      count,
      ...(jobIds?.length ? { job_ids: jobIds } : {}),
    }),
  status: (projectId: number) =>
    api.get<BgBatchStatus>(`/api/ai-factory/projects/${projectId}/batch-bg/status`),
  stop: (projectId: number) =>
    api.post<{ ok: boolean }>(`/api/ai-factory/projects/${projectId}/batch-bg/stop`),
};

/** 拆书学习：范式笔记（可编辑，注入立项/设定） */
export interface ReferenceNote {
  title?: string;
  worldview_framework?: string;
  power_system?: string;
  character_config?: { role?: string; archetype?: string; traits?: string }[];
  pacing?: string;
  hooks?: string[];
  voice?: string;
  avoid?: string[];
  borrow_notes?: string;
}

export const REFERENCE_FIELDS: { key: keyof ReferenceNote; label: string; hint: string; list?: boolean }[] = [
  { key: "worldview_framework", label: "世界观结构", hint: "如：宗门林立+位面晋升" },
  { key: "power_system", label: "力量体系", hint: "等级阶梯/晋升方式/代价" },
  { key: "pacing", label: "节奏与爽点", hint: "多少章一个小高潮" },
  { key: "voice", label: "语言调性", hint: "句长/对白比例/视角" },
  { key: "hooks", label: "钩子手法", hint: "每行一条", list: true },
  { key: "avoid", label: "必须避开", hint: "参考书已用烂的桥段，每行一条", list: true },
  { key: "borrow_notes", label: "借鉴建议", hint: "借什么、换什么、怎么差异化" },
];

export const deconstructApi = {
  run: (text: string, titleHint = "") =>
    api.post<{
      reference: ReferenceNote;
      usage?: { model?: string; promptTokens?: number; completionTokens?: number };
    }>("/api/ai-factory/deconstruct", { text, title_hint: titleHint }),
  save: (projectId: number, reference: ReferenceNote) =>
    api.put<{ ok: boolean; reference: ReferenceNote }>(`/api/ai-factory/projects/${projectId}/reference`, { reference }),
  clear: (projectId: number) => api.delete<{ ok: boolean }>(`/api/ai-factory/projects/${projectId}/reference`),
  /** 拆书步骤暂存（防抖调用）：刷新页面后从这里恢复断点 */
  saveDraft: (projectId: number, payload: { text: string; hint: string; note: ReferenceNote | null }) =>
    api.put<{ ok: boolean; chars: number; has_note: boolean }>(
      `/api/ai-factory/projects/${projectId}/deconstruct-draft`,
      payload
    ),
};

/** 章节生成失败：分类后的「病因 + 怎么办」 */
export interface FailureReason {
  code: string;
  title: string;
  hint: string;
  raw: string;
}

/** 单章诊断结果（为什么失败 / 本次上下文规模） */
export interface JobDiagnosis {
  status: string;
  attempt: number;
  last_error: string;
  reason: FailureReason | null;
  context_chars: number;
  context_tokens_est: number;
  context_error: string;
  orphan: boolean;
  orphan_hint: string;
  own_configs: { chapter_llm: string; summary_llm: string; review_llm: string };
  /** 正文这一步**实际**会用到的配置与模型（含「静默回退到默认配置」的实情） */
  effective_chapter?: {
    requested: string;
    resolved: string;
    base_url?: string;
    problem?: string;
  };
}

export const aiFactoryFailApi = {
  /** 前台流式生成失败时回写原因（否则服务端只剩一个 status=failed） */
  markFailed: (projectId: number, jobId: number, error: string) =>
    api.post<{ ok: boolean; reason: FailureReason }>(
      `/api/ai-factory/projects/${projectId}/jobs/${jobId}/fail`,
      { error }
    ),
  diagnose: (projectId: number, jobId: number) =>
    api.get<JobDiagnosis>(`/api/ai-factory/projects/${projectId}/jobs/${jobId}/diagnose`),
  /** 解锁卡死任务：状态置回待生成（此前没有任何接口能把 writing 改回去） */
  resetJob: (projectId: number, jobId: number) =>
    api.post<{ ok: boolean; status: string }>(
      `/api/ai-factory/projects/${projectId}/jobs/${jobId}/reset`,
      {}
    ),
  /** 删除任务（清理失去关联章节、永远生成不了的死结任务） */
  deleteJob: (projectId: number, jobId: number) =>
    api.delete<{ ok: boolean }>(`/api/ai-factory/projects/${projectId}/jobs/${jobId}`),
  /** 一键重试全部失败章节（后台执行） */
  retryFailed: (projectId: number, count = 3) =>
    api.post<{ queued: number; job_ids: number[]; status?: { ok: boolean; error?: string } }>(
      `/api/ai-factory/projects/${projectId}/retry-failed`,
      { count }
    ),
};

// ---------- 外部可信时间戳（批次六 c4，RFC-3161，手动选择性盖章） ----------

/** 盖章记录（只元数据；TSR 令牌正文不外泄，回验走 verify 接口）。 */
export interface EvidenceStamp {
  id: number;
  anchor_hash: string;
  tsa_url: string;
  provider: string;
  /** TSA 回的时间（UTC ISO）——可信度来自 TSA 背书 */
  gen_time: string;
  /** 本机落库时刻（UTC ISO） */
  created_at: string;
}

/** 回验结果：ok=false 时 gen_time 为 null（回验不过的时间不可采信），message 是中文说明。
 *  anchor_matches_current_chain=false 表示"盖章之后链被增删/改写"（TSR 本身仍有效，
 *  与 ok 分开看）；current_anchor_hash 是当前链锚点，供与存档 anchor_hash 并排对照。 */
export interface EvidenceStampVerify {
  ok: boolean;
  gen_time: string | null;
  message: string;
  anchor_matches_current_chain: boolean;
  current_anchor_hash: string;
}

/** 当前存证链的锚点指纹与环数（空链为 sha256("|0") / total=0）。 */
export interface EvidenceAnchor {
  anchor_hash: string;
  total: number;
}

/** 当前存证链锚点（盖章前/后并排对照用；不落库、不联网）。 */
export function getEvidenceAnchor(novelId: number): Promise<EvidenceAnchor> {
  return api.get<EvidenceAnchor>(`/api/novels/${novelId}/evidence/anchor`);
}

/** 手动盖章：把当前存证链的锚点指纹送 TSA 背书（一次一枚；**绝无自动/定时盖章**）。
 *  空链/TSA 不可用/指纹不符等失败返回 422 中文说明，且不落任何行（本地存证链不受影响）。 */
export function sealEvidenceChain(novelId: number): Promise<EvidenceStamp> {
  return api.post<EvidenceStamp>(`/api/novels/${novelId}/evidence/seal`);
}

/** 该书的盖章记录列表（按盖章先后升序）。 */
export function listEvidenceStamps(novelId: number): Promise<EvidenceStamp[]> {
  return api.get<EvidenceStamp[]>(`/api/novels/${novelId}/evidence/stamps`);
}

/** 回验一条盖章记录：存档 TSR 可解析、messageImprint 与锚点指纹一致，且比对当前链锚点
 *  （anchor_matches_current_chain）。完整 TSA 签名链/证书链校验未做（诚实边界见 EvidencePanel 文案）。 */
export function verifyEvidenceStamp(novelId: number, stampId: number): Promise<EvidenceStampVerify> {
  return api.post<EvidenceStampVerify>(`/api/novels/${novelId}/evidence/stamps/${stampId}/verify`);
}
