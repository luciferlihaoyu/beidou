import { useCallback, useEffect, useState } from "react";
import { CheckCircle2, Clock, Fingerprint, Loader2, ShieldCheck, Stamp, XCircle } from "lucide-react";
import { toast } from "sonner";
import {
  api,
  listEvidenceStamps,
  sealEvidenceChain,
  verifyEvidenceStamp,
  type EvidenceStamp,
  type EvidenceStampVerify,
} from "@/lib/api";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { ScrollArea } from "@/components/ui/scroll-area";

/**
 * 存证面板（批次六 c2 本地存证链 + c4 外部可信时间戳）。
 *
 * c2（tier-1）：
 * - 链列表：seq / 章节 / 时间 / 指纹缩略（悬停可看完整指纹）；
 * - "验链"按钮：服务端重算整条链逐环比对，ok 绿 / broken_at 红并标出断点；
 * - 诚实边界：只防"链内单行被改/断环"，不防"整库替换"（攻击者整库重写可造新链）、
 *   **链尾截断不可检出**（删掉最后几环，剩余链依然自洽）。
 *
 * c4（tier-2，RFC-3161 手动选择性盖章）：
 * - "时间戳盖章"按钮：**只在用户点击时**把当前链的锚点指纹（sha256）交给外部 TSA 背书，
 *   一次一枚；**绝无自动/定时盖章**（L 2027-01-01 拍板手动选择性盖章）；
 * - 盖章记录列表：时间 / 锚点缩略 / provider / 回验按钮与结果；
 * - 诚实边界：免费公共 TSA 可用性不保证（失败只提示错误，不影响本地存证链）；
 *   只上传锚点指纹，正文任何内容不出服务器；回验只校验"存档 TSR 可解析且
 *   messageImprint 与锚点一致"，**完整 TSA 签名链/证书链校验未做**，gen_time 的可信度
 *   来自 TSA 背书。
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

  // c4：外部可信时间戳（手动盖章 / 记录列表 / 回验）
  const [stamps, setStamps] = useState<EvidenceStamp[] | null>(null);
  const [sealing, setSealing] = useState(false);
  const [verifyingStampId, setVerifyingStampId] = useState<number | null>(null);
  const [stampResults, setStampResults] = useState<Record<number, EvidenceStampVerify>>({});

  const load = useCallback(() => {
    api
      .get<EvidenceLink[]>(`/api/novels/${novelId}/evidence-chain`)
      .then(setLinks)
      .catch((e) => toast.error(e.message));
  }, [novelId]);
  useEffect(load, [load]);

  const loadStamps = useCallback(() => {
    listEvidenceStamps(novelId)
      .then(setStamps)
      .catch((e) => toast.error((e as Error).message));
  }, [novelId]);
  useEffect(loadStamps, [loadStamps]);

  async function verify() {
    setVerifying(true);
    setResult(null);
    try {
      const r = await api.get<EvidenceVerify>(`/api/novels/${novelId}/evidence-chain/verify`);
      setResult(r);
      if (r.ok) {
        toast.success(`验链通过：${r.total} 环，链内各环自洽`);
      } else {
        toast.error(`链在 seq ${r.broken_at} 处发现断链或改环`);
      }
    } catch (e) {
      toast.error((e as Error).message);
    } finally {
      setVerifying(false);
    }
  }

  /** 手动盖章：一次点击一枚，不发任何定时/自动请求。失败（422 中文说明）只弹提示，不动本地链。 */
  async function seal() {
    setSealing(true);
    try {
      const s = await sealEvidenceChain(novelId);
      toast.success(`已盖章：锚点 ${shortHash(s.anchor_hash)} 已交 TSA 背书`);
      loadStamps();
    } catch (e) {
      toast.error((e as Error).message);
    } finally {
      setSealing(false);
    }
  }

  async function verifyStamp(id: number) {
    setVerifyingStampId(id);
    try {
      const r = await verifyEvidenceStamp(novelId, id);
      setStampResults((prev) => ({ ...prev, [id]: r }));
      if (r.ok) {
        toast.success("回验通过：存档时间戳与锚点指纹一致");
      } else {
        toast.error("回验未通过：见该条记录下方说明");
      }
    } catch (e) {
      toast.error((e as Error).message);
    } finally {
      setVerifyingStampId(null);
    }
  }

  const noChain = links !== null && links.length === 0;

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
        外部可信时间戳（见下方"时间戳盖章"）可把链锚点交给 TSA 背书，补上"何时存在"的外部证据。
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

      {/* c4：外部可信时间戳（RFC-3161，手动选择性盖章） */}
      <div className="space-y-3 rounded-md border p-3">
        <div className="flex flex-wrap items-center gap-2">
          <Button onClick={seal} disabled={sealing || noChain} size="sm" variant="outline">
            {sealing ? (
              <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" />
            ) : (
              <Stamp className="mr-1.5 h-3.5 w-3.5" />
            )}
            时间戳盖章
          </Button>
          <span className="text-xs text-muted-foreground">
            {noChain
              ? "还没有存证记录，保存章节正文后可盖章。"
              : "把当前存证链的锚点指纹（sha256）交给外部 TSA 背书；一次一枚，仅在你点击时发生。"}
          </span>
        </div>

        <p className="text-xs text-muted-foreground">
          时间戳盖章是手动操作，不会自动或定时发生；只把链的锚点指纹发给 TSA，正文任何内容不出服务器。
          默认使用免费公共 TSA，可用性不保证——盖章失败只提示错误，不影响本地存证链。
          回验只校验"存档 TSR 可解析且 messageImprint 与锚点指纹一致"，完整 TSA 签名链/证书链校验未做，
          时间本身的可信度来自 TSA 背书。
        </p>

        {stamps === null ? (
          <p className="text-sm text-muted-foreground">加载盖章记录…</p>
        ) : stamps.length === 0 ? (
          <p className="text-sm text-muted-foreground">
            还没有时间戳盖章记录：点击上方"时间戳盖章"把当前链的锚点交给 TSA 背书。
          </p>
        ) : (
          <ScrollArea className="h-[260px] rounded-md border">
            <div className="divide-y">
              {stamps.map((s) => {
                const r = stampResults[s.id];
                return (
                  <div key={s.id} className="space-y-1.5 px-3 py-2 text-sm">
                    <div className="flex items-center gap-3">
                      <Badge variant="outline" className="shrink-0 font-mono">
                        #{s.id}
                      </Badge>
                      <div className="min-w-0 flex-1">
                        <div className="flex items-center gap-1.5 text-xs text-muted-foreground">
                          <Clock className="h-3.5 w-3.5 shrink-0" />
                          <span title={`本机落库：${s.created_at}\nTSA 时间：${s.gen_time}`}>
                            {fmtTime(s.created_at)}（TSA 时间 {fmtTime(s.gen_time)}）
                          </span>
                        </div>
                        <div
                          className="flex items-center gap-1 font-mono text-xs text-muted-foreground"
                          title={`锚点指纹：${s.anchor_hash}\nTSA：${s.tsa_url}`}
                        >
                          <Fingerprint className="h-3.5 w-3.5 shrink-0" />
                          {shortHash(s.anchor_hash)}
                          <Badge variant="outline" className="ml-1 font-mono">
                            {s.provider}
                          </Badge>
                        </div>
                      </div>
                      <Button
                        onClick={() => verifyStamp(s.id)}
                        disabled={verifyingStampId === s.id}
                        size="sm"
                        variant="ghost"
                        className="shrink-0"
                      >
                        {verifyingStampId === s.id ? (
                          <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" />
                        ) : (
                          <ShieldCheck className="mr-1 h-3.5 w-3.5" />
                        )}
                        回验
                      </Button>
                    </div>
                    {r && (
                      <div
                        className={
                          "flex items-start gap-1.5 rounded-md border px-2 py-1.5 text-xs " +
                          (r.ok
                            ? "border-green-500/40 bg-green-500/10 text-green-700 dark:text-green-400"
                            : "border-red-500/40 bg-red-500/10 text-red-700 dark:text-red-400")
                        }
                      >
                        {r.ok ? (
                          <CheckCircle2 className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                        ) : (
                          <XCircle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                        )}
                        <span>
                          {r.message}
                          {r.ok && r.gen_time ? `（TSA 时间 ${fmtTime(r.gen_time)}）` : ""}
                        </span>
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          </ScrollArea>
        )}
      </div>
    </div>
  );
}
