import { useEffect, useState } from "react";
import { api, type Character, type CharacterRelation, type Foreshadowing } from "@/lib/api";
import { Badge } from "@/components/ui/badge";
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog";

/** 状态徽标配色：沿用 NovelSettings.tsx ForeshadowingTab 的 FS_STATUS_BADGE（amber/green 照 Factory.tsx 配方，「进行中=蓝」同款） */
const FS_STATUS_BADGE: Record<string, string> = {
  未回收: "bg-amber-500/10 text-amber-600 dark:text-amber-400",
  进行中: "bg-blue-500/10 text-blue-600 dark:text-blue-400",
  已回收: "bg-green-500/10 text-green-600 dark:text-green-400",
};

interface Props {
  novelId: number;
  /** 档案主角（来自关系图已加载的角色列表）；null = 关闭态 */
  character: Character | null;
  open: boolean;
  onClose: () => void;
}

/** 人物档案卡（批次五 t5）：在关系图上点击人物节点弹出。
 *  数据点开时现拉（relations + foreshadowings 两次 fetch、前端过滤），
 *  失败静默降级——对应段显示「加载失败」，不炸弹窗（照 ChapterGenPanel 的 .catch(() => {}) 克制风格）。 */
export default function CharacterProfileDialog({ novelId, character, open, onClose }: Props) {
  const [relations, setRelations] = useState<CharacterRelation[] | null>(null);
  const [relFailed, setRelFailed] = useState(false);
  const [foreshadowings, setForeshadowings] = useState<Foreshadowing[] | null>(null);
  const [fsFailed, setFsFailed] = useState(false);

  const char = character; // 局部 const 别名，方便 TS 收窄

  /* 点开时拉取全量再前端过滤；关闭态不动数据（留给退场动画） */
  useEffect(() => {
    if (!open || !char) return;
    setRelations(null);
    setRelFailed(false);
    setForeshadowings(null);
    setFsFailed(false);
    api
      .get<CharacterRelation[]>(`/api/novels/${novelId}/relations`)
      .then(setRelations)
      .catch(() => setRelFailed(true));
    api
      .get<Foreshadowing[]>(`/api/novels/${novelId}/settings/foreshadowings`)
      .then(setForeshadowings)
      .catch(() => setFsFailed(true));
  }, [char, open, novelId]);

  /* 关系：from_character_id 或 to_character_id 等于该人物 id（按 id 匹配，防同名互串；
   *  from_name/to_name 只作展示）；伏笔：linked_character_id 等于该人物 id */
  const myRelations =
    char && relations
      ? relations.filter((r) => r.from_character_id === char.id || r.to_character_id === char.id)
      : [];
  const myForeshadowings =
    char && foreshadowings ? foreshadowings.filter((f) => f.linked_character_id === char.id) : [];

  return (
    <Dialog
      open={open}
      onOpenChange={(o) => {
        if (!o) onClose();
      }}
    >
      <DialogContent>
        {char && (
          <>
            {/* 头：人物名 + role 徽标 + tags（逗号分隔的小标签，照 CharactersTab 卡片样式） */}
            <DialogHeader>
              <DialogTitle className="flex flex-wrap items-center gap-2">
                <span className="font-content">{char.name}</span>
                <Badge variant="secondary">{char.role}</Badge>
              </DialogTitle>
              {char.tags && (
                <div className="flex flex-wrap gap-1.5">
                  {char.tags
                    .split(/[,，]/)
                    .filter(Boolean)
                    .map((t) => (
                      <span
                        key={t}
                        className="rounded border border-border px-1.5 py-0.5 text-[11px] text-muted-foreground"
                      >
                        {t.trim()}
                      </span>
                    ))}
                </div>
              )}
            </DialogHeader>

            {/* 简介：全文（超长时随 DialogContent 自带的 overflow-y-auto 滚动） */}
            <section>
              <h3 className="mb-1.5 text-xs font-medium tracking-widest text-muted-foreground">简介</h3>
              {char.description ? (
                <p className="whitespace-pre-wrap text-sm leading-6">{char.description}</p>
              ) : (
                <p className="text-sm text-muted-foreground">暂无简介</p>
              )}
            </section>

            {/* 关系网：每条 = 方向（我→他/他→我）+ 对方名 + 关系名 + 补充说明 */}
            <section>
              <h3 className="mb-1.5 text-xs font-medium tracking-widest text-muted-foreground">关系网</h3>
              {relations === null ? (
                <p className="text-sm text-muted-foreground">{relFailed ? "加载失败" : "加载中…"}</p>
              ) : myRelations.length === 0 ? (
                <p className="text-sm text-muted-foreground">暂无人物关系</p>
              ) : (
                <div className="space-y-2">
                  {myRelations.map((r) => {
                    const outgoing = r.from_character_id === char.id;
                    return (
                      <div key={r.id} className="rounded-lg border border-border bg-card px-3 py-2">
                        <div className="flex flex-wrap items-center gap-1.5">
                          <span className="rounded border border-border px-1.5 py-0.5 text-[11px] text-muted-foreground">
                            {outgoing ? "我→他" : "他→我"}
                          </span>
                          <span className="font-content font-medium">{outgoing ? r.to_name : r.from_name}</span>
                          <span className="text-sm font-medium text-primary">{r.relation}</span>
                        </div>
                        {r.description && (
                          <p className="mt-1 text-xs leading-5 text-muted-foreground">{r.description}</p>
                        )}
                      </div>
                    );
                  })}
                </div>
              )}
            </section>

            {/* 关联伏笔：《标题》+ 状态徽标 + 章号徽标（配色/风格照 ForeshadowingTab） */}
            <section>
              <h3 className="mb-1.5 text-xs font-medium tracking-widest text-muted-foreground">关联伏笔</h3>
              {foreshadowings === null ? (
                <p className="text-sm text-muted-foreground">{fsFailed ? "加载失败" : "加载中…"}</p>
              ) : myForeshadowings.length === 0 ? (
                <p className="text-sm text-muted-foreground">暂无关联伏笔</p>
              ) : (
                <div className="space-y-2">
                  {myForeshadowings.map((f) => (
                    <div key={f.id} className="rounded-lg border border-border bg-card px-3 py-2">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="font-content font-medium">《{f.title}》</span>
                        <span className={`rounded px-1.5 py-0.5 text-[11px] ${FS_STATUS_BADGE[f.status] ?? ""}`}>
                          {f.status}
                        </span>
                        {f.planted_chapter_no !== null ? (
                          <span className="rounded border border-border px-1.5 py-0.5 text-[11px] tnum">
                            第{f.planted_chapter_no}章
                          </span>
                        ) : (
                          <span className="rounded border border-border px-1.5 py-0.5 text-[11px] text-muted-foreground">
                            未挂章
                          </span>
                        )}
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </section>
          </>
        )}
      </DialogContent>
    </Dialog>
  );
}
