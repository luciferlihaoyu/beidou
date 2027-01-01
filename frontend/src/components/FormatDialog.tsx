/** 批次六 c3 一键排版：dry_run 预览 → 确认后应用落库。
 *
 * 流程（与后端 POST /api/novels/{nid}/chapters/{cid}/format 契约一一对应）：
 * 1. 打开即 dry_run=true（不落库）→ 各规则计数汇总 + 一处前后对照
 * 2. 预览层显示「将调整 N 处」+ 各规则计数 + before/after 对照
 * 3. [应用] dry_run=false → 服务端先落「一键排版前」manual 快照再改正文（同步字数与 FTS），
 *    随后由父级把新正文刷进编辑器（父级负责同步保存态与编辑器状态）
 * 4. [取消] 关闭，正文不动
 *
 * 规则口径与前端 lib/punctRules.ts 同源（服务端为 Python 移植），差异见
 * backend/app/formatter.py 模块注释。**排版只改文本节点**：标签、行内格式（加粗/斜体/
 * <code>/<br>/图片）逐字节保留，结构规则只做「连续空段折叠」与「块间多余空行压缩」；
 * 「一键排版前」快照仍作为整体撤销的安全网。
 *
 * total 语义（c3 返工后）：total === 0 ⇔ 服务端正文逐字节不变（不再出现「显示 0 处
 * 但 API 会真改」的矛盾），所以下面用 total === 0 禁用「应用」按钮是准确的。
 */

import { useCallback, useEffect, useState } from "react";
import { Loader2, PenLine } from "lucide-react";
import { toast } from "sonner";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Button } from "@/components/ui/button";
import { api } from "@/lib/api";

interface FormatDialogProps {
  open: boolean;
  onOpenChange: (v: boolean) => void;
  novelId: number;
  /** 要排版的章节 id（null = 未选章，不发起请求） */
  chapterId: number | null;
  /** 应用成功后回调（父级把新正文刷进编辑器并同步保存态；字数由父级本地口径重算） */
  onApplied: (chapterId: number, content: string) => void;
}

/** dry_run=true 的返回体 */
type DryRunResult = {
  changes: { rule: string; count: number }[];
  total: number;
  example: { before: string; after: string } | null;
};

/** dry_run=false 的返回体 */
type ApplyResult = {
  content: string;
  word_count: number;
  changed: boolean;
};

/** 规则 id → 中文说明（与 backend/app/formatter.py 的五条规则契约一致，恒按此顺序返回） */
const RULE_LABELS: Record<string, string> = {
  punctuation: "半角标点转全角",
  punct_normalize: "省略号 / 破折号归一、重复标点收敛",
  blank_lines: "段间空行规范",
  paragraph_trim: "段落首尾空白清理",
  text_trim: "全篇首尾空白清理",
};

type Phase = "idle" | "loading" | "ready" | "applying" | "error";

export default function FormatDialog({
  open,
  onOpenChange,
  novelId,
  chapterId,
  onApplied,
}: FormatDialogProps) {
  const [phase, setPhase] = useState<Phase>("idle");
  const [preview, setPreview] = useState<DryRunResult | null>(null);

  /** dry_run=true：只取预览，不动正文 */
  const loadPreview = useCallback(async () => {
    if (chapterId === null) return;
    setPhase("loading");
    setPreview(null);
    try {
      const data = await api.post<DryRunResult>(
        `/api/novels/${novelId}/chapters/${chapterId}/format?dry_run=true`
      );
      setPreview(data);
      setPhase("ready");
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "排版预览失败");
      setPhase("error");
    }
  }, [novelId, chapterId]);

  // 打开（或换章）即拉预览。关闭时不清状态：下次打开 loadPreview 会先把 phase 置回
  // loading 并清空上一次的 preview，所以不会闪出旧结果。
  useEffect(() => {
    if (!open) return;
    // 数据拉取型 effect（同 SnapshotPanel / HooksPanel 既有写法）：loadPreview 在 await 前
    // 同步置 loading，属有意为之的「打开即出加载态」。
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void loadPreview();
  }, [open, chapterId, loadPreview]);

  /** dry_run=false：落库（服务端先存「一键排版前」快照），成功后交给父级刷编辑器 */
  const apply = useCallback(async () => {
    if (chapterId === null) return;
    setPhase("applying");
    try {
      const r = await api.post<ApplyResult>(
        `/api/novels/${novelId}/chapters/${chapterId}/format?dry_run=false`
      );
      if (!r.changed) {
        toast.info("没有需要调整的内容");
        setPhase("ready");
        return;
      }
      onApplied(chapterId, r.content);
      toast.success("排版已应用（原文已快照，可在历史版本里回滚）");
      onOpenChange(false);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "排版应用失败");
      setPhase("ready");
    }
  }, [novelId, chapterId, onApplied, onOpenChange]);

  const total = preview?.total ?? 0;
  const busy = phase === "loading" || phase === "applying";
  const rows = (preview?.changes ?? []).filter((c) => c.count > 0);

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="sm:max-w-lg">
        <DialogHeader>
          <DialogTitle className="text-sm">一键排版</DialogTitle>
          <DialogDescription className="text-xs">
            半角标点转全角 / 省略号破折号归一 / 段间空行规范 / 段首空白清理。
            只改文字，加粗、斜体、代码块、换行与图片都原样保留。
            应用前会自动存一份「一键排版前」快照，可随时回滚。
          </DialogDescription>
        </DialogHeader>

        {phase === "loading" && (
          <div className="flex items-center gap-2 py-6 text-xs text-muted-foreground">
            <Loader2 className="h-3.5 w-3.5 animate-spin" />
            正在检查正文…
          </div>
        )}

        {phase === "error" && (
          <div className="py-6 text-xs text-muted-foreground">
            预览加载失败。
            <button className="ml-1 text-primary underline" onClick={() => void loadPreview()}>
              重试
            </button>
          </div>
        )}

        {(phase === "ready" || phase === "applying") && preview && (
          <div className="space-y-3">
            <div className="text-sm">
              将调整 <span className="font-semibold">{total}</span> 处
            </div>

            {rows.length > 0 ? (
              <ul className="space-y-1 rounded-md border border-border p-2 text-xs">
                {rows.map((c) => (
                  <li key={c.rule} className="flex items-center justify-between gap-2">
                    <span className="text-muted-foreground">
                      {RULE_LABELS[c.rule] ?? c.rule}
                    </span>
                    <span className="tabular-nums">{c.count}</span>
                  </li>
                ))}
              </ul>
            ) : (
              <div className="rounded-md border border-border p-2 text-xs text-muted-foreground">
                正文已符合排版规范，无需调整。
              </div>
            )}

            {preview.example && (
              <div className="space-y-2 text-xs">
                <div className="text-muted-foreground">示例对照</div>
                <div className="space-y-1 rounded-md border border-border bg-muted/40 p-2">
                  <div className="text-[10px] text-muted-foreground">调整前</div>
                  <div className="whitespace-pre-wrap break-all">{preview.example.before}</div>
                </div>
                <div className="space-y-1 rounded-md border border-border bg-muted/40 p-2">
                  <div className="text-[10px] text-muted-foreground">调整后</div>
                  <div className="whitespace-pre-wrap break-all">{preview.example.after}</div>
                </div>
              </div>
            )}
          </div>
        )}

        <DialogFooter>
          <Button
            variant="outline"
            size="sm"
            disabled={phase === "applying"}
            onClick={() => onOpenChange(false)}
          >
            取消
          </Button>
          <Button
            size="sm"
            disabled={busy || total === 0}
            onClick={() => void apply()}
          >
            {phase === "applying" ? (
              <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" />
            ) : (
              <PenLine className="mr-1 h-3.5 w-3.5" />
            )}
            应用
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
