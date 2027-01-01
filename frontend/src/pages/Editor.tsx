import { useCallback, useEffect, useMemo, useRef, useState, type CSSProperties, type RefObject } from "react";
import { useNavigate, useParams } from "react-router";
import {
  AlignJustify,
  AlignVerticalJustifyCenter,
  ArrowDown,
  ArrowUp,
  BookMarked,
  BookmarkPlus,
  BookOpen,
  CalendarDays,
  Award,
  Check,
  CheckSquare,
  ChevronRight,
  Palette,
  Download,
  FileText,
  FolderInput,
  FolderPlus,
  Gauge,
  History,
  LibraryBig,
  ListTree,
  Loader2,
  Maximize2,
  Minimize2,
  MoreHorizontal,
  Fish,
  NotebookText,
  PenLine,
  Plus,
  Search,
  Settings,
  Settings2,
  Sparkles,
  Trash2,
  Wand2,
  X,
  List,
  Pilcrow,
  Bold,
  Italic,
  Quote,
  MessageSquareQuote,
  Eraser,
  ShieldAlert,
} from "lucide-react";
import { toast } from "sonner";
import AppShell from "@/components/AppShell";
import AIPanel from "@/components/AIPanel";
import ChapterMetaEditor from "@/components/ChapterMetaEditor";
import ShortcutCheatsheet from "@/components/ShortcutCheatsheet";
import CommandPalette from "@/components/CommandPalette";
import KnowledgeCabinet from "@/components/KnowledgeCabinet";
import IdeaNotes from "@/components/IdeaNotes";
import OutlineBoard from "@/components/OutlineBoard";
import GoalsBadges from "@/components/GoalsBadges";
import FullTextSearch from "@/components/FullTextSearch";
import EditorThemeSettings from "@/components/EditorThemeSettings";
import ExportDialog from "@/components/ExportDialog";
import PolishDialog from "@/components/PolishDialog";
import FormatDialog from "@/components/FormatDialog";
import CensorPanel from "@/components/CensorPanel";
import QualityRadar from "@/components/QualityRadar";
import RecycleBinView, { type RestoredPayload } from "@/components/RecycleBin";
import {
  type EditorTheme,
  GRID_MAX,
  GRID_MIN,
  inPaperMode,
  loadTheme,
  paperMetrics,
} from "@/lib/editorTheme";
import { normalizeParagraph } from "@/lib/punctRules";
import { focusShortcutAction, loadFocusMode, saveFocusMode } from "@/lib/focusMode";
import SnapshotPanel from "@/components/SnapshotPanel";
import HooksPanel from "@/components/HooksPanel";
import TermsPanel from "@/components/TermsPanel";
import TiptapEditor, { type EditorHandle, type OutlineItem } from "@/components/TiptapEditor";
import { useGlobalShortcuts } from "@/hooks/useGlobalShortcuts";
import { POMODORO_WRITE_MIN, usePomodoro } from "@/hooks/usePomodoro";
import { ReferenceDataProvider, type ReferenceData } from "@/contexts/ReferenceDataContext";
import {
  aiAssist,
  api,
  listChapters,
  streamPost,
  updateChapter,
  type AiAssistAction,
  type AIConfig,
  type Character,
  type Chapter,
  type ChapterStatus,
  type DailyStat,
  type Foreshadowing,
  type Novel,
  type SearchResult,
  type Volume,
  type WorldviewEntry,
} from "@/lib/api";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  DropdownMenu,
  DropdownMenuCheckboxItem,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuSub,
  DropdownMenuSubContent,
  DropdownMenuSubTrigger,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Input } from "@/components/ui/input";
import { ScrollArea } from "@/components/ui/scroll-area";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Textarea } from "@/components/ui/textarea";

type SaveState = "saved" | "saving" | "dirty";

/** 字数统计：去标签、去空白（与后端口径一致） */
function stripHtml(html: string): string {
  return html
    .replace(/<\/(p|h[1-4]|li|blockquote|div)>/gi, "\n")
    .replace(/<br\s*\/?>/gi, "\n")
    .replace(/<[^>]+>/g, "")
    .replace(/&nbsp;/g, " ")
    .replace(/&amp;/g, "&")
    .replace(/&lt;/g, "<")
    .replace(/&gt;/g, ">")
    .replace(/&quot;/g, '"')
    .replace(/&#39;/g, "'");
}

// ---------- 字数三口径（与后端 deps.count_words_split 一致） ----------

interface WordSplit {
  /** 中文：CJK 字符数（汉字/假名/谚文，不含标点） */
  cn: number;
  /** English：连续 ASCII 字母单词数 */
  en: number;
  /** 总计：去空白全部字符数（等价于 countWords） */
  total: number;
}

const CJK_RE = /[\u4e00-\u9fff\u3040-\u309f\u30a0-\u30ff\uac00-\ud7af]/g;

function splitWords(html: string): WordSplit {
  const plain = stripHtml(html);
  const cn = (plain.match(CJK_RE) ?? []).length;
  const en = (plain.match(/\b[A-Za-z]+\b/g) ?? []).length;
  const total = plain.replace(/\s/g, "").length;
  return { cn, en, total };
}

/** 章节对象 → 三口径字数（优先用后端 word_count_split，缺失时本地计算） */
function chapterToSplit(c: Chapter): WordSplit {
  const s = c.word_count_split;
  if (s) return { cn: s.cjk, en: s.en, total: s.total };
  return splitWords(c.content ?? "");
}

// ---------- 排版与标点 ----------

/** 半角标点 → 全角映射 */
function fmtDate(d: Date): string {
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

// ---------- 写作排版偏好 ----------

type TypoFontSize = "sm" | "md" | "lg";
type TypoLineHeight = "compact" | "normal" | "loose";
type TypoWidth = "std" | "wide" | "full";

type FormatAction = "bold" | "italic" | "quote" | "clear" | "wrapq";

type TypoIndent = "none" | "two";
type TypoParaSpacing = "tight" | "normal" | "loose";
type TypoAlign = "left" | "justify";

interface Typography {
  fontSize: TypoFontSize;
  lineHeight: TypoLineHeight;
  width: TypoWidth;
  /** 首行缩进：两字符（中文惯例）/ 不缩进 */
  paraIndent: TypoIndent;
  /** 段间距 */
  paraSpacing: TypoParaSpacing;
  /** 对齐：左对齐 / 两端对齐 */
  align: TypoAlign;
}

/** 常用中文标点（含成对标点的左右两半；点击插入光标处） */
const PUNCTUATIONS: { mark: string; label: string }[] = [
  { mark: "，", label: "逗号" },
  { mark: "。", label: "句号" },
  { mark: "、", label: "顿号" },
  { mark: "？", label: "问号" },
  { mark: "！", label: "叹号" },
  { mark: "：", label: "冒号" },
  { mark: "；", label: "分号" },
  { mark: "“”", label: "双引号" },
  { mark: "‘’", label: "单引号" },
  { mark: "（）", label: "圆括号" },
  { mark: "《》", label: "书名号" },
  { mark: "【】", label: "方头括号" },
  { mark: "——", label: "破折号" },
  { mark: "……", label: "省略号" },
  { mark: "·", label: "间隔号" },
  { mark: "～", label: "波浪号" },
];

const DEFAULT_TYPOGRAPHY: Typography = {
  fontSize: "md",
  lineHeight: "normal",
  width: "std",
  paraIndent: "two",
  paraSpacing: "normal",
  align: "left",
};

/** 首行缩进档位 → --bd-para-indent */
const PARA_INDENT_VAR: Record<TypoIndent, string> = { none: "0", two: "2em" };
/** 段间距档位 → --bd-para-spacing */
const PARA_SPACING_VAR: Record<TypoParaSpacing, string> = { tight: "0.25em", normal: "0.55em", loose: "1.1em" };

/** 字号档位 → --bd-font-size */
const FONT_SIZE_VAR: Record<TypoFontSize, string> = { sm: "1rem", md: "1.0625rem", lg: "1.25rem" };
/** 行距档位 → --bd-line-height */
const LINE_HEIGHT_VAR: Record<TypoLineHeight, string> = { compact: "1.8", normal: "2.05", loose: "2.4" };
/** 页宽档位 → 写作卡片容器类名 */
const WIDTH_CLASS: Record<TypoWidth, string> = { std: "max-w-3xl", wide: "max-w-5xl", full: "max-w-none" };

/** 枚举字段校验：非法值回退默认档位 */
function pickEnum<T extends string>(value: unknown, allowed: readonly T[], fallback: T): T {
  return typeof value === "string" && (allowed as readonly string[]).includes(value) ? (value as T) : fallback;
}

/** 从 localStorage 读取排版偏好（JSON 解析失败或字段非法时回退默认值） */
function loadTypography(): Typography {
  try {
    const raw = localStorage.getItem("beidou_typography");
    if (!raw) return DEFAULT_TYPOGRAPHY;
    const parsed = JSON.parse(raw) as Record<string, unknown>;
    return {
      fontSize: pickEnum(parsed.fontSize, ["sm", "md", "lg"], DEFAULT_TYPOGRAPHY.fontSize),
      lineHeight: pickEnum(parsed.lineHeight, ["compact", "normal", "loose"], DEFAULT_TYPOGRAPHY.lineHeight),
      width: pickEnum(parsed.width, ["std", "wide", "full"], DEFAULT_TYPOGRAPHY.width),
      paraIndent: pickEnum(parsed.paraIndent, ["none", "two"], DEFAULT_TYPOGRAPHY.paraIndent),
      paraSpacing: pickEnum(parsed.paraSpacing, ["tight", "normal", "loose"], DEFAULT_TYPOGRAPHY.paraSpacing),
      align: pickEnum(parsed.align, ["left", "justify"], DEFAULT_TYPOGRAPHY.align),
    };
  } catch {
    return DEFAULT_TYPOGRAPHY;
  }
}

function heatColor(words: number, goal: number): string {
  if (words <= 0) return "bg-muted";
  const target = goal > 0 ? goal : 2000;
  const ratio = words / target;
  if (ratio < 0.5) return "bg-primary/25";
  if (ratio < 1) return "bg-primary/55";
  if (ratio < 1.5) return "bg-primary/80";
  return "bg-primary";
}

/** GitHub 风格码字热力图：近 15 周，每格一天，颜色深浅按当日字数/目标比例 */
function WritingHeatmap({ stats, goal }: { stats: DailyStat[]; goal: number }) {
  const map = new Map(stats.map((s) => [s.date, s.words]));
  const today = new Date();
  const start = new Date(today);
  start.setDate(start.getDate() - (15 * 7 - 1));
  start.setDate(start.getDate() - ((start.getDay() + 6) % 7)); // 对齐到周一
  const cells: { date: string; words: number }[] = [];
  for (let d = new Date(start); d <= today; d.setDate(d.getDate() + 1)) {
    const key = fmtDate(d);
    cells.push({ date: key, words: map.get(key) ?? 0 });
  }
  return (
    <div className="grid grid-flow-col grid-rows-7 justify-start gap-[3px]">
      {cells.map((c) => (
        <div
          key={c.date}
          title={`${c.date} · ${c.words.toLocaleString()} 字`}
          className={`h-2.5 w-2.5 rounded-[3px] ${heatColor(c.words, goal)}`}
        />
      ))}
    </div>
  );
}

export default function Editor() {
  const { id } = useParams<{ id: string }>();
  const novelId = Number(id);
  const navigate = useNavigate();

  const [novel, setNovel] = useState<Novel | null>(null);
  const [chapters, setChapters] = useState<Chapter[]>([]);
  const [volumes, setVolumes] = useState<Volume[]>([]);
  const [activeId, setActiveId] = useState<number | null>(null);
  const [activeContent, setActiveContent] = useState<string | null>(null);
  const [saveState, setSaveState] = useState<SaveState>("saved");
  const [aiOpen, setAiOpen] = useState(true);
  const [focus, setFocus] = useState(() => loadFocusMode());
  const [mobileNav, setMobileNav] = useState(false);  // 移动端目录抽屉
  const [punctOpen, setPunctOpen] = useState(false);  // 标点符号快捷栏
  const [collapsedVols, setCollapsedVols] = useState<Set<number>>(new Set());

  // 章节列表状态过滤："all" 表示不过滤；"draft"/"writing"/"done" 调 GET ?status=... 拉服务端过滤后的列表
  const [statusFilter, setStatusFilter] = useState<"all" | ChapterStatus>("all");

  // 章内标题大纲面板（按章节归属存储：切章后旧章条目派生为空，天然失效）
  const [outlineOpen, setOutlineOpen] = useState(false);
  const [outline, setOutline] = useState<{ chapterId: number | null; items: OutlineItem[] }>({
    chapterId: null,
    items: [],
  });
  // 打字机模式（思源式：文末垫半屏空白 + 光标偏离中线超阈值才回中）
  const [typewriter, setTypewriter] = useState(
    () => localStorage.getItem("beidou_typewriter") === "1"
  );
  // 写作排版偏好（字号 / 行距 / 页宽），持久化于 localStorage["beidou_typography"]
  const [typo, setTypo] = useState<Typography>(loadTypography);

  // A1 本章字数目标（每小说一个，localStorage beidou:chapter-goal:{novelId}；0=未设）
  const [chapterGoal, setChapterGoal] = useState<number>(0);
  useEffect(() => {
    setChapterGoal(Number(localStorage.getItem(`beidou:chapter-goal:${novelId}`) || "0"));
  }, [novelId]);
  const saveChapterGoal = useCallback(
    (v: number) => {
      setChapterGoal(v);
      if (v > 0) localStorage.setItem(`beidou:chapter-goal:${novelId}`, String(v));
      else localStorage.removeItem(`beidou:chapter-goal:${novelId}`);
    },
    [novelId]
  );

  // 对话框
  const [chDialog, setChDialog] = useState<{ volumeId: number | null } | null>(null);
  const [chTitle, setChTitle] = useState("");
  const [renaming, setRenaming] = useState<Chapter | null>(null);
  const [renameValue, setRenameValue] = useState("");
  const [volDialog, setVolDialog] = useState<{ id: number | null } | null>(null);
  const [volTitle, setVolTitle] = useState("");

  // 写作状态栏统计（今日字数以服务端统计为基准，本地输入实时累加）
  const [liveWords, setLiveWords] = useState(0);
  // 三口径字数（中文/English/总计），与 liveWords（=total）同步维护
  const [liveSplit, setLiveSplit] = useState<WordSplit>({ cn: 0, en: 0, total: 0 });
  // 状态栏字数口径：total → cn → split 循环，localStorage beidou:wordcount-mode
  const [wordMode, setWordMode] = useState<"total" | "cn" | "split">(() => {
    const v = localStorage.getItem("beidou:wordcount-mode");
    return v === "cn" || v === "split" ? v : "total";
  });
  const cycleWordMode = useCallback(() => {
    setWordMode((prev) => {
      const next = prev === "total" ? "cn" : prev === "cn" ? "split" : "total";
      localStorage.setItem("beidou:wordcount-mode", next);
      return next;
    });
  }, []);
  // 输入时自动转标点开关，localStorage beidou:auto-punct
  const [autoPunct, setAutoPunct] = useState(() => localStorage.getItem("beidou:auto-punct") === "1");
  const toggleAutoPunct = useCallback(() => {
    setAutoPunct((prev) => {
      const next = !prev;
      localStorage.setItem("beidou:auto-punct", next ? "1" : "0");
      return next;
    });
  }, []);
  // 常用词面板
  const [termsOpen, setTermsOpen] = useState(false);
  // 钩子库面板（批次六 c5）：开场钩/断章钩/结尾留扣素材，插入光标处
  const [hooksOpen, setHooksOpen] = useState(false);
  // 一键排版预览层（批次六 c3）：先 dry_run 预览，确认后再应用落库
  const [formatOpen, setFormatOpen] = useState(false);
  // 敏感词检测面板（批次六 c7）：发布前自检 + 词库/白名单管理
  const [censorOpen, setCensorOpen] = useState(false);
  const [reformatting, setReformatting] = useState(false);
  const [todayWords, setTodayWords] = useState(0);
  const [sessionChars, setSessionChars] = useState(0);
  const sessionStart = useRef(Date.now());
  const prevWords = useRef(0);

  // 码字日历
  const [statsOpen, setStatsOpen] = useState(false);
  const [statsList, setStatsList] = useState<DailyStat[]>([]);
  const [goalInput, setGoalInput] = useState("");

  // 全书查找替换
  const [searchOpen, setSearchOpen] = useState(false);
  const [searchQ, setSearchQ] = useState("");
  const [searching, setSearching] = useState(false);
  const [searchResults, setSearchResults] = useState<SearchResult[] | null>(null);
  const [searchTotal, setSearchTotal] = useState(0);
  const [replaceWith, setReplaceWith] = useState("");
  const [replacing, setReplacing] = useState(false);
  const [reloadTick, setReloadTick] = useState(0); // 替换后强制重载编辑器

  // 章内搜索替换（浮动条，Ctrl/Cmd+F 打开）
  const [inSearchOpen, setInSearchOpen] = useState(false);
  const [inSearchQ, setInSearchQ] = useState("");
  const [inSearchReplace, setInSearchReplace] = useState("");
  const [inSearchIdx, setInSearchIdx] = useState(-1); // 当前命中序号；-1 = 未定位
  const [inSearchTotal, setInSearchTotal] = useState(0);

  // 大章节拆分
  const [splitting, setSplitting] = useState(false);
  // 编辑器 AI 助手（续写 / 润色 / 头脑风暴）
  const [aiAssistOpen, setAiAssistOpen] = useState(false);

  // 章节快照（面板 + 手动存稿点 Dialog）
  const [snapshotOpen, setSnapshotOpen] = useState(false);
  const [saveSnapshotOpen, setSaveSnapshotOpen] = useState(false);
  const [snapshotLabel, setSnapshotLabel] = useState("");
  const [savingSnapshot, setSavingSnapshot] = useState(false);

  const editorRef = useRef<EditorHandle | null>(null);
  // 写作区最外层容器（挂排版 CSS 变量 + Ctrl/Cmd+滚轮监听）
  const writingAreaRef = useRef<HTMLDivElement | null>(null);
  const saveTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  // 待保存内容与章节号绑成原子对象：flushSave 只认这里的 chapterId，绝不读 activeIdRef。
  // 这样即便切章后 activeIdRef 已指向新章，旧章未存正文也只会 PUT 回它自己的章节号，
  // 从根本上杜绝「B 章 id + A 章正文」的串章覆盖 / 丢稿事故（P0-2）。
  const pendingSave = useRef<{ chapterId: number; html: string } | null>(null);
  const activeIdRef = useRef<number | null>(null);
  activeIdRef.current = activeId;

  // flushSave / onEditorUpdate 必须声明在下面「初始加载 effect」之前，好让该 effect 的 deps 合法引用 flushSave
  // （否则触发 TS2448 使用前声明）。两者皆为无副作用的 useCallback，上移不改变行为，也不破坏 hook 调用顺序一致性。
  // 返回是否「已落盘」（无待存内容时也算成功）。调用方需要区分成败时必须读这个返回值：
  // 失败时本函数只 toast、不抛错，`await flushSave()` 之后照常往下走就等于「拿旧正文干活」
  // （c3 返工修的 M4：保存失败还开排版预览 → 预览读的是旧内容，用户点应用会把未保存的最新
  // 正文 discardPendingEdits 掉 = 静默丢稿）。
  const flushSave = useCallback(async (): Promise<boolean> => {
    // 只认 pendingSave 里绑定的 chapterId —— 不再读 activeIdRef。
    // 切章时 activeIdRef 已指向新章，读它就会把旧章正文发去新章 id（串章事故病根）。
    const pending = pendingSave.current;
    if (pending === null) return true;
    const { chapterId, html } = pending;
    pendingSave.current = null;
    setSaveState("saving");
    try {
      const updated = await updateChapter(novelId, chapterId, { content: html });
      setChapters((prev) =>
        prev.map((c) => (c.id === chapterId ? { ...c, word_count: updated.word_count } : c))
      );
      // 指示灯守卫（残余1）：仅当用户仍停留在本次 PUT 的章节时，才把指示灯置为"已保存"。
      // 否则旧章的慢 PUT 迟到返回时，会把用户已切入的新章真实状态（dirty）盖成"已保存"，
      // 误导用户以为已安全、关页即丢稿。⚠ 守卫只作用于指示灯；PUT 目标始终用 pending 里的
      // chapterId（P0-2 病根修复，绝不动摇）。
      if (activeIdRef.current === chapterId) setSaveState("saved");
      return true;
    } catch {
      // 失败重试（残余1）：本次待存内容已被消费（pendingSave 置 null）。若期间没有产生更新的
      // 待存内容（pendingSave 仍为 null），把它写回，让下一次 flushSave（下次击键或切章）重试
      // 同一 {chapterId, html}；若已有更新的 pendingSave，则不覆盖它（保留最新章节的待存内容）。
      if (pendingSave.current === null) {
        pendingSave.current = { chapterId, html };
      }
      if (activeIdRef.current === chapterId) setSaveState("dirty");
      toast.error("自动保存失败，请检查网络");
      return false;
    }
  }, [novelId]);

  const onEditorUpdate = useCallback(
    (html: string) => {
      // 击键这一刻，当前编辑器实例仍归属旧章，activeIdRef.current 就是旧章 id
      // （TiptapEditor key=`${activeId}:${reloadTick}` 按章重挂载，旧实例已销毁、onUpdate 不跨章派发）。
      // 把正文与章节号在同一时刻绑死，flushSave 之后无论何时执行都能落到正确章节。
      const chapterId = activeIdRef.current;
      pendingSave.current = chapterId === null ? null : { chapterId, html };
      setSaveState("dirty");
      // 写作统计
      const split = splitWords(html);
      const words = split.total;
      setLiveSplit(split);
      const delta = words - prevWords.current;
      if (delta > 0) {
        prevWords.current = words;
        setSessionChars((s) => s + delta);
        setTodayWords((t) => t + delta);
      } else {
        prevWords.current = words;
      }
      setLiveWords(words);
      if (saveTimer.current) clearTimeout(saveTimer.current);
      saveTimer.current = setTimeout(() => void flushSave(), 1200);
    },
    [flushSave]
  );

  /**
   * 拉取章节列表。
   * - 默认按 statusFilter 过滤；statusFilter 变化时需要刷新（通过显式传入参数触发）
   * - 列表过滤会改变 chapters 内容；调用方负责协调 activeId
   */
  const loadChapters = useCallback(
    async (filter: "all" | ChapterStatus = statusFilter) => {
      const list = await listChapters(
        novelId,
        filter === "all" ? {} : { status: filter }
      );
      setChapters(list);
      return list;
    },
    [novelId, statusFilter]
  );

  const loadVolumes = useCallback(async () => {
    const list = await api.get<Volume[]>(`/api/novels/${novelId}/volumes`);
    setVolumes(list);
    return list;
  }, [novelId]);

  useEffect(() => {
    (async () => {
      try {
        const [n, list] = await Promise.all([
          api.get<Novel>(`/api/novels/${novelId}`),
          loadChapters(),
          loadVolumes(),
        ]);
        setNovel(n);
        // 重置 activeId 前先落盘上一章未存内容，防止串章（初始化时 pendingSave 为 null，是安全 no-op；
        // 真正的兜底是切章 cleanup 与 handleStatusFilterChange，此处保持"所有 setActiveId 前先 flush"的不变式）。
        await flushSave();
        if (list.length > 0) setActiveId(list[0].id);
        // 今日已写字数以服务端统计为准
        api
          .get<DailyStat[]>(`/api/novels/${novelId}/stats/daily?days=1`)
          .then((s) => setTodayWords(s[0]?.words ?? 0))
          .catch(() => {});
      } catch (err) {
        toast.error(err instanceof Error ? err.message : "加载失败");
        navigate("/");
      }
    })();
  }, [novelId, loadChapters, loadVolumes, navigate, flushSave]);

  // 加载当前章节正文
  useEffect(() => {
    if (activeId === null) {
      setActiveContent(null);
      return;
    }
    setActiveContent(null);
    api
      .get<Chapter>(`/api/novels/${novelId}/chapters/${activeId}`)
      .then((c) => {
        if (activeIdRef.current === activeId) {
          setActiveContent(c.content ?? "");
          setLiveWords(c.word_count);
          setLiveSplit(chapterToSplit(c));
          prevWords.current = c.word_count;
          setSaveState("saved");
        }
      })
      .catch((err) => toast.error(err instanceof Error ? err.message : "章节加载失败"));
  }, [activeId, novelId]);

  // 切章/离开前强制保存
  useEffect(() => {
    return () => {
      if (saveTimer.current) clearTimeout(saveTimer.current);
      void flushSave();
    };
  }, [flushSave, activeId]);

  // 专注模式 Esc 退出
  useEffect(() => {
    if (!focus) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setFocus(false);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [focus]);

  // 专注模式状态持久（刷新不忘；口径同 beidou_typewriter 的 "1"/"0"）
  useEffect(() => {
    saveFocusMode(focus);
  }, [focus]);

  // 快捷键：速查面板状态（? 打开 / Esc 关闭）
  const [cheatsheetOpen, setCheatsheetOpen] = useState(false);

  // 番茄钟
  const pomodoro = usePomodoro({ novelId });

  // 命令面板：state + AI 配置（命令面板要列出可切换的配置）
  const [cmdOpen, setCmdOpen] = useState(false);
  const [aiConfigs, setAiConfigs] = useState<AIConfig[]>([]);
  useEffect(() => {
    api.get<AIConfig[]>("/api/ai/configs").then(setAiConfigs).catch(() => setAiConfigs([]));
  }, []);

  // 右栏面板：AI / 知识舱 切换
  const [rightTab, setRightTab] = useState<"ai" | "knowledge">("ai");

  // 大纲卡片视图（Scrivener 风格）
  const [boardOpen, setBoardOpen] = useState(false);

  // 写作仪表盘（连击 + 徽章）
  const [goalsOpen, setGoalsOpen] = useState(false);

  // 全书搜索（FTS5 / Ctrl+Alt+F）
  const [ftsOpen, setFtsOpen] = useState(false);

  // 写作区主题（横线 + 背景图）
  const [theme, setTheme] = useState<EditorTheme>(() => loadTheme());
  const [themeOpen, setThemeOpen] = useState(false);

  // 稿纸格模式：字号与行高由「格边长」吸附（一字一格、正方形格）。
  // 注意这里只影响**渲染**，不改写用户存的排版偏好——切回「跟随文字」立刻还原。
  const paperMode = inPaperMode(theme);
  const paperM = paperMetrics(theme.gridSize);
  const fontVar = paperMode ? `${paperM.fontSize}px` : FONT_SIZE_VAR[typo.fontSize];
  const lineHeightRatio = paperMode ? paperM.lineHeight : LINE_HEIGHT_VAR[typo.lineHeight];
  const lineBoxVar = paperMode
    ? `${paperM.lineBox}px`
    : "calc(var(--bd-font-size) * var(--bd-line-height))";

  // 废纸篓
  const [recycleOpen, setRecycleOpen] = useState(false);

  // B4 自定义导出
  const [exportDialogOpen, setExportDialogOpen] = useState(false);

  // B3 章节多选批量操作
  const [batchMode, setBatchMode] = useState(false);
  const [batchPicked, setBatchPicked] = useState<Set<number>>(new Set());

  // B1 品质雷达
  const [qualityOpen, setQualityOpen] = useState(false);
  const [qualityText, setQualityText] = useState("");

  // B5 AI 润色（单章 dialog / 批量串行）
  const [polishChapter, setPolishChapter] = useState<Chapter | null>(null);
  const [batchPolishing, setBatchPolishing] = useState(false);
  function toggleBatchPick(id: number) {
    setBatchPicked((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }
  async function runBatch(action: "delete" | "move" | "status", extra?: { volume_id?: number | null; status?: string }) {
    if (batchPicked.size === 0) return;
    if (action === "delete" && !window.confirm(`批量删除 ${batchPicked.size} 章？会进废纸篓，30 天内可恢复。`)) return;
    try {
      // 批量操作前先落盘当前章未存内容：若当前章被删，进废纸篓的才是最新正文；也避免随后 activeId 跳变遗留串章。
      await flushSave();
      await api.post(`/api/novels/${novelId}/chapters/batch`, {
        action,
        chapter_ids: Array.from(batchPicked),
        ...extra,
      });
      toast.success(`已处理 ${batchPicked.size} 章`);
      setBatchPicked(new Set());
      setBatchMode(false);
      await Promise.all([loadChapters(), loadVolumes()]);
      // 如果删掉了当前章节，跳到第一章
      if (action === "delete" && activeId !== null && batchPicked.has(activeId)) {
        const list = await api.get<Chapter[]>(`/api/novels/${novelId}/chapters`);
        setActiveId(list[0]?.id ?? null);
      }
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "批量操作失败");
    }
  }

  // B5 批量润色：逐章串行流式生成 + 自动写回（原文走服务端 auto 快照兜底）
  async function runBatchPolish() {
    if (batchPicked.size === 0 || batchPolishing) return;
    const targets = chapters.filter((c) => batchPicked.has(c.id) && c.word_count >= 20);
    if (targets.length === 0) {
      toast.error("选中章节都太短，无需润色");
      return;
    }
    if (
      !window.confirm(
        `将对 ${targets.length} 章逐章 AI 润色并直接替换正文（每章原文自动快照可恢复）。\n` +
          `约消耗 ${Math.round((targets.reduce((s, c) => s + c.word_count, 0) * 2) / 1000)}k tokens，确定继续？`
      )
    )
      return;
    setBatchPolishing(true);
    let done = 0;
    let failed = 0;
    for (const c of targets) {
      try {
        let output = "";
        await streamPost("/api/ai/action/polish", { novel_id: novelId, chapter_id: c.id }, (chunk) => {
          output += chunk;
        });
        if (!output.trim()) throw new Error("空输出");
        const html = output
          .split(/\n{2,}/)
          .map((p) => p.trim())
          .filter(Boolean)
          .map((p) => `<p>${p.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/\n/g, "<br>")}</p>`)
          .join("");
        await api.put(`/api/novels/${novelId}/chapters/${c.id}`, { content: html });
        done++;
        toast.success(`润色 ${done}/${targets.length}：${c.display_title}`);
      } catch {
        failed++;
        toast.error(`润色失败：${c.display_title}`);
      }
    }
    setBatchPolishing(false);
    setBatchPicked(new Set());
    setBatchMode(false);
    await loadChapters();
    // 当前章被润色过则刷新编辑器内容
    if (activeId !== null && targets.some((c) => c.id === activeId)) {
      const fresh = await api.get<Chapter>(`/api/novels/${novelId}/chapters/${activeId}`);
      setActiveContent(fresh.content ?? null);
    }
    toast.success(`批量润色完成：成功 ${done}，失败 ${failed}`);
  }

  // B5 单章润色应用后：刷新列表 + 当前章内容
  async function handlePolishApplied(chapterId: number, newHtml: string) {
    await loadChapters();
    if (chapterId === activeId) setActiveContent(newHtml);
  }

  // 块引用数据：人物 / 设定 / 伏笔，供编辑器 chip 浮卡预览
  const [refData, setRefData] = useState<ReferenceData>({
    characters: [],
    settings: [],
    foreshadows: [],
  });
  useEffect(() => {
    if (!novelId) return;
    let cancelled = false;
    Promise.all([
      api
        .get<Character[]>(`/api/novels/${novelId}/characters`)
        .catch(() => [] as Character[]),
      api
        .get<WorldviewEntry[]>(`/api/novels/${novelId}/worldview`)
        .catch(() => [] as WorldviewEntry[]),
      api
        .get<Foreshadowing[]>(`/api/novels/${novelId}/foreshadowings`)
        .catch(() => [] as Foreshadowing[]),
    ]).then(([characters, settings, foreshadows]) => {
      if (!cancelled) setRefData({ characters, settings, foreshadows });
    });
    return () => {
      cancelled = true;
    };
  }, [novelId]);

  // 全局快捷键注册。allowInEditable 列出在编辑元素聚焦时仍可触发的（? 用于随时呼出速查）
  useGlobalShortcuts(
    {
      "?": () => setCheatsheetOpen(true),
      "ctrl+k": () => setCmdOpen(true),
      "ctrl+s": (e) => {
        e.preventDefault();
        void flushSave();
      },
      "ctrl+f": (e) => {
        e.preventDefault();
        openInSearch();
      },
      "meta+f": (e) => {
        e.preventDefault();
        openInSearch();
      },
      "ctrl+shift+t": () => toggleTypewriter(),
      "ctrl+shift+f": (e) => {
        e.preventDefault();
        // 专注模式接管 Ctrl+Shift+F：已专注 → 退出；全文搜索开着 → 先关弹窗；否则进入（进入前强制保存，与按钮一致）
        const action = focusShortcutAction({ focus, fullTextOpen: ftsOpen });
        if (action === "exit-focus") {
          setFocus(false);
        } else if (action === "close-fulltext") {
          setFtsOpen(false);
        } else {
          void flushSave();
          setFocus(true);
        }
      },
      "ctrl+alt+f": (e) => {
        e.preventDefault();
        // 全文搜索原挂在 Ctrl+Shift+F，专注模式接管后挪到此处
        setFtsOpen(true);
      },
      f11: (e) => {
        e.preventDefault();
        setFocus((v) => !v);
      },
      escape: () => {
        // 优先关弹窗，再退专注
        if (inSearchOpen) closeInSearch();
        else if (cheatsheetOpen) setCheatsheetOpen(false);
        else if (cmdOpen) setCmdOpen(false);
        else if (focus) setFocus(false);
      },
    },
    { allowInEditable: ["?", "ctrl+shift+f", "ctrl+alt+f", "ctrl+f", "meta+f"] }
  );

  // ---------- 大纲 / 打字机 / 排版偏好 ----------

  // 仅展示当前章节的大纲：编辑器重挂载后 onOutlineChange 会重新上报，
  // 归属校验可避免 300ms 去抖窗口内点到上一章的标题位置（纯派生，无需清理副作用）
  const outlineItems = outline.chapterId === activeId ? outline.items : [];

  const handleOutlineChange = useCallback(
    (items: OutlineItem[]) => setOutline({ chapterId: activeIdRef.current, items }),
    []
  );

  const toggleTypewriter = useCallback(() => setTypewriter((prev) => !prev), []);

  // 打字机开关写回 localStorage
  useEffect(() => {
    localStorage.setItem("beidou_typewriter", typewriter ? "1" : "0");
  }, [typewriter]);

  // 更新一组排版档位并写回 localStorage
  const patchTypo = useCallback(
    <K extends keyof Typography>(key: K, value: Typography[K]) =>
      setTypo((prev) => ({ ...prev, [key]: value })),
    []
  );

  // 排版变更统一写回 localStorage（单一出口，避免各入口重复落盘逻辑）
  useEffect(() => {
    localStorage.setItem("beidou_typography", JSON.stringify(typo));
  }, [typo]);

  // 彩蛋：写作区 Ctrl/Cmd + 滚轮 快速调整字号档位（preventDefault 阻止浏览器缩放）
  useEffect(() => {
    const el = writingAreaRef.current;
    if (!el) return;
    const onWheel = (e: WheelEvent) => {
      if (!(e.ctrlKey || e.metaKey)) return;
      e.preventDefault();
      setTypo((prev) => {
        const order: TypoFontSize[] = ["sm", "md", "lg"];
        const step = e.deltaY < 0 ? 1 : -1; // 上滚放大、下滚缩小
        const idx = Math.min(order.length - 1, Math.max(0, order.indexOf(prev.fontSize) + step));
        return order[idx] === prev.fontSize ? prev : { ...prev, fontSize: order[idx] };
      });
    };
    el.addEventListener("wheel", onWheel, { passive: false });
    return () => el.removeEventListener("wheel", onWheel);
  }, []);
  // 稿纸格模式下同上快捷键改「格边长」：此时字号由格子决定，改字号档位没有视觉效果
  useEffect(() => {
    const el = writingAreaRef.current;
    if (!el || !paperMode) return;
    const onWheel = (e: WheelEvent) => {
      if (!(e.ctrlKey || e.metaKey)) return;
      e.preventDefault();
      const step = e.deltaY < 0 ? 1 : -1;
      setTheme((prev) => ({
        ...prev,
        gridSize: Math.min(GRID_MAX, Math.max(GRID_MIN, prev.gridSize + step)),
      }));
    };
    el.addEventListener("wheel", onWheel, { passive: false });
    return () => el.removeEventListener("wheel", onWheel);
  }, [paperMode]);

  const totalWords = useMemo(
    () => chapters.reduce((sum, c) => sum + c.word_count, 0),
    [chapters]
  );

  // 卷 → 章节 分组（chapters 已由后端排好序并带 number）
  const groups = useMemo(() => {
    const byVol = new Map<number | null, Chapter[]>();
    for (const c of chapters) {
      const list = byVol.get(c.volume_id) ?? [];
      list.push(c);
      byVol.set(c.volume_id, list);
    }
    return byVol;
  }, [chapters]);

  const activeChapter = chapters.find((c) => c.id === activeId) ?? null;

  // ---------- 章节操作 ----------

  async function createChapter() {
    if (!chDialog) return;
    try {
      const chapter = await api.post<Chapter>(`/api/novels/${novelId}/chapters`, {
        title: chTitle.trim(),
        volume_id: chDialog.volumeId,
      });
      setChDialog(null);
      setChTitle("");
      await Promise.all([loadChapters(), loadVolumes()]);
      void flushSave(); // 切到新章前先落盘上一章未存内容，防止串章
      setActiveId(chapter.id);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "创建失败");
    }
  }

  async function deleteChapter(chapter: Chapter) {
    if (!window.confirm(`删除「${chapter.display_title}」？正文将一并删除。`)) return;
    try {
      // 删除前先落盘当前章未存内容：若删的正是当前章，进废纸篓归档的才是最新正文；也避免 activeId 跳变串章。
      await flushSave();
      await api.delete(`/api/novels/${novelId}/chapters/${chapter.id}`);
      const list = await loadChapters();
      void loadVolumes();
      if (activeId === chapter.id) setActiveId(list[0]?.id ?? null);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "删除失败");
    }
  }

  async function moveChapter(chapter: Chapter, dir: -1 | 1) {
    const group = groups.get(chapter.volume_id) ?? [];
    const index = group.findIndex((c) => c.id === chapter.id);
    const target = index + dir;
    if (target < 0 || target >= group.length) return;
    const ordered = [...group];
    [ordered[index], ordered[target]] = [ordered[target], ordered[index]];
    try {
      await api.post(`/api/novels/${novelId}/chapters/reorder`, {
        volume_id: chapter.volume_id,
        ordered_ids: ordered.map((c) => c.id),
      });
      await loadChapters();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "排序失败");
    }
  }

  async function moveToVolume(chapter: Chapter, volumeId: number | null) {
    try {
      await updateChapter(novelId, chapter.id, { volume_id: volumeId });
      await Promise.all([loadChapters(), loadVolumes()]);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "移动失败");
    }
  }

  async function renameChapter() {
    if (!renaming) return;
    try {
      await updateChapter(novelId, renaming.id, { title: renameValue.trim() });
      setRenaming(null);
      void loadChapters();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "重命名失败");
    }
  }

  // ---------- 章节 status / tags 即时编辑 ----------

  /**
   * 状态改动：乐观更新本地 + 即时 PUT，失败回滚并提示。
   * 不刷新列表的原因：本地已同步，避免列表重排造成的选中跳动。
   */
  async function changeChapterStatus(chapterId: number, newStatus: ChapterStatus) {
    const before = chapters.find((c) => c.id === chapterId);
    if (!before || before.status === newStatus) return;
    setChapters((prev) =>
      prev.map((c) => (c.id === chapterId ? { ...c, status: newStatus } : c))
    );
    try {
      await updateChapter(novelId, chapterId, { status: newStatus });
    } catch (err) {
      // 回滚
      setChapters((prev) =>
        prev.map((c) => (c.id === chapterId ? { ...c, status: before.status } : c))
      );
      toast.error(err instanceof Error ? err.message : "状态更新失败");
    }
  }

  /** 标签改动：同上模式，乐观更新 + 失败回滚 */
  async function changeChapterTags(chapterId: number, newTags: string[]) {
    const before = chapters.find((c) => c.id === chapterId);
    if (!before) return;
    const same =
      before.tags.length === newTags.length &&
      before.tags.every((t, i) => t === newTags[i]);
    if (same) return;
    setChapters((prev) =>
      prev.map((c) => (c.id === chapterId ? { ...c, tags: newTags } : c))
    );
    try {
      await updateChapter(novelId, chapterId, { tags: newTags });
    } catch (err) {
      setChapters((prev) =>
        prev.map((c) => (c.id === chapterId ? { ...c, tags: before.tags } : c))
      );
      toast.error(err instanceof Error ? err.message : "标签更新失败");
    }
  }

  /**
   * status 过滤 tabs 切换：拉到过滤后的列表，并把 activeId 限制在新列表内。
   * 若当前章节被过滤掉，把 activeId 切到过滤后列表的第一项（保持写作区不空白）。
   */
  async function handleStatusFilterChange(next: "all" | ChapterStatus) {
    // 过滤 tab 切换会让当前章可能被过滤掉、activeId 跳变；先落盘未存内容防串章。
    void flushSave();
    setStatusFilter(next);
    const list = await listChapters(
      novelId,
      next === "all" ? {} : { status: next }
    );
    setChapters(list);
    if (activeId !== null && !list.some((c) => c.id === activeId)) {
      setActiveId(list[0]?.id ?? null);
    }
  }

  // ---------- 章节快照 ----------

  /** 打开「保存存稿点」Dialog 前先 flushSave，避免未落盘内容被快照忽略 */
  function openSaveSnapshotDialog() {
    if (activeId === null) {
      toast.error("请先选择章节");
      return;
    }
    void flushSave();
    setSnapshotLabel("");
    setSaveSnapshotOpen(true);
  }

  async function submitSaveSnapshot() {
    if (activeId === null) return;
    setSavingSnapshot(true);
    try {
      // 先把最新内容落盘，确保快照拿到的是当前编辑器状态
      await flushSave();
      await api.post(`/api/novels/${novelId}/chapters/${activeId}/snapshots`, {
        label: snapshotLabel.trim() || undefined,
      });
      toast.success("已保存存稿点");
      setSaveSnapshotOpen(false);
      setSnapshotLabel("");
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "保存存稿点失败");
    } finally {
      setSavingSnapshot(false);
    }
  }

  /** 行内格式动作：作用于选区；无选区时作用于当前段落 */
  function runFormat(action: FormatAction) {
    const ed = editorRef.current?.getEditor();
    if (!ed || ed.isDestroyed) return;
    switch (action) {
      case "bold":
        ed.chain().focus().toggleBold().run();
        return;
      case "italic":
        ed.chain().focus().toggleItalic().run();
        return;
      case "quote":
        ed.chain().focus().toggleBlockquote().run();
        return;
      case "clear":
        ed.chain().focus().unsetAllMarks().clearNodes().run();
        return;
      case "wrapq": {
        const { from, to, empty } = ed.state.selection;
        if (empty) {
          // 无选区：给整段加引号（对话段落常见需求）
          const $from = ed.state.doc.resolve(from);
          const paraFrom = $from.start();
          const paraTo = $from.end();
          const para = ed.state.doc.textBetween(paraFrom, paraTo);
          if (!para.trim()) return;
          const wrapped = /^[“"].*[”"]$/.test(para.trim()) ? para : `“${para}”`;
          ed.chain().focus().insertContentAt({ from: paraFrom, to: paraTo }, wrapped).run();
          return;
        }
        const sel = ed.state.doc.textBetween(from, to);
        const wrapped = /^[“"].*[”"]$/.test(sel.trim()) ? sel : `“${sel}”`;
        ed.chain().focus().insertContentAt({ from, to }, wrapped).run();
        return;
      }
    }
  }

  /**
   * 一键排版：先落盘 + 自动快照（label「一键排版前」），再对当前章全文做
   * 标点全角化 / 引号配对 / 空行压缩 / 行首空格清理 / 省略号归并。
   * 逐文本块单事务替换，保留段落与标题结构（单个 undo 步可整体撤销）。
   */
  /**
   * 章节批量变换：先落盘 + 自动快照，再逐文本块替换（单个 undo 步可整体撤销）。
   * @param transform  单段变换；返回 null 表示「删除该空段」
   * @param label      快照标签 / 成功提示用的动作名
   * @param collapseEmpty 是否顺带合并多余空段（一键排版需要，段首清理不需要）
   */
  async function applyChapterTransform(
    transform: (text: string) => string | null,
    label: string,
    collapseEmpty = false
  ) {
    if (activeId === null) {
      toast.error("请先选择章节");
      return;
    }
    const ed = editorRef.current?.getEditor();
    if (!ed || ed.isDestroyed) return;
    setReformatting(true);
    try {
      await flushSave(); // 先落盘，快照拿到的是当前编辑器状态
      await api.post(`/api/novels/${novelId}/chapters/${activeId}/snapshots`, {
        label: `${label}前`,
      });
    } catch (err) {
      setReformatting(false);
      toast.error(err instanceof Error ? err.message : "快照失败，已中止");
      return;
    }
    // 收集操作：多余空段删除（text=null）+ 文本块内容替换；按位置倒序应用到同一事务
    const ops: { from: number; to: number; text: string | null }[] = [];
    let prevEmpty = false;
    ed.state.doc.forEach((node, offset) => {
      if (!node.isTextblock) {
        prevEmpty = false;
        return;
      }
      const text = node.textContent;
      if (text.trim() === "") {
        if (collapseEmpty && prevEmpty) ops.push({ from: offset, to: offset + node.nodeSize, text: null });
        prevEmpty = true;
        return;
      }
      prevEmpty = false;
      const next = transform(text);
      if (next !== null && next !== text) {
        ops.push({ from: offset + 1, to: offset + node.nodeSize - 1, text: next });
      }
    });
    setReformatting(false);
    if (ops.length === 0) {
      toast.info("没有需要调整的内容");
      return;
    }
    const tr = ed.state.tr;
    for (const op of [...ops].sort((a, b) => b.from - a.from)) {
      if (op.text === null) tr.delete(op.from, op.to);
      else tr.replaceWith(op.from, op.to, ed.state.schema.text(op.text));
    }
    ed.view.dispatch(tr.scrollIntoView());
    toast.success(`${label}完成（原文已快照，可随时撤销）`);
  }

  /** 一键排版：标点全角化 / 引号配对 / 省略号破折号归一 / 重复标点收敛 / 空行压缩 / 行首空格清理 */
  async function runReformat() {
    await applyChapterTransform(normalizeParagraph, "一键排版", true);
  }

  /**
   * 一键排版（批次六 c3）：先 flushSave 把编辑器最新正文落盘，再打开预览层。
   * 预览层自己调 POST /chapters/{id}/format?dry_run=true —— 后端读的是服务端正文，
   * 不先落盘就会拿 1.2s 防抖窗口里的旧内容做预览。
   *
   * ⚠ 保存失败**绝不能开预览**（c3 返工 M4）：flushSave 的 catch 只 toast 不抛错，
   * 照常开层就会用服务端旧正文做预览；用户点「应用」后 handleFormatApplied 会
   * discardPendingEdits()（清掉未保存的最新正文）→ 静默丢稿。所以这里读 flushSave
   * 的返回值，失败就中文提示并中止（待存内容已由 flushSave 写回 pendingSave，下次击键/
   * 切章会重试，不丢）。
   */
  async function openFormatPreview() {
    if (activeId === null) {
      toast.error("请先选择章节");
      return;
    }
    const saved = await flushSave();
    if (!saved) {
      toast.error("正文保存失败，已取消打开排版预览。请检查网络后重试（你的修改还在编辑器里）");
      return;
    }
    setFormatOpen(true);
  }

  /**
   * 敏感词检测（批次六 c7）：先 flushSave 把编辑器最新正文落盘，再打开面板。
   * 面板调 POST /chapters/{id}/censor-check——后端读的是服务端正文，
   * 不先落盘就会拿 1.2s 防抖窗口里的旧内容做检测（与一键排版同款处理）。
   *
   * ⚠ 同 c3 的 M4 口径：flushSave 只 toast 不抛错，保存失败时必须**中止开面板**
   * （否则检测的是服务端旧正文，命中位置与当前编辑器正文对不上，用户照位置去改会改错行）。
   */
  async function openCensorCheck() {
    if (activeId === null) {
      toast.error("请先选择章节");
      return;
    }
    const saved = await flushSave();
    if (!saved) {
      toast.error("正文保存失败，已取消打开敏感词检测。请检查网络后重试（你的修改还在编辑器里）");
      return;
    }
    setCensorOpen(true);
  }

  /**
   * 点击命中项 → 在编辑器里定位并选中那一段（批次六 c7）。
   * pos 是后端「去标签正文」的纯文本偏移；TiptapEditor.selectPlainText 按同一口径换算成
   * 文档位置。正文在检测后被改过 → 找不到就提示重检，绝不跳到错误位置。
   */
  function locateCensorHit(pos: number | null, word: string | null) {
    if (pos === null || !word) {
      toast.info("这一项没有可定位的位置（如重复段落），请按片段人工查看");
      return;
    }
    const ok = editorRef.current?.selectPlainText(pos, word) ?? false;
    if (!ok) toast.info("正文已改动，未找到该处——请重新检测");
  }

  /**
   * 一键排版应用成功后的编辑器同步（批次六 c3）：服务端已落库新正文并落了「一键排版前」
   * manual 快照，这里照 runReplace 的既有做法把返回的新正文刷进编辑器：
   *   ① discardPendingEdits —— 清防抖定时器 + 置空 pendingSave，防排版前的旧正文被定时器回写；
   *   ② 正文/字数/中英拆分/prevWords/saveState 全部按后端返回值重置（saveState 置 saved：
   *      此刻服务端正文即权威，编辑器侧没有待存内容）；
   *   ③ 递增 reloadTick —— TiptapEditor 只在挂载时读 content（prop 变更不同步），
   *      只能靠 key=`${activeId}:${reloadTick}` 整体重挂载才能显示新正文；
   *   ④ 刷新侧边章节列表的字数。
   */
  async function handleFormatApplied(chapterId: number, content: string) {
    if (chapterId !== activeIdRef.current) return; // 应用期间切章：丢弃过期结果
    discardPendingEdits();
    const split = splitWords(content);
    setActiveContent(content);
    setLiveWords(split.total);
    setLiveSplit(split);
    prevWords.current = split.total;
    setSaveState("saved");
    setReloadTick((t) => t + 1);
    await loadChapters();
  }

  /**
   * 段首缩进批量应用：首行缩进由 CSS 变量控制，正文里若残留手工打的
   * 全角/半角空格会与 CSS 缩进叠加（看起来缩进了四个字）。
   * 这里一次性清掉所有段落的行首空格，让缩进统一由排版设置驱动。
   */
  async function runStripIndentSpaces() {
    await applyChapterTransform((t) => t.replace(/^[ \t\u3000]+/, ""), "清理段首空格", false);
  }

  /**
   * 弃用（discard）编辑器侧尚未落盘的防抖内容：清防抖定时器 + 置空 pendingSave。
   * 专用于「快照恢复」路径——恢复是用户显式动作，语义上取代未存的 1.2s 内击键，应丢弃而非
   * 落盘（落盘会用旧正文 PUT 冲掉刚恢复的快照）。两处共用同一实现：
   *   ① SnapshotPanel 的 onBeforeRestore（restore 请求发出前，主，关闭 in-flight 窄竞态）；
   *   ② onRestored（请求后，冗余兜底）。
   */
  function discardPendingEdits() {
    if (saveTimer.current) {
      clearTimeout(saveTimer.current);
      saveTimer.current = null;
    }
    pendingSave.current = null;
  }

  /** 快照面板恢复成功后重新拉章节正文并重挂编辑器 */
  async function reloadActiveChapter() {
    const id = activeIdRef.current;
    if (id === null) return;
    try {
      // 前置 flush 仅为防御性兜底：本函数当前唯一调用点是快照恢复(onRestored)，恢复路径已在
      // 回调里 discard 待存内容（clearTimeout + pendingSave=null），故此处 flushSave 遇
      // pending===null 立即 return、恒为 no-op。保留它是给将来「确需先保住未存编辑再重载」的
      // 新调用者兜底。⚠ 方向辨析：替换(:1291)/拆分(:1450) 是「先 flush 落盘 → 再改服务端」；
      // 快照恢复相反，是「restore 已改完服务端 → 再 reload」，此路径绝不能靠 flush 落盘，
      // 否则会用旧正文 PUT 冲掉刚恢复的快照——只能 discard（见 onRestored 回调）。
      await flushSave();
      const c = await api.get<Chapter>(`/api/novels/${novelId}/chapters/${id}`);
      if (activeIdRef.current !== id) return; // 恢复期间切章了，丢弃过期结果
      setActiveContent(c.content ?? "");
      setLiveWords(c.word_count);
      setLiveSplit(chapterToSplit(c));
      prevWords.current = c.word_count;
      // 重载后清空 pending：此刻服务器正文（恢复路径下即刚回滚的快照）已是权威；GET 期间
      // 万一又积累了待存内容也一并弃用，防止被后续定时器幽灵保存。恢复路径上游已 discard
      // 并清了定时器，此处为兜底二次清空（非"裸清空"——上游已确保不会 flush 旧正文）。
      pendingSave.current = null;
      setSaveState("saved");
      setReloadTick((t) => t + 1);
      // 恢复后的章节总字数也可能变化，刷新侧边目录
      void loadChapters();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "恢复后重新加载章节失败");
    }
  }

  // ---------- 分卷操作 ----------

  async function saveVolume() {
    if (!volDialog || !volTitle.trim()) return;
    try {
      if (volDialog.id === null) {
        await api.post(`/api/novels/${novelId}/volumes`, { title: volTitle.trim() });
      } else {
        await api.put(`/api/novels/${novelId}/volumes/${volDialog.id}`, { title: volTitle.trim() });
      }
      setVolDialog(null);
      setVolTitle("");
      void loadVolumes();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "保存失败");
    }
  }

  async function moveVolume(volume: Volume, dir: -1 | 1) {
    const index = volumes.findIndex((v) => v.id === volume.id);
    const target = index + dir;
    if (target < 0 || target >= volumes.length) return;
    const ordered = [...volumes];
    [ordered[index], ordered[target]] = [ordered[target], ordered[index]];
    try {
      await api.post(`/api/novels/${novelId}/volumes/reorder`, {
        ordered_ids: ordered.map((v) => v.id),
      });
      await Promise.all([loadVolumes(), loadChapters()]);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "排序失败");
    }
  }

  async function deleteVolume(volume: Volume) {
    if (!window.confirm(`删除分卷「${volume.title}」？其中的章节会移到「未分卷」。`)) return;
    try {
      await api.delete(`/api/novels/${novelId}/volumes/${volume.id}`);
      await Promise.all([loadVolumes(), loadChapters()]);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "删除失败");
    }
  }

  function toggleVol(id: number) {
    setCollapsedVols((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }

  // ---------- 码字日历 / 每日目标 ----------

  async function openStats() {
    setStatsOpen(true);
    setGoalInput(String(novel?.daily_goal ?? 0));
    try {
      setStatsList(await api.get<DailyStat[]>(`/api/novels/${novelId}/stats/daily?days=120`));
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "统计加载失败");
    }
  }

  async function saveGoal() {
    const goal = Math.max(0, Math.floor(Number(goalInput) || 0));
    try {
      await api.put(`/api/novels/${novelId}/goal`, { daily_goal: goal });
      setNovel((n) => (n ? { ...n, daily_goal: goal } : n));
      toast.success(goal > 0 ? `每日目标已设为 ${goal.toLocaleString()} 字` : "已关闭每日目标");
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "保存失败");
    }
  }

  const writingDays = statsList.filter((s) => s.words > 0).length;
  const streak = (() => {
    const map = new Map(statsList.map((s) => [s.date, s.words]));
    const d = new Date();
    if (!(map.get(fmtDate(d)) ?? 0)) d.setDate(d.getDate() - 1); // 今天还没写不算断签
    let n = 0;
    while ((map.get(fmtDate(d)) ?? 0) > 0) {
      n++;
      d.setDate(d.getDate() - 1);
    }
    return n;
  })();

  // ---------- 全书查找替换 ----------

  async function runSearch() {
    const q = searchQ.trim();
    if (!q) return;
    setSearching(true);
    try {
      const data = await api.get<{ total: number; results: SearchResult[] }>(
        `/api/novels/${novelId}/search?q=${encodeURIComponent(q)}`
      );
      setSearchResults(data.results);
      setSearchTotal(data.total);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "查找失败");
    } finally {
      setSearching(false);
    }
  }

  async function runReplace() {
    const q = searchQ.trim();
    if (!q || !searchResults?.length) return;
    if (!window.confirm(`确认把全书 ${searchTotal} 处「${q}」替换为「${replaceWith}」？`)) return;
    setReplacing(true);
    try {
      await flushSave(); // 先落盘，避免未保存内容覆盖替换结果
      const r = await api.post<{ replaced: number; chapters_affected: number }>(
        `/api/novels/${novelId}/search/replace`,
        { query: q, replacement: replaceWith }
      );
      toast.success(`已替换 ${r.replaced} 处（涉及 ${r.chapters_affected} 章）`);
      await Promise.all([loadChapters(), loadVolumes()]);
      if (activeId !== null) {
        const c = await api.get<Chapter>(`/api/novels/${novelId}/chapters/${activeId}`);
        setActiveContent(c.content ?? "");
        setLiveWords(c.word_count);
        setLiveSplit(chapterToSplit(c));
        prevWords.current = c.word_count;
        pendingSave.current = null;
        setReloadTick((t) => t + 1); // 强制重挂载编辑器以显示新内容
      }
      await runSearch();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "替换失败");
    } finally {
      setReplacing(false);
    }
  }

  // ---------- 章内搜索替换（浮动条） ----------

  // 切章时收起浮动条并清空命中状态（旧章位置在新章无意义）
  useEffect(() => {
    setInSearchOpen(false);
    setInSearchIdx(-1);
    setInSearchTotal(0);
  }, [activeId]);

  /** 收集当前章内所有命中位置：遍历 text 节点，大小写不敏感（中文场景够用） */
  function collectInChapterMatches(q: string): { from: number; to: number }[] {
    const editor = editorRef.current?.getEditor();
    if (!editor || editor.isDestroyed || !q) return [];
    const lower = q.toLowerCase();
    const matches: { from: number; to: number }[] = [];
    editor.state.doc.descendants((node, pos) => {
      if (!node.isText || !node.text) return;
      const text = node.text.toLowerCase();
      let i = text.indexOf(lower);
      while (i !== -1) {
        matches.push({ from: pos + i, to: pos + i + q.length });
        i = text.indexOf(lower, i + q.length);
      }
    });
    return matches;
  }

  /** 跳转到第 idx 个命中：选中该段文本（即高亮）并滚动到可见区域 */
  function jumpToInSearchMatch(matches: { from: number; to: number }[], idx: number) {
    const editor = editorRef.current?.getEditor();
    if (!editor || editor.isDestroyed || matches.length === 0) return;
    const m = matches[idx];
    editor.chain().focus().setTextSelection({ from: m.from, to: m.to }).scrollIntoView().run();
  }

  /** 以上一个命中后的位置为锚，找下一个/上一个命中（越界回绕） */
  function inSearchFind(dir: 1 | -1, anchor?: number) {
    const editor = editorRef.current?.getEditor();
    const q = inSearchQ;
    if (!editor || editor.isDestroyed || !q) return;
    const matches = collectInChapterMatches(q);
    setInSearchTotal(matches.length);
    if (matches.length === 0) {
      setInSearchIdx(-1);
      return;
    }
    const sel = editor.state.selection;
    const fromPos = anchor ?? (dir === 1 ? sel.head : sel.from);
    let idx: number;
    if (dir === 1) {
      idx = matches.findIndex((m) => m.from >= fromPos);
      if (idx === -1) idx = 0; // 回绕到开头
    } else {
      idx = -1;
      for (let i = matches.length - 1; i >= 0; i--) {
        if (matches[i].to <= fromPos) {
          idx = i;
          break;
        }
      }
      if (idx === -1) idx = matches.length - 1; // 回绕到末尾
    }
    setInSearchIdx(idx);
    jumpToInSearchMatch(matches, idx);
  }

  /** 替换当前命中：选区不在命中上时先定位到下一个命中（再点一次才替换） */
  function inSearchReplaceCurrent() {
    const editor = editorRef.current?.getEditor();
    const q = inSearchQ;
    if (!editor || editor.isDestroyed || !q) return;
    const matches = collectInChapterMatches(q);
    setInSearchTotal(matches.length);
    if (matches.length === 0) {
      setInSearchIdx(-1);
      return;
    }
    const sel = editor.state.selection;
    const hit = matches.findIndex((m) => m.from === sel.from && m.to === sel.to);
    if (hit === -1) {
      inSearchFind(1);
      return;
    }
    const m = matches[hit];
    // tr.insertText 按纯文本插入并保留原位 marks（insertContentAt 会把替换词当 HTML 解析）
    editor.view.dispatch(editor.state.tr.insertText(inSearchReplace, m.from, m.to));
    editor.chain().focus().run();
    // 替换后从插入点之后继续找下一个命中，避免替换词本身仍命中时原地打转
    inSearchFind(1, m.from + inSearchReplace.length);
  }

  /** 全部替换：一次 transaction，从后往前替换避免位置偏移 */
  function inSearchReplaceAll() {
    const editor = editorRef.current?.getEditor();
    const q = inSearchQ;
    if (!editor || editor.isDestroyed || !q) return;
    const matches = collectInChapterMatches(q);
    if (matches.length === 0) {
      setInSearchTotal(0);
      setInSearchIdx(-1);
      return;
    }
    const tr = editor.state.tr;
    for (let i = matches.length - 1; i >= 0; i--) {
      tr.insertText(inSearchReplace, matches[i].from, matches[i].to);
    }
    editor.view.dispatch(tr);
    toast.success(`已替换 ${matches.length} 处`);
    setInSearchTotal(0);
    setInSearchIdx(-1);
  }

  function openInSearch() {
    if (activeId === null) return;
    setInSearchOpen(true);
  }

  /** 收起浮动条并把焦点还给编辑器 */
  function closeInSearch() {
    setInSearchOpen(false);
    setInSearchIdx(-1);
    setInSearchTotal(0);
    editorRef.current?.getEditor()?.chain().focus().run();
  }

  // ---------- 大章节拆分 ----------

  /** 在光标处拆分：光标前纯文本字符数 → 后端按段落边界切成两章 */
  async function splitAtCursor() {
    const editor = editorRef.current?.getEditor();
    if (activeId === null || !editor || editor.isDestroyed) return;
    const cursorPos = editor.state.selection.head;
    const splitAt = editor.state.doc.textBetween(0, cursorPos, "\n").length;
    setSplitting(true);
    try {
      await flushSave(); // 先落盘，后端基于最新正文拆分
      await api.post<{ original: Chapter; created: Chapter }>(
        `/api/novels/${novelId}/chapters/${activeId}/split`,
        { split_at_char: splitAt }
      );
      toast.success("已在光标处拆分为两章");
      await Promise.all([loadChapters(), loadVolumes()]);
      // 当前章只剩前半，重载编辑器内容
      const c = await api.get<Chapter>(`/api/novels/${novelId}/chapters/${activeId}`);
      setActiveContent(c.content ?? "");
      setLiveWords(c.word_count);
      setLiveSplit(chapterToSplit(c));
      prevWords.current = c.word_count;
      pendingSave.current = null;
      setReloadTick((t) => t + 1); // 强制重挂载编辑器以显示新内容
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "拆分失败");
    } finally {
      setSplitting(false);
    }
  }

  // ---------- 导出 ----------

  function exportNovel(format: string) {
    const token = localStorage.getItem("beidou_token") ?? "";
    fetch(`/api/novels/${novelId}/export?format=${format}`, {
      headers: { Authorization: `Bearer ${token}` },
    })
      .then(async (resp) => {
        if (!resp.ok) throw new Error((await resp.json()).detail ?? "导出失败");
        const blob = await resp.blob();
        triggerDownload(blob, `${novel?.title ?? "novel"}.${format}`);
      })
      .catch((err) => toast.error(err.message));
  }

  function triggerDownload(blob: Blob, filename: string) {
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    a.click();
    URL.revokeObjectURL(url);
  }

  // ---------- 渲染 ----------

  const saveIndicator =
    saveState === "saving" ? (
      <span className="flex items-center gap-1 text-xs text-muted-foreground">
        <Loader2 className="h-3 w-3 animate-spin" />
        保存中
      </span>
    ) : saveState === "dirty" ? (
      <span className="text-xs text-muted-foreground">编辑中…</span>
    ) : (
      <span className="flex items-center gap-1 text-xs text-muted-foreground">
        <Check className="h-3 w-3 text-primary" />
        已保存
      </span>
    );

  const speed = (() => {
    const minutes = (Date.now() - sessionStart.current) / 60000;
    return minutes >= 1 && sessionChars > 0 ? Math.round(sessionChars / minutes) : null;
  })();

  function renderChapterRow(chapter: Chapter, group: Chapter[]) {
    const index = group.findIndex((c) => c.id === chapter.id);
    const picked = batchPicked.has(chapter.id);
    return (
      <li key={chapter.id} className="group relative">
        <button
          onClick={() => {
            // B3 多选模式：点击=切换选中，不打开章节
            if (batchMode) {
              toggleBatchPick(chapter.id);
              return;
            }
            if (chapter.id !== activeId) {
              void flushSave();
              setActiveId(chapter.id);
            }
          }}
          className={`flex w-full items-center gap-2 rounded-md px-2.5 py-2 text-left text-sm transition-colors ${
            batchMode && picked
              ? "bg-primary/10 text-primary"
              : chapter.id === activeId && !batchMode
                ? "bg-accent text-accent-foreground"
                : "text-foreground hover:bg-muted"
          }`}
        >
          {batchMode ? (
            <span
              className={`flex h-3.5 w-3.5 shrink-0 items-center justify-center rounded border ${
                picked ? "border-primary bg-primary text-primary-foreground" : "border-muted-foreground/40"
              }`}
            >
              {picked && <Check className="h-2.5 w-2.5" />}
            </span>
          ) : (
            <FileText
              className={`h-3.5 w-3.5 shrink-0 ${
                chapter.id === activeId ? "text-primary" : "text-muted-foreground/50"
              }`}
            />
          )}
          <span
            aria-label={`状态：${chapter.status}`}
            className={`inline-block h-1.5 w-1.5 shrink-0 rounded-full ${
              chapter.status === "draft"
                ? "status-dot-draft"
                : chapter.status === "writing"
                  ? "status-dot-writing"
                  : "status-dot-done"
            }`}
          />
          <span className="min-w-0 flex-1 truncate">{chapter.display_title}</span>
          {chapter.tags.length > 0 && (
            <span className="flex shrink-0 items-center gap-0.5 text-[10px] text-muted-foreground">
              {chapter.tags.slice(0, 2).map((t) => (
                <span
                  key={t}
                  className="max-w-[60px] truncate rounded bg-muted px-1 py-px text-[10px]"
                  title={t}
                >
                  {t}
                </span>
              ))}
              {chapter.tags.length > 2 && (
                <span className="text-[10px] text-muted-foreground/70">+{chapter.tags.length - 2}</span>
              )}
            </span>
          )}
          <span className="text-[10px] text-muted-foreground tnum group-hover:hidden">
            {chapter.word_count_split ? (
              <>
                中{chapter.word_count_split.cjk}
                {chapter.word_count_split.en > 0 && (
                  <span className="opacity-70"> · EN{chapter.word_count_split.en}</span>
                )}
              </>
            ) : (
              chapter.word_count > 0 ? chapter.word_count : ""
            )}
          </span>
          {!batchMode && (
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <span
                className="hidden rounded p-0.5 text-muted-foreground hover:bg-border group-hover:block"
                onClick={(e) => e.stopPropagation()}
              >
                <MoreHorizontal className="h-3.5 w-3.5" />
              </span>
            </DropdownMenuTrigger>
            <DropdownMenuContent align="start" onClick={(e) => e.stopPropagation()}>
              <DropdownMenuItem
                onClick={() => {
                  setRenaming(chapter);
                  setRenameValue(chapter.title);
                }}
              >
                <PenLine className="mr-2 h-4 w-4" />
                重命名
              </DropdownMenuItem>
              <DropdownMenuItem onClick={() => setPolishChapter(chapter)}>
                <Sparkles className="mr-2 h-4 w-4" />
                AI 润色本章
              </DropdownMenuItem>
              <DropdownMenuItem disabled={index === 0} onClick={() => moveChapter(chapter, -1)}>
                <ArrowUp className="mr-2 h-4 w-4" />
                上移
              </DropdownMenuItem>
              <DropdownMenuItem disabled={index === group.length - 1} onClick={() => moveChapter(chapter, 1)}>
                <ArrowDown className="mr-2 h-4 w-4" />
                下移
              </DropdownMenuItem>
              <DropdownMenuSub>
                <DropdownMenuSubTrigger>
                  <FolderInput className="mr-2 h-4 w-4" />
                  移动到
                </DropdownMenuSubTrigger>
                <DropdownMenuSubContent>
                  {volumes.map((v) => (
                    <DropdownMenuItem
                      key={v.id}
                      disabled={chapter.volume_id === v.id}
                      onClick={() => moveToVolume(chapter, v.id)}
                    >
                      {v.title}
                    </DropdownMenuItem>
                  ))}
                  {chapter.volume_id !== null && (
                    <DropdownMenuItem onClick={() => moveToVolume(chapter, null)}>
                      未分卷
                    </DropdownMenuItem>
                  )}
                </DropdownMenuSubContent>
              </DropdownMenuSub>
              <DropdownMenuItem
                className="text-destructive"
                onClick={() => deleteChapter(chapter)}
              >
                <Trash2 className="mr-2 h-4 w-4" />
                删除
              </DropdownMenuItem>
            </DropdownMenuContent>
          </DropdownMenu>
          )}
        </button>
      </li>
    );
  }

  function renderVolume(volume: Volume, volIndex: number) {
    const volChapters = groups.get(volume.id) ?? [];
    const isOpen = !collapsedVols.has(volume.id);
    return (
      <div key={volume.id}>
        <div className="group flex items-center gap-1 rounded-md px-1.5 py-1.5 transition-colors hover:bg-muted">
          <button className="shrink-0 text-muted-foreground" onClick={() => toggleVol(volume.id)}>
            <ChevronRight
              className={`h-3.5 w-3.5 transition-transform ${isOpen ? "rotate-90" : ""}`}
            />
          </button>
          <div className="min-w-0 flex-1">
            <div className="truncate text-xs font-medium">{volume.title}</div>
            <div className="text-[10px] text-muted-foreground tnum">
              {volume.chapter_count} 章 · {volume.word_count.toLocaleString()} 字
            </div>
          </div>
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <button className="rounded p-0.5 text-muted-foreground opacity-0 transition-opacity hover:bg-border group-hover:opacity-100">
                <MoreHorizontal className="h-3.5 w-3.5" />
              </button>
            </DropdownMenuTrigger>
            <DropdownMenuContent align="start">
              <DropdownMenuItem
                onClick={() => {
                  setChDialog({ volumeId: volume.id });
                  setChTitle("");
                }}
              >
                <Plus className="mr-2 h-4 w-4" />
                在此卷新建章节
              </DropdownMenuItem>
              <DropdownMenuItem
                onClick={() => {
                  setVolDialog({ id: volume.id });
                  setVolTitle(volume.title);
                }}
              >
                <PenLine className="mr-2 h-4 w-4" />
                重命名
              </DropdownMenuItem>
              <DropdownMenuItem disabled={volIndex === 0} onClick={() => moveVolume(volume, -1)}>
                <ArrowUp className="mr-2 h-4 w-4" />
                上移
              </DropdownMenuItem>
              <DropdownMenuItem disabled={volIndex === volumes.length - 1} onClick={() => moveVolume(volume, 1)}>
                <ArrowDown className="mr-2 h-4 w-4" />
                下移
              </DropdownMenuItem>
              <DropdownMenuItem className="text-destructive" onClick={() => deleteVolume(volume)}>
                <Trash2 className="mr-2 h-4 w-4" />
                删除
              </DropdownMenuItem>
            </DropdownMenuContent>
          </DropdownMenu>
        </div>
        {isOpen && (
          <ul className="ml-3 border-l border-border pl-1.5">
            {volChapters.map((c) => renderChapterRow(c, volChapters))}
            {volChapters.length === 0 && (
              <li className="px-2.5 py-1.5 text-[11px] text-muted-foreground/70">暂无章节</li>
            )}
          </ul>
        )}
      </div>
    );
  }

  const unfiled = groups.get(null) ?? [];

  return (
    <AppShell
      back="/"
      focus={focus}
      title={
        <span className="font-content font-medium">{novel?.title ?? "…"}</span>
      }
      actions={
        <>
          {saveIndicator}
          <span className="mx-1 hidden text-xs text-muted-foreground tnum sm:block">
            全书 {totalWords.toLocaleString()} 字
          </span>
          <Button
            variant="ghost"
            size="sm"
            className="h-8 px-2"
            title="码字日历 / 每日目标"
            onClick={() => void openStats()}
          >
            <CalendarDays className="h-4 w-4" />
          </Button>
          <Button
            variant="ghost"
            size="sm"
            className="h-8"
            onClick={() => navigate(`/novel/${novelId}/library`)}
          >
            <LibraryBig className="mr-1 h-4 w-4" />
            资料库
          </Button>
          <Button
            variant="ghost"
            size="sm"
            className="h-8"
            onClick={() => navigate(`/novel/${novelId}/settings`)}
          >
            <Settings className="mr-1 h-4 w-4" />
            设定
          </Button>
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <Button variant="ghost" size="sm" className="h-8">
                <Download className="mr-1 h-4 w-4" />
                导出
              </Button>
            </DropdownMenuTrigger>
            <DropdownMenuContent align="end">
              <DropdownMenuItem onClick={() => exportNovel("txt")}>TXT 纯文本</DropdownMenuItem>
              <DropdownMenuItem onClick={() => exportNovel("md")}>Markdown · 简书/飞书/GitBook 通用</DropdownMenuItem>
              <DropdownMenuItem onClick={() => exportNovel("epub")}>EPUB 电子书</DropdownMenuItem>
              <DropdownMenuSeparator />
              <DropdownMenuItem onClick={() => setExportDialogOpen(true)}>
                自定义导出（按卷/选章）…
              </DropdownMenuItem>
            </DropdownMenuContent>
          </DropdownMenu>
          <Button
            variant={aiOpen ? "secondary" : "ghost"}
            size="sm"
            className="h-8"
            onClick={() => setAiOpen((v) => !v)}
          >
            <Sparkles className="mr-1 h-4 w-4" />
            AI
          </Button>
          <Button
            variant="ghost"
            size="sm"
            className="h-8"
            title="保存存稿点（手动快照，可加备注）"
            disabled={activeId === null}
            onClick={openSaveSnapshotDialog}
          >
            <BookmarkPlus className="h-4 w-4 sm:mr-1" />
            <span className="hidden sm:inline">保存存稿点</span>
          </Button>
          <Button
            variant="ghost"
            size="sm"
            className="h-8 lg:hidden"
            title="目录"
            onClick={() => setMobileNav((v) => !v)}
          >
            <List className="h-4 w-4 sm:mr-1" />
            <span className="hidden sm:inline">目录</span>
          </Button>
          <Button
            variant="ghost"
            size="sm"
            className="h-8"
            title="专注模式（Ctrl+Shift+F / Esc 退出）"
            onClick={() => {
              void flushSave();
              setFocus(true);
            }}
          >
            <Maximize2 className="h-4 w-4 sm:mr-1" />
            <span className="hidden sm:inline">专注</span>
          </Button>
        </>
      }
    >
      <div className="relative flex h-full">
        {/* 章节栏 */}
        {mobileNav && (
          <div className="absolute inset-0 z-20 bg-black/30 lg:hidden" onClick={() => setMobileNav(false)} />
        )}
        <aside
          className={`w-60 shrink-0 flex-col border-r border-border bg-card max-lg:absolute max-lg:z-30 max-lg:h-full max-lg:shadow-xl ${
            focus ? "hidden" : "flex"
          } ${mobileNav ? "" : "max-lg:hidden"}`}
        >
          <div className="flex h-11 items-center justify-between border-b border-border px-3">
            <span className="text-xs font-medium text-muted-foreground">目录</span>
            <div className="flex items-center">
              <Button
                variant="ghost"
                size="icon"
                className="h-7 w-7"
                title="标题大纲"
                onClick={() => setOutlineOpen((v) => !v)}
              >
                <ListTree className={`h-4 w-4 ${outlineOpen ? "text-primary" : ""}`} />
              </Button>
              <Button
                variant="ghost"
                size="icon"
                className="h-7 w-7"
                title="大纲卡片视图（Scrivener 风格 + 拖拽排序）"
                onClick={() => setBoardOpen(true)}
              >
                <BookOpen className="h-4 w-4" />
              </Button>
              <Button
                variant="ghost"
                size="icon"
                className="h-7 w-7"
                title="写作仪表盘（连击 + 徽章）"
                onClick={() => setGoalsOpen(true)}
              >
                <Award className="h-4 w-4" />
              </Button>
              <Button
                variant="ghost"
                size="icon"
                className="h-7 w-7"
                title="全书搜索（Ctrl+Alt+F / FTS5）"
                onClick={() => setFtsOpen(true)}
              >
                <Search className="h-4 w-4" />
              </Button>
              <Button
                variant="ghost"
                size="icon"
                className="h-7 w-7"
                title="写作区主题（横线 / 背景 / 上传图）"
                onClick={() => setThemeOpen(true)}
              >
                <Palette className="h-4 w-4" />
              </Button>
              <Button
                variant="ghost"
                size="icon"
                className="h-7 w-7"
                title="废纸篓（删除 30 天内可恢复）"
                onClick={() => setRecycleOpen(true)}
              >
                <Trash2 className="h-4 w-4" />
              </Button>
              <Button
                variant="ghost"
                size="icon"
                className="h-7 w-7"
                title="全书查找替换"
                onClick={() => setSearchOpen(true)}
              >
                <Search className="h-4 w-4" />
              </Button>
              <Button
                variant="ghost"
                size="icon"
                className="h-7 w-7"
                title="新建分卷"
                onClick={() => {
                  setVolDialog({ id: null });
                  setVolTitle("");
                }}
              >
                <FolderPlus className="h-4 w-4" />
              </Button>
              <Button
                variant="ghost"
                size="icon"
                className="h-7 w-7"
                title="多选批量操作（删除/移卷/改状态）"
                onClick={() => {
                  setBatchMode((v) => !v);
                  setBatchPicked(new Set());
                }}
              >
                <CheckSquare className={`h-4 w-4 ${batchMode ? "text-primary" : ""}`} />
              </Button>
              <Button
                variant="ghost"
                size="icon"
                className="h-7 w-7"
                title="新建章节"
                onClick={() => {
                  setChDialog({ volumeId: activeChapter?.volume_id ?? volumes[0]?.id ?? null });
                  setChTitle("");
                }}
              >
                <Plus className="h-4 w-4" />
              </Button>
            </div>
          </div>
          {/* 章节状态过滤 tabs：点击切换即向服务端发 ?status=... 拉过滤列表 */}
          <div className="border-b border-border px-2 py-1.5">
            <Tabs
              value={statusFilter}
              onValueChange={(v) => void handleStatusFilterChange(v as "all" | ChapterStatus)}
            >
              <TabsList className="h-7 w-full">
                <TabsTrigger value="all" className="h-5 flex-1 text-[11px]">
                  全部
                </TabsTrigger>
                <TabsTrigger value="draft" className="h-5 flex-1 text-[11px]">
                  <span className="mr-1 inline-block h-1.5 w-1.5 rounded-full status-dot-draft" />
                  草稿
                </TabsTrigger>
                <TabsTrigger value="writing" className="h-5 flex-1 text-[11px]">
                  <span className="mr-1 inline-block h-1.5 w-1.5 rounded-full status-dot-writing" />
                  写作中
                </TabsTrigger>
                <TabsTrigger value="done" className="h-5 flex-1 text-[11px]">
                  <span className="mr-1 inline-block h-1.5 w-1.5 rounded-full status-dot-done" />
                  已完成
                </TabsTrigger>
              </TabsList>
            </Tabs>
          </div>
          <ScrollArea className="min-h-0 flex-1">
            {chapters.length === 0 && volumes.length === 0 ? (
              <div className="px-4 py-10 text-center text-xs leading-6 text-muted-foreground">
                还没有章节
                <br />
                点右上角 + 新建章节
              </div>
            ) : chapters.length === 0 ? (
              <div className="px-4 py-10 text-center text-xs leading-6 text-muted-foreground">
                该状态下没有章节
              </div>
            ) : (
              <div className="p-2">
                {volumes.map((v, i) => renderVolume(v, i))}
                {unfiled.length > 0 && volumes.length > 0 && (
                  <div className="px-1.5 pb-1 pt-2 text-[10px] font-medium text-muted-foreground">
                    未分卷
                  </div>
                )}
                <ul>{unfiled.map((c) => renderChapterRow(c, unfiled))}</ul>
              </div>
            )}
          </ScrollArea>
          {/* B3 多选操作栏：多选模式时替代章节元信息区 */}
          {batchMode ? (
            <div className="border-t border-border bg-card px-2.5 py-2">
              <div className="mb-1.5 flex items-center justify-between text-[11px] text-muted-foreground">
                <span>
                  已选 <span className="font-medium text-primary">{batchPicked.size}</span> 章
                </span>
                <button
                  className="text-primary hover:underline"
                  onClick={() =>
                    setBatchPicked(
                      batchPicked.size === chapters.length ? new Set() : new Set(chapters.map((c) => c.id))
                    )
                  }
                >
                  {batchPicked.size === chapters.length ? "清空" : "全选"}
                </button>
              </div>
              <div className="flex flex-wrap items-center gap-1">
                <Button
                  variant="outline"
                  size="sm"
                  className="h-6 px-2 text-[11px]"
                  disabled={batchPicked.size === 0}
                  onClick={() => void runBatch("delete")}
                >
                  <Trash2 className="mr-1 h-3 w-3" />
                  删除
                </Button>
                <DropdownMenu>
                  <DropdownMenuTrigger asChild>
                    <Button variant="outline" size="sm" className="h-6 px-2 text-[11px]" disabled={batchPicked.size === 0}>
                      <FolderInput className="mr-1 h-3 w-3" />
                      移到卷
                    </Button>
                  </DropdownMenuTrigger>
                  <DropdownMenuContent align="start">
                    {volumes.map((v) => (
                      <DropdownMenuItem key={v.id} onClick={() => void runBatch("move", { volume_id: v.id })}>
                        {v.title}
                      </DropdownMenuItem>
                    ))}
                    {volumes.length > 0 && <DropdownMenuSeparator />}
                    <DropdownMenuItem onClick={() => void runBatch("move", { volume_id: null })}>
                      未分卷
                    </DropdownMenuItem>
                  </DropdownMenuContent>
                </DropdownMenu>
                <DropdownMenu>
                  <DropdownMenuTrigger asChild>
                    <Button variant="outline" size="sm" className="h-6 px-2 text-[11px]" disabled={batchPicked.size === 0}>
                      改状态
                    </Button>
                  </DropdownMenuTrigger>
                  <DropdownMenuContent align="start">
                    <DropdownMenuItem onClick={() => void runBatch("status", { status: "draft" })}>草稿</DropdownMenuItem>
                    <DropdownMenuItem onClick={() => void runBatch("status", { status: "writing" })}>写作中</DropdownMenuItem>
                    <DropdownMenuItem onClick={() => void runBatch("status", { status: "done" })}>已完成</DropdownMenuItem>
                  </DropdownMenuContent>
                </DropdownMenu>
                <Button
                  variant="outline"
                  size="sm"
                  className="h-6 px-2 text-[11px]"
                  disabled={batchPicked.size === 0 || batchPolishing}
                  onClick={() => void runBatchPolish()}
                >
                  {batchPolishing ? (
                    <Loader2 className="mr-1 h-3 w-3 animate-spin" />
                  ) : (
                    <Sparkles className="mr-1 h-3 w-3" />
                  )}
                  {batchPolishing ? "润色中…" : "AI 润色"}
                </Button>
                <Button
                  variant="ghost"
                  size="sm"
                  className="ml-auto h-6 px-2 text-[11px]"
                  onClick={() => {
                    setBatchMode(false);
                    setBatchPicked(new Set());
                  }}
                >
                  退出多选
                </Button>
              </div>
            </div>
          ) : (
          /* 当前章节元信息：紧贴切换器下方，受控编辑 status / tags */
          activeChapter && (
            <div className="border-t border-border bg-card px-2.5 py-2">
              <div className="mb-1.5 truncate text-[11px] font-medium text-muted-foreground">
                {activeChapter.display_title}
              </div>
              <ChapterMetaEditor
                status={activeChapter.status}
                tags={activeChapter.tags}
                onStatusChange={(s) => void changeChapterStatus(activeChapter.id, s)}
                onTagsChange={(t) => void changeChapterTags(activeChapter.id, t)}
              />
            </div>
          )
          )}
        </aside>

        {/* 标题大纲栏（专注模式下隐藏，与章节栏一致）；小屏为覆盖式抽屉，不挤压正文 */}
        {outlineOpen && !focus && (
          <>
            <div className="fixed inset-0 z-30 bg-black/30 lg:hidden" onClick={() => setOutlineOpen(false)} />
            <aside className="flex w-52 shrink-0 flex-col border-r border-border bg-card max-lg:fixed max-lg:inset-y-0 max-lg:left-0 max-lg:z-40 max-lg:shadow-xl">
            <div className="flex h-11 items-center justify-between border-b border-border px-3">
              <span className="text-xs font-medium text-muted-foreground">大纲</span>
              <Button
                variant="ghost"
                size="icon"
                className="h-6 w-6"
                title="关闭大纲"
                onClick={() => setOutlineOpen(false)}
              >
                <X className="h-3.5 w-3.5" />
              </Button>
            </div>
            <ScrollArea className="min-h-0 flex-1">
              {outlineItems.length === 0 ? (
                <p className="px-4 py-6 text-xs leading-6 text-muted-foreground">
                  正文输入 “# 标题” 即可生成大纲
                </p>
              ) : (
                <ul className="p-1">
                  {outlineItems.map((item, i) => (
                    <li key={`${item.pos}:${i}`}>
                      <button
                        onClick={() => editorRef.current?.jumpToHeading(item.pos)}
                        title={item.title || "无标题"}
                        className={`block w-full truncate rounded-md py-1.5 pr-2.5 text-left text-xs transition-colors hover:bg-muted ${
                          item.level === 1
                            ? "pl-0 font-medium text-foreground"
                            : item.level === 2
                              ? "pl-3 text-muted-foreground"
                              : "pl-6 text-muted-foreground"
                        }`}
                      >
                        {item.title || "无标题"}
                      </button>
                    </li>
                  ))}
                </ul>
              )}
            </ScrollArea>
          </aside>
          </>
        )}

        {/* 写作区 */}
        <div
          ref={writingAreaRef}
          className="bd-writing-area relative flex min-w-0 flex-1 flex-col bg-background"
          style={
            {
              "--bd-font-size": fontVar,
              "--bd-line-height": String(lineHeightRatio),
              // 一行文字的实际行框高度：横线/方格按它平铺，线才能始终落在字下方
              "--bd-line-box": lineBoxVar,
              "--bd-para-indent": PARA_INDENT_VAR[typo.paraIndent ?? "two"],
              // 稿纸格模式段间距归零：真稿纸没有段间距，且首段上外边距会顶下 0.55em 破坏行行对齐
              "--bd-para-spacing": paperMode ? "0" : PARA_SPACING_VAR[typo.paraSpacing ?? "normal"],
              "--bd-align": typo.align ?? "left",
            } as CSSProperties
          }
        >
          {activeId !== null && activeContent !== null ? (
            <ReferenceDataProvider value={refData}>
              <>
                {/* 大章节温和提示条：超 2 万字建议在光标处拆分（非阻塞） */}
                {liveWords > 20000 && (
                  <div className="flex shrink-0 items-center gap-2 border-b border-amber-200 bg-amber-50 px-4 py-1.5 text-xs text-amber-800 dark:border-amber-900/60 dark:bg-amber-950/40 dark:text-amber-200">
                    <span className="min-w-0 truncate">
                      本章已超 2 万字，长章节可能编辑卡顿，建议在光标处拆分
                    </span>
                    <Button
                      variant="outline"
                      size="sm"
                      className="ml-auto h-6 shrink-0 border-amber-300 px-2 text-[11px] dark:border-amber-800"
                      disabled={splitting}
                      onClick={() => void splitAtCursor()}
                    >
                      {splitting ? <Loader2 className="mr-1 h-3 w-3 animate-spin" /> : null}
                      在光标处拆分
                    </Button>
                  </div>
                )}
                {/* 章内搜索替换浮动条（Ctrl/Cmd+F） */}
                {inSearchOpen && (
                  <div className="absolute left-1/2 top-2 z-20 flex -translate-x-1/2 items-center gap-1.5 rounded-lg border border-border bg-card px-2.5 py-1.5 shadow-lg">
                    <Input
                      value={inSearchQ}
                      onChange={(e) => {
                        setInSearchQ(e.target.value);
                        setInSearchIdx(-1);
                        setInSearchTotal(collectInChapterMatches(e.target.value).length);
                      }}
                      placeholder="搜索本章内容"
                      className="h-7 w-44 text-xs"
                      autoFocus
                      onKeyDown={(e) => {
                        if (e.key === "Enter") {
                          e.preventDefault();
                          inSearchFind(e.shiftKey ? -1 : 1);
                        } else if (e.key === "Escape") {
                          closeInSearch();
                        }
                      }}
                    />
                    <Input
                      value={inSearchReplace}
                      onChange={(e) => setInSearchReplace(e.target.value)}
                      placeholder="替换为"
                      className="h-7 w-36 text-xs"
                      onKeyDown={(e) => {
                        if (e.key === "Enter") {
                          e.preventDefault();
                          inSearchReplaceCurrent();
                        } else if (e.key === "Escape") {
                          closeInSearch();
                        }
                      }}
                    />
                    <span className="w-12 shrink-0 text-center text-[11px] text-muted-foreground tnum">
                      {inSearchTotal > 0 ? `${inSearchIdx >= 0 ? inSearchIdx + 1 : 0}/${inSearchTotal}` : "0/0"}
                    </span>
                    <Button
                      variant="ghost"
                      size="icon"
                      className="h-7 w-7"
                      title="上一个（Shift+Enter）"
                      disabled={!inSearchQ}
                      onClick={() => inSearchFind(-1)}
                    >
                      <ArrowUp className="h-3.5 w-3.5" />
                    </Button>
                    <Button
                      variant="ghost"
                      size="icon"
                      className="h-7 w-7"
                      title="下一个（Enter）"
                      disabled={!inSearchQ}
                      onClick={() => inSearchFind(1)}
                    >
                      <ArrowDown className="h-3.5 w-3.5" />
                    </Button>
                    <Button
                      variant="outline"
                      size="sm"
                      className="h-7 px-2 text-[11px]"
                      disabled={!inSearchQ || inSearchTotal === 0}
                      onClick={() => inSearchReplaceCurrent()}
                    >
                      替换
                    </Button>
                    <Button
                      variant="outline"
                      size="sm"
                      className="h-7 px-2 text-[11px]"
                      disabled={!inSearchQ || inSearchTotal === 0}
                      onClick={() => inSearchReplaceAll()}
                    >
                      全部替换
                    </Button>
                    <Button
                      variant="ghost"
                      size="icon"
                      className="h-7 w-7"
                      title="关闭（Esc）"
                      onClick={closeInSearch}
                    >
                      <X className="h-3.5 w-3.5" />
                    </Button>
                  </div>
                )}
                <div className="min-h-0 flex-1 overflow-hidden">
                  <div
                    className={`mx-auto h-full ${WIDTH_CLASS[typo.width]} overflow-hidden bg-card shadow-[0_1px_20px_rgba(0,0,0,0.03)]`}
                  >
                    <TiptapEditor
                      key={`${activeId}:${reloadTick}`}
                      content={activeContent}
                      onUpdate={onEditorUpdate}
                      onOutlineChange={handleOutlineChange}
                      typewriter={typewriter}
                      novelId={novelId}
                      chapterId={activeId}
                      theme={theme}
                      autoPunct={autoPunct}
                      onReady={(h) => (editorRef.current = h)}
                    />
                </div>
              </div>
              {/* 写作工具条（可开合）：标点组 + 行内格式组 */}
              {punctOpen && (
                <div className="flex shrink-0 flex-wrap items-center gap-x-2 gap-y-1 border-t border-border bg-card px-2 py-1">
                  <span className="flex flex-wrap items-center gap-0.5">
                    {PUNCTUATIONS.map((p) => (
                      <button
                        key={p.mark}
                        title={`${p.label}（插入光标处）`}
                        className="min-w-7 rounded px-1.5 py-0.5 text-sm leading-6 text-foreground/80 transition-colors hover:bg-muted hover:text-foreground"
                        onClick={() => editorRef.current?.insertInline(p.mark)}
                      >
                        {p.mark}
                      </button>
                    ))}
                  </span>
                  <span className="flex items-center gap-0.5 border-l border-border pl-2">
                    {[
                      { key: "bold", label: "加粗", icon: <Bold className="h-3.5 w-3.5" />, title: "加粗（Ctrl/⌘+B）" },
                      { key: "italic", label: "斜体", icon: <Italic className="h-3.5 w-3.5" />, title: "斜体（Ctrl/⌘+I）" },
                      { key: "quote", label: "引用", icon: <Quote className="h-3.5 w-3.5" />, title: "整段转为引用块" },
                      { key: "wrapq", label: "对话引号", icon: <MessageSquareQuote className="h-3.5 w-3.5" />, title: "给选中文字或整段加 “ ”" },
                      { key: "clear", label: "清格式", icon: <Eraser className="h-3.5 w-3.5" />, title: "清除加粗/斜体/引用等格式" },
                    ].map((b) => (
                      <button
                        key={b.key}
                        title={b.title}
                        className="rounded p-1 text-muted-foreground transition-colors hover:bg-muted hover:text-foreground"
                        onClick={() => runFormat(b.key as FormatAction)}
                      >
                        {b.icon}
                      </button>
                    ))}
                  </span>
                  <span className="text-[11px] text-muted-foreground">标点插入光标处 · 格式作用于选区或整段</span>
                </div>
              )}
              {/* 写作状态栏 */}
              <div className="flex min-h-8 shrink-0 flex-wrap items-center justify-between gap-x-2 gap-y-1 border-t border-border bg-card px-2 py-1 text-[11px] text-muted-foreground sm:px-4 sm:py-0">
                <span className="flex min-w-0 items-center gap-1.5">
                  <Button
                    variant="ghost"
                    size="icon"
                    className="h-5 w-5 shrink-0"
                    title="保存存稿点（手动快照，可加备注）"
                    disabled={activeId === null}
                    onClick={openSaveSnapshotDialog}
                  >
                    <BookmarkPlus className="h-3.5 w-3.5" />
                  </Button>
                  <Button
                    variant="ghost"
                    size="icon"
                    className="h-5 w-5 shrink-0"
                    title="章节快照（查看/对比/恢复）"
                    disabled={activeId === null}
                    onClick={() => setSnapshotOpen(true)}
                  >
                    <History className="h-3.5 w-3.5" />
                  </Button>
                  <Button
                    variant="ghost"
                    size="icon"
                    className={`h-5 w-5 shrink-0 ${typewriter ? "text-primary" : "text-muted-foreground"}`}
                    title="打字机模式"
                    onClick={toggleTypewriter}
                  >
                    <AlignVerticalJustifyCenter className="h-3.5 w-3.5" />
                  </Button>
                  {/* 番茄钟：状态栏常驻入口 */}
                  <div className="flex items-center gap-1 tnum">
                    <Button
                      variant="ghost"
                      size="icon"
                      className={`h-5 w-5 shrink-0 ${
                        pomodoro.phase === "running"
                          ? "text-red-500"
                          : pomodoro.phase === "break"
                            ? "text-green-500"
                            : "text-muted-foreground"
                      }`}
                      title={
                        pomodoro.phase === "idle"
                          ? `开始番茄钟（${POMODORO_WRITE_MIN} 分钟写作）`
                          : pomodoro.phase === "running"
                            ? `写作中（点击停止）`
                            : "休息中（点击停止）"
                      }
                      onClick={() => {
                        if (pomodoro.phase === "idle") pomodoro.start();
                        else pomodoro.stop();
                      }}
                    >
                      <span className="text-sm leading-none">🍅</span>
                    </Button>
                    <span
                      className="text-[11px] tabular-nums"
                      title={`今日 ${pomodoro.todayCount} 个，累计 ${pomodoro.totalCount} 个`}
                    >
                      {pomodoro.phase === "idle" ? pomodoro.todayCount : pomodoro.remainingLabel}
                    </span>
                  </div>
                  <span className="min-w-0 truncate">{activeChapter?.display_title ?? ""}</span>
                </span>
                <span className="flex shrink-0 items-center gap-3 tnum">
                  {/* 字数口径切换：总计 → 中文 → 中·英 三态循环（偏好存 localStorage） */}
                  <button
                    className="rounded px-1 hover:bg-accent"
                    title="字数口径：点击切换（总计 → 中文 → 中英）"
                    onClick={cycleWordMode}
                  >
                    {wordMode === "total"
                      ? `总计 ${liveSplit.total.toLocaleString()}`
                      : wordMode === "cn"
                        ? `中文 ${liveSplit.cn.toLocaleString()}`
                        : `中 ${liveSplit.cn.toLocaleString()} · 英 ${liveSplit.en.toLocaleString()}`}
                  </button>
                  {/* A1 本章字数目标：点击设置，达标变绿 */}
                  <DropdownMenu>
                    <DropdownMenuTrigger asChild>
                      <button
                        className="flex items-center gap-1.5 rounded px-1 hover:bg-accent"
                        title={chapterGoal > 0 ? "本章字数目标（点击修改）" : "点击设置本章字数目标"}
                      >
                        <span className={chapterGoal > 0 && liveWords >= chapterGoal ? "font-medium text-green-600 dark:text-green-400" : ""}>
                          本章 {liveWords.toLocaleString()}
                          {chapterGoal > 0 ? `/${chapterGoal.toLocaleString()}` : ""} 字
                          {chapterGoal > 0 && liveWords >= chapterGoal ? " ✓" : ""}
                        </span>
                        {chapterGoal > 0 && (
                          <span className="h-1.5 w-14 overflow-hidden rounded-full bg-muted">
                            <span
                              className={`block h-full rounded-full transition-all ${
                                liveWords >= chapterGoal ? "bg-green-500" : "bg-primary"
                              }`}
                              style={{ width: `${Math.min(100, (liveWords / chapterGoal) * 100)}%` }}
                            />
                          </span>
                        )}
                      </button>
                    </DropdownMenuTrigger>
                    <DropdownMenuContent align="end" className="w-40">
                      <DropdownMenuLabel className="px-2 py-1 text-[10px] font-normal text-muted-foreground">
                        本章目标字数
                      </DropdownMenuLabel>
                      {([1000, 2000, 3000, 5000, 8000] as const).map((v) => (
                        <DropdownMenuItem key={v} onClick={() => saveChapterGoal(v)}>
                          <Check className={`size-3.5 ${chapterGoal === v ? "" : "opacity-0"}`} />
                          {v.toLocaleString()} 字
                        </DropdownMenuItem>
                      ))}
                      <DropdownMenuSeparator />
                      <DropdownMenuItem
                        onClick={() => {
                          const input = window.prompt("自定义本章目标字数", String(chapterGoal || 3000));
                          const v = Number(input);
                          if (input !== null && Number.isFinite(v) && v > 0) saveChapterGoal(Math.floor(v));
                        }}
                      >
                        自定义…
                      </DropdownMenuItem>
                      {chapterGoal > 0 && (
                        <DropdownMenuItem onClick={() => saveChapterGoal(0)}>
                          <X className="size-3.5" />
                          清除目标
                        </DropdownMenuItem>
                      )}
                    </DropdownMenuContent>
                  </DropdownMenu>
                  {novel?.daily_goal ? (
                    <span className={todayWords >= novel.daily_goal ? "font-medium text-primary" : ""}>
                      今日 {todayWords.toLocaleString()}/{novel.daily_goal.toLocaleString()} 字
                      {todayWords >= novel.daily_goal ? " ✓" : ""}
                    </span>
                  ) : (
                    <span>今日 +{todayWords.toLocaleString()} 字</span>
                  )}
                  {speed !== null && <span>{speed.toLocaleString()} 字/时</span>}
                  {/* 章内搜索替换（浮动条，Ctrl/Cmd+F） */}
                  <Button
                    variant="ghost"
                    size="icon"
                    className={`h-5 w-5 ${inSearchOpen ? "text-primary" : ""}`}
                    title="章内搜索替换（Ctrl/Cmd+F）"
                    onClick={() => (inSearchOpen ? closeInSearch() : openInSearch())}
                  >
                    <Search className="h-3.5 w-3.5" />
                  </Button>
                  {/* B1 品质雷达 */}
                  <Button
                    variant="ghost"
                    size="icon"
                    className="h-7 w-7 sm:h-5 sm:w-5"
                    title="品质雷达（句长/对话比/段落健康，本地分析）"
                    onClick={() => {
                      setQualityText(editorRef.current?.getText() ?? "");
                      setQualityOpen(true);
                    }}
                  >
                    <Gauge className="h-3.5 w-3.5" />
                  </Button>
                  {/* AI 助手：续写 / 润色 / 头脑风暴 */}
                  <Button
                    variant="ghost"
                    size="icon"
                    className={`h-5 w-5 ${aiAssistOpen ? "text-primary" : ""}`}
                    title="AI 助手（续写 / 润色 / 头脑风暴）"
                    disabled={activeId === null}
                    onClick={() => setAiAssistOpen(true)}
                  >
                    <Wand2 className="h-3.5 w-3.5" />
                  </Button>
                  {/* 一键排版（批次六 c3）：先 dry_run 预览各规则计数与前后对照，确认后再应用落库 */}
                  <Button
                    variant="ghost"
                    size="icon"
                    className="h-7 w-7 sm:h-5 sm:w-5"
                    title="一键排版（先预览，确认后应用）"
                    disabled={activeId === null}
                    onClick={() => void openFormatPreview()}
                  >
                    <AlignJustify className="h-3.5 w-3.5" />
                  </Button>
                  {/* 敏感词检测（批次六 c7）：发书前自检——命中列表可点击定位 + 词库/白名单管理 */}
                  <Button
                    variant="ghost"
                    size="icon"
                    className={`h-7 w-7 sm:h-5 sm:w-5 ${censorOpen ? "text-primary" : ""}`}
                    title="敏感词检测（发布前自检，非内容审查）"
                    disabled={activeId === null}
                    onClick={() => void openCensorCheck()}
                  >
                    <ShieldAlert className="h-3.5 w-3.5" />
                  </Button>
                  {/* 排版与标点：标点快修（前端即时替换，自动快照）+ 输入时自动转标点。
                      与工具条的「一键排版」（服务端规则集，先预览后应用）区分命名，避免两处同名混淆。 */}
                  <DropdownMenu>
                    <DropdownMenuTrigger asChild>
                      <Button
                        variant="ghost"
                        size="icon"
                        className="h-7 w-7 sm:h-5 sm:w-5"
                        title="排版与标点"
                        disabled={activeId === null || reformatting}
                      >
                        {reformatting ? (
                          <Loader2 className="h-3.5 w-3.5 animate-spin" />
                        ) : (
                          <PenLine className="h-3.5 w-3.5" />
                        )}
                      </Button>
                    </DropdownMenuTrigger>
                    <DropdownMenuContent align="end" className="w-48">
                      <DropdownMenuItem onClick={() => void runReformat()}>
                        <PenLine className="size-3.5" />
                        标点快修（即时替换）
                      </DropdownMenuItem>
                      <DropdownMenuItem disabled={reformatting} onClick={() => void runStripIndentSpaces()}>
                        清理段首空格（配合首行缩进）
                      </DropdownMenuItem>
                      <DropdownMenuSeparator />
                      <DropdownMenuCheckboxItem
                        checked={autoPunct}
                        onCheckedChange={() => toggleAutoPunct()}
                      >
                        输入时自动转标点
                      </DropdownMenuCheckboxItem>
                    </DropdownMenuContent>
                  </DropdownMenu>
                  {/* 常用词库：分类分组，点击插入光标处 */}
                  <Button
                    variant="ghost"
                    size="icon"
                    className={`h-5 w-5 ${termsOpen ? "text-primary" : ""}`}
                    title="常用词库（人名 / 地名 / 招式 / 法宝）"
                    onClick={() => setTermsOpen(true)}
                  >
                    <NotebookText className="h-3.5 w-3.5" />
                  </Button>
                  {/* 钩子库：开场钩/断章钩/结尾留扣素材，插入光标处 */}
                  <Button
                    variant="ghost"
                    size="icon"
                    className={`h-5 w-5 ${hooksOpen ? "text-primary" : ""}`}
                    title="钩子库（开场钩 / 断章钩 / 结尾留扣）"
                    onClick={() => setHooksOpen(true)}
                  >
                    <Fish className="h-3.5 w-3.5" />
                  </Button>
                  {/* 标点符号快捷栏：常用中文标点一键插入 */}
                  <Button
                    variant="ghost"
                    size="icon"
                    className={`h-5 w-5 ${punctOpen ? "text-primary" : ""}`}
                    title="标点符号快捷栏"
                    onClick={() => setPunctOpen((v) => !v)}
                  >
                    <Pilcrow className="h-3.5 w-3.5" />
                  </Button>
                  {/* 写作排版偏好：字号 / 行距 / 页宽 */}
                  <DropdownMenu>
                    <DropdownMenuTrigger asChild>
                      <Button variant="ghost" size="icon" className="h-7 w-7 sm:h-5 sm:w-5" title="写作排版">
                        <Settings2 className="h-3.5 w-3.5" />
                      </Button>
                    </DropdownMenuTrigger>
                    <DropdownMenuContent align="end" className="w-36">
                      {paperMode && (
                        <>
                          <DropdownMenuLabel className="px-2 py-1 text-[10px] font-normal leading-relaxed text-muted-foreground">
                            稿纸格模式
                            <br />
                            字号 {paperM.fontSize}px · 行距 1.0
                            <br />
                            由格边长决定（写作区主题里可改）
                          </DropdownMenuLabel>
                          <DropdownMenuSeparator />
                        </>
                      )}
                      <DropdownMenuLabel className="px-2 py-1 text-[10px] font-normal text-muted-foreground">
                        字号
                      </DropdownMenuLabel>
                      {([
                        ["sm", "小"],
                        ["md", "中"],
                        ["lg", "大"],
                      ] as const).map(([value, label]) => (
                        <DropdownMenuItem
                          key={value}
                          disabled={paperMode}
                          onClick={() => patchTypo("fontSize", value)}
                        >
                          <Check className={`size-3.5 ${typo.fontSize === value ? "" : "opacity-0"}`} />
                          {label}
                        </DropdownMenuItem>
                      ))}
                      <DropdownMenuSeparator />
                      <DropdownMenuLabel className="px-2 py-1 text-[10px] font-normal text-muted-foreground">
                        行距
                      </DropdownMenuLabel>
                      {([
                        ["compact", "紧凑"],
                        ["normal", "标准"],
                        ["loose", "宽松"],
                      ] as const).map(([value, label]) => (
                        <DropdownMenuItem
                          key={value}
                          disabled={paperMode}
                          onClick={() => patchTypo("lineHeight", value)}
                        >
                          <Check className={`size-3.5 ${typo.lineHeight === value ? "" : "opacity-0"}`} />
                          {label}
                        </DropdownMenuItem>
                      ))}
                      <DropdownMenuSeparator />
                      <DropdownMenuLabel className="px-2 py-1 text-[10px] font-normal text-muted-foreground">
                        页宽
                      </DropdownMenuLabel>
                      {([
                        ["std", "标准"],
                        ["wide", "宽"],
                        ["full", "全宽"],
                      ] as const).map(([value, label]) => (
                        <DropdownMenuItem key={value} onClick={() => patchTypo("width", value)}>
                          <Check className={`size-3.5 ${typo.width === value ? "" : "opacity-0"}`} />
                          {label}
                        </DropdownMenuItem>
                      ))}
                      <DropdownMenuSeparator />
                      <DropdownMenuLabel className="px-2 py-1 text-[10px] font-normal text-muted-foreground">
                        首行缩进
                      </DropdownMenuLabel>
                      {([
                        ["two", "两字符（中文惯例）"],
                        ["none", "不缩进"],
                      ] as const).map(([value, label]) => (
                        <DropdownMenuItem key={value} onClick={() => patchTypo("paraIndent", value)}>
                          <Check className={`size-3.5 ${(typo.paraIndent ?? "two") === value ? "" : "opacity-0"}`} />
                          {label}
                        </DropdownMenuItem>
                      ))}
                      <DropdownMenuSeparator />
                      <DropdownMenuLabel className="px-2 py-1 text-[10px] font-normal text-muted-foreground">
                        段间距
                      </DropdownMenuLabel>
                      {([
                        ["tight", "紧凑"],
                        ["normal", "标准"],
                        ["loose", "宽松"],
                      ] as const).map(([value, label]) => (
                        <DropdownMenuItem key={value} onClick={() => patchTypo("paraSpacing", value)}>
                          <Check className={`size-3.5 ${(typo.paraSpacing ?? "normal") === value ? "" : "opacity-0"}`} />
                          {label}
                        </DropdownMenuItem>
                      ))}
                      <DropdownMenuSeparator />
                      <DropdownMenuLabel className="px-2 py-1 text-[10px] font-normal text-muted-foreground">
                        对齐
                      </DropdownMenuLabel>
                      {([
                        ["left", "左对齐"],
                        ["justify", "两端对齐"],
                      ] as const).map(([value, label]) => (
                        <DropdownMenuItem key={value} onClick={() => patchTypo("align", value)}>
                          <Check className={`size-3.5 ${(typo.align ?? "left") === value ? "" : "opacity-0"}`} />
                          {label}
                        </DropdownMenuItem>
                      ))}
                    </DropdownMenuContent>
                  </DropdownMenu>
                </span>
              </div>
              </>
            </ReferenceDataProvider>
          ) : chapters.length === 0 ? (
            <div className="flex h-full flex-col items-center justify-center">
              <FileText className="mb-4 h-10 w-10 text-primary/25" strokeWidth={1.2} />
              <p className="mb-5 text-sm text-muted-foreground">这本书还没有章节</p>
              <Button
                onClick={() => {
                  setChDialog({ volumeId: volumes[0]?.id ?? null });
                  setChTitle("");
                }}
              >
                <Plus className="mr-1 h-4 w-4" />
                创建第一章
              </Button>
            </div>
          ) : (
            <div className="flex h-full flex-col items-center justify-center text-sm text-muted-foreground">
              <FileText className="mb-3 h-8 w-8 text-muted-foreground/30" strokeWidth={1.2} />
              选择左侧章节
            </div>
          )}
        </div>

        {/* 右栏：AI / 知识舱 tab 切换 */}
        {aiOpen && !focus && (
          <aside className="flex w-80 shrink-0 flex-col border-l border-border max-lg:absolute max-lg:right-0 max-lg:z-30 max-lg:h-full max-lg:w-[88vw] max-lg:shadow-xl">
            <div className="flex h-9 shrink-0 items-center gap-1 border-b border-border bg-card px-2 text-[11px]">
              <button
                className={`rounded px-2 py-0.5 ${rightTab === "ai" ? "bg-primary/10 font-medium text-primary" : "text-muted-foreground hover:text-foreground"}`}
                onClick={() => setRightTab("ai")}
                title="AI 助手"
              >
                <Sparkles className="mr-1 inline h-3 w-3" />
                AI
              </button>
              <button
                className={`rounded px-2 py-0.5 ${rightTab === "knowledge" ? "bg-primary/10 font-medium text-primary" : "text-muted-foreground hover:text-foreground"}`}
                onClick={() => setRightTab("knowledge")}
                title="知识舱（人物 / 设定 / 伏笔）"
              >
                <BookMarked className="mr-1 inline h-3 w-3" />
                知识舱
              </button>
            </div>
            {rightTab === "ai" ? (
              <div className="min-h-0 flex-1">
                <AIPanel
                  novelId={novelId}
                  chapterId={activeId}
                  onInsert={(text) => editorRef.current?.insertAtCursor(text)}
                />
              </div>
            ) : (
              <KnowledgeCabinet
                characters={refData.characters}
                settings={refData.settings}
                foreshadows={refData.foreshadows}
                activeContentHtml={activeContent ?? ""}
                onInsertReference={(kind, target) => {
                  editorRef.current?.insertReference(kind, target);
                  toast.success(`已插入 @${target}`);
                }}
              />
            )}
          </aside>
        )}

        {/* 快捷键速查面板（? 触发） */}
        <ShortcutCheatsheet open={cheatsheetOpen} onOpenChange={setCheatsheetOpen} />

        {/* 灵感便签（写作时随叫随到） */}
        <IdeaNotes novelId={novelId} />

        {/* 大纲卡片视图（Scrivener 风格 + 拖拽排序） */}
        <OutlineBoard
          open={boardOpen}
          onOpenChange={setBoardOpen}
          novelId={novelId}
          chapters={chapters}
          volumes={volumes}
          onJumpChapter={(id) => {
            void flushSave(); // 跳章前先落盘上一章未存内容，防止串章
            setActiveId(id);
            setActiveContent(null);
          }}
          onNewChapter={() => setChDialog({ volumeId: null })}
          onChanged={() => void loadChapters()}
        />

        {/* 写作仪表盘（连击 + 徽章） */}
        <GoalsBadges
          open={goalsOpen}
          onOpenChange={setGoalsOpen}
          novelId={novelId}
          dailyGoal={novel?.daily_goal ?? null}
        />

        {/* 全书搜索（Ctrl+Alt+F / FTS5） */}
        <FullTextSearch
          open={ftsOpen}
          onOpenChange={setFtsOpen}
          novelId={novelId}
          chapters={chapters}
          onJumpChapter={(id) => {
            void flushSave(); // 跳章前先落盘上一章未存内容，防止串章
            setActiveId(id);
            setActiveContent(null);
          }}
        />

        {/* 写作区主题（横线 + 背景图） */}
        <EditorThemeSettings
          open={themeOpen}
          onOpenChange={setThemeOpen}
          theme={theme}
          onChange={setTheme}
          previewVars={{
            "--bd-font-size": fontVar,
            "--bd-line-height": String(lineHeightRatio),
            "--bd-line-box": lineBoxVar,
            // 预览块自己没有内边距，把相位补偿归零——否则小色块会被推开一大截、看着像空的
            "--bd-pad-x": "0px",
            "--bd-pad-y": "0px",
          }}
        />

        {/* B4 自定义导出（按卷/选章） */}
        <ExportDialog
          open={exportDialogOpen}
          onOpenChange={setExportDialogOpen}
          novelId={novelId}
          novelTitle={novel?.title ?? "novel"}
          chapters={chapters}
          volumes={volumes}
        />

        {/* B1 品质雷达 */}
        <QualityRadar
          open={qualityOpen}
          onOpenChange={setQualityOpen}
          text={qualityText}
          chapterTitle={activeChapter?.display_title ?? ""}
        />

        {/* B5 AI 单章润色 */}
        <PolishDialog
          open={polishChapter !== null}
          onOpenChange={(v) => !v && setPolishChapter(null)}
          novelId={novelId}
          chapter={polishChapter}
          onApplied={(id, html) => void handlePolishApplied(id, html)}
        />

        {/* 编辑器 AI 助手（续写 / 润色 / 头脑风暴） */}
        <AiAssistDialog
          open={aiAssistOpen}
          onOpenChange={setAiAssistOpen}
          novelId={novelId}
          chapterId={activeId}
          editorRef={editorRef}
        />

        {/* 一键排版预览层（批次六 c3）：dry_run 预览 → 应用落库（服务端先落「一键排版前」快照） */}
        <FormatDialog
          open={formatOpen}
          onOpenChange={setFormatOpen}
          novelId={novelId}
          chapterId={activeId}
          onApplied={(id, content) => void handleFormatApplied(id, content)}
        />

        {/* 废纸篓（P4-2） */}
        <RecycleBinView
          open={recycleOpen}
          onOpenChange={setRecycleOpen}
          currentNovelId={novelId}
          onRestored={(payload?: RestoredPayload) => {
            // 章节/人物/设定恢复：刷列表
            if (!payload || payload.kind !== "paragraph") {
              void loadChapters();
              void runSearch();
              return;
            }
            // 段落恢复：跳到目标章节 + 追加段落到末尾
            if (payload.chapterId) {
              void flushSave(); // 跳到恢复目标章前先落盘上一章未存内容，防止串章（P0-2 排查发现的漏网路径）
              setActiveId(payload.chapterId);
              setActiveContent(null);
              // 等编辑器重挂载后再 append：观察 reloadTick 或延迟
              // 这里用 setTimeout 简单处理；TiptapEditor key=activeId:reloadTick 重挂载
              setTimeout(() => {
                const html = (payload.paragraphs ?? []).join("\n");
                if (html) editorRef.current?.appendContent(html);
              }, 350);
            }
          }}
        />

        {/* 命令面板（ctrl+k 触发） */}
        <CommandPalette
          open={cmdOpen}
          onOpenChange={setCmdOpen}
          novelId={novelId}
          chapters={chapters}
          aiConfigs={aiConfigs}
          onJumpChapter={(id) => {
            void flushSave(); // 跳章前先落盘上一章未存内容，防止串章
            setActiveId(id);
            setActiveContent(null);
            // 触发加载（与点击章节列表同路径）
            window.setTimeout(() => {
              // Editor.tsx 没有显式 loadChapter(id)，但 activeId 变化会触发 effect 自动拉取
            }, 0);
          }}
          onNewChapter={() => {
            // 复用 ChapterMetaEditor 逻辑：通过 setChDialog 打开新建弹窗
            setChDialog({ volumeId: null });
          }}
          onOpenSnapshot={() => setSnapshotOpen(true)}
          onOpenSaveSnapshot={() => openSaveSnapshotDialog()}
          onOpenAIPanel={() => setAiOpen(true)}
          onSwitchAIConfig={(_id) => {
            // 命令面板把选择写入 localStorage，AIPanel 会从 localStorage 读
            // 这里由 CommandPalette 内部 toast 反馈
            toast.info("AI 模型切换已通过 AIPanel 状态保留；面板打开即生效");
          }}
          onBackupNow={() => {
            toast.info("请到「账号设置 → 集成 → 立即备份」执行");
          }}
        />

        {/* 专注模式浮动退出 */}
        {focus && (
          <button
            className="absolute bottom-12 right-5 flex items-center gap-1.5 rounded-full border border-border bg-card px-3 py-1.5 text-xs text-muted-foreground shadow-md transition-colors hover:text-foreground"
            onClick={() => setFocus(false)}
          >
            <Minimize2 className="h-3.5 w-3.5" />
            退出专注（Esc）
          </button>
        )}
      </div>

      {/* 新建章节 */}
      <Dialog open={!!chDialog} onOpenChange={() => setChDialog(null)}>
        <DialogContent className="sm:max-w-sm">
          <DialogHeader>
            <DialogTitle>
              新建章节
              {chDialog &&
                `（序号自动为第 ${chapters.length + 1} 章${
                  chDialog.volumeId
                    ? `，归入「${volumes.find((v) => v.id === chDialog.volumeId)?.title ?? ""}」`
                    : ""
                }）`}
            </DialogTitle>
          </DialogHeader>
          <Input
            value={chTitle}
            onChange={(e) => setChTitle(e.target.value)}
            placeholder="章节名（可选，如：夜探王府）"
            autoFocus
            onKeyDown={(e) => e.key === "Enter" && void createChapter()}
          />
          <DialogFooter>
            <Button onClick={() => void createChapter()}>创建</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* 重命名章节（只改自定义名，序号自动维护） */}
      <Dialog open={!!renaming} onOpenChange={() => setRenaming(null)}>
        <DialogContent className="sm:max-w-sm">
          <DialogHeader>
            <DialogTitle>重命名章节</DialogTitle>
          </DialogHeader>
          <Input
            value={renameValue}
            onChange={(e) => setRenameValue(e.target.value)}
            placeholder="留空则只显示序号"
            autoFocus
            onKeyDown={(e) => e.key === "Enter" && void renameChapter()}
          />
          <DialogFooter>
            <Button onClick={() => void renameChapter()}>保存</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* 新建/重命名分卷 */}
      <Dialog open={!!volDialog} onOpenChange={() => setVolDialog(null)}>
        <DialogContent className="sm:max-w-sm">
          <DialogHeader>
            <DialogTitle>{volDialog?.id === null ? "新建分卷" : "重命名分卷"}</DialogTitle>
          </DialogHeader>
          <Input
            value={volTitle}
            onChange={(e) => setVolTitle(e.target.value)}
            placeholder="如：第一卷 潜龙在渊"
            autoFocus
            onKeyDown={(e) => e.key === "Enter" && void saveVolume()}
          />
          <DialogFooter>
            <Button onClick={() => void saveVolume()}>保存</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* 码字日历 / 每日目标 */}
      <Dialog open={statsOpen} onOpenChange={setStatsOpen}>
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle>码字日历</DialogTitle>
          </DialogHeader>
          <div className="space-y-1.5">
            <div className="flex items-baseline justify-between text-xs">
              <span className="text-muted-foreground">
                今日已写 <span className="font-medium text-foreground tnum">{todayWords.toLocaleString()}</span> 字
              </span>
              {(novel?.daily_goal ?? 0) > 0 && (
                <span className="text-muted-foreground tnum">
                  目标 {novel!.daily_goal.toLocaleString()} 字
                  {todayWords >= novel!.daily_goal && <span className="ml-1 text-primary">已达成 ✓</span>}
                </span>
              )}
            </div>
            {(novel?.daily_goal ?? 0) > 0 && (
              <div className="h-1.5 overflow-hidden rounded bg-muted">
                <div
                  className="h-1.5 rounded bg-primary transition-all"
                  style={{ width: `${Math.min(100, (todayWords / novel!.daily_goal) * 100)}%` }}
                />
              </div>
            )}
          </div>
          <WritingHeatmap stats={statsList} goal={novel?.daily_goal ?? 0} />
          <div className="flex items-center justify-between text-[11px] text-muted-foreground">
            <span className="tnum">
              累计 {writingDays} 天码字 · 连续 {streak} 天
            </span>
            <span>近 15 周</span>
          </div>
          <div className="flex items-center gap-2 border-t border-border pt-3">
            <span className="shrink-0 text-xs">每日目标</span>
            <Input
              value={goalInput}
              onChange={(e) => setGoalInput(e.target.value.replace(/[^\d]/g, ""))}
              className="h-8 w-24 tnum"
              inputMode="numeric"
              placeholder="0"
              onKeyDown={(e) => e.key === "Enter" && void saveGoal()}
            />
            <span className="text-xs text-muted-foreground">字（0 = 不设定）</span>
            <Button size="sm" className="ml-auto h-8" onClick={() => void saveGoal()}>
              保存
            </Button>
          </div>
        </DialogContent>
      </Dialog>

      {/* 全书查找替换 */}
      <Dialog open={searchOpen} onOpenChange={setSearchOpen}>
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle>全书查找替换</DialogTitle>
          </DialogHeader>
          <div className="flex gap-2">
            <Input
              value={searchQ}
              onChange={(e) => setSearchQ(e.target.value)}
              placeholder="查找内容（如角色名、地名）"
              autoFocus
              onKeyDown={(e) => e.key === "Enter" && void runSearch()}
            />
            <Button
              variant="secondary"
              onClick={() => void runSearch()}
              disabled={!searchQ.trim() || searching}
            >
              {searching ? <Loader2 className="h-4 w-4 animate-spin" /> : "查找"}
            </Button>
          </div>
          {searchResults !== null &&
            (searchResults.length === 0 ? (
              <p className="py-4 text-center text-xs text-muted-foreground">
                全书没有找到「{searchQ.trim()}」
              </p>
            ) : (
              <>
                <p className="text-xs text-muted-foreground tnum">
                  共 {searchTotal} 处，分布在 {searchResults.length} 章
                </p>
                <ScrollArea className="max-h-48">
                  <ul className="space-y-0.5">
                    {searchResults.map((r) => (
                      <li key={r.chapter_id}>
                        <button
                          className="flex w-full items-center justify-between rounded-md px-2.5 py-1.5 text-left text-sm transition-colors hover:bg-muted"
                          onClick={() => {
                            setSearchOpen(false);
                            if (r.chapter_id !== activeId) {
                              void flushSave();
                              setActiveId(r.chapter_id);
                            }
                          }}
                        >
                          <span className="min-w-0 truncate">{r.display_title}</span>
                          <span className="shrink-0 text-[11px] text-muted-foreground tnum">
                            {r.count} 处
                          </span>
                        </button>
                      </li>
                    ))}
                  </ul>
                </ScrollArea>
                <div className="flex gap-2 border-t border-border pt-3">
                  <Input
                    value={replaceWith}
                    onChange={(e) => setReplaceWith(e.target.value)}
                    placeholder="替换为（留空 = 删除这些文字）"
                  />
                  <Button
                    variant="destructive"
                    className="shrink-0"
                    onClick={() => void runReplace()}
                    disabled={replacing}
                  >
                    {replacing ? <Loader2 className="h-4 w-4 animate-spin" /> : "全部替换"}
                  </Button>
                </div>
              </>
            ))}
        </DialogContent>
      </Dialog>

      {/* 保存存稿点（手动快照） */}
      <Dialog open={saveSnapshotOpen} onOpenChange={(v) => !v && setSaveSnapshotOpen(false)}>
        <DialogContent className="sm:max-w-sm">
          <DialogHeader>
            <DialogTitle>保存存稿点</DialogTitle>
          </DialogHeader>
          <p className="text-xs text-muted-foreground">
            可填备注（留空则只记录时间）。当前章节的最新内容会被快照下来。
          </p>
          <Input
            value={snapshotLabel}
            onChange={(e) => setSnapshotLabel(e.target.value)}
            placeholder="如：大纲转折点、第三次修改版"
            autoFocus
            maxLength={100}
            onKeyDown={(e) => e.key === "Enter" && void submitSaveSnapshot()}
          />
          <DialogFooter>
            <Button
              variant="ghost"
              onClick={() => setSaveSnapshotOpen(false)}
              disabled={savingSnapshot}
            >
              取消
            </Button>
            <Button onClick={() => void submitSaveSnapshot()} disabled={savingSnapshot}>
              {savingSnapshot ? <Loader2 className="mr-1 h-4 w-4 animate-spin" /> : null}
              保存
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* 章节快照面板（侧边 Sheet：列表/对比/详情 + 恢复二次确认） */}
      {activeId !== null && (
        <SnapshotPanel
          open={snapshotOpen}
          onOpenChange={setSnapshotOpen}
          novelId={novelId}
          chapterId={activeId}
          onBeforeRestore={discardPendingEdits}
          onRestored={() => {
            // 冗余兜底：主 discard 已前移到 onBeforeRestore（restore 请求发出前，关闭 in-flight
            // 窗口内防抖定时器 PUT 旧正文冲掉快照的窄竞态）。此处再 discard 一次，覆盖"请求
            // in-flight 期间又有击键"的极窄残留（面板打开时编辑器不可聚焦，正常不发生）。快照
            // 恢复取代未存击键，故 discard 而非 flush；随后 reloadActiveChapter 的 flush 变 no-op。
            discardPendingEdits();
            void reloadActiveChapter();
          }}
        />
      )}

      {/* 钩子库面板（批次六 c5）：分类 tab + 搜索 + 条目卡 + 插入光标处。
          insert_text 由后端 format_hook_insert 生成（【钩子·分类】提示行 + 示例），
          insertAtCursor 按换行分段插入，每段都是可编辑纯文本 */}
      <HooksPanel
        open={hooksOpen}
        onOpenChange={setHooksOpen}
        onInsert={(hook) => {
          editorRef.current?.insertAtCursor(hook.insert_text);
          setHooksOpen(false);
        }}
      />

      {/* 敏感词检测面板（批次六 c7）：命中列表（点击定位）+ 词库/白名单管理 */}
      <CensorPanel
        open={censorOpen}
        onOpenChange={setCensorOpen}
        novelId={novelId}
        chapterId={activeId}
        onLocate={locateCensorHit}
      />

      {/* 常用词库面板：分类分组 + 点击插入光标处 + 增删改 */}
      <TermsPanel
        open={termsOpen}
        onOpenChange={setTermsOpen}
        novelId={novelId}
        onInsert={(term) => {
          editorRef.current?.insertInline(term.name);
        }}
      />
    </AppShell>
  );
}

/**
 * AI 助手对话框：续写 / 润色 / 头脑风暴（人工写作编辑器的 AI 辅助，走 SSE 流式）。
 *
 * 说明：本组件常驻挂载（state 都在组件内），关闭弹窗只卸载 DialogContent，
 * 进行中的流式请求不会中断，重新打开仍能看到已生成的内容。
 */
function AiAssistDialog({
  open,
  onOpenChange,
  novelId,
  chapterId,
  editorRef,
}: {
  open: boolean;
  onOpenChange: (v: boolean) => void;
  novelId: number;
  chapterId: number | null;
  editorRef: RefObject<EditorHandle | null>;
}) {
  const [tab, setTab] = useState<AiAssistAction>("continue");
  const [instruction, setInstruction] = useState("");
  const [result, setResult] = useState("");
  const [streaming, setStreaming] = useState(false);
  // 润色：打开弹窗瞬间抓取的选区文本与位置（弹窗打开期间编辑器文档不变，位置仍有效）
  const [selText, setSelText] = useState("");
  const selRange = useRef<{ from: number; to: number } | null>(null);

  useEffect(() => {
    if (!open) return;
    setResult("");
    setInstruction("");
    const ed = editorRef.current?.getEditor();
    if (ed && !ed.isDestroyed) {
      const { from, to } = ed.state.selection;
      selRange.current = from === to ? null : { from, to };
      setSelText(from === to ? "" : ed.state.doc.textBetween(from, to, "\n").trim());
    } else {
      selRange.current = null;
      setSelText("");
    }
    // editorRef 是 ref，无需入依赖；chapterId 变化时重抓选区
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, chapterId]);

  async function run(action: AiAssistAction, selectedText = "") {
    setResult("");
    setStreaming(true);
    try {
      await aiAssist(
        novelId,
        { action, selected_text: selectedText, instruction: instruction.trim(), chapter_id: chapterId },
        (t) => setResult((prev) => prev + t)
      );
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "AI 请求失败");
    } finally {
      setStreaming(false);
    }
  }

  /** 纯文本 → 段落 HTML（转义 <，与 TiptapEditor.insertAtCursor 同口径） */
  function toParagraphHtml(text: string) {
    return text
      .split(/\n+/)
      .filter((l) => l.trim())
      .map((l) => `<p>${l.replace(/</g, "&lt;")}</p>`)
      .join("");
  }

  function insertContinue() {
    if (!result.trim()) return;
    editorRef.current?.insertAtCursor(result);
    toast.success("已插入到光标处");
    onOpenChange(false);
  }

  function replaceSelection() {
    const ed = editorRef.current?.getEditor();
    const range = selRange.current;
    if (!ed || ed.isDestroyed || !range || !result.trim()) return;
    // insertContentAt({from,to}) 等价于「删除选区后在原位插入」
    ed.chain().focus().insertContentAt(range, toParagraphHtml(result)).run();
    toast.success("已替换选中文本");
    onOpenChange(false);
  }

  async function copyResult() {
    try {
      await navigator.clipboard.writeText(result);
      toast.success("已复制到剪贴板");
    } catch {
      toast.error("复制失败，请手动选择复制");
    }
  }

  const resultBlock = (placeholder: string) =>
    streaming || result ? (
      <div className="max-h-64 overflow-y-auto rounded-md border border-border bg-muted/30 p-3">
        {streaming && (
          <p className="mb-1 flex items-center gap-1.5 text-[11px] text-muted-foreground">
            <Loader2 className="h-3 w-3 animate-spin" />
            AI 正在生成…
          </p>
        )}
        <p className="whitespace-pre-wrap text-sm leading-relaxed">
          {result}
          {streaming && <span className="animate-pulse">▍</span>}
        </p>
        {!streaming && !result && (
          <p className="text-xs text-muted-foreground">{placeholder}</p>
        )}
      </div>
    ) : null;

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="flex max-h-[85vh] flex-col sm:max-w-xl">
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            <Wand2 className="h-4 w-4" />
            AI 助手
          </DialogTitle>
        </DialogHeader>

        <Tabs
          value={tab}
          onValueChange={(v) => {
            setTab(v as AiAssistAction);
            setResult("");
            setInstruction("");
          }}
        >
          <TabsList className="grid h-8 w-full grid-cols-3">
            <TabsTrigger value="continue" className="h-6 text-xs">
              续写
            </TabsTrigger>
            <TabsTrigger value="polish" className="h-6 text-xs">
              润色
            </TabsTrigger>
            <TabsTrigger value="brainstorm" className="h-6 text-xs">
              头脑风暴
            </TabsTrigger>
          </TabsList>

          {/* 续写 */}
          <TabsContent value="continue" className="space-y-3 pt-1">
            <p className="text-xs text-muted-foreground">
              基于当前章节结尾（最近 2000 字）与作品信息，无缝续写 300-600 字正文。
            </p>
            <Textarea
              className="min-h-16 text-sm"
              value={instruction}
              onChange={(e) => setInstruction(e.target.value)}
              placeholder="续写方向指示（可选），如：让冲突在这里爆发、插入一段回忆"
            />
            {resultBlock("生成结果会显示在这里")}
            <div className="flex justify-end gap-2">
              {result && !streaming && (
                <Button variant="outline" size="sm" onClick={() => void run("continue")}>
                  重新生成
                </Button>
              )}
              {(!result || streaming) && (
                <Button
                  size="sm"
                  disabled={streaming || chapterId === null}
                  onClick={() => void run("continue")}
                >
                  {streaming ? <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" /> : <Sparkles className="mr-1 h-3.5 w-3.5" />}
                  开始续写
                </Button>
              )}
              {result && !streaming && (
                <Button size="sm" onClick={insertContinue}>
                  插入到光标处
                </Button>
              )}
            </div>
          </TabsContent>

          {/* 润色 */}
          <TabsContent value="polish" className="space-y-3 pt-1">
            {selText ? (
              <div className="max-h-28 overflow-y-auto rounded-md border border-border bg-muted/30 p-2.5">
                <p className="mb-1 text-[11px] text-muted-foreground tnum">
                  已选中 {selText.length} 字（超 3000 字后端自动截断）
                </p>
                <p className="whitespace-pre-wrap text-xs leading-relaxed text-muted-foreground">
                  {selText.length > 200 ? selText.slice(0, 200) + "…" : selText}
                </p>
              </div>
            ) : (
              <p className="rounded-md border border-dashed border-border p-3 text-xs text-muted-foreground">
                未检测到选中文字——请先在编辑器中选中要润色的段落，再打开本面板。
              </p>
            )}
            <Textarea
              className="min-h-14 text-sm"
              value={instruction}
              onChange={(e) => setInstruction(e.target.value)}
              placeholder="润色要求（可选），如：加强画面感、压缩对话"
            />
            {resultBlock("润色结果会显示在这里")}
            <div className="flex justify-end gap-2">
              {result && !streaming && (
                <Button variant="outline" size="sm" onClick={() => void run("polish", selText)}>
                  重新生成
                </Button>
              )}
              {(!result || streaming) && (
                <Button
                  size="sm"
                  disabled={streaming || !selText}
                  onClick={() => void run("polish", selText)}
                >
                  {streaming ? <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" /> : <Sparkles className="mr-1 h-3.5 w-3.5" />}
                  开始润色
                </Button>
              )}
              {result && !streaming && (
                <Button size="sm" onClick={replaceSelection}>
                  替换选中文本
                </Button>
              )}
            </div>
          </TabsContent>

          {/* 头脑风暴 */}
          <TabsContent value="brainstorm" className="space-y-3 pt-1">
            <p className="text-xs text-muted-foreground">
              基于作品信息与已有章节概要，针对卡文点给出 3 个剧情走向建议（概述 + 冲突点 + 钩子）。
            </p>
            <Textarea
              className="min-h-16 text-sm"
              value={instruction}
              onChange={(e) => setInstruction(e.target.value)}
              placeholder="你卡在哪里？如：主角拿到玉佩后不知道该怎么推进了"
            />
            {resultBlock("建议会显示在这里")}
            <div className="flex justify-end gap-2">
              {result && !streaming && (
                <Button variant="outline" size="sm" onClick={() => void copyResult()}>
                  复制
                </Button>
              )}
              <Button
                size="sm"
                disabled={streaming}
                onClick={() => void run("brainstorm")}
              >
                {streaming ? <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" /> : <Sparkles className="mr-1 h-3.5 w-3.5" />}
                {result && !streaming ? "再来一组" : "生成建议"}
              </Button>
            </div>
          </TabsContent>
        </Tabs>
      </DialogContent>
    </Dialog>
  );
}
