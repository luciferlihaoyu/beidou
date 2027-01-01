import { useCallback, useEffect, useState } from "react";
import { Loader2, MousePointerClick, Search } from "lucide-react";
import { toast } from "sonner";
import { hooksApi, type HookEntry } from "@/lib/api";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { ScrollArea } from "@/components/ui/scroll-area";
import { Sheet, SheetContent, SheetDescription, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";

/** 分类 tab 取值："" = 全部；与后端 CATEGORY_LABELS 对应 */
const TABS: { value: string; label: string }[] = [
  { value: "", label: "全部" },
  { value: "opening", label: "开场钩" },
  { value: "cliffhanger", label: "断章钩" },
  { value: "ending", label: "结尾留扣" },
];

interface HooksPanelProps {
  open: boolean;
  onOpenChange: (v: boolean) => void;
  /** 点击"插入到正文"：把 hook.insert_text 插到编辑器光标处（格式由后端生成） */
  onInsert: (hook: HookEntry) => void;
}

/** 开头/结尾钩子库侧边面板（批次六 c5）：分类 tab + 搜索 + 条目卡 + 一键插入光标处 */
export default function HooksPanel({ open, onOpenChange, onInsert }: HooksPanelProps) {
  const [list, setList] = useState<HookEntry[]>([]);
  const [loading, setLoading] = useState(false);
  const [category, setCategory] = useState("");
  const [keyword, setKeyword] = useState("");

  const load = useCallback(async (cat: string, q: string) => {
    setLoading(true);
    try {
      setList(await hooksApi.list(cat || undefined, q));
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "钩子库加载失败");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    if (!open) return;
    // 关键词输入防抖 250ms（每击键都打一次接口既浪费又会让列表闪烁）；
    // 分类切换与面板打开立即生效。
    if (keyword === "") {
      void load(category, keyword);
      return;
    }
    const timer = window.setTimeout(() => void load(category, keyword), 250);
    return () => window.clearTimeout(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, category, keyword, load]);

  return (
    <Sheet open={open} onOpenChange={onOpenChange}>
      <SheetContent side="right" className="flex w-full flex-col gap-0 p-0 sm:max-w-md">
        <SheetHeader className="border-b border-border px-4 py-3">
          <SheetTitle className="text-sm">钩子库</SheetTitle>
          <SheetDescription className="text-xs">
            开场钩 / 断章钩 / 结尾留扣素材，点「插入」放进正文光标处，再照自己的书改写。
          </SheetDescription>
        </SheetHeader>

        {/* 分类 tab + 搜索框 */}
        <div className="space-y-2 border-b border-border px-4 py-3">
          <Tabs value={category} onValueChange={setCategory}>
            <TabsList className="h-8 w-full">
              {TABS.map((t) => (
                <TabsTrigger key={t.value} value={t.value} className="h-7 flex-1 px-2 text-xs">
                  {t.label}
                </TabsTrigger>
              ))}
            </TabsList>
          </Tabs>
          <div className="relative">
            <Search className="absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted-foreground" />
            <Input
              value={keyword}
              onChange={(e) => setKeyword(e.target.value)}
              placeholder="搜标题 / 手法 / 示例…"
              className="h-8 pl-8 text-sm"
            />
          </div>
        </div>

        {/* 条目卡列表 */}
        <ScrollArea className="min-h-0 flex-1">
          {loading ? (
            <div className="flex items-center justify-center py-10 text-muted-foreground">
              <Loader2 className="h-4 w-4 animate-spin" />
            </div>
          ) : list.length === 0 ? (
            <p className="px-4 py-10 text-center text-xs text-muted-foreground">
              没有匹配的钩子，换个关键词试试
            </p>
          ) : (
            <div className="space-y-3 px-4 py-3">
              {list.map((h) => (
                <div key={h.id} className="rounded-lg border border-border p-3">
                  <div className="mb-1.5 flex items-center justify-between gap-2">
                    <div className="flex min-w-0 items-center gap-2">
                      <Badge variant="secondary" className="shrink-0 text-[10px]">
                        {h.category_label}
                      </Badge>
                      <span className="truncate text-sm font-medium">{h.title}</span>
                    </div>
                    <Button
                      size="sm"
                      variant="outline"
                      className="h-7 shrink-0 text-xs"
                      title={h.insert_text}
                      onClick={() => onInsert(h)}
                    >
                      <MousePointerClick className="mr-1 h-3 w-3" />
                      插入到正文
                    </Button>
                  </div>
                  <p className="text-xs text-muted-foreground">{h.technique}</p>
                  <blockquote className="mt-2 border-l-2 border-border pl-2.5 text-[13px] leading-relaxed">
                    {h.example}
                  </blockquote>
                  <p className="mt-2 text-[11px] text-muted-foreground/80">💡 {h.adaptation_tips}</p>
                </div>
              ))}
            </div>
          )}
        </ScrollArea>
      </SheetContent>
    </Sheet>
  );
}
