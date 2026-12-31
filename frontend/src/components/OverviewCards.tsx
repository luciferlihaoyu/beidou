/** 创作总览仪表盘（批次五 t7）：完成度环 + 日均字速 + 预计完稿 + 总字数/章节数 + 设定目标。
 *
 * 数据：GET /api/novels/{id}/stats/overview（fetchOverviewStats）+ GET /api/novels/{id}（目标表单初值）。
 * 挂载：NovelSettings 页顶部——设定枢纽是纵向滚动内容流，一排卡片零布局手术；
 *       Editor 是 h-full 三栏写作工作台且已有「码字日历」（GoalsBadges）统计入口，
 *       常驻卡带会吃掉写作纵向空间，故不挂 Editor。
 * 降级：overview 拉取失败**静默**降级为 "--"（照 ChapterGenPanel 的克制处理，
 *       统计卡不是关键路径，弹 toast 反而吵）；保存目标是用户显式动作，失败用 toast 报错。
 *
 * 🔴 保存目标的防坑说明（novels.py 的全字段覆盖语义）：PUT /api/novels/{id} 是
 * NovelIn.model_dump() 后逐键 setattr——漏发的字段会被重置为默认值（title 甚至必填）。
 * 所以 saveGoals 绝不"只发两个字段"：先 GET 全量最新小说，再在其上合并这两个目标字段
 * 全量 PUT。没显示的字段（标题/简介/每日目标等）一个都不会被清掉。
 */

import { useEffect, useState } from "react";
import { BookOpen, CalendarClock, Loader2, Save, Gauge, Target } from "lucide-react";
import { toast } from "sonner";
import { api, fetchOverviewStats, type Novel, type OverviewStats } from "@/lib/api";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";

interface Props {
  novelId: number;
}

/** SVG 环形进度：完成章节数 / 计划章数。未设目标 → 灰态环。 */
function ProgressRing({ done, planned }: { done: number; planned: number | null }) {
  const size = 76;
  const stroke = 7;
  const r = (size - stroke) / 2;
  const c = 2 * Math.PI * r;
  const hasGoal = planned !== null;
  const pct = hasGoal && planned > 0 ? Math.min(1, done / planned) : 0;
  return (
    <div className="relative" style={{ width: size, height: size }}>
      <svg width={size} height={size} viewBox={`0 0 ${size} ${size}`} className="-rotate-90">
        <circle cx={size / 2} cy={size / 2} r={r} fill="none" strokeWidth={stroke} className="stroke-muted" />
        {pct > 0 && (
          <circle
            cx={size / 2}
            cy={size / 2}
            r={r}
            fill="none"
            strokeWidth={stroke}
            strokeDasharray={c}
            strokeDashoffset={c * (1 - pct)}
            strokeLinecap="round"
            className="stroke-primary"
          />
        )}
      </svg>
      <div className="absolute inset-0 flex flex-col items-center justify-center text-center leading-tight">
        {hasGoal ? (
          <>
            <span className="text-sm font-semibold tnum">{Math.round(pct * 100)}%</span>
            <span className="text-[10px] text-muted-foreground tnum">
              {done}/{planned} 章
            </span>
          </>
        ) : (
          <span className="px-1 text-[10px] text-muted-foreground">未设目标</span>
        )}
      </div>
    </div>
  );
}

function StatCard({
  icon,
  label,
  children,
  dimmed,
}: {
  icon: React.ReactNode;
  label: string;
  children: React.ReactNode;
  dimmed?: boolean;
}) {
  return (
    <div className={`rounded-lg border border-border bg-card p-3 ${dimmed ? "opacity-70" : ""}`}>
      <div className="mb-1.5 flex items-center gap-1.5 text-xs text-muted-foreground">
        {icon}
        {label}
      </div>
      {children}
    </div>
  );
}

export default function OverviewCards({ novelId }: Props) {
  const [overview, setOverview] = useState<OverviewStats | null>(null);
  const [chaptersInput, setChaptersInput] = useState("");
  const [wordsInput, setWordsInput] = useState("");
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    if (!novelId) return;
    let alive = true;
    // 统计与小说本体并行拉；失败各自静默（卡片显示 "--"），不弹 toast
    fetchOverviewStats(novelId)
      .then((v) => {
        if (alive) setOverview(v);
      })
      .catch(() => {});
    api
      .get<Novel>(`/api/novels/${novelId}`)
      .then((n) => {
        if (!alive) return;
        setChaptersInput(n.planned_chapters != null ? String(n.planned_chapters) : "");
        setWordsInput(n.planned_words != null ? String(n.planned_words) : "");
      })
      .catch(() => {});
    return () => {
      alive = false;
    };
  }, [novelId]);

  /** 保存目标：先 GET 全量再合并全量 PUT（防坑说明见文件头注释）。 */
  async function saveGoals() {
    const chapters = chaptersInput.trim() === "" ? null : Number(chaptersInput);
    const words = wordsInput.trim() === "" ? null : Number(wordsInput);
    if (chapters !== null && (!Number.isInteger(chapters) || chapters < 1)) {
      toast.error("计划章数需为正整数（留空 = 不设定）");
      return;
    }
    if (words !== null && (!Number.isInteger(words) || words < 1)) {
      toast.error("计划字数需为正整数（留空 = 不设定）");
      return;
    }
    setSaving(true);
    try {
      // ① GET 全量：拿到的是库内最新字段（防止用页面上的陈旧副本覆盖他人/他端改动）
      const full = await api.get<Novel>(`/api/novels/${novelId}`);
      // ② 全量 PUT + 合并这两个字段——字段集合与后端 NovelIn 一一对应，一个不漏
      const updated = await api.put<Novel>(`/api/novels/${novelId}`, {
        title: full.title,
        author: full.author,
        description: full.description,
        genre: full.genre,
        status: full.status,
        cover_color: full.cover_color,
        daily_goal: full.daily_goal,
        planned_chapters: chapters,
        planned_words: words,
      });
      setChaptersInput(updated.planned_chapters != null ? String(updated.planned_chapters) : "");
      setWordsInput(updated.planned_words != null ? String(updated.planned_words) : "");
      const ov = await fetchOverviewStats(novelId);
      setOverview(ov);
      toast.success("完本目标已保存");
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "保存失败");
    } finally {
      setSaving(false);
    }
  }

  const totalWords = overview?.total_words ?? null;
  const chapterTotal = overview
    ? Object.values(overview.status_groups).reduce((s, n) => s + n, 0)
    : null;
  const doneChapters = overview?.status_groups["done"] ?? 0;

  // 完成度环的 planned 值：目标输入框有值即视为已设目标（保存前也能预览环形）
  const plannedChaptersNum =
    chaptersInput.trim() !== "" && Number.isInteger(Number(chaptersInput)) && Number(chaptersInput) >= 1
      ? Number(chaptersInput)
      : null;

  return (
    <div className="space-y-3">
      <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
        {/* 完成度环 */}
        <StatCard icon={<Target className="h-3.5 w-3.5" />} label="章节完成度" dimmed={plannedChaptersNum === null}>
          <div className="flex items-center gap-3">
            <ProgressRing done={doneChapters} planned={plannedChaptersNum} />
            <div className="text-[11px] leading-snug text-muted-foreground">
              {plannedChaptersNum === null ? (
                <p>在下方设定计划章数，环将显示完本进度</p>
              ) : (
                <p>
                  已完成 <span className="font-medium text-foreground tnum">{doneChapters}</span> 章
                  <br />
                  计划 <span className="font-medium text-foreground tnum">{plannedChaptersNum.toLocaleString()}</span> 章
                </p>
              )}
            </div>
          </div>
        </StatCard>

        {/* 日均字速 */}
        <StatCard icon={<Gauge className="h-3.5 w-3.5" />} label="日均字速">
          <div className="text-2xl font-semibold tnum">
            {overview ? overview.daily_avg_7d.toLocaleString() : "--"}
            <span className="ml-1 text-xs font-normal text-muted-foreground">字/天</span>
          </div>
          <p className="mt-0.5 text-[11px] text-muted-foreground">近 7 天按实际写作天数均摊</p>
        </StatCard>

        {/* 预计完稿 */}
        <StatCard
          icon={<CalendarClock className="h-3.5 w-3.5" />}
          label="预计完稿"
          dimmed={!overview?.projection}
        >
          {overview?.projection ? (
            <>
              <div className="text-2xl font-semibold tnum">{overview.projection.finish_date}</div>
              <p className="mt-0.5 text-[11px] text-muted-foreground">
                按当前字速约 {overview.projection.days} 天 · 剩 {overview.projection.remaining_words.toLocaleString()} 字
              </p>
            </>
          ) : (
            <>
              <div className="text-2xl font-semibold text-muted-foreground">--</div>
              <p className="mt-0.5 text-[11px] text-muted-foreground">
                {overview ? overview.projection_hint ?? "暂无法预计" : "暂无法预计"}
              </p>
            </>
          )}
        </StatCard>

        {/* 总字数/章节数 */}
        <StatCard icon={<BookOpen className="h-3.5 w-3.5" />} label="累计成果">
          <div className="text-2xl font-semibold tnum">
            {totalWords === null ? "--" : totalWords.toLocaleString()}
            <span className="ml-1 text-xs font-normal text-muted-foreground">字</span>
          </div>
          <p className="mt-0.5 text-[11px] text-muted-foreground">
            共 {chapterTotal === null ? "--" : chapterTotal.toLocaleString()} 章
          </p>
        </StatCard>
      </div>

      {/* 设定目标 */}
      <div className="rounded-lg border border-border bg-card p-3">
        <div className="mb-2 flex items-center gap-1.5 text-xs font-medium uppercase tracking-wide text-muted-foreground">
          <Target className="h-3.5 w-3.5" />
          设定完本目标
        </div>
        <div className="flex flex-wrap items-end gap-3">
          <label className="w-36">
            <span className="mb-1 block text-[11px] text-muted-foreground">计划章数</span>
            <Input
              type="number"
              min={1}
              placeholder="留空 = 不设定"
              value={chaptersInput}
              onChange={(e) => setChaptersInput(e.target.value)}
              className="h-8 tnum"
            />
          </label>
          <label className="w-44">
            <span className="mb-1 block text-[11px] text-muted-foreground">计划字数</span>
            <Input
              type="number"
              min={1}
              placeholder="留空 = 不设定"
              value={wordsInput}
              onChange={(e) => setWordsInput(e.target.value)}
              className="h-8 tnum"
            />
          </label>
          <Button size="sm" className="h-8" disabled={saving} onClick={() => void saveGoals()}>
            {saving ? <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" /> : <Save className="mr-1 h-3.5 w-3.5" />}
            保存目标
          </Button>
        </div>
        <p className="mt-1.5 text-[11px] text-muted-foreground">
          两项都填写且近 7 天有字速记录时，总览才会推算预计完稿日期；清空并保存即取消目标。
        </p>
      </div>
    </div>
  );
}
