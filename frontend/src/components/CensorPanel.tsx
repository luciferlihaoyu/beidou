/** 批次六 c7 敏感词检测：发布前自检面板（命中列表 + 词库/白名单管理）。
 *
 * 与后端契约一一对应：
 * - `POST /api/novels/{nid}/chapters/{cid}/censor-check` → {hits,total,summary,note}
 *   hits[].pos/length 是**去标签正文（纯文本）**偏移，不是 HTML 偏移；
 *   pos=null 表示该项没有可定位的位置（如「重复填充」），此时只给片段、不定位。
 * - 词库 `/settings/censor/words`（增/删/启停 + 幂等补种子词）
 * - 白名单 `/settings/censor/whitelist`（增/删；整词豁免，优先于词库与内置词库）
 *
 * 诚实边界（文案必须说清，别把自检说成内容审查）：
 * 这是**作者发书前自检**，不是内容审查，也不保证平台过审；各平台确切屏蔽词库是内部
 * 机密且动态更新，这里不是任何平台的确切词库；误报用白名单豁免或人工复核。
 */

import { useCallback, useEffect, useState } from "react";
import { Loader2, Plus, RotateCw, ShieldAlert, Trash2, Crosshair } from "lucide-react";
import { toast } from "sonner";
import {
  censorApi,
  type CensorCheckResult,
  type CensorHit,
  type CensorWhitelistItem,
  type CensorWord,
} from "@/lib/api";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { ScrollArea } from "@/components/ui/scroll-area";
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";

interface CensorPanelProps {
  open: boolean;
  onOpenChange: (v: boolean) => void;
  novelId: number;
  /** 当前章节 id（null = 未选章，检测页不发起请求） */
  chapterId: number | null;
  /** 点击命中项定位：pos 为纯文本偏移，word 为命中词（无位置/无词时不调用） */
  onLocate: (pos: number | null, word: string | null) => void;
}

const LEVEL_LABEL: Record<string, string> = {
  block: "硬红线",
  fix: "影响审核",
  review: "待复核",
};

const LEVEL_CLASS: Record<string, string> = {
  block: "border-red-500/60 text-red-600",
  fix: "border-orange-500/60 text-orange-600",
  review: "border-sky-500/60 text-sky-600",
};

/** 把片段里的命中词标出来（找不到就原样返回，不编造高亮） */
function Snippet({ hit }: { hit: CensorHit }) {
  const { snippet, word } = hit;
  if (!word) return <span>{snippet}</span>;
  const at = snippet.indexOf(word);
  if (at < 0) return <span>{snippet}</span>;
  return (
    <span>
      {snippet.slice(0, at)}
      <mark className="rounded bg-yellow-200 px-0.5 text-foreground">{word}</mark>
      {snippet.slice(at + word.length)}
    </span>
  );
}

export default function CensorPanel({
  open,
  onOpenChange,
  novelId,
  chapterId,
  onLocate,
}: CensorPanelProps) {
  const [tab, setTab] = useState("hits");
  const [checking, setChecking] = useState(false);
  const [result, setResult] = useState<CensorCheckResult | null>(null);
  const [words, setWords] = useState<CensorWord[]>([]);
  const [whitelist, setWhitelist] = useState<CensorWhitelistItem[]>([]);
  const [loadingWords, setLoadingWords] = useState(false);
  const [newWord, setNewWord] = useState("");
  const [newWhitelist, setNewWhitelist] = useState("");

  /** 检测当前章（按钮触发；服务端正文，父级已在打开前 flushSave 落盘） */
  const runCheck = useCallback(() => {
    if (chapterId === null) return;
    setChecking(true);
    censorApi
      .check(novelId, chapterId)
      .then(setResult)
      .catch((err: unknown) => {
        toast.error(err instanceof Error ? err.message : "敏感词检测失败");
        setResult(null);
      })
      .finally(() => setChecking(false));
  }, [chapterId, novelId]);

  const loadWords = useCallback(() => {
    setLoadingWords(true);
    Promise.all([censorApi.words(novelId), censorApi.whitelist(novelId)])
      .then(([w, wl]) => {
        setWords(w);
        setWhitelist(wl);
      })
      .catch((err: unknown) => toast.error(err instanceof Error ? err.message : "词库加载失败"))
      .finally(() => setLoadingWords(false));
  }, [novelId]);

  /**
   * 面板打开时加载（检测 + 词库 + 白名单）。
   * 刻意写成 `.then(setX)` 链而不设 loading 标志：effect 体内同步 setState 会触发
   * `react-hooks/set-state-in-effect` 告警（与 EvidencePanel 的 load 同款写法）。
   */
  const loadOnOpen = useCallback(() => {
    if (!open) return;
    if (chapterId !== null) {
      censorApi
        .check(novelId, chapterId)
        .then(setResult)
        .catch((err: unknown) => toast.error(err instanceof Error ? err.message : "敏感词检测失败"));
    }
    censorApi.words(novelId).then(setWords).catch(() => setWords([]));
    censorApi.whitelist(novelId).then(setWhitelist).catch(() => setWhitelist([]));
  }, [open, chapterId, novelId]);

  useEffect(loadOnOpen, [loadOnOpen]);

  async function addWord() {
    const word = newWord.trim();
    if (!word) return;
    try {
      const created = await censorApi.addWord(novelId, { word });
      setWords((prev) => [...prev, created]);
      setNewWord("");
      toast.success(`已加入词库：${created.word}`);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "加词失败");
    }
  }

  async function toggleWord(item: CensorWord) {
    try {
      const updated = await censorApi.updateWord(novelId, item.id, { enabled: !item.enabled });
      setWords((prev) => prev.map((w) => (w.id === updated.id ? updated : w)));
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "启停失败");
    }
  }

  async function removeWord(item: CensorWord) {
    try {
      await censorApi.removeWord(novelId, item.id);
      setWords((prev) => prev.filter((w) => w.id !== item.id));
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "删词失败");
    }
  }

  async function loadSeed() {
    try {
      const r = await censorApi.seedWords(novelId);
      toast.success(r.added ? `已补入 ${r.added} 条种子词` : "种子词都已在词库里");
      loadWords();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "载入种子词库失败");
    }
  }

  async function addWhitelist() {
    const word = newWhitelist.trim();
    if (!word) return;
    try {
      const created = await censorApi.addWhitelist(novelId, word);
      setWhitelist((prev) => [...prev, created]);
      setNewWhitelist("");
      toast.success(`已豁免：${created.word}`);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "加白名单失败");
    }
  }

  async function removeWhitelist(item: CensorWhitelistItem) {
    try {
      await censorApi.removeWhitelist(novelId, item.id);
      setWhitelist((prev) => prev.filter((w) => w.id !== item.id));
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "移除白名单失败");
    }
  }

  return (
    <Sheet open={open} onOpenChange={onOpenChange}>
      <SheetContent side="right" className="flex w-full flex-col gap-0 p-0 sm:max-w-lg">
        <SheetHeader className="border-b border-border px-4 py-3">
          <SheetTitle className="flex items-center gap-2 text-sm">
            <ShieldAlert className="size-4" />
            敏感词检测（发布前自检）
          </SheetTitle>
          <SheetDescription className="text-xs">
            发书前自检用，不是内容审查；各平台确切屏蔽词库是内部机密，这里不是任何平台的词表。
          </SheetDescription>
        </SheetHeader>

        <Tabs value={tab} onValueChange={setTab} className="flex min-h-0 flex-1 flex-col">
          <div className="border-b border-border px-4 py-2">
            <TabsList className="grid w-full grid-cols-2">
              <TabsTrigger value="hits">检测结果</TabsTrigger>
              <TabsTrigger value="words">词库与白名单</TabsTrigger>
            </TabsList>
          </div>

          {/* ---------- 检测结果 ---------- */}
          <TabsContent value="hits" className="mt-0 flex min-h-0 flex-1 flex-col">
            <div className="flex items-center justify-between gap-2 border-b border-border px-4 py-2">
              <div className="flex flex-wrap items-center gap-1">
                {result ? (
                  <>
                    <Badge variant="outline" className={LEVEL_CLASS.block}>
                      硬红线 {result.summary.block}
                    </Badge>
                    <Badge variant="outline" className={LEVEL_CLASS.fix}>
                      影响审核 {result.summary.fix}
                    </Badge>
                    <Badge variant="outline" className={LEVEL_CLASS.review}>
                      待复核 {result.summary.review}
                    </Badge>
                  </>
                ) : (
                  <span className="text-xs text-muted-foreground">
                    {chapterId === null ? "请先在左侧选择章节" : "尚未检测"}
                  </span>
                )}
              </div>
              <Button
                variant="ghost"
                size="sm"
                disabled={checking || chapterId === null}
                onClick={() => void runCheck()}
              >
                {checking ? (
                  <Loader2 className="size-3.5 animate-spin" />
                ) : (
                  <RotateCw className="size-3.5" />
                )}
                重新检测
              </Button>
            </div>

            <ScrollArea className="min-h-0 flex-1">
              <div className="space-y-2 p-4">
                {checking && (
                  <div className="flex items-center gap-2 text-xs text-muted-foreground">
                    <Loader2 className="size-3.5 animate-spin" /> 检测中…
                  </div>
                )}
                {!checking && result && result.total === 0 && (
                  <p className="text-sm text-muted-foreground">
                    未命中词库/内置规则中的风险项。仍请人工通读——本检测不是平台过审依据。
                  </p>
                )}
                {!checking &&
                  result?.hits.map((hit, i) => (
                    <div
                      key={`${hit.category}-${hit.pos}-${hit.word ?? ""}-${i}`}
                      className="rounded-md border border-border p-2.5"
                    >
                      <div className="mb-1 flex items-center gap-2">
                        <Badge variant="outline" className={LEVEL_CLASS[hit.level]}>
                          {LEVEL_LABEL[hit.level] ?? hit.level}
                        </Badge>
                        <span className="text-xs font-medium">{hit.category}</span>
                        {hit.word && (
                          <span className="text-xs text-muted-foreground">「{hit.word}」</span>
                        )}
                        <Button
                          variant="ghost"
                          size="sm"
                          className="ml-auto h-6 px-2 text-xs"
                          disabled={hit.pos === null}
                          title={
                            hit.pos === null
                              ? "这一项没有可定位的位置"
                              : "在正文里定位并选中这一处"
                          }
                          onClick={() => onLocate(hit.pos, hit.word)}
                        >
                          <Crosshair className="size-3.5" />
                          定位
                        </Button>
                      </div>
                      {hit.snippet && (
                        <p className="text-xs leading-relaxed text-muted-foreground">
                          <Snippet hit={hit} />
                        </p>
                      )}
                      {hit.suggestion && (
                        <p className="mt-1 text-xs">
                          可替换为：<span className="font-medium">{hit.suggestion}</span>
                        </p>
                      )}
                      {hit.advice && (
                        <p className="mt-1 text-xs text-muted-foreground">改法方向：{hit.advice}</p>
                      )}
                    </div>
                  ))}
                {result && (
                  <p className="pt-2 text-[11px] leading-relaxed text-muted-foreground">
                    {result.note}
                  </p>
                )}
              </div>
            </ScrollArea>
          </TabsContent>

          {/* ---------- 词库与白名单 ---------- */}
          <TabsContent value="words" className="mt-0 flex min-h-0 flex-1 flex-col">
            <ScrollArea className="min-h-0 flex-1">
              <div className="space-y-4 p-4">
                <section>
                  <div className="mb-2 flex items-center justify-between">
                    <h4 className="text-xs font-medium">词库（{words.length} 条）</h4>
                    <Button variant="outline" size="sm" onClick={() => void loadSeed()}>
                      载入种子词库
                    </Button>
                  </div>
                  <div className="mb-2 flex gap-2">
                    <Input
                      value={newWord}
                      placeholder="加一个自定义词（如人物化名、项目内禁用词）"
                      onChange={(e) => setNewWord(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === "Enter") void addWord();
                      }}
                    />
                    <Button size="sm" onClick={() => void addWord()} disabled={!newWord.trim()}>
                      <Plus className="size-3.5" />
                      加词
                    </Button>
                  </div>
                  <p className="mb-2 text-[11px] text-muted-foreground">
                    内置词库里的词可以逐词停用（这本书不算它）；非内置词是自定义词，启用才参与检测。
                  </p>
                  {loadingWords && (
                    <div className="flex items-center gap-2 text-xs text-muted-foreground">
                      <Loader2 className="size-3.5 animate-spin" /> 加载中…
                    </div>
                  )}
                  {!loadingWords && words.length === 0 && (
                    <p className="text-xs text-muted-foreground">
                      词库为空。内置规则仍在生效；点「载入种子词库」可得到一份可逐词启停的清单。
                    </p>
                  )}
                  <ul className="space-y-1">
                    {words.map((w) => (
                      <li
                        key={w.id}
                        className="flex items-center gap-2 rounded-md border border-border px-2 py-1.5"
                      >
                        <span className={`text-sm ${w.enabled ? "" : "text-muted-foreground line-through"}`}>
                          {w.word}
                        </span>
                        <Badge variant="outline" className="text-[10px]">
                          {w.builtin ? `内置·${w.category}` : w.category}
                        </Badge>
                        <Button
                          variant="ghost"
                          size="sm"
                          className="ml-auto h-6 px-2 text-xs"
                          onClick={() => void toggleWord(w)}
                        >
                          {w.enabled ? "停用" : "启用"}
                        </Button>
                        <Button
                          variant="ghost"
                          size="icon"
                          className="h-6 w-6"
                          title="从词库删除"
                          onClick={() => void removeWord(w)}
                        >
                          <Trash2 className="size-3.5" />
                        </Button>
                      </li>
                    ))}
                  </ul>
                </section>

                <section>
                  <h4 className="mb-2 text-xs font-medium">白名单（{whitelist.length} 条）</h4>
                  <div className="mb-2 flex gap-2">
                    <Input
                      value={newWhitelist}
                      placeholder="这个词在这本书里不算违规（整词豁免）"
                      onChange={(e) => setNewWhitelist(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === "Enter") void addWhitelist();
                      }}
                    />
                    <Button size="sm" onClick={() => void addWhitelist()} disabled={!newWhitelist.trim()}>
                      <Plus className="size-3.5" />
                      豁免
                    </Button>
                  </div>
                  <p className="mb-2 text-[11px] text-muted-foreground">
                    白名单优先于词库与内置词库：命中的词整词不报（不做上下文豁免，需上下文判断的
                    请人工复核）。
                  </p>
                  {whitelist.length === 0 && (
                    <p className="text-xs text-muted-foreground">暂无白名单。</p>
                  )}
                  <ul className="space-y-1">
                    {whitelist.map((w) => (
                      <li
                        key={w.id}
                        className="flex items-center gap-2 rounded-md border border-border px-2 py-1.5"
                      >
                        <span className="text-sm">{w.word}</span>
                        <Button
                          variant="ghost"
                          size="icon"
                          className="ml-auto h-6 w-6"
                          title="移出白名单"
                          onClick={() => void removeWhitelist(w)}
                        >
                          <Trash2 className="size-3.5" />
                        </Button>
                      </li>
                    ))}
                  </ul>
                </section>
              </div>
            </ScrollArea>
          </TabsContent>
        </Tabs>
      </SheetContent>
    </Sheet>
  );
}
