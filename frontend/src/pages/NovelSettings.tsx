import { useCallback, useEffect, useState } from "react";
import { useParams } from "react-router";
import { CalendarDays, Check, Fingerprint, GitBranch, Landmark, ListChecks, MoreHorizontal, PenLine, Plus, Share2, Trash2, TrendingUp, Users } from "lucide-react";
import { toast } from "sonner";
import AppShell from "@/components/AppShell";
import EvidencePanel from "@/components/EvidencePanel";
import OverviewCards from "@/components/OverviewCards";
import RelationGraph from "@/components/RelationGraph";
import {
  api,
  type Character,
  type Chapter,
  type Foreshadowing,
  type Novel,
  type OutlineNode,
  type PublishDateCheck,
  type PublishPlan,
  type PublishSnapshot,
  type RevisionItem,
  type WorldviewEntry,
  listChapters,
  publishPlanApi,
  publishSnapshotApi,
  revisionApi,
} from "@/lib/api";
import { Badge } from "@/components/ui/badge";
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
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Progress } from "@/components/ui/progress";
import { ScrollArea } from "@/components/ui/scroll-area";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Textarea } from "@/components/ui/textarea";

const CHARACTER_ROLES = ["主角", "配角", "反派", "导师", "其他"];
const WORLDVIEW_CATEGORIES = ["势力", "地理", "历史", "规则", "物品", "其他"];
const FS_STATUSES = ["未回收", "进行中", "已回收"];

/* ---------------- 角色 ---------------- */

function CharactersTab({ novelId }: { novelId: number }) {
  const [items, setItems] = useState<Character[]>([]);
  const [open, setOpen] = useState(false);
  const [editing, setEditing] = useState<Character | null>(null);
  const [form, setForm] = useState({ name: "", role: "配角", tags: "", description: "", relations: "" });

  const load = useCallback(() => {
    api.get<Character[]>(`/api/novels/${novelId}/settings/characters`).then(setItems).catch((e) => toast.error(e.message));
  }, [novelId]);
  useEffect(load, [load]);

  function openDialog(item: Character | null) {
    setEditing(item);
    setForm(
      item
        ? { name: item.name, role: item.role, tags: item.tags, description: item.description, relations: item.relations }
        : { name: "", role: "配角", tags: "", description: "", relations: "" }
    );
    setOpen(true);
  }

  async function save() {
    if (!form.name.trim()) return toast.error("请填写角色名");
    try {
      if (editing) await api.put(`/api/novels/${novelId}/settings/characters/${editing.id}`, form);
      else await api.post(`/api/novels/${novelId}/settings/characters`, form);
      setOpen(false);
      load();
    } catch (e) {
      toast.error((e as Error).message);
    }
  }

  async function remove(item: Character) {
    if (!window.confirm(`删除角色「${item.name}」？`)) return;
    await api.delete(`/api/novels/${novelId}/settings/characters/${item.id}`);
    load();
  }

  return (
    <div>
      <TabHeader title="角色" count={items.length} onAdd={() => openDialog(null)} />
      {items.length === 0 ? (
        <EmptyHint text="创建第一个角色卡片" />
      ) : (
        <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
          {items.map((c) => (
            <div key={c.id} className="rounded-lg border border-border bg-card p-4">
              <div className="flex items-start justify-between">
                <div>
                  <span className="font-content text-base font-semibold">{c.name}</span>
                  <Badge variant="secondary" className="ml-2">{c.role}</Badge>
                </div>
                <ItemMenu onEdit={() => openDialog(c)} onDelete={() => void remove(c)} />
              </div>
              {c.tags && (
                <div className="mt-2 flex flex-wrap gap-1.5">
                  {c.tags.split(/[,，]/).filter(Boolean).map((t) => (
                    <span key={t} className="rounded border border-border px-1.5 py-0.5 text-[11px] text-muted-foreground">
                      {t.trim()}
                    </span>
                  ))}
                </div>
              )}
              {c.description && <p className="mt-2 whitespace-pre-wrap text-sm leading-6 text-muted-foreground">{c.description}</p>}
              {c.relations && <p className="mt-2 border-t border-border pt-2 text-xs text-muted-foreground">关系：{c.relations}</p>}
            </div>
          ))}
        </div>
      )}

      <Dialog open={open} onOpenChange={setOpen}>
        <DialogContent className="sm:max-w-md">
          <DialogHeader><DialogTitle>{editing ? "编辑角色" : "新建角色"}</DialogTitle></DialogHeader>
          <div className="space-y-4">
            <div className="grid grid-cols-2 gap-4">
              <div className="space-y-2">
                <Label>姓名</Label>
                <Input value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value })} />
              </div>
              <div className="space-y-2">
                <Label>定位</Label>
                <Select value={form.role} onValueChange={(v) => setForm({ ...form, role: v })}>
                  <SelectTrigger><SelectValue /></SelectTrigger>
                  <SelectContent>
                    {CHARACTER_ROLES.map((r) => <SelectItem key={r} value={r}>{r}</SelectItem>)}
                  </SelectContent>
                </Select>
              </div>
            </div>
            <div className="space-y-2">
              <Label>性格标签（逗号分隔）</Label>
              <Input value={form.tags} onChange={(e) => setForm({ ...form, tags: e.target.value })} placeholder="冷静，护短，嘴硬" />
            </div>
            <div className="space-y-2">
              <Label>人物小传</Label>
              <Textarea rows={4} value={form.description} onChange={(e) => setForm({ ...form, description: e.target.value })} />
            </div>
            <div className="space-y-2">
              <Label>人物关系</Label>
              <Textarea rows={2} value={form.relations} onChange={(e) => setForm({ ...form, relations: e.target.value })} placeholder="与××是师徒；与××有血仇…" />
            </div>
          </div>
          <DialogFooter><Button onClick={() => void save()}>保存</Button></DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}

/* ---------------- 世界观 ---------------- */

/** 批次五 t6：era 徽标（照伏笔章号徽标配方）；空 era 用灰字降级（照"未挂章"配方） */
const WV_ERA_BADGE = "rounded border border-border px-1.5 py-0.5 text-[11px] tnum";
const WV_ERA_BADGE_EMPTY = "rounded border border-border px-1.5 py-0.5 text-[11px] text-muted-foreground";

function WorldviewTab({ novelId }: { novelId: number }) {
  const [items, setItems] = useState<WorldviewEntry[]>([]);
  const [open, setOpen] = useState(false);
  const [editing, setEditing] = useState<WorldviewEntry | null>(null);
  const [view, setView] = useState<"列表" | "时间轴">("列表");
  const [form, setForm] = useState({ category: "其他", title: "", content: "", era: "" });

  const load = useCallback(() => {
    api.get<WorldviewEntry[]>(`/api/novels/${novelId}/settings/worldview`).then(setItems).catch((e) => toast.error(e.message));
  }, [novelId]);
  useEffect(load, [load]);

  const grouped = WORLDVIEW_CATEGORIES.map((cat) => ({
    cat,
    list: items.filter((i) => i.category === cat),
  })).filter((g) => g.list.length > 0);

  async function save() {
    if (!form.title.trim()) return toast.error("请填写标题");
    try {
      if (editing) await api.put(`/api/novels/${novelId}/settings/worldview/${editing.id}`, form);
      else await api.post(`/api/novels/${novelId}/settings/worldview`, form);
      setOpen(false);
      load();
    } catch (e) {
      toast.error((e as Error).message);
    }
  }

  return (
    <div>
      <TabHeader title="世界观" count={items.length} onAdd={() => { setEditing(null); setForm({ category: "其他", title: "", content: "", era: "" }); setOpen(true); }} />

      {/* 列表 / 时间轴视图切换（照伏笔筛选 chips 配方） */}
      <div className="mb-3 flex flex-wrap gap-1.5">
        {(["列表", "时间轴"] as const).map((v) => (
          <button
            key={v}
            onClick={() => setView(v)}
            className={`rounded-full border px-2.5 py-0.5 text-xs transition-colors ${
              view === v
                ? "border-primary bg-primary text-primary-foreground"
                : "border-border text-muted-foreground hover:bg-muted"
            }`}
          >
            {v}
          </button>
        ))}
      </div>

      {items.length === 0 ? (
        <EmptyHint text="记录势力、地理、规则等设定" />
      ) : view === "时间轴" ? (
        /* 时间轴视图：后端已按 era 升序（空最后、同 era 内 id 稳定）返回，直用此序竖排。
           左侧圆点+竖线纯 CSS 零依赖；content 截断配 title 悬停看全文（克制做法）。 */
        <div className="relative space-y-3 pl-6">
          <div className="absolute bottom-3 left-[7px] top-3 w-px bg-border" aria-hidden />
          {items.map((w) => (
            <div key={w.id} className="relative">
              <span className="absolute -left-6 top-[19px] h-3.5 w-3.5 rounded-full border-2 border-primary bg-background" aria-hidden />
              <div className="rounded-lg border border-border bg-card p-4">
                <div className="flex flex-wrap items-center gap-1.5">
                  {w.era ? (
                    <span className={WV_ERA_BADGE}>{w.era}</span>
                  ) : (
                    <span className={WV_ERA_BADGE_EMPTY}>未标年代</span>
                  )}
                  <span className="font-medium">{w.title}</span>
                </div>
                {w.content && (
                  <p className="mt-1.5 truncate text-sm leading-6 text-muted-foreground" title={w.content}>
                    {w.content}
                  </p>
                )}
              </div>
            </div>
          ))}
        </div>
      ) : (
        <div className="space-y-6">
          {grouped.map((g) => (
            <div key={g.cat}>
              <h3 className="mb-2 text-xs font-medium tracking-widest text-muted-foreground">{g.cat}</h3>
              <div className="space-y-2">
                {g.list.map((w) => (
                  <div key={w.id} className="rounded-lg border border-border bg-card p-4">
                    <div className="flex items-start justify-between">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="font-medium">{w.title}</span>
                        {w.era && <span className={WV_ERA_BADGE}>{w.era}</span>}
                      </div>
                      <ItemMenu
                        onEdit={() => { setEditing(w); setForm({ category: w.category, title: w.title, content: w.content, era: w.era ?? "" }); setOpen(true); }}
                        onDelete={async () => {
                          if (window.confirm(`删除「${w.title}」？`)) {
                            await api.delete(`/api/novels/${novelId}/settings/worldview/${w.id}`);
                            load();
                          }
                        }}
                      />
                    </div>
                    {w.content && <p className="mt-1.5 whitespace-pre-wrap text-sm leading-6 text-muted-foreground">{w.content}</p>}
                  </div>
                ))}
              </div>
            </div>
          ))}
        </div>
      )}

      <Dialog open={open} onOpenChange={setOpen}>
        <DialogContent className="sm:max-w-md">
          <DialogHeader><DialogTitle>{editing ? "编辑条目" : "新建条目"}</DialogTitle></DialogHeader>
          <div className="space-y-4">
            <div className="grid grid-cols-1 gap-4 sm:grid-cols-3">
              <div className="space-y-2">
                <Label>分类</Label>
                <Select value={form.category} onValueChange={(v) => setForm({ ...form, category: v })}>
                  <SelectTrigger><SelectValue /></SelectTrigger>
                  <SelectContent>
                    {WORLDVIEW_CATEGORIES.map((c) => <SelectItem key={c} value={c}>{c}</SelectItem>)}
                  </SelectContent>
                </Select>
              </div>
              <div className="col-span-2 space-y-2">
                <Label>标题</Label>
                <Input value={form.title} onChange={(e) => setForm({ ...form, title: e.target.value })} />
              </div>
            </div>
            <div className="space-y-2">
              <Label>年代</Label>
              <Input value={form.era} onChange={(e) => setForm({ ...form, era: e.target.value })} placeholder="如：太古三年 / 开朝300年" />
            </div>
            <div className="space-y-2">
              <Label>内容</Label>
              <Textarea rows={5} value={form.content} onChange={(e) => setForm({ ...form, content: e.target.value })} />
            </div>
          </div>
          <DialogFooter><Button onClick={() => void save()}>保存</Button></DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}

/* ---------------- 伏笔 ---------------- */

/** 筛选 chips 档位（含"全部"） */
const FS_FILTERS = ["全部", "未回收", "进行中", "已回收"];

/** 状态徽标配色（amber/green 照 Factory.tsx 配方；“进行中=蓝”为本面板自选，Factory 无此色） */
const FS_STATUS_BADGE: Record<string, string> = {
  未回收: "bg-amber-500/10 text-amber-600 dark:text-amber-400",
  进行中: "bg-blue-500/10 text-blue-600 dark:text-blue-400",
  已回收: "bg-green-500/10 text-green-600 dark:text-green-400",
};

/** Select 的空值哨兵：radix SelectItem 的 value 只接受 string，null 走哨兵值 */
const FS_SELECT_NONE = "none";

/** 保存伏笔的请求体。PUT 语义：这 4 个新字段显式传 null = 清空、不传 = 保留原值，
 *  所以保存时总是把 4 个字段全部带上（null 也显式传）。 */
interface ForeshadowingPayload {
  title: string;
  content: string;
  status: string;
  planted_chapter_id: number | null;
  planted_chapter_no: number | null;
  resolution_note: string;
  linked_character_id: number | null;
}

function ForeshadowingTab({ novelId }: { novelId: number }) {
  const [items, setItems] = useState<Foreshadowing[]>([]);
  const [chapters, setChapters] = useState<Chapter[]>([]);
  const [characters, setCharacters] = useState<Character[]>([]);
  const [filter, setFilter] = useState<string>("全部");
  const [open, setOpen] = useState(false);
  const [editing, setEditing] = useState<Foreshadowing | null>(null);
  const [form, setForm] = useState<ForeshadowingPayload>({
    title: "",
    content: "",
    status: "未回收",
    planted_chapter_id: null,
    planted_chapter_no: null,
    resolution_note: "",
    linked_character_id: null,
  });

  const load = useCallback(() => {
    api.get<Foreshadowing[]>(`/api/novels/${novelId}/settings/foreshadowings`).then(setItems).catch((e) => toast.error(e.message));
  }, [novelId]);
  useEffect(load, [load]);

  // 章节下拉数据源：照抄项目现成的 listChapters（埋设章节选项按全书章号升序）
  useEffect(() => {
    listChapters(novelId)
      .then((list) => setChapters([...list].sort((a, b) => a.number - b.number)))
      .catch((e) => toast.error(e.message));
  }, [novelId]);
  // 人物下拉数据源：照抄 CharactersTab 的现成加载方式
  useEffect(() => {
    api.get<Character[]>(`/api/novels/${novelId}/settings/characters`).then(setCharacters).catch((e) => toast.error(e.message));
  }, [novelId]);

  const counts: Record<string, number> = {
    全部: items.length,
    未回收: items.filter((i) => i.status === "未回收").length,
    进行中: items.filter((i) => i.status === "进行中").length,
    已回收: items.filter((i) => i.status === "已回收").length,
  };
  const visible = filter === "全部" ? items : items.filter((i) => i.status === filter);

  function openDialog(item: Foreshadowing | null) {
    setEditing(item);
    setForm(
      item
        ? {
            title: item.title,
            content: item.content,
            status: item.status,
            planted_chapter_id: item.planted_chapter_id ?? null,
            planted_chapter_no: item.planted_chapter_no ?? null,
            resolution_note: item.resolution_note ?? "",
            linked_character_id: item.linked_character_id ?? null,
          }
        : {
            title: "",
            content: "",
            status: "未回收",
            planted_chapter_id: null,
            planted_chapter_no: null,
            resolution_note: "",
            linked_character_id: null,
          }
    );
    setOpen(true);
  }

  /** 选中章节时把该书的全书章号（Chapter.number）写入冗余字段 planted_chapter_no；
   *  选"未挂章"则两者一起清空。 */
  function pickChapter(value: string) {
    if (value === FS_SELECT_NONE) {
      setForm({ ...form, planted_chapter_id: null, planted_chapter_no: null });
      return;
    }
    const ch = chapters.find((c) => String(c.id) === value);
    setForm({ ...form, planted_chapter_id: ch ? ch.id : null, planted_chapter_no: ch ? ch.number : null });
  }

  async function save() {
    if (!form.title.trim()) return toast.error("请填写标题");
    // 后端 PUT 语义要求显式传 null 才清空：4 个新字段总是全量带上（null 也显式传）
    const payload: ForeshadowingPayload = { ...form, title: form.title.trim() };
    try {
      if (editing) await api.put(`/api/novels/${novelId}/settings/foreshadowings/${editing.id}`, payload);
      else await api.post(`/api/novels/${novelId}/settings/foreshadowings`, payload);
      setOpen(false);
      load();
    } catch (e) {
      toast.error((e as Error).message);
    }
  }

  return (
    <div>
      <TabHeader title="伏笔" count={items.length} onAdd={() => openDialog(null)} />

      {/* 状态筛选 chips */}
      <div className="mb-3 flex flex-wrap gap-1.5">
        {FS_FILTERS.map((f) => (
          <button
            key={f}
            onClick={() => setFilter(f)}
            className={`rounded-full border px-2.5 py-0.5 text-xs transition-colors ${
              filter === f
                ? "border-primary bg-primary text-primary-foreground"
                : "border-border text-muted-foreground hover:bg-muted"
            }`}
          >
            {f}
            <span className="ml-1 tnum">{counts[f] ?? 0}</span>
          </button>
        ))}
      </div>

      {visible.length === 0 ? (
        <EmptyHint text={items.length === 0 ? "埋下的伏笔记在这里，别忘回收" : "该状态下暂无伏笔"} />
      ) : (
        <div className="space-y-2">
          {visible.map((f) => (
            <div
              key={f.id}
              className={`rounded-lg border border-border bg-card p-4 ${f.status === "已回收" ? "opacity-60" : ""}`}
            >
              <div className="flex items-start justify-between">
                <div className="flex flex-wrap items-center gap-1.5">
                  <span className="font-medium">{f.title}</span>
                  <span className={`rounded px-1.5 py-0.5 text-[11px] ${FS_STATUS_BADGE[f.status] ?? ""}`}>{f.status}</span>
                  {f.planted_chapter_no !== null ? (
                    <span className="rounded border border-border px-1.5 py-0.5 text-[11px] tnum">第{f.planted_chapter_no}章</span>
                  ) : (
                    <span className="rounded border border-border px-1.5 py-0.5 text-[11px] text-muted-foreground">未挂章</span>
                  )}
                </div>
                <ItemMenu
                  onEdit={() => openDialog(f)}
                  onDelete={async () => {
                    if (window.confirm(`删除伏笔「${f.title}」？`)) {
                      await api.delete(`/api/novels/${novelId}/settings/foreshadowings/${f.id}`);
                      load();
                    }
                  }}
                />
              </div>
              {f.content && <p className="mt-1.5 whitespace-pre-wrap text-sm leading-6 text-muted-foreground">{f.content}</p>}
              {f.resolution_note && (
                <p className="mt-1.5 truncate text-xs text-muted-foreground" title={f.resolution_note}>
                  推进：{f.resolution_note}
                </p>
              )}
            </div>
          ))}
        </div>
      )}

      <Dialog open={open} onOpenChange={setOpen}>
        <DialogContent className="sm:max-w-md">
          <DialogHeader><DialogTitle>{editing ? "编辑伏笔" : "新建伏笔"}</DialogTitle></DialogHeader>
          <div className="space-y-4">
            <div className="grid grid-cols-1 gap-4 sm:grid-cols-3">
              <div className="space-y-2">
                <Label>状态</Label>
                <Select value={form.status} onValueChange={(v) => setForm({ ...form, status: v })}>
                  <SelectTrigger><SelectValue /></SelectTrigger>
                  <SelectContent>
                    {FS_STATUSES.map((s) => <SelectItem key={s} value={s}>{s}</SelectItem>)}
                  </SelectContent>
                </Select>
              </div>
              <div className="col-span-2 space-y-2">
                <Label>标题</Label>
                <Input value={form.title} onChange={(e) => setForm({ ...form, title: e.target.value })} />
              </div>
            </div>
            <div className="grid grid-cols-2 gap-4">
              <div className="space-y-2">
                <Label>埋设章节</Label>
                <Select
                  value={form.planted_chapter_id === null ? FS_SELECT_NONE : String(form.planted_chapter_id)}
                  onValueChange={pickChapter}
                >
                  <SelectTrigger><SelectValue /></SelectTrigger>
                  <SelectContent>
                    <SelectItem value={FS_SELECT_NONE}>未挂章</SelectItem>
                    {chapters.map((c) => (
                      <SelectItem key={c.id} value={String(c.id)}>{c.display_title}</SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
              <div className="space-y-2">
                <Label>关联人物</Label>
                <Select
                  value={form.linked_character_id === null ? FS_SELECT_NONE : String(form.linked_character_id)}
                  onValueChange={(v) => setForm({ ...form, linked_character_id: v === FS_SELECT_NONE ? null : Number(v) })}
                >
                  <SelectTrigger><SelectValue /></SelectTrigger>
                  <SelectContent>
                    <SelectItem value={FS_SELECT_NONE}>不关联</SelectItem>
                    {characters.map((c) => (
                      <SelectItem key={c.id} value={String(c.id)}>{c.name}</SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
            </div>
            <div className="space-y-2">
              <Label>伏笔内容与回收计划</Label>
              <Textarea rows={4} value={form.content} onChange={(e) => setForm({ ...form, content: e.target.value })} />
            </div>
            <div className="space-y-2">
              <Label>推进备注</Label>
              <Textarea rows={2} value={form.resolution_note} onChange={(e) => setForm({ ...form, resolution_note: e.target.value })} placeholder="伏笔最新推进到哪里…" />
            </div>
          </div>
          <DialogFooter><Button onClick={() => void save()}>保存</Button></DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}

/* ---------------- 修订校勘清单（批次五 t8） ---------------- */

/** Tab 徽标配色：全完成变绿（照伏笔"已回收"徽标 green 配方），进行中灰 */
const REV_BADGE_DONE = "bg-green-500/10 text-green-600 dark:text-green-400";
const REV_BADGE_TODO = "bg-muted text-muted-foreground";

function RevisionTab({
  novelId,
  items,
  reload,
}: {
  novelId: number;
  items: RevisionItem[];
  reload: () => void;
}) {
  const [draft, setDraft] = useState("");

  // 进度统计本地算（响应保持纯列表，与伏笔/世界观端点形状一致）
  const doneCount = items.filter((i) => i.done).length;
  const total = items.length;
  const allDone = total > 0 && doneCount === total;
  const pct = total === 0 ? 0 : Math.round((doneCount / total) * 100);

  async function add() {
    const title = draft.trim();
    if (!title) return toast.error("请填写要修订的内容");
    try {
      await revisionApi.create(novelId, { title });
      setDraft("");
      reload();
    } catch (e) {
      toast.error((e as Error).message);
    }
  }

  async function toggle(item: RevisionItem) {
    try {
      await revisionApi.update(novelId, item.id, { done: !item.done });
      reload();
    } catch (e) {
      toast.error((e as Error).message);
    }
  }

  async function remove(item: RevisionItem) {
    if (!window.confirm(`删除修订项「${item.title}」？`)) return;
    try {
      await revisionApi.remove(novelId, item.id);
      reload();
    } catch (e) {
      toast.error((e as Error).message);
    }
  }

  return (
    <div>
      {/* 顶部进度条：done/total 百分比；全完成 100% 变绿 */}
      <div className="mb-4">
        <div className="mb-1.5 flex items-center justify-between text-xs text-muted-foreground">
          <span>修订进度</span>
          <span className="tnum">
            {doneCount}/{total}
            {allDone && " · 全部完成"}
          </span>
        </div>
        <Progress value={pct} className={allDone ? "[&>div]:bg-green-500" : undefined} />
      </div>

      {/* 输入框 + 添加钮（回车可提交） */}
      <div className="mb-4 flex gap-2">
        <Input
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter") void add();
          }}
          placeholder="要改什么？如：第三章时间线前后矛盾"
          maxLength={200}
        />
        <Button size="sm" variant="outline" className="h-8 shrink-0" onClick={() => void add()}>
          <Plus className="mr-1 h-4 w-4" />
          添加
        </Button>
      </div>

      {items.length === 0 ? (
        <EmptyHint text="把要修订的地方记成清单，逐条勾掉" />
      ) : (
        <div className="space-y-2">
          {items.map((item) => (
            <div
              key={item.id}
              className={`flex items-center gap-3 rounded-lg border border-border bg-card px-4 py-3 ${
                item.done ? "opacity-60" : ""
              }`}
            >
              <button
                onClick={() => void toggle(item)}
                aria-label={item.done ? "标记为未完成" : "标记为已完成"}
                className={`flex h-5 w-5 shrink-0 items-center justify-center rounded border transition-colors ${
                  item.done
                    ? "border-green-500 bg-green-500 text-white"
                    : "border-muted-foreground/40 hover:border-primary"
                }`}
              >
                {item.done && <Check className="h-3.5 w-3.5" />}
              </button>
              <span className={`flex-1 text-sm ${item.done ? "line-through" : ""}`}>{item.title}</span>
              <button
                onClick={() => void remove(item)}
                className="rounded p-1 text-muted-foreground hover:bg-muted hover:text-destructive"
                title="删除"
              >
                <Trash2 className="h-3.5 w-3.5" />
              </button>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

/* ---------------- 连载排期（批次五 t9） ---------------- */

/** 周几中文名（口径与后端一致：date.weekday()+1，周一=1…周日=7） */
const WEEKDAY_NAMES: Record<number, string> = {
  1: "周一",
  2: "周二",
  3: "周三",
  4: "周四",
  5: "周五",
  6: "周六",
  7: "周日",
};
const WEEKDAY_NOS = [1, 2, 3, 4, 5, 6, 7];

/** 表单态（weekdays 用数字数组承接 chips 多选，保存时序列化成 "3,6"） */
interface ScheduleForm {
  next_chapter_title: string;
  target_words: string; // 输入框字符串；"" = 未填（保存时转 null）
  weekdays: number[];
  next_date: string;
}

function ScheduleTab({ novelId }: { novelId: number }) {
  const [plan, setPlan] = useState<PublishPlan | null>(null);
  const [open, setOpen] = useState(false);
  const [form, setForm] = useState<ScheduleForm>({
    next_chapter_title: "",
    target_words: "",
    weekdays: [],
    next_date: "",
  });
  const [check, setCheck] = useState<PublishDateCheck | null>(null);

  const load = useCallback(() => {
    publishPlanApi
      .get(novelId)
      .then((p) => {
        setPlan(p);
        if (p === null) setOpen(false); // 计划被清（他端删除）时回到引导态
      })
      .catch((e) => toast.error(e.message));
  }, [novelId]);
  useEffect(load, [load]);

  // 实时校验（t9 灵魂）：选中日期后立即调 check-date（后端按已保存计划判定）。
  // alive 哨兵丢弃乱序慢响应；接口失败静默不显示（克制风格）。
  useEffect(() => {
    if (!open || !form.next_date) {
      setCheck(null);
      return;
    }
    let alive = true;
    publishPlanApi
      .checkDate(novelId, form.next_date)
      .then((res) => {
        if (alive) setCheck(res);
      })
      .catch(() => {
        if (alive) setCheck(null);
      });
    return () => {
      alive = false;
    };
  }, [novelId, open, form.next_date]);

  /** 表单当前所选更新日的中文名（结果行括号里的「设定更新日」） */
  const plannedNames = [...form.weekdays]
    .sort((a, b) => a - b)
    .map((no) => WEEKDAY_NAMES[no])
    .join("、");

  function openForm() {
    setForm(
      plan
        ? {
            next_chapter_title: plan.next_chapter_title,
            target_words: plan.target_words === null ? "" : String(plan.target_words),
            weekdays: plan.weekdays.split(",").filter(Boolean).map(Number),
            next_date: plan.next_date,
          }
        : { next_chapter_title: "", target_words: "", weekdays: [], next_date: "" }
    );
    setCheck(null);
    setOpen(true);
  }

  function closeForm() {
    setOpen(false);
    setCheck(null);
  }

  /** 更新日 chips 多选：点选高亮/再点取消（照 t3 筛选 chips 配色，多选语义） */
  function toggleWeekday(no: number) {
    setForm((f) => ({
      ...f,
      weekdays: f.weekdays.includes(no) ? f.weekdays.filter((d) => d !== no) : [...f.weekdays, no],
    }));
  }

  async function save() {
    if (!form.next_chapter_title.trim()) return toast.error("请填写下一章标题");
    if (form.weekdays.length === 0) return toast.error("请至少选择一个更新日");
    if (!form.next_date) return toast.error("请选择下次更新日期");
    const tw = form.target_words.trim();
    if (tw && (!Number.isInteger(Number(tw)) || Number(tw) < 1)) {
      return toast.error("单章目标字数需为不小于 1 的整数");
    }
    try {
      await publishPlanApi.save(novelId, {
        next_chapter_title: form.next_chapter_title.trim(),
        target_words: tw === "" ? null : Number(tw),
        weekdays: [...form.weekdays].sort((a, b) => a - b).join(","),
        next_date: form.next_date,
      });
      toast.success("排期已保存");
      closeForm();
      load();
    } catch (e) {
      toast.error((e as Error).message);
    }
  }

  const formBlock = (
    <div className="space-y-4 rounded-lg border border-border bg-card p-4">
      <div className="space-y-2">
        <Label>下一章标题</Label>
        <Input
          value={form.next_chapter_title}
          onChange={(e) => setForm({ ...form, next_chapter_title: e.target.value })}
          placeholder="如：第九章 暗流"
          maxLength={200}
        />
      </div>
      <div className="grid grid-cols-2 gap-4">
        <div className="space-y-2">
          <Label>单章目标字数（可空）</Label>
          <Input
            type="number"
            min={1}
            value={form.target_words}
            onChange={(e) => setForm({ ...form, target_words: e.target.value })}
            placeholder="如 3000"
          />
        </div>
        <div className="space-y-2">
          <Label>下次更新日期</Label>
          <Input
            type="date"
            value={form.next_date}
            onChange={(e) => setForm({ ...form, next_date: e.target.value })}
          />
          {/* 实时校验结果行：符合=绿色 / 不符合=橙色 / 接口失败=静默不显示 */}
          {check && (
            <p
              className={`text-xs leading-5 ${
                check.ok ? "text-green-600 dark:text-green-400" : "text-orange-600 dark:text-orange-400"
              }`}
            >
              {check.ok
                ? `所选日期为${check.weekday_name}，符合设定更新频率（${plannedNames}）`
                : `所选日期为${check.weekday_name}，不在设定更新日（${plannedNames}）`}
            </p>
          )}
        </div>
      </div>
      <div className="space-y-2">
        <Label>更新日（可多选）</Label>
        <div className="flex flex-wrap gap-1.5">
          {WEEKDAY_NOS.map((no) => (
            <button
              key={no}
              type="button"
              onClick={() => toggleWeekday(no)}
              className={`rounded-full border px-2.5 py-0.5 text-xs transition-colors ${
                form.weekdays.includes(no)
                  ? "border-primary bg-primary text-primary-foreground"
                  : "border-border text-muted-foreground hover:bg-muted"
              }`}
            >
              {WEEKDAY_NAMES[no]}
            </button>
          ))}
        </div>
      </div>
      <div className="flex gap-2">
        <Button size="sm" onClick={() => void save()}>
          保存排期
        </Button>
        <Button size="sm" variant="ghost" onClick={closeForm}>
          取消
        </Button>
      </div>
    </div>
  );

  if (open) {
    return (
      <div>
        <div className="mb-4">
          <p className="text-sm text-muted-foreground">{plan ? "修改更新计划" : "设定更新计划"}</p>
        </div>
        {formBlock}
      </div>
    );
  }

  if (plan === null) {
    // 引导态：说明用途 + 「开始排期」展开表单
    return (
      <div className="rounded-lg border border-dashed border-input py-16 text-center">
        <p className="text-sm text-muted-foreground">还没设置连载排期</p>
        <p className="mx-auto mt-1.5 max-w-md text-xs leading-5 text-muted-foreground">
          定好每周哪几天更新、下一章写什么、单章目标多少字，再选下次更新日——
          选日期时会实时告诉你那天是不是更新日。
        </p>
        <Button size="sm" variant="outline" className="mt-4 h-8" onClick={openForm}>
          <CalendarDays className="mr-1 h-4 w-4" />
          开始排期
        </Button>
      </div>
    );
  }

  // 已设置：只读卡 + 「修改计划」展开表单
  const plannedNamesRO = plan.weekdays
    .split(",")
    .filter(Boolean)
    .map((n) => WEEKDAY_NAMES[Number(n)] ?? `周${n}`)
    .join("、");
  return (
    <div>
      <div className="mb-4 flex items-center justify-between">
        <p className="text-sm text-muted-foreground">当前排期</p>
        <Button size="sm" variant="outline" className="h-8" onClick={openForm}>
          <PenLine className="mr-1 h-4 w-4" />
          修改计划
        </Button>
      </div>
      <div className="rounded-lg border border-border bg-card p-4">
        <div className="flex flex-wrap items-center gap-1.5">
          <span className="font-content text-base font-semibold">{plan.next_chapter_title}</span>
          {plan.target_words !== null && (
            <span className="rounded border border-border px-1.5 py-0.5 text-[11px] tnum">
              目标 {plan.target_words} 字
            </span>
          )}
        </div>
        <div className="mt-3 space-y-1.5 text-sm">
          <p className="text-muted-foreground">更新日：{plannedNamesRO}</p>
          <p className="text-muted-foreground tnum">下次更新：{plan.next_date}</p>
        </div>
      </div>
    </div>
  );
}

/* ---------------- 发布数据快照（批次五 t10） ---------------- */

/** 表单态：数字字段用字符串承接输入框（保存时转换；score "" = 未填） */
interface PublishForm {
  recorded_date: string;
  reads: string;
  comments: string;
  favorites: string;
  score: string;
}

const EMPTY_PUBLISH_FORM: PublishForm = {
  recorded_date: "",
  reads: "",
  comments: "",
  favorites: "",
  score: "",
};

/** 环比增量配色：增=绿 / 减=红 / 持平=灰 */
function deltaCls(d: number): string {
  if (d > 0) return "text-green-600 dark:text-green-400";
  if (d < 0) return "text-red-600 dark:text-red-400";
  return "text-muted-foreground";
}

/** 环比增量文本：+123 / -45 / ±0 */
function deltaText(d: number): string {
  if (d > 0) return `+${d}`;
  if (d < 0) return String(d); // 负号自带
  return "±0";
}

/** 单项数值 + 环比增量（首条无上一条可比，只显数值） */
function DeltaCell({ value, delta }: { value: number; delta: number | null }) {
  return (
    <span className="text-sm tnum">
      {value}
      {delta !== null && (
        <span className={`ml-1.5 text-xs ${deltaCls(delta)}`}>{deltaText(delta)}</span>
      )}
    </span>
  );
}

function PublishTab({ novelId }: { novelId: number }) {
  const [items, setItems] = useState<PublishSnapshot[]>([]);
  const [open, setOpen] = useState(false); // 新录入表单展开
  const [editingId, setEditingId] = useState<number | null>(null); // 行内编辑展开
  const [form, setForm] = useState<PublishForm>(EMPTY_PUBLISH_FORM);

  const load = useCallback(() => {
    publishSnapshotApi
      .list(novelId)
      .then(setItems)
      .catch((e) => toast.error(e.message));
  }, [novelId]);
  useEffect(load, [load]);

  function openCreate() {
    setEditingId(null);
    setForm(EMPTY_PUBLISH_FORM);
    setOpen(true);
  }

  // 行内编辑：展开表单预填该行当前值
  function openEdit(item: PublishSnapshot) {
    setOpen(false);
    setEditingId(item.id);
    setForm({
      recorded_date: item.recorded_date,
      reads: String(item.reads),
      comments: String(item.comments),
      favorites: String(item.favorites),
      score: item.score === null ? "" : String(item.score),
    });
  }

  function closeForm() {
    setOpen(false);
    setEditingId(null);
    setForm(EMPTY_PUBLISH_FORM);
  }

  async function save() {
    if (!form.recorded_date) return toast.error("请选择日期");
    const reads = Number(form.reads);
    const comments = Number(form.comments);
    const favorites = Number(form.favorites);
    if (!Number.isInteger(reads) || reads < 0) return toast.error("阅读量需为不小于 0 的整数");
    if (!Number.isInteger(comments) || comments < 0) return toast.error("评论数需为不小于 0 的整数");
    if (!Number.isInteger(favorites) || favorites < 0) return toast.error("收藏数需为不小于 0 的整数");
    const sc = form.score.trim();
    if (sc !== "") {
      const v = Number(sc);
      if (!Number.isFinite(v) || v < 0 || v > 10) return toast.error("评分需在 0~10 之间");
    }
    const payload = {
      recorded_date: form.recorded_date,
      reads,
      comments,
      favorites,
      score: sc === "" ? null : Number(sc),
    };
    try {
      if (editingId !== null) {
        await publishSnapshotApi.update(novelId, editingId, payload);
        toast.success("已保存");
      } else {
        await publishSnapshotApi.create(novelId, payload);
        toast.success("已录入");
      }
      closeForm();
      load();
    } catch (e) {
      // 撞日 422：ApiError.message 即后端 detail（"当日已有记录，请在原记录上修改"）
      toast.error((e as Error).message);
    }
  }

  async function remove(item: PublishSnapshot) {
    if (!window.confirm(`删除 ${item.recorded_date} 的发布记录？`)) return;
    try {
      await publishSnapshotApi.remove(novelId, item.id);
      if (editingId === item.id) closeForm(); // 删掉正在编辑的行时收起表单
      load();
    } catch (e) {
      toast.error((e as Error).message);
    }
  }

  // 评分列全空则不显示评分头（grid 列模板随之少一列）
  const showScore = items.some((i) => i.score !== null);
  const gridCls = showScore
    ? "grid grid-cols-[7.5rem_1fr_1fr_1fr_6.5rem_4rem] items-center gap-2"
    : "grid grid-cols-[7.5rem_1fr_1fr_1fr_4rem] items-center gap-2";

  const formBlock = (
    <div className="space-y-4 rounded-lg border border-border bg-card p-4">
      <div className="grid grid-cols-2 gap-4">
        <div className="space-y-2">
          <Label>日期</Label>
          <Input
            type="date"
            value={form.recorded_date}
            onChange={(e) => setForm({ ...form, recorded_date: e.target.value })}
          />
        </div>
        <div className="space-y-2">
          <Label>评分（可空，0~10）</Label>
          <Input
            type="number"
            min={0}
            max={10}
            step={0.1}
            value={form.score}
            onChange={(e) => setForm({ ...form, score: e.target.value })}
            placeholder="如 8.9；不填 = 不记录"
          />
        </div>
      </div>
      <div className="grid grid-cols-3 gap-4">
        <div className="space-y-2">
          <Label>阅读量</Label>
          <Input
            type="number"
            min={0}
            step={1}
            value={form.reads}
            onChange={(e) => setForm({ ...form, reads: e.target.value })}
            placeholder="平台后台阅读数"
          />
        </div>
        <div className="space-y-2">
          <Label>评论数</Label>
          <Input
            type="number"
            min={0}
            step={1}
            value={form.comments}
            onChange={(e) => setForm({ ...form, comments: e.target.value })}
            placeholder="平台后台评论数"
          />
        </div>
        <div className="space-y-2">
          <Label>收藏数</Label>
          <Input
            type="number"
            min={0}
            step={1}
            value={form.favorites}
            onChange={(e) => setForm({ ...form, favorites: e.target.value })}
            placeholder="平台后台收藏数"
          />
        </div>
      </div>
      <div className="flex gap-2">
        <Button size="sm" onClick={() => void save()}>
          {editingId !== null ? "保存修改" : "录入"}
        </Button>
        <Button size="sm" variant="ghost" onClick={closeForm}>
          取消
        </Button>
      </div>
    </div>
  );

  if (items.length === 0) {
    if (open) {
      return (
        <div>
          <p className="mb-4 text-sm text-muted-foreground">录入第一条发布数据</p>
          {formBlock}
        </div>
      );
    }
    // 空态：诚实口径——北斗不自动抓取平台数据，绝不造假数据
    return (
      <div className="rounded-lg border border-dashed border-input py-16 text-center">
        <p className="mx-auto max-w-md text-sm leading-6 text-muted-foreground">
          还没有发布数据。北斗不自动抓取平台数据，在这里手动录入平台后台的数字，记录成长轨迹。
        </p>
        <Button size="sm" variant="outline" className="mt-4 h-8" onClick={openCreate}>
          <Plus className="mr-1 h-4 w-4" />
          录入第一条
        </Button>
      </div>
    );
  }

  return (
    <div>
      <TabHeader title="发布" count={items.length} onAdd={openCreate} addLabel="录入数据" />
      {open && editingId === null && <div className="mb-4">{formBlock}</div>}
      <div className="overflow-hidden rounded-lg border border-border">
        {/* 表头（环比增量与上一条比，日期升序由后端保证） */}
        <div className={`${gridCls} border-b border-border bg-muted/40 px-4 py-2 text-xs text-muted-foreground`}>
          <span>日期</span>
          <span>阅读</span>
          <span>评论</span>
          <span>收藏</span>
          {showScore && <span>评分</span>}
          <span />
        </div>
        {items.map((item, idx) => (
          <div key={item.id} className="border-b border-border last:border-b-0">
            <div className={`${gridCls} px-4 py-2.5`}>
              <span className="text-sm tnum">{item.recorded_date}</span>
              <DeltaCell
                value={item.reads}
                delta={idx > 0 ? item.reads - items[idx - 1].reads : null}
              />
              <DeltaCell
                value={item.comments}
                delta={idx > 0 ? item.comments - items[idx - 1].comments : null}
              />
              <DeltaCell
                value={item.favorites}
                delta={idx > 0 ? item.favorites - items[idx - 1].favorites : null}
              />
              {showScore && (
                <span className="text-sm tnum">
                  {item.score !== null ? `评分 ${item.score.toFixed(1)}` : "—"}
                </span>
              )}
              <div className="justify-self-end">
                <ItemMenu onEdit={() => openEdit(item)} onDelete={() => void remove(item)} />
              </div>
            </div>
            {editingId === item.id && <div className="px-4 pb-3">{formBlock}</div>}
          </div>
        ))}
      </div>
    </div>
  );
}

/* ---------------- 大纲 ---------------- */

function OutlineTab({ novelId }: { novelId: number }) {
  const [nodes, setNodes] = useState<OutlineNode[]>([]);
  const [open, setOpen] = useState(false);
  const [editing, setEditing] = useState<OutlineNode | null>(null);
  const [parentId, setParentId] = useState<number | null>(null);
  const [form, setForm] = useState({ title: "", content: "" });

  const load = useCallback(() => {
    api.get<OutlineNode[]>(`/api/novels/${novelId}/settings/outline`).then(setNodes).catch((e) => toast.error(e.message));
  }, [novelId]);
  useEffect(load, [load]);

  function openDialog(item: OutlineNode | null, parent: number | null) {
    setEditing(item);
    setParentId(item ? item.parent_id : parent);
    setForm(item ? { title: item.title, content: item.content } : { title: "", content: "" });
    setOpen(true);
  }

  async function save() {
    if (!form.title.trim()) return toast.error("请填写标题");
    try {
      if (editing) {
        await api.put(`/api/novels/${novelId}/settings/outline/${editing.id}`, {
          parent_id: editing.parent_id,
          sort_order: editing.sort_order,
          ...form,
        });
      } else {
        await api.post(`/api/novels/${novelId}/settings/outline`, { parent_id: parentId, sort_order: nodes.length, ...form });
      }
      setOpen(false);
      load();
    } catch (e) {
      toast.error((e as Error).message);
    }
  }

  async function remove(node: OutlineNode) {
    if (!window.confirm(`删除「${node.title}」？其下子节点也会删除。`)) return;
    await api.delete(`/api/novels/${novelId}/settings/outline/${node.id}`);
    load();
  }

  function renderLevel(parent: number | null, depth: number) {
    const list = nodes.filter((n) => n.parent_id === parent);
    if (list.length === 0) return null;
    return (
      <div className={depth > 0 ? "ml-5 border-l border-border pl-3" : ""}>
        {list.map((n) => (
          <div key={n.id} className="mb-2">
            <div className="rounded-lg border border-border bg-card p-3.5">
              <div className="flex items-start justify-between">
                <div className="flex items-center gap-2">
                  {depth === 0 && <GitBranch className="h-3.5 w-3.5 text-primary" />}
                  <span className={depth === 0 ? "font-medium" : "text-sm font-medium"}>{n.title}</span>
                </div>
                <div className="flex items-center">
                  {depth < 2 && (
                    <button
                      className="mr-1 rounded p-1 text-muted-foreground hover:bg-muted hover:text-primary"
                      title="添加子节点"
                      onClick={() => openDialog(null, n.id)}
                    >
                      <Plus className="h-3.5 w-3.5" />
                    </button>
                  )}
                  <ItemMenu onEdit={() => openDialog(n, n.parent_id)} onDelete={() => void remove(n)} />
                </div>
              </div>
              {n.content && <p className="mt-1 whitespace-pre-wrap text-sm leading-6 text-muted-foreground">{n.content}</p>}
            </div>
            {renderLevel(n.id, depth + 1)}
          </div>
        ))}
      </div>
    );
  }

  return (
    <div>
      <TabHeader title="大纲" count={nodes.length} onAdd={() => openDialog(null, null)} addLabel="新建节点" />
      {nodes.length === 0 ? (
        <EmptyHint text="按「卷 → 章 → 场景」组织你的大纲" />
      ) : (
        renderLevel(null, 0)
      )}

      <Dialog open={open} onOpenChange={setOpen}>
        <DialogContent className="sm:max-w-md">
          <DialogHeader><DialogTitle>{editing ? "编辑节点" : parentId ? "新建子节点" : "新建节点"}</DialogTitle></DialogHeader>
          <div className="space-y-4">
            <div className="space-y-2">
              <Label>标题</Label>
              <Input value={form.title} onChange={(e) => setForm({ ...form, title: e.target.value })} placeholder="如：第一卷 · 少年出山" />
            </div>
            <div className="space-y-2">
              <Label>内容</Label>
              <Textarea rows={5} value={form.content} onChange={(e) => setForm({ ...form, content: e.target.value })} placeholder="这一阶段发生什么…" />
            </div>
          </div>
          <DialogFooter><Button onClick={() => void save()}>保存</Button></DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}

/* ---------------- 公共小组件 ---------------- */

function TabHeader({ title, count, onAdd, addLabel }: { title: string; count: number; onAdd: () => void; addLabel?: string }) {
  return (
    <div className="mb-4 flex items-center justify-between">
      <p className="text-sm text-muted-foreground tnum">{count} 条{title}</p>
      <Button size="sm" variant="outline" className="h-8" onClick={onAdd}>
        <Plus className="mr-1 h-4 w-4" />
        {addLabel ?? `新建${title}`}
      </Button>
    </div>
  );
}

function ItemMenu({ onEdit, onDelete }: { onEdit: () => void; onDelete: () => void }) {
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <button className="rounded p-1 text-muted-foreground hover:bg-muted">
          <MoreHorizontal className="h-4 w-4" />
        </button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end">
        <DropdownMenuItem onClick={onEdit}>
          <PenLine className="mr-2 h-4 w-4" />
          编辑
        </DropdownMenuItem>
        <DropdownMenuItem className="text-destructive" onClick={onDelete}>
          <Trash2 className="mr-2 h-4 w-4" />
          删除
        </DropdownMenuItem>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

function EmptyHint({ text }: { text: string }) {
  return (
    <div className="rounded-lg border border-dashed border-input py-16 text-center text-sm text-muted-foreground">
      {text}
    </div>
  );
}

/* ---------------- 页面 ---------------- */

export default function NovelSettings() {
  const { id } = useParams<{ id: string }>();
  const novelId = Number(id);
  const [novel, setNovel] = useState<Novel | null>(null);
  // 修订清单数据提升到页面层（t8）：Tab 标题徽标与 Tab 内进度条共用同一份，
  // 任何增删改后 reload 同时刷新徽标
  const [revisionItems, setRevisionItems] = useState<RevisionItem[]>([]);
  const loadRevisionItems = useCallback(() => {
    revisionApi.list(novelId).then(setRevisionItems).catch((e) => toast.error(e.message));
  }, [novelId]);
  useEffect(loadRevisionItems, [loadRevisionItems]);

  const revDone = revisionItems.filter((i) => i.done).length;
  const revTotal = revisionItems.length;
  const revAllDone = revTotal > 0 && revDone === revTotal;

  useEffect(() => {
    api.get<Novel>(`/api/novels/${novelId}`).then(setNovel).catch((e) => toast.error(e.message));
  }, [novelId]);

  return (
    <AppShell
      back={`/novel/${novelId}`}
      title={
        <span>
          <span className="font-content font-medium">{novel?.title ?? "…"}</span>
          <span className="ml-2 text-muted-foreground">设定</span>
        </span>
      }
    >
      <ScrollArea className="h-full">
        <div className="mx-auto max-w-4xl px-6 py-8">
          {/* 创作总览仪表盘（t7）：挂在设定页顶部——纵向滚动布局天然容纳卡带，
              且「设定完本目标」语义上属设定页；Editor 是写作工作台不占其空间 */}
          <div className="mb-6">
            <OverviewCards novelId={novelId} />
          </div>
          <Tabs defaultValue="outline">
            <TabsList className="mb-6">
              <TabsTrigger value="outline">
                <GitBranch className="mr-1.5 h-3.5 w-3.5" />
                大纲
              </TabsTrigger>
              <TabsTrigger value="characters">
                <Users className="mr-1.5 h-3.5 w-3.5" />
                角色
              </TabsTrigger>
              <TabsTrigger value="relations">
                <Share2 className="mr-1.5 h-3.5 w-3.5" />
                关系图
              </TabsTrigger>
              <TabsTrigger value="worldview">
                <Landmark className="mr-1.5 h-3.5 w-3.5" />
                世界观
              </TabsTrigger>
              <TabsTrigger value="foreshadowing">
                <GitBranch className="mr-1.5 h-3.5 w-3.5 rotate-180" />
                伏笔
              </TabsTrigger>
              <TabsTrigger value="revision">
                <ListChecks className="mr-1.5 h-3.5 w-3.5" />
                修订
                {revTotal > 0 && (
                  <span className={`ml-1.5 rounded px-1.5 py-0.5 text-[11px] tnum ${revAllDone ? REV_BADGE_DONE : REV_BADGE_TODO}`}>
                    {revAllDone && <Check className="mr-0.5 inline h-3 w-3 align-[-1px]" />}
                    {revDone}/{revTotal}
                  </span>
                )}
              </TabsTrigger>
              <TabsTrigger value="schedule">
                <CalendarDays className="mr-1.5 h-3.5 w-3.5" />
                排期
              </TabsTrigger>
              <TabsTrigger value="publish">
                <TrendingUp className="mr-1.5 h-3.5 w-3.5" />
                发布
              </TabsTrigger>
              <TabsTrigger value="evidence">
                <Fingerprint className="mr-1.5 h-3.5 w-3.5" />
                存证链
              </TabsTrigger>
            </TabsList>
            <TabsContent value="outline"><OutlineTab novelId={novelId} /></TabsContent>
            <TabsContent value="characters"><CharactersTab novelId={novelId} /></TabsContent>
            <TabsContent value="relations"><RelationGraph novelId={novelId} /></TabsContent>
            <TabsContent value="worldview"><WorldviewTab novelId={novelId} /></TabsContent>
            <TabsContent value="foreshadowing"><ForeshadowingTab novelId={novelId} /></TabsContent>
            <TabsContent value="revision">
              <RevisionTab novelId={novelId} items={revisionItems} reload={loadRevisionItems} />
            </TabsContent>
            <TabsContent value="schedule"><ScheduleTab novelId={novelId} /></TabsContent>
            <TabsContent value="publish"><PublishTab novelId={novelId} /></TabsContent>
            <TabsContent value="evidence"><EvidencePanel novelId={novelId} /></TabsContent>
          </Tabs>
        </div>
      </ScrollArea>
    </AppShell>
  );
}
