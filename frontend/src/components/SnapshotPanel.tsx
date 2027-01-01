import { useCallback, useEffect, useState } from "react";
import { Eye, GitCompare, History, Loader2, RotateCcw } from "lucide-react";
import { toast } from "sonner";
import { api, type Snapshot, type SnapshotDiffResult, type SnapshotDiffSummary } from "@/lib/api";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { ScrollArea } from "@/components/ui/scroll-area";
import { Sheet, SheetContent, SheetDescription, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";

/** 详情端结构 = 列表端 + content + 后端派生的纯文本 content_text */
type Detail = Snapshot & { content: string; content_text: string };
type RestoreResult = { ok: boolean; pre_rollback_id: number; restored_snapshot: Detail };
type DiffResult = SnapshotDiffResult;

interface SnapshotPanelProps {
  open: boolean;
  onOpenChange: (v: boolean) => void;
  novelId: number;
  chapterId: number;
  /** 恢复成功后由父级重新加载章节正文 */
  onRestored: () => void;
  /**
   * 恢复请求「发出之前」回调：父级据此 discard 编辑器侧尚未落盘的防抖内容（清防抖定时器 +
   * 置空 pendingSave），关闭"restore in-flight 期间定时器触发 flushSave、PUT 旧正文冲掉刚
   * 恢复快照"的窄竞态。可选——不传则退化为仅在 onRestored 之后处理。
   */
  onBeforeRestore?: () => void;
}

const TRIGGER_LABEL: Record<Snapshot["trigger"], string> = {
  auto: "自动",
  manual: "手动",
  pre_rollback: "回滚前",
  ai_rewrite: "AI 改写前",
};

const TRIGGER_VARIANT: Record<Snapshot["trigger"], "default" | "secondary" | "outline"> = {
  auto: "outline",
  manual: "default",
  pre_rollback: "secondary",
  ai_rewrite: "secondary",
};

function fmtDate(iso: string): string {
  const d = new Date(iso);
  if (isNaN(d.getTime())) return iso;
  const pad = (n: number) => String(n).padStart(2, "0");
  return (
    `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ` +
    `${pad(d.getHours())}:${pad(d.getMinutes())}`
  );
}

export default function SnapshotPanel({
  open,
  onOpenChange,
  novelId,
  chapterId,
  onRestored,
  onBeforeRestore,
}: SnapshotPanelProps) {
  const [list, setList] = useState<Snapshot[]>([]);
  const [loading, setLoading] = useState(false);
  const [tab, setTab] = useState<"list" | "diff" | "detail">("list");
  const [detail, setDetail] = useState<Detail | null>(null);
  const [diffHtml, setDiffHtml] = useState("");
  const [diffMode, setDiffMode] = useState<"current" | "another">("current");
  const [diffWith, setDiffWith] = useState<number | null>(null);
  /** 行级差异摘要（批次六 c1）：增/删/改行数与片段 */
  const [diffSummary, setDiffSummary] = useState<SnapshotDiffSummary | null>(null);
  /** 「与另一快照对比」模式选中的目标版本 id */
  const [diffOther, setDiffOther] = useState<number | null>(null);
  const [restoreTarget, setRestoreTarget] = useState<Detail | null>(null);
  const [restoring, setRestoring] = useState(false);

  // 打开或切章时拉列表
  const loadList = useCallback(async () => {
    setLoading(true);
    try {
      const rows = await api.get<Snapshot[]>(
        `/api/novels/${novelId}/chapters/${chapterId}/snapshots`
      );
      setList(rows);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "快照列表加载失败");
    } finally {
      setLoading(false);
    }
  }, [novelId, chapterId]);

  useEffect(() => {
    if (!open) return;
    setTab("list");
    setDetail(null);
    setDiffHtml("");
    setDiffWith(null);
    setDiffSummary(null);
    setDiffOther(null);
    void loadList();
  }, [open, chapterId, loadList]);

  const openDetail = useCallback(
    async (sid: number) => {
      try {
        const d = await api.get<Detail>(
          `/api/novels/${novelId}/chapters/${chapterId}/snapshots/${sid}`
        );
        setDetail(d);
        setTab("detail");
      } catch (err) {
        toast.error(err instanceof Error ? err.message : "快照详情加载失败");
      }
    },
    [novelId, chapterId]
  );

  const openDiffWithCurrent = useCallback(
    async (sid: number) => {
      setDiffWith(sid);
      setDiffMode("current");
      setTab("diff");
      try {
        // b = "current" 由后端识别为「与当前章节正文对比」
        const r = await api.get<DiffResult>(
          `/api/novels/${novelId}/chapters/${chapterId}/snapshots/${sid}/diff/current`
        );
        setDiffHtml(r.html);
        setDiffSummary(r.summary);
        setDiffOther(null);
      } catch (err) {
        toast.error(err instanceof Error ? err.message : "diff 加载失败");
      }
    },
    [novelId, chapterId]
  );

  /** 批次六 c1：与另一快照对比（后端 diff 端点 b 本就支持数字 id，此前前端无入口） */
  const openDiffWithAnother = useCallback(
    async (otherId: number) => {
      if (diffWith === null || otherId === diffWith) return;
      setDiffMode("another");
      setDiffOther(otherId);
      setTab("diff");
      try {
        const r = await api.get<DiffResult>(
          `/api/novels/${novelId}/chapters/${chapterId}/snapshots/${diffWith}/${otherId}`
        );
        setDiffHtml(r.html);
        setDiffSummary(r.summary);
      } catch (err) {
        toast.error(err instanceof Error ? err.message : "diff 加载失败");
      }
    },
    [novelId, chapterId, diffWith]
  );

  const confirmRestore = useCallback(
    async (sid: number) => {
      // 二次确认前先取详情作为确认卡片展示
      try {
        const d = await api.get<Detail>(
          `/api/novels/${novelId}/chapters/${chapterId}/snapshots/${sid}`
        );
        setRestoreTarget(d);
      } catch (err) {
        toast.error(err instanceof Error ? err.message : "快照详情加载失败");
      }
    },
    [novelId, chapterId]
  );

  const doRestore = useCallback(async () => {
    if (!restoreTarget) return;
    setRestoring(true);
    try {
      // 关键时序：restore 请求「发出之前」先让父级 discard 编辑器待存内容 + 清防抖定时器，
      // 关闭"请求 in-flight 期间防抖定时器触发 flushSave、PUT 旧正文冲掉快照"的窄竞态。
      onBeforeRestore?.();
      const r = await api.post<RestoreResult>(
        `/api/novels/${novelId}/chapters/${chapterId}/snapshots/${restoreTarget.id}/restore`
      );
      toast.success(
        `已恢复。旧内容已存为 pre_rollback #${r.pre_rollback_id}`
      );
      setRestoreTarget(null);
      await loadList();
      onRestored();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "恢复失败");
    } finally {
      setRestoring(false);
    }
  }, [restoreTarget, novelId, chapterId, loadList, onRestored, onBeforeRestore]);

  return (
    <>
      {/* diff 表格样式：作用域限定在 .diff-view，不污染全局。
          diffHtml 来自后端 difflib.HtmlDiff：其 _format_line 对每行文本先做
          & < > 转义再拼 <table>/<td>，章节原文无法变成标签/脚本，故这里保留
          dangerouslySetInnerHTML（此判断仅针对内部生成的 diff，不适用于快照原文）。 */}
      <style>{`
        .diff-view table.diff { border-collapse: collapse; width: 100%; }
        .diff-view td { padding: 2px 6px; vertical-align: top; font-size: 12px; line-height: 1.6; }
        .diff-view .diff_add { background: #d4f4d2; }
        .diff-view .diff_sub { background: #fbd7d7; text-decoration: line-through; }
        .diff-view .diff_chg { background: #fff5d4; }
      `}</style>

      <Sheet open={open} onOpenChange={onOpenChange}>
        <SheetContent side="right" className="w-full gap-0 p-0 sm:max-w-xl">
          <SheetHeader className="border-b border-border">
            <SheetTitle className="flex items-center gap-2 text-base">
              <History className="h-4 w-4 text-primary" />
              章节快照
            </SheetTitle>
            <SheetDescription>
              {loading
                ? "加载中…"
                : list.length === 0
                  ? "尚无快照"
                  : `共 ${list.length} 个存稿点`}
            </SheetDescription>
          </SheetHeader>

          <Tabs
            value={tab}
            onValueChange={(v) => setTab(v as typeof tab)}
            className="flex min-h-0 flex-1 flex-col"
          >
            <TabsList className="mx-3 mt-3 self-start">
              <TabsTrigger value="list">列表</TabsTrigger>
              <TabsTrigger value="diff" disabled={diffWith === null}>
                对比
              </TabsTrigger>
              <TabsTrigger value="detail" disabled={!detail}>
                详情
              </TabsTrigger>
            </TabsList>

            {/* 列表 */}
            <TabsContent value="list" className="mt-0 min-h-0 flex-1 overflow-hidden">
              {loading ? (
                <div className="flex h-full items-center justify-center text-xs text-muted-foreground">
                  <Loader2 className="mr-2 h-4 w-4 animate-spin" />
                  加载中…
                </div>
              ) : list.length === 0 ? (
                <div className="px-6 py-12 text-center text-xs leading-6 text-muted-foreground">
                  这章还没有快照。
                  <br />
                  点编辑器顶栏「保存存稿点」可手动建一个。
                </div>
              ) : (
                <ScrollArea className="h-full">
                  <ul className="divide-y divide-border">
                    {list.map((s) => (
                      <li
                        key={s.id}
                        className="group flex items-center gap-2 px-4 py-2.5 transition-colors hover:bg-muted/60"
                      >
                        <div className="min-w-0 flex-1">
                          <div className="flex min-w-0 items-center gap-1.5">
                            <span className="shrink-0 text-xs text-muted-foreground tnum">
                              {fmtDate(s.created_at)}
                            </span>
                            <Badge
                              variant={TRIGGER_VARIANT[s.trigger]}
                              className="shrink-0 px-1.5 py-0 text-[10px]"
                            >
                              {TRIGGER_LABEL[s.trigger]}
                            </Badge>
                            {s.label ? (
                              <span className="truncate text-sm font-medium text-foreground">
                                {s.label}
                              </span>
                            ) : (
                              <span className="truncate text-xs text-muted-foreground/70">
                                {s.trigger === "auto"
                                  ? "自动存档"
                                  : s.trigger === "pre_rollback"
                                    ? "回滚前备份"
                                    : s.trigger === "ai_rewrite"
                                      ? "AI 改写前备份"
                                      : "快照"}
                              </span>
                            )}
                          </div>
                          <div className="mt-0.5 text-[11px] text-muted-foreground tnum">
                            {s.word_count.toLocaleString()} 字
                          </div>
                        </div>
                        <div className="flex shrink-0 items-center gap-0.5 opacity-0 transition-opacity group-hover:opacity-100 group-focus-within:opacity-100">
                          <Button
                            variant="ghost"
                            size="icon-sm"
                            title="查看只读预览"
                            onClick={() => void openDetail(s.id)}
                          >
                            <Eye className="h-3.5 w-3.5" />
                          </Button>
                          <Button
                            variant="ghost"
                            size="icon-sm"
                            title="与当前对比"
                            onClick={() => void openDiffWithCurrent(s.id)}
                          >
                            <GitCompare className="h-3.5 w-3.5" />
                          </Button>
                          <Button
                            variant="ghost"
                            size="icon-sm"
                            title="恢复到此存稿点"
                            onClick={() => void confirmRestore(s.id)}
                          >
                            <RotateCcw className="h-3.5 w-3.5" />
                          </Button>
                        </div>
                      </li>
                    ))}
                  </ul>
                </ScrollArea>
              )}
            </TabsContent>

            {/* 对比 */}
            <TabsContent value="diff" className="mt-0 min-h-0 flex-1 overflow-hidden">
              <div className="flex h-full flex-col">
                <div className="flex items-center gap-1 border-b border-border px-4 py-2 text-xs text-muted-foreground">
                  <span>对比模式：</span>
                  <Button
                    size="sm"
                    variant={diffMode === "current" ? "secondary" : "ghost"}
                    className="h-7"
                    onClick={() => void openDiffWithCurrent(diffWith!)}
                  >
                    与当前对比
                  </Button>
                  <Button
                    size="sm"
                    variant={diffMode === "another" ? "secondary" : "ghost"}
                    className="h-7"
                    onClick={() => setDiffMode("another")}
                  >
                    与另一快照对比
                  </Button>
                  {diffMode === "another" && (
                    <select
                      className="h-7 max-w-[200px] appearance-none rounded-md border border-border bg-background px-2 text-xs"
                      value={diffOther ?? ""}
                      onChange={(e) => {
                        const v = Number(e.target.value);
                        if (!Number.isNaN(v) && v > 0) void openDiffWithAnother(v);
                      }}
                    >
                      <option value="" disabled>
                        选择目标版本…
                      </option>
                      {list
                        .filter((s) => s.id !== diffWith)
                        .map((s) => (
                          <option key={s.id} value={s.id}>
                            #{s.id} {fmtDate(s.created_at)}
                            {s.label ? ` · ${s.label}` : ""}
                          </option>
                        ))}
                    </select>
                  )}
                </div>
                {diffSummary && (
                  <div className="border-b border-border px-4 py-2 text-xs">
                    <div className="flex items-center gap-2 tnum">
                      <span className="text-emerald-600">+{diffSummary.added} 增</span>
                      <span className="text-red-600">-{diffSummary.removed} 删</span>
                      <span className="text-amber-600">~{diffSummary.changed} 改</span>
                      {diffSummary.added + diffSummary.removed + diffSummary.changed === 0 && (
                        <span className="text-muted-foreground">两个版本内容一致</span>
                      )}
                    </div>
                    {(diffSummary.added_lines.length > 0 ||
                      diffSummary.removed_lines.length > 0 ||
                      diffSummary.changed_pairs.length > 0) && (
                      <div className="mt-1.5 space-y-1 break-words">
                        {diffSummary.added_lines.length > 0 && (
                          <div className="text-emerald-700">
                            增：
                            {diffSummary.added_lines.map((l, i) => (
                              <span key={i} className="mr-1">
                                「{l}」
                              </span>
                            ))}
                          </div>
                        )}
                        {diffSummary.removed_lines.length > 0 && (
                          <div className="text-red-700">
                            删：
                            {diffSummary.removed_lines.map((l, i) => (
                              <span key={i} className="mr-1">
                                「{l}」
                              </span>
                            ))}
                          </div>
                        )}
                        {diffSummary.changed_pairs.length > 0 && (
                          <div className="text-amber-700">
                            改：
                            {diffSummary.changed_pairs.map((p, i) => (
                              <span key={i} className="mr-1">
                                「{p.old}」→「{p.new}」
                              </span>
                            ))}
                          </div>
                        )}
                      </div>
                    )}
                  </div>
                )}
                {diffHtml ? (
                  <ScrollArea className="min-h-0 flex-1">
                    <div
                      className="diff-view p-3"
                      dangerouslySetInnerHTML={{ __html: diffHtml }}
                    />
                  </ScrollArea>
                ) : (
                  <div className="flex h-full items-center justify-center text-xs text-muted-foreground">
                    暂无 diff
                  </div>
                )}
              </div>
            </TabsContent>

            {/* 详情 */}
            <TabsContent value="detail" className="mt-0 min-h-0 flex-1 overflow-hidden">
              {detail ? (
                <ScrollArea className="h-full">
                  <div className="space-y-3 p-4">
                    <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
                      <span className="tnum">{fmtDate(detail.created_at)}</span>
                      <Badge
                        variant={TRIGGER_VARIANT[detail.trigger]}
                        className="px-1.5 py-0 text-[10px]"
                      >
                        {TRIGGER_LABEL[detail.trigger]}
                      </Badge>
                      {detail.label && (
                        <span className="text-foreground">{detail.label}</span>
                      )}
                      <span className="ml-auto tnum">
                        {detail.word_count.toLocaleString()} 字
                      </span>
                    </div>
                    {/* 只读预览用后端已存的纯文本 content_text 渲染（React 文本节点自动转义），
                        不再注入章节原始 HTML —— 存储内容可能含 <img onerror=...> 等任意标记。 */}
                    <div className="prose prose-sm max-w-none whitespace-pre-wrap break-words rounded-md border border-border bg-card p-4">
                      {detail.content_text}
                    </div>
                  </div>
                </ScrollArea>
              ) : (
                <div className="flex h-full items-center justify-center text-xs text-muted-foreground">
                  暂无详情
                </div>
              )}
            </TabsContent>
          </Tabs>
        </SheetContent>
      </Sheet>

      {/* 恢复二次确认 */}
      <Dialog open={!!restoreTarget} onOpenChange={(v) => !v && setRestoreTarget(null)}>
        <DialogContent className="sm:max-w-sm">
          <DialogHeader>
            <DialogTitle>恢复到此存稿点？</DialogTitle>
            <DialogDescription>
              恢复前会先把当前内容存为 pre_rollback 备份。
              如需撤销，可从备份再次回滚。
            </DialogDescription>
          </DialogHeader>
          {restoreTarget && (
            <div className="rounded-md border border-border bg-muted/40 p-2 text-xs">
              <div className="text-muted-foreground tnum">
                {fmtDate(restoreTarget.created_at)}
              </div>
              <div className="mt-1 flex items-center gap-1.5">
                <Badge
                  variant={TRIGGER_VARIANT[restoreTarget.trigger]}
                  className="px-1.5 py-0 text-[10px]"
                >
                  {TRIGGER_LABEL[restoreTarget.trigger]}
                </Badge>
                {restoreTarget.label && <span>{restoreTarget.label}</span>}
                <span className="ml-auto text-muted-foreground tnum">
                  {restoreTarget.word_count.toLocaleString()} 字
                </span>
              </div>
            </div>
          )}
          <DialogFooter>
            <Button
              variant="ghost"
              onClick={() => setRestoreTarget(null)}
              disabled={restoring}
            >
              取消
            </Button>
            <Button onClick={() => void doRestore()} disabled={restoring}>
              {restoring ? <Loader2 className="mr-1 h-4 w-4 animate-spin" /> : null}
              确认恢复
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  );
}
