import { useCallback, useEffect, useState } from "react";
import { CheckCircle2, Fingerprint, Loader2, ShieldCheck, XCircle } from "lucide-react";
import { toast } from "sonner";
import { api } from "@/lib/api";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { ScrollArea } from "@/components/ui/scroll-area";

/**
 * 存证链面板（批次六 c2）：章节内容指纹按时间成链，本地可验"何时写的、之后改没改"。
 *
 * - 链列表：seq / 章节 / 时间 / 指纹缩略（悬停可看完整指纹）；
 * - "验链"按钮：服务端重算整条链逐环比对，ok 绿 / broken_at 红并标出断点；
 * - 诚实边界（tier-1）：只防"链内单行被改/断环"，不防"整库替换"（攻击者整库重写可造
 *   新链）、**链尾截断不可检出**（删掉最后几环，剩余链依然自洽）；外部可信时间戳属
 *   tier-2（批次六 c4），本面板不承诺防整库替换。
 */

interface EvidenceLink {
  seq: number;
  chapter_id: number;
  chapter_title: string | null;
  content_sha256: string;
  prev_hash: string;
  hash: string;
  created_at: string;
}

interface EvidenceVerify {
  ok: boolean;
  broken_at: number | null;
  total: number;
}

/** 指纹缩略：前 8 + … + 后 4；完整指纹放 title 悬停可见 */
function shortHash(h: string): string {
  if (!h || h.length < 16) return h;
  return `${h.slice(0, 8)}…${h.slice(-4)}`;
}

function fmtTime(iso: string): string {
  const d = new Date(iso);
  if (isNaN(d.getTime())) return iso;
  const pad = (n: number) => String(n).padStart(2, "0");
  return (
    `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ` +
    `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`
  );
}

export default function EvidencePanel({ novelId }: { novelId: number }) {
  const [links, setLinks] = useState<EvidenceLink[] | null>(null);
  const [verifying, setVerifying] = useState(false);
  const [result, setResult] = useState<EvidenceVerify | null>(null);

  const load = useCallback(() => {
    api
      .get<EvidenceLink[]>(`/api/novels/${novelId}/evidence-chain`)
      .then(setLinks)
      .catch((e) => toast.error(e.message));
  }, [novelId]);
  useEffect(load, [load]);

  async function verify() {
    setVerifying(true);
    setResult(null);
    try {
      const r = await api.get<EvidenceVerify>(`/api/novels/${novelId}/evidence-chain/verify`);
      setResult(r);
      if (r.ok) {
        toast.success(`验链通过：${r.total} 环全部完好`);
      } else {
        toast.error(`链在 seq ${r.broken_at} 处被篡改或断裂`);
      }
    } catch (e) {
      toast.error((e as Error).message);
    } finally {
      setVerifying(false);
    }
  }

  return (
    <div className="space-y-4">
      {/* 顶部：操作 + 结果展示 */}
      <div className="flex items-start gap-3">
        <Button onClick={verify} disabled={verifying} size="sm">
          {verifying ? <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" /> : <ShieldCheck className="mr-1.5 h-3.5 w-3.5" />}
          验链
        </Button>
        {result && (
          <div
            className={
              "flex-1 rounded-md border px-3 py-2 text-sm " +
              (result.ok
                ? "border-green-500/40 bg-green-500/10 text-green-700 dark:text-green-400"
                : "border-red-500/40 bg-red-500/10 text-red-700 dark:text-red-400")
            }
          >
            {result.ok ? (
              <span className="flex items-center gap-1.5">
                <CheckCircle2 className="h-4 w-4 shrink-0" />
                验链通过：共 {result.total} 环，链内各环自洽，未发现断链或改环。
              </span>
            ) : (
              <span className="flex items-center gap-1.5">
                <XCircle className="h-4 w-4 shrink-0" />
                验链失败：在第 {result.broken_at} 环发现篡改或断裂（共 {result.total} 环）。
              </span>
            )}
          </div>
        )}
      </div>

      {/* 诚实边界提示（tier-1） */}
      <p className="text-xs text-muted-foreground">
        存证链在本机数据库内成链，可发现链内单行被误改/篡改或断环；但无法防范"整库替换"
        （若整库被重写会生成全新链），也无法检出链尾截断（删掉最后几环，剩余链依然自洽）。
        更高级别的外部可信时间戳将在后续版本提供。
      </p>

      {/* 链列表 */}
      {links === null ? (
        <p className="text-sm text-muted-foreground">加载中…</p>
      ) : links.length === 0 ? (
        <p className="text-sm text-muted-foreground">
          还没有存证记录：编辑并保存章节正文后会自动入链。
        </p>
      ) : (
        <ScrollArea className="h-[420px] rounded-md border">
          <div className="divide-y">
            {links.map((link) => (
              <div key={link.seq} className="flex items-center gap-3 px-3 py-2 text-sm">
                <Badge variant="outline" className="shrink-0 font-mono">
                  #{link.seq}
                </Badge>
                <div className="min-w-0 flex-1">
                  <div className="truncate font-content">
                    {link.chapter_title || `章节 #${link.chapter_id}`}
                  </div>
                  <div className="text-xs text-muted-foreground">{fmtTime(link.created_at)}</div>
                </div>
                <div
                  className="flex shrink-0 items-center gap-1 font-mono text-xs text-muted-foreground"
                  title={`本环指纹：${link.hash}\n上一环：${link.prev_hash}\n内容指纹：${link.content_sha256}`}
                >
                  <Fingerprint className="h-3.5 w-3.5" />
                  {shortHash(link.hash)}
                </div>
              </div>
            ))}
          </div>
        </ScrollArea>
      )}
    </div>
  );
}
