/** AI 工厂 · 章节生成面板（向导页 writing 阶段）
 *
 * job 表格（章节/状态/字数/操作）+ 流式生成弹窗 + 审校结果弹窗 + 项目设置。
 * 生成流程：SSE 流式收集 → [采用并定稿] finalize 落库（状态文件同步更新）。
 */

import { useCallback, useEffect, useRef, useState } from "react";
import { toast } from "sonner";
import {
  CheckCircle2,
  Circle,
  Copy,
  Eraser,
  FileEdit,
  Loader2,
  RefreshCw,
  ShieldCheck,
  Sparkles,
  X,
  Wand2,
  CloudCog,
  Square,
  AlertTriangle,
  Unlock,
} from "lucide-react";
import { aiFactoryApi, aiFactoryBg, aiFactoryFailApi, aiFactoryM2, aiFactoryM3, aiFactoryM6, aiFactoryM7, aiFactoryM9, api, streamPost, downloadDeaiReport, type AiChapterJob, type AiProject, type BgBatchStatus, type ChapterGenRequestBody, type Foreshadowing, type HookAlert } from "@/lib/api";
import { M3Toolbar, RetentionPanel } from "@/components/FactoryM3";
import FailureDiagnoseDialog from "@/components/FailureDiagnoseDialog";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogDescription,
} from "@/components/ui/dialog";
import { ScrollArea } from "@/components/ui/scroll-area";
import { Textarea } from "@/components/ui/textarea";

const JOB_STATUS: Record<string, { label: string; icon: React.ReactNode }> = {
  pending: { label: "待生成", icon: <Circle className="h-3.5 w-3.5 text-muted-foreground" /> },
  writing: { label: "生成中", icon: <Loader2 className="h-3.5 w-3.5 animate-spin text-primary" /> },
  // 卡死（点停止/关页面/重启导致的中断）：不再显示无尽转圈，改显示中断态
  stuck: { label: "已中断", icon: <AlertTriangle className="h-3.5 w-3.5 text-amber-500" /> },
  done: { label: "已定稿", icon: <CheckCircle2 className="h-3.5 w-3.5 text-green-500" /> },
  needs_fix: { label: "待修复", icon: <FileEdit className="h-3.5 w-3.5 text-amber-500" /> },
  failed: { label: "失败", icon: <X className="h-3.5 w-3.5 text-destructive" /> },
};

export default function ChapterGenPanel({
  project,
  onProjectChange,
}: {
  project: AiProject;
  onProjectChange: (p: AiProject) => void;
}) {
  const [jobs, setJobs] = useState<AiChapterJob[]>([]);
  const [genJob, setGenJob] = useState<AiChapterJob | null>(null);
  const [genOutput, setGenOutput] = useState("");
  const [genBusy, setGenBusy] = useState(false);
  const [waitingFirstToken, setWaitingFirstToken] = useState(false);
  const [finalizing, setFinalizing] = useState(false);
  const [reviewJob, setReviewJob] = useState<AiChapterJob | null>(null);
  const [reviewBusy, setReviewBusy] = useState(false);
  const [rewriteJob, setRewriteJob] = useState<AiChapterJob | null>(null);
  const [revising, setRevising] = useState(false);
  const [hookAlerts, setHookAlerts] = useState<HookAlert[]>([]);

  // ---------- t4 本章回收伏笔：默认折叠、不勾选对生成零影响 ----------
  const [fsList, setFsList] = useState<Foreshadowing[]>([]);
  const [fsIds, setFsIds] = useState<Set<number>>(new Set());
  const loadFs = useCallback(() => {
    if (project.novel_id == null) return;
    api
      .get<Foreshadowing[]>(`/api/novels/${project.novel_id}/settings/foreshadowings`)
      .then((rows) => setFsList(rows.filter((f) => f.status !== "已回收")))
      // 伏笔勾选是可选增强：拉取失败静默跳过，绝不阻塞生成面板
      .catch(() => {});
  }, [project.novel_id]);
  useEffect(loadFs, [loadFs]);

  const loadHookAlerts = useCallback(() => {
    aiFactoryM7.hookAlerts(project.id).then((r) => setHookAlerts(r.alerts)).catch(() => {});
  }, [project.id]);
  useEffect(loadHookAlerts, [loadHookAlerts]);
  const abortRef = useRef<AbortController | null>(null);
  const scrollRef = useRef<HTMLDivElement>(null);
  // FIX-7：本次弹窗内容是否来自服务端草稿恢复（描述文案与关闭确认都要区分）
  const [restoredDraft, setRestoredDraft] = useState(false);

  const loadJobs = useCallback(() => {
    aiFactoryM2.jobs(project.id).then(setJobs).catch((e) => toast.error(e.message));
  }, [project.id]);
  useEffect(loadJobs, [loadJobs]);

  // ---------- 后台连跑状态轮询 ----------
  const [bg, setBg] = useState<BgBatchStatus | null>(null);
  const [diagJob, setDiagJob] = useState<AiChapterJob | null>(null);
  const failedJobs = jobs.filter((j) => j.status === "failed");
  const stuckJobs = jobs.filter((j) => j.stuck);
  const [retryBusy, setRetryBusy] = useState(false);
  const bgWasRunning = useRef(false);
  useEffect(() => {
    let timer: ReturnType<typeof setInterval> | null = null;
    const poll = () => {
      aiFactoryBg
        .status(project.id)
        .then((s) => {
          setBg(s.total > 0 || s.running ? s : null);
          if (s.running) {
            bgWasRunning.current = true;
            if (!timer) timer = setInterval(poll, 3000);
          } else if (bgWasRunning.current) {
            // 刚跑完：刷新章节列表 + 项目数据（token 账本/战报）
            bgWasRunning.current = false;
            loadJobs();
            aiFactoryApi.get(project.id).then(onProjectChange).catch(() => {});
            if (timer) {
              clearInterval(timer);
              timer = null;
            }
          }
        })
        .catch(() => {});
    };
    poll();
    return () => {
      if (timer) clearInterval(timer);
    };
  }, [project.id, loadJobs, onProjectChange]);

  const doneCount = jobs.filter((j) => j.status === "done" || j.status === "needs_fix").length;
  const totalWords = jobs.reduce((s, j) => s + j.actual_words, 0);

  // FIX-7：「采用并定稿」禁用时给用户可见的原因（按钮 title + 底栏小字共用）
  const finalizeDisabledReason = genBusy
    ? "正在生成，等流结束"
    : finalizing
      ? "正在定稿…"
      : !genOutput.trim()
        ? "还没有正文，先点生成"
        : "";

  // ---------- 流式生成 ----------
  // 单章后台生成：复用后台连跑管线（job_ids 指定本章）
  async function startBgOne(job: AiChapterJob) {
    try {
      await aiFactoryBg.start(project.id, 1, [job.id]);
      toast.success(`「${job.chapter_title}」已转入后台生成——页面可关，进度见顶部状态卡`);
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "启动失败");
    }
  }

  function stopGenerate(job: AiChapterJob) {
    abortRef.current?.abort();
    // 只 abort fetch 的话，服务端的 StreamingResponse 被取消后没人把 job.status
    // 从 writing 改回去 → 这一行永远转圈、停不掉也看不到内容。所以主动解锁。
    aiFactoryFailApi
      .resetJob(project.id, job.id)
      .then(() => {
        toast.success("已停止并解锁该章——可重新生成");
        loadJobs();
      })
      .catch((e) => toast.error(e instanceof Error ? e.message : "停止失败"));
  }

  function startGenerate(job: AiChapterJob, instruction = "") {
    abortRef.current?.abort();
    const ctrl = new AbortController();
    abortRef.current = ctrl;
    setGenJob(job);
    setGenOutput("");
    setRestoredDraft(false); // 点生成 = 明确覆盖：草稿恢复标记一并清掉
    setGenBusy(true);
    setWaitingFirstToken(false);
    // t4：勾选了必收伏笔才随请求附带 id 集合——不勾选时请求体与从前完全一致
    const genBody: ChapterGenRequestBody = { instruction };
    if (fsIds.size > 0) genBody.resolve_foreshadowing_ids = [...fsIds];
    streamPost(
      `/api/ai-factory/projects/${project.id}/jobs/${job.id}/generate`,
      genBody,
      (chunk) => {
        if (chunk.length > 0) setWaitingFirstToken(false);
        setGenOutput((prev) => prev + chunk);
        requestAnimationFrame(() => {
          const el = scrollRef.current?.querySelector("[data-radix-scroll-area-viewport]");
          if (el) el.scrollTop = el.scrollHeight;
        });
      },
      ctrl.signal,
      // 已经连上服务端、正在等模型吐第一个字。慢模型下这段等待可能很久，
      // 以前界面只有「生成中」三个字，用户不知道是在跑还是已经死了。
      (stage) => {
        if (stage === "connected") setWaitingFirstToken(true);
      }
    )
      // t4：勾选过必收伏笔才提醒——提示去设定页把状态改成「已回收」，闭环台账
      .then(() => {
        if (fsIds.size > 0) toast.success("本章涉及伏笔回收，写完记得去设定页标记已回收");
      })
      // 零内容/被切断/后端报错都由 streamPost 统一抛错走 catch——
      // 单一真相来源，面板不再自己判定（否则两处文案会各自漂移）。
      .catch((e) => {
        if (ctrl.signal.aborted) return;
        const msg = e instanceof Error ? e.message : "生成失败";
        toast.error(msg);
        // 把失败原因回写服务端：SSE 的错误只有前端看得到，不回写就只剩「失败」二字
        void aiFactoryFailApi
          .markFailed(project.id, job.id, msg)
          .then(() => loadJobs())
          .catch(() => {});
      })
      .finally(() => setGenBusy(false));
  }

  async function unlockJob(j: AiChapterJob) {
    try {
      await aiFactoryFailApi.resetJob(project.id, j.id);
      toast.success(`已解锁「${j.chapter_title}」——现在可以重新生成`);
      loadJobs();
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "解锁失败");
    }
  }

  async function unlockAllStuck() {
    const targets = stuckJobs;
    if (targets.length === 0) return;
    try {
      await Promise.all(targets.map((j) => aiFactoryFailApi.resetJob(project.id, j.id)));
      toast.success(`已解锁 ${targets.length} 章——现在都可以重新生成`);
      loadJobs();
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "解锁失败");
      loadJobs();
    }
  }

  async function retryAllFailed() {
    setRetryBusy(true);
    try {
      const r = await aiFactoryFailApi.retryFailed(project.id, 3);
      // 批次病根修复④：后端若拒绝启动（已有后台连跑在跑），必须如实报错——
      // 过去 toast 无条件说「已排入」，用户以为在跑、实际没人动
      if (r.status && r.status.ok === false) {
        toast.error(r.status.error || "已有后台连跑在执行，等它跑完再重试");
      } else {
        toast.success(`已排入后台重试 ${r.queued} 章——进度见顶部状态卡`);
      }
      loadJobs();
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "重试失败");
    } finally {
      setRetryBusy(false);
    }
  }

  /** 把 fetch 层的英文技术串翻成可读中文（「点了没反应」的另一半现场：报错没人看得懂） */
  function humanizeError(e: unknown, fallback: string): string {
    const msg = e instanceof Error ? e.message : "";
    if (!msg) return fallback;
    if (/failed to fetch/i.test(msg)) return "网络请求失败：请检查网络；若刚重启过服务，请刷新页面重新登录";
    return msg;
  }

  async function finalize() {
    if (!genJob) return;
    if (!genOutput.trim()) {
      // FIX-7：过去的静默 return 是「点了没反应」的主嫌疑之一——失败必须可见
      toast.error("还没有正文，等生成完再定稿");
      return;
    }
    setFinalizing(true);
    try {
      const r = await aiFactoryM2.finalize(project.id, genJob.id, genOutput);
      // 复评必修 3：拆分场景用户刚看着 6500 字定稿，toast 只写首段字数（2400）会误导
      toast.success(
        r.split_into && r.split_into > 1
          ? `已定稿，并自动拆分为 ${r.split_into} 章（共 ${r.word_count.toLocaleString()} 字）`
          : `已定稿（${r.word_count.toLocaleString()} 字）` + (r.state_updated ? "，状态文件已更新" : "")
      );
      setGenJob(null);
      setGenOutput("");
      setRestoredDraft(false);
      loadJobs();
      loadHookAlerts();
      // 刷新项目（状态文件变化）
      onProjectChange(await aiFactoryApi.get(project.id));
    } catch (e) {
      toast.error(humanizeError(e, "定稿失败"));
    } finally {
      setFinalizing(false);
    }
  }

  /** FIX-7 自救口：定稿前把正文抄进剪贴板，关弹窗/刷新也不怕 */
  async function copyOutput() {
    if (!genOutput.trim()) return;
    const chars = genOutput.replace(/\s/g, "").length.toLocaleString();
    const ok = (text: string) => toast.success(text);
    try {
      await navigator.clipboard.writeText(genOutput);
      ok(`已复制 ${chars} 字到剪贴板`);
    } catch {
      // http 部署下 navigator.clipboard 不可用：退回老式选区复制
      try {
        const ta = document.createElement("textarea");
        ta.value = genOutput;
        document.body.appendChild(ta);
        ta.select();
        const done = document.execCommand("copy");
        document.body.removeChild(ta);
        if (!done) throw new Error("execCommand failed");
        ok(`已复制 ${chars} 字到剪贴板`);
      } catch {
        toast.error("复制失败：请手动全选正文复制");
      }
    }
  }

  /** FIX-7：从任务行打开「采用并定稿」——该章有服务端草稿时先拉来预填 */
  async function openDraftDialog(job: AiChapterJob) {
    setGenJob(job);
    setGenOutput("");
    setRestoredDraft(false);
    if (!job.has_draft) return;
    try {
      const d = await aiFactoryM2.draft(project.id, job.id);
      if (d.text.trim()) {
        setGenOutput(d.text);
        setRestoredDraft(true);
      }
    } catch {
      // 拉不到草稿不拦路：弹窗仍打开，用户可点「重新生成」
    }
  }

  // ---------- 增强审校（M3 28维：本地 AI 味 + LLM 结构化 + 追读力） ----------
  async function runReviewFull(job: AiChapterJob) {
    setReviewBusy(true);
    try {
      const r = await aiFactoryM3.reviewFull(project.id, job.id);
      setReviewJob({ ...job, review_issues: r.issues, review_score: r.score });
      if (r.issues.length === 0) toast.success(`审校通过（AI味 ${r.deai_score} 分）`);
      else if (r.has_high) toast.warning(`发现 ${r.issues.length} 个问题（含高危）`);
      loadJobs();
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "审校失败");
    } finally {
      setReviewBusy(false);
    }
  }

  // ---------- 去 AI 味（M9：三遍法改写，前后分数对比） ----------
  const [deflavoringId, setDeflavoringId] = useState<number | null>(null);
  async function runDeflavor(job: AiChapterJob) {
    setDeflavoringId(job.id);
    try {
      const r = await aiFactoryM9.deflavor(project.id, job.id);
      if (r.saved) {
        toast.success(`去味完成：AI 味 ${r.before_score} → ${r.after_score} 分`);
      } else {
        toast.info(r.message ?? `改写后未提升（${r.before_score} → ${r.after_score}），已保留原文`);
      }
      loadJobs();
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "去味失败");
    } finally {
      setDeflavoringId(null);
    }
  }

  // ---------- 单章 AI 味检测报告下载（fetch + Bearer；直开 <a href> 会 401） ----------
  const [deaiReportBusy, setDeaiReportBusy] = useState(false);
  const [deaiWithReviewer, setDeaiWithReviewer] = useState(false);
  const [deaiProbeLogprobs, setDeaiProbeLogprobs] = useState(false);
  async function runDownloadDeai(chapterId: number) {
    setDeaiReportBusy(true);
    try {
      // 章号取自后端 job 投影的 chapter_no（真章号，非主键）。旧行缺该字段时才退回，
      // 退回会让文件名显示主键——那是错的数字，所以只在真拿不到时发生。
      const jobForDeai = jobs.find((j) => j.chapter_id === chapterId);
      await downloadDeaiReport(project.id, chapterId, {
        chapterNo: jobForDeai?.chapter_no,
        withReviewer: deaiWithReviewer,
        probeLogprobs: deaiProbeLogprobs,
      });
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "报告生成失败");
    } finally {
      setDeaiReportBusy(false);
    }
  }

  // ---------- 一键修订（M6：按审校意见修全文） ----------
  async function runRevise(job: AiChapterJob) {
    setRevising(true);
    try {
      const r = await aiFactoryM6.revise(project.id, job.id);
      toast.success(`已修订 ${r.fixed_issues} 个问题（${r.word_count.toLocaleString()} 字 · AI味复检 ${r.deai_score} 分）`);
      setReviewJob(null);
      loadJobs();
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "修订失败");
    } finally {
      setRevising(false);
    }
  }

  // ---------- 设置 ----------
  async function toggleAutoMode() {
    try {
      const p = await aiFactoryM2.updateProject(project.id, { auto_mode: !project.auto_mode });
      onProjectChange(p);
      toast.success(p.auto_mode ? "全自动模式已开（生成后仍需定稿确认状态文件）" : "全自动模式已关");
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "设置失败");
    }
  }

  return (
    <div className="space-y-4">
      {/* M3 工具条：批量连跑 + 控制面 */}
      <M3Toolbar
        project={project}
        onProjectChange={onProjectChange}
        onBatchFinished={() => {
          // 刷新项目（状态文件变化）
          aiFactoryApi.get(project.id).then(onProjectChange).catch(() => {});
        }}
        onJobsChanged={loadJobs}
      />

      {/* 进度总览 */}
      <div className="rounded-lg border border-border bg-card p-4">
        <div className="mb-2 flex items-center justify-between">
          <span className="text-sm font-medium">
            生成进度 {doneCount}/{jobs.length} 章 · 共 {totalWords.toLocaleString()} 字
            {project.target_total_words ? (
              <span className="text-muted-foreground"> / 目标 {(project.target_total_words / 10000).toFixed(1)}万字</span>
            ) : null}
            {/* FIX-8C：推导章数与算式（设置目标后全书规模一目了然） */}
            {project.derived_target_chapters ? (
              <span className="ml-2 text-xs text-muted-foreground">
                全书预计 {project.derived_target_chapters.toLocaleString()} 章
                {project.target_total_words && project.target_chapter_words
                  ? `（${project.target_total_words.toLocaleString()} ÷ ${project.target_chapter_words.toLocaleString()}）`
                  : ""}
              </span>
            ) : null}
          </span>
          <label className="flex cursor-pointer items-center gap-1.5 text-xs text-muted-foreground">
            <input
              type="checkbox"
              className="accent-primary"
              checked={project.auto_mode}
              onChange={() => void toggleAutoMode()}
            />
            全自动模式
          </label>
        </div>
        <div className="h-2 overflow-hidden rounded-full bg-muted">
          <div
            className="h-full rounded-full bg-primary transition-all"
            style={{ width: `${jobs.length ? (doneCount / jobs.length) * 100 : 0}%` }}
          />
        </div>
        {/* 完本预测：按近 7 天定稿速度推算（FIX-8C：全书章数用推导口径，别被 30 章首批大纲骗到） */}
        {(() => {
          // 已定稿字数 ≥ 总字数目标 → 完本（有 target 才判）
          if (project.target_total_words && totalWords >= project.target_total_words) {
            return (
              <p className="text-[11px] text-green-600 dark:text-green-400">
                🎉 全书完本（已定稿 {totalWords.toLocaleString()} 字 ≥ 目标{" "}
                {(project.target_total_words / 10000).toFixed(0)} 万字）
              </p>
            );
          }
          const target = project.derived_target_chapters ?? jobs.length;
          const remaining = Math.max(0, target - doneCount);
          if (remaining === 0) return null;
          const weekAgo = Date.now() - 7 * 86400_000;
          const recentDone = jobs.filter(
            (j) => j.finished_at && new Date(j.finished_at).getTime() > weekAgo
          ).length;
          if (recentDone === 0) return null;
          const days = Math.ceil((remaining / recentDone) * 7);
          const eta = new Date(Date.now() + days * 86400_000);
          return (
            <p className="text-[11px] text-muted-foreground">
              📅 全书预计 {target.toLocaleString()} 章，近 7 天定稿 {recentDone} 章，还剩 {remaining.toLocaleString()} 章 ——
              按此速度预计{" "}
              <span className="font-medium text-foreground">{eta.getMonth() + 1} 月 {eta.getDate()} 日</span>完本
              {project.target_total_words ? `（${totalWords.toLocaleString()} / ${project.target_total_words.toLocaleString()} 字）` : ""}
            </p>
          );
        })()}
        {/* Token 成本账本 + 夜间连跑战报 */}
        {(project.tokens_prompt > 0 || project.tokens_completion > 0) && (
          <p className="text-[11px] text-muted-foreground">
            🪙 累计消耗 {((project.tokens_prompt + project.tokens_completion) / 1000).toFixed(1)}K tokens
            （输入 {(project.tokens_prompt / 1000).toFixed(1)}K / 输出 {(project.tokens_completion / 1000).toFixed(1)}K，含估算）
          </p>
        )}
        {stuckJobs.length > 0 && (
          <div className="mb-2 flex items-center justify-between gap-2 rounded-md border border-amber-500/40 bg-amber-500/5 px-3 py-2 text-xs">
            <span className="flex items-center gap-1.5 text-amber-600 dark:text-amber-400">
              <AlertTriangle className="h-3.5 w-3.5" />
              {stuckJobs.length} 章生成中断（停在「生成中」过久，通常是你点过停止、关过页面或服务重启）
            </span>
            <Button
              size="sm"
              variant="outline"
              className="h-7 text-xs"
              title="把这些任务全部解锁回「待生成」"
              onClick={() => void unlockAllStuck()}
            >
              <Unlock className="mr-1 h-3 w-3" />
              全部解锁（{stuckJobs.length}）
            </Button>
          </div>
        )}

        {failedJobs.length > 0 && (
          <div className="mb-2 flex items-center justify-between gap-2 rounded-md border border-destructive/40 bg-destructive/5 px-3 py-2 text-xs">
            <span className="flex items-center gap-1.5 text-destructive">
              <AlertTriangle className="h-3.5 w-3.5" />
              {failedJobs.length} 章生成失败——点每行的「为什么失败」看原因
            </span>
            <Button
              size="sm"
              variant="outline"
              className="h-7 text-xs"
              disabled={retryBusy}
              title="后台依次重试失败章节（一次最多 3 章，避免额度和上下文一起打满）"
              onClick={() => void retryAllFailed()}
            >
              {retryBusy ? <Loader2 className="mr-1 h-3 w-3 animate-spin" /> : <RefreshCw className="mr-1 h-3 w-3" />}
              重试失败章节
            </Button>
          </div>
        )}

        {/* 后台连跑状态（窗口可关，这里实时可见） */}
        {bg && (bg.running || bg.results.length > 0) && (
          <div className="rounded-md border border-sky-500/30 bg-sky-500/5 px-3 py-2 text-xs">
            <div className="flex items-center justify-between">
              <p className="font-medium text-sky-600 dark:text-sky-400">
                {bg.running ? (
                  <>
                    🚀 后台连跑中 {bg.done}/{bg.total} 章
                    {bg.current && <span className="ml-1 font-normal text-muted-foreground">正在写：{bg.current}</span>}
                  </>
                ) : (
                  <>🚀 后台连跑结束：完成 {bg.results.filter((r) => r.ok).length}/{bg.results.length} 章</>
                )}
              </p>
              {bg.running && (
                <button
                  className="text-muted-foreground hover:text-destructive"
                  onClick={() => void aiFactoryBg.stop(project.id).then(() => toast.success("已请求停止（当前章写完后停）"))}
                >
                  停止
                </button>
              )}
            </div>
            {bg.results.length > 0 && (
              <p className="mt-0.5 text-muted-foreground">
                {bg.results.map((r) => (r.ok ? `✅ ${r.title}${r.deai_score != null ? `(${r.deai_score}分)` : ""}` : `❌ ${r.title ?? ""}${r.error ?? ""}`)).join(" · ")}
              </p>
            )}
            {bg.error && <p className="mt-0.5 text-destructive">{bg.error}</p>}
          </div>
        )}
        {project.nightly_last_run && (
          <div className="rounded-md border border-indigo-500/30 bg-indigo-500/5 px-3 py-2 text-xs">
            <p className="font-medium text-indigo-600 dark:text-indigo-400">
              🌙 夜间连跑战报（{project.nightly_last_run.date}）：完成 {project.nightly_last_run.done}/{project.nightly_last_run.total} 章
              {project.nightly_last_run.chapters.length > 0 &&
                ` · ${project.nightly_last_run.chapters.map((c) => c.title).join("、")}`}
            </p>
            {project.nightly_last_run.errors.length > 0 && (
              <p className="mt-0.5 text-destructive">
                {project.nightly_last_run.errors.map((e) => e.error).join("；")}
              </p>
            )}
          </div>
        )}
        {/* 伏笔到期提醒 */}
        {hookAlerts.length > 0 && (
          <div className="rounded-md border border-amber-500/30 bg-amber-500/5 px-3 py-2">
            <p className="mb-1 text-xs font-medium text-amber-600 dark:text-amber-400">
              ⚓ {hookAlerts.filter((a) => a.level === "overdue").length > 0 ? `${hookAlerts.filter((a) => a.level === "overdue").length} 条伏笔严重超期` : ""}
              {hookAlerts.filter((a) => a.level === "overdue").length > 0 && hookAlerts.filter((a) => a.level === "aging").length > 0 ? " · " : ""}
              {hookAlerts.filter((a) => a.level === "aging").length > 0 ? `${hookAlerts.filter((a) => a.level === "aging").length} 条待推进` : ""}
              （已自动注入生成提示）
            </p>
            <div className="space-y-0.5">
              {hookAlerts.slice(0, 5).map((a, i) => (
                <p key={i} className="text-xs text-foreground/80">
                  {a.level === "overdue" ? "🔴" : "🟡"} {a.title}
                  <span className="text-muted-foreground"> · 埋于第 {a.planted_chapter} 章 · {a.age} 章未推进</span>
                </p>
              ))}
              {hookAlerts.length > 5 && (
                <p className="text-[11px] text-muted-foreground">…共 {hookAlerts.length} 条</p>
              )}
            </div>
          </div>
        )}
        {/* t4 本章回收伏笔：默认折叠（原生 details），不勾选对生成流程零影响 */}
        {fsList.length > 0 && (
          <details className="text-xs text-muted-foreground">
            <summary className="cursor-pointer hover:text-foreground">
              本章回收伏笔 · 已选 {fsIds.size}/{fsList.length}（勾选后随本章生成注入「必收」指令）
            </summary>
            <div className="mt-1.5 space-y-1">
              {fsList.map((f) => (
                <label
                  key={f.id}
                  className="flex cursor-pointer items-center gap-2 rounded bg-muted/40 px-2 py-1 leading-5"
                >
                  <input
                    type="checkbox"
                    className="h-3.5 w-3.5 shrink-0 accent-primary"
                    checked={fsIds.has(f.id)}
                    onChange={(e) => {
                      const next = new Set(fsIds);
                      if (e.target.checked) next.add(f.id);
                      else next.delete(f.id);
                      setFsIds(next);
                    }}
                  />
                  <span className="font-medium text-foreground/80">《{f.title}》</span>
                  {f.planted_chapter_no != null && (
                    <span className="text-muted-foreground">第{f.planted_chapter_no}章</span>
                  )}
                </label>
              ))}
            </div>
          </details>
        )}
        {project.global_summary && (
          <details className="mt-2 text-xs text-muted-foreground">
            <summary className="cursor-pointer hover:text-foreground">前情摘要（状态文件）</summary>
            <p className="mt-1 whitespace-pre-wrap leading-5">{project.global_summary}</p>
          </details>
        )}
        {/* 最近十章记忆卡（滚动记忆，生成时自动注入防断片） */}
        {jobs.some((j) => j.summary) && (
          <details className="text-xs text-muted-foreground">
            <summary className="cursor-pointer hover:text-foreground">
              记忆卡 · 最近 {jobs.filter((j) => j.summary).slice(-10).length} 章（自动生成注入）
            </summary>
            <div className="mt-1.5 space-y-1">
              {jobs
                .filter((j) => j.summary)
                .slice(-10)
                .map((j) => (
                  <p key={j.id} className="rounded bg-muted/40 px-2 py-1 leading-5">
                    <span className="font-medium text-foreground/80">{j.chapter_title}</span>
                    <span className="mx-1 text-muted-foreground/50">·</span>
                    {j.summary}
                  </p>
                ))}
            </div>
          </details>
        )}
      </div>

      {/* 章节任务表 */}
      <div className="overflow-hidden rounded-lg border border-border">
        {jobs.map((j) => (
          <div
            key={j.id}
            className="flex flex-wrap items-center gap-2 border-b border-border bg-card px-3 py-2 text-sm last:border-b-0 sm:gap-3"
          >
            <span title={j.stuck ? `${j.last_error || "生成中断"}` : JOB_STATUS[j.status]?.label}>
              {j.stuck ? JOB_STATUS.stuck.icon : JOB_STATUS[j.status]?.icon}
            </span>
            <div className="min-w-0 flex-1">
              <div className="flex items-center gap-1.5">
                <span className="truncate font-medium">{j.chapter_title}</span>
                {j.stuck && (
                  <span className="shrink-0 rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] text-amber-600 dark:text-amber-400">
                    生成中断{j.stuck_minutes ? ` · ${j.stuck_minutes} 分钟` : ""}
                  </span>
                )}
              </div>
              <div className="truncate text-xs text-muted-foreground" title={j.outline}>
                {j.outline || "（无大纲）"}
              </div>
            </div>
            <span className="shrink-0 text-xs text-muted-foreground tnum">
              {j.actual_words > 0 ? `${j.actual_words.toLocaleString()} 字` : ""}
              {j.attempt > 1 ? ` · 第${j.attempt}次` : ""}
            </span>
            <div className="flex shrink-0 flex-wrap items-center gap-1">
              {/* 本章正在前台生成 → 显示停止（点即中止，已生成内容保留在弹窗里可定稿） */}
              {genBusy && genJob?.id === j.id ? (
                <Button
                  variant="ghost"
                  size="sm"
                  className="h-7 px-2 text-xs text-destructive hover:text-destructive"
                  title="停止生成（已写出的部分保留；同时解锁该章，不必删任务重建）"
                  onClick={() => stopGenerate(j)}
                >
                  <Square className="mr-1 h-3 w-3" />
                  停止
                </Button>
              ) : (
                <Button
                  variant="ghost"
                  size="sm"
                  className="h-7 px-2 text-xs"
                  disabled={genBusy}
                  onClick={() => {
                    if (j.status === "done" || j.status === "needs_fix") setRewriteJob(j);
                    else startGenerate(j);
                  }}
                >
                  {j.status === "done" || j.status === "needs_fix" ? (
                    <>
                      <RefreshCw className="mr-1 h-3 w-3" />
                      重写
                    </>
                  ) : (
                    <>
                      <Sparkles className="mr-1 h-3 w-3" />
                      生成
                    </>
                  )}
                </Button>
              )}
              {/* FIX-7：该章有服务端草稿且未定稿 → 直接入口定稿（丢稿恢复的主入口）。
                  条件不限于 writing：点「停止」的行会被 reset 回 pending，但草稿还在，
                  这批行同样要能找回（done 行不可能有草稿——finalize 成功即清空）。 */}
              {j.has_draft && j.status !== "done" && (
                <Button
                  variant="ghost"
                  size="sm"
                  className="h-7 px-2 text-xs text-primary"
                  disabled={genBusy}
                  title={`该章有未定稿草稿（${(j.draft_chars ?? 0).toLocaleString()} 字，上次生成已自动存服务端），点开可直接定稿`}
                  onClick={() => void openDraftDialog(j)}
                >
                  <CheckCircle2 className="mr-1 h-3 w-3" />
                  采用并定稿
                </Button>
              )}
              {j.stuck && (
                <Button
                  variant="ghost"
                  size="sm"
                  className="h-7 px-2 text-xs text-amber-600 dark:text-amber-400"
                  title={j.last_error || "生成中断，点此解锁后重新生成"}
                  onClick={() => void unlockJob(j)}
                >
                  <Unlock className="mr-1 h-3 w-3" />
                  解锁
                </Button>
              )}
              {j.status === "failed" && (
                <Button
                  variant="ghost"
                  size="sm"
                  className="h-7 px-2 text-xs text-destructive"
                  title={j.last_error || "查看失败原因与诊断"}
                  onClick={() => setDiagJob(j)}
                >
                  <AlertTriangle className="mr-1 h-3 w-3" />
                  为什么失败
                </Button>
              )}
              {(j.status === "pending" || j.status === "failed") && (
                <Button
                  variant="ghost"
                  size="sm"
                  className="h-7 px-1.5 text-xs text-muted-foreground"
                  title="后台生成：服务端执行，页面可关，进度见顶部状态卡"
                  disabled={bg?.running}
                  onClick={() => void startBgOne(j)}
                >
                  <CloudCog className="h-3 w-3" />
                </Button>
              )}
              {(j.status === "done" || j.status === "needs_fix") && (
                <Button
                  variant="ghost"
                  size="sm"
                  className="h-7 px-2 text-xs"
                  disabled={reviewBusy}
                  onClick={() => void runReviewFull(j)}
                >
                  <ShieldCheck className="mr-1 h-3 w-3" />
                  审校
                </Button>
              )}
              {(j.status === "done" || j.status === "needs_fix") && (
                <Button
                  variant="ghost"
                  size="sm"
                  className="h-7 px-2 text-xs"
                  disabled={deflavoringId !== null}
                  title="三遍法去 AI 味（保剧情保字数，前后分数对比，不提升不保存）"
                  onClick={() => void runDeflavor(j)}
                >
                  {deflavoringId === j.id ? (
                    <Loader2 className="mr-1 h-3 w-3 animate-spin" />
                  ) : (
                    <Eraser className="mr-1 h-3 w-3" />
                  )}
                  去味
                </Button>
              )}
              {j.chapter_id !== null && (j.status === "done" || j.status === "needs_fix") && (
                <span className="ml-1 inline-flex flex-wrap items-center gap-1 align-middle">
                  <Button
                    variant="ghost"
                    size="sm"
                    className="h-7 px-2 text-xs"
                    disabled={deaiReportBusy}
                    title="下载单章 AI 味检测报告（自包含 HTML：双击可开、Ctrl+P 存 PDF）"
                    onClick={() => void runDownloadDeai(j.chapter_id as number)}
                  >
                    {deaiReportBusy ? (
                      <Loader2 className="mr-1 h-3 w-3 animate-spin" />
                    ) : (
                      <FileEdit className="mr-1 h-3 w-3" />
                    )}
                    AI 味报告
                  </Button>
                  <label className="flex items-center gap-1 text-[10px] text-muted-foreground" title="多一次模型调用：规则+审校师两路参与打分">
                    <input type="checkbox" className="h-3 w-3" checked={deaiWithReviewer} onChange={(e) => setDeaiWithReviewer(e.target.checked)} />
                    含审校师（多一次模型调用，覆盖率 1/3 → 2/3）
                  </label>
                  <label className="flex items-center gap-1 text-[10px] text-muted-foreground" title="多一次网络往返；当前模型探测不到 logprobs，通常仍只有规则一路">
                    <input type="checkbox" className="h-3 w-3" checked={deaiProbeLogprobs} onChange={(e) => setDeaiProbeLogprobs(e.target.checked)} />
                    探测困惑度（多一次网络往返；当前模型不支持，通常仍是 1/3）
                  </label>
                </span>
              )}
              {j.review_score !== null && j.review_score !== undefined && (
                <span
                  className={`tnum text-xs font-medium ${
                    j.review_score >= 85
                      ? "text-green-600 dark:text-green-400"
                      : j.review_score >= 70
                        ? "text-amber-600 dark:text-amber-400"
                        : "text-destructive"
                  }`}
                  title="审校总分（含 AI 味检测）"
                >
                  {j.review_score}
                </span>
              )}
              {j.review_issues && j.review_issues.length > 0 && (
                <button
                  className="text-xs text-amber-600 hover:underline dark:text-amber-400"
                  onClick={() => setReviewJob(j)}
                >
                  {j.review_issues.length} 问题
                </button>
              )}
            </div>
          </div>
        ))}
        {jobs.length === 0 && (
          <p className="py-10 text-center text-sm text-muted-foreground">还没有章节任务（请先生成大纲）</p>
        )}
      </div>

      {/* 追读力仪表盘（M3） */}
      <RetentionPanel projectId={project.id} />

      {/* 流式生成弹窗 */}
      <Dialog open={genJob !== null} onOpenChange={(v) => {
        if (!v) {
          // 关弹窗时若还在生成，同样要解锁服务端状态，否则留下一行永远转圈
          if (genBusy && genJob) stopGenerate(genJob);
          else abortRef.current?.abort();
          // FIX-7：正文没定稿就要关弹窗——拦一次，说清草稿已存服务端可恢复
          if (!genBusy && genJob && genOutput.trim() && genJob.status !== "done") {
            if (!window.confirm("正文还没定稿。草稿已自动存在服务端，关闭后可在任务行点「采用并定稿」找回。确定关闭？")) {
              return;
            }
          }
          setGenJob(null);
          setRestoredDraft(false);
        }
      }}>
        {/* 布局注记（FIX-7 复评后定稿）：显式三行模板 grid-rows-[auto_minmax(0,1fr)_auto]，
            语义自明、不依赖工具类顺序（标题行 / 正文 1fr / 操作行）。 */}
        <DialogContent className="grid max-h-[85vh] grid-rows-[auto_minmax(0,1fr)_auto] sm:max-w-2xl">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2">
              <Sparkles className="h-4 w-4 text-primary" />
              {genJob?.chapter_title}
            </DialogTitle>
            <DialogDescription>
              {genBusy
                ? waitingFirstToken && genOutput.length === 0
                  ? "已连上模型，正在等它吐第一个字…（慢模型可能等几十秒，连接有心跳，不会断）"
                  : `生成中… 已 ${genOutput.replace(/\s/g, "").length.toLocaleString()} 字`
                : restoredDraft
                  ? `已恢复未定稿草稿 · ${genOutput.replace(/\s/g, "").length.toLocaleString()} 字（点生成则覆盖草稿）`
                  : `生成完成 · ${genOutput.replace(/\s/g, "").length.toLocaleString()} 字`}
              {genJob?.outline ? ` · 大纲：${genJob.outline.slice(0, 50)}` : ""}
            </DialogDescription>
          </DialogHeader>
          <ScrollArea ref={scrollRef} className="min-h-0 rounded-md border border-border bg-muted/30">
            <div className="whitespace-pre-wrap px-4 py-3 font-content text-sm leading-7">
              {genOutput}
              {genBusy && <span className="animate-pulse text-primary">▍</span>}
            </div>
          </ScrollArea>
          <div className="flex items-center justify-between gap-3 border-t border-border pt-3">
            <div className="min-w-0 text-[11px]">
              <p className="text-muted-foreground">定稿 = 写入书稿 + AI 更新前情摘要/角色状态/伏笔</p>
              {/* FIX-7：禁用原因必须可见——「按钮灰着点了没反应」的根治 */}
              {finalizeDisabledReason && (
                <p className="text-amber-600 dark:text-amber-400">「采用并定稿」暂不可用：{finalizeDisabledReason}</p>
              )}
            </div>
            <div className="flex shrink-0 gap-2">
              {genBusy ? (
                <Button
                  variant="outline"
                  size="sm"
                  type="button"
                  className="text-destructive hover:text-destructive"
                  onClick={() => genJob && stopGenerate(genJob)}
                >
                  <Square className="mr-1 h-3.5 w-3.5" />
                  停止生成
                </Button>
              ) : (
                <>
                  <Button
                    variant="outline"
                    size="sm"
                    type="button"
                    disabled={!genOutput.trim()}
                    title="把正文复制到剪贴板——关弹窗/刷新前的自救口"
                    onClick={() => void copyOutput()}
                  >
                    <Copy className="mr-1 h-3.5 w-3.5" />
                    复制正文
                  </Button>
                  <Button variant="outline" size="sm" type="button" onClick={() => genJob && startGenerate(genJob)}>
                    <RefreshCw className="mr-1 h-3.5 w-3.5" />
                    重新生成
                  </Button>
                </>
              )}
              <Button
                size="sm"
                type="button"
                disabled={genBusy || finalizing || !genOutput.trim()}
                title={finalizeDisabledReason || "把当前正文写入书稿"}
                onClick={() => void finalize()}
              >
                {finalizing ? <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" /> : <CheckCircle2 className="mr-1 h-3.5 w-3.5" />}
                采用并定稿
              </Button>
            </div>
          </div>
        </DialogContent>
      </Dialog>

      {/* 审校结果弹窗 */}
      <Dialog open={reviewJob !== null} onOpenChange={(v) => !v && setReviewJob(null)}>
        <DialogContent className="sm:max-w-lg">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2">
              <ShieldCheck className="h-4 w-4" />
              审校报告 · {reviewJob?.chapter_title}
            </DialogTitle>
          </DialogHeader>
          {reviewJob?.review_issues?.length ? (
            <div className="space-y-2">
              {reviewJob.review_issues.map((issue, i) => (
                <div
                  key={i}
                  className={`rounded-md border px-3 py-2 text-sm ${
                    issue.severity === "high"
                      ? "border-destructive/40 bg-destructive/5"
                      : "border-border bg-muted/30"
                  }`}
                >
                  <div className="mb-0.5 flex items-center gap-2 text-xs">
                    <span className={`rounded px-1 py-px ${issue.severity === "high" ? "bg-destructive/15 text-destructive" : "bg-muted text-muted-foreground"}`}>
                      {issue.type ?? "问题"}
                    </span>
                    <span className="text-muted-foreground">{issue.severity === "high" ? "高危" : "建议"}</span>
                  </div>
                  <p className="leading-5">{issue.issue}</p>
                  {issue.suggestion && (
                    <p className="mt-1 text-xs text-muted-foreground">建议：{issue.suggestion}</p>
                  )}
                </div>
              ))}
            </div>
          ) : (
            <p className="py-6 text-center text-sm text-muted-foreground">未发现问题 ✅</p>
          )}
          {reviewJob?.review_issues?.length ? (
            <div className="flex items-center justify-between border-t border-border pt-3">
              <p className="text-[11px] text-muted-foreground">修订会按以上意见改全文，保剧情保篇幅</p>
              <Button size="sm" disabled={revising} onClick={() => reviewJob && void runRevise(reviewJob)}>
                {revising ? <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" /> : <Wand2 className="mr-1 h-3.5 w-3.5" />}
                一键修订
              </Button>
            </div>
          ) : null}
        </DialogContent>
      </Dialog>

      {/* 重写对话框（整章带指示 / 局部摘段） */}
      <RewriteDialog
        project={project}
        job={rewriteJob}
        onClose={() => setRewriteJob(null)}
        onFullRewrite={(instruction) => {
          const j = rewriteJob;
          setRewriteJob(null);
          if (j) startGenerate(j, instruction);
        }}
        onPartialDone={() => {
          setRewriteJob(null);
          loadJobs();
        }}
      />

      <FailureDiagnoseDialog
        open={!!diagJob}
        onOpenChange={(v) => !v && setDiagJob(null)}
        projectId={project.id}
        job={diagJob}
        onRetry={(j) => startGenerate(j)}
      />
    </div>
  );
}

/** 重写对话框（M6）：整章重写（带作者指示）或局部摘段重写 */
function RewriteDialog({
  project,
  job,
  onClose,
  onFullRewrite,
  onPartialDone,
}: {
  project: AiProject;
  job: AiChapterJob | null;
  onClose: () => void;
  onFullRewrite: (instruction: string) => void;
  onPartialDone: () => void;
}) {
  const [scope, setScope] = useState<"full" | "partial">("full");
  const [instruction, setInstruction] = useState("");
  const [excerpt, setExcerpt] = useState("");
  const [busy, setBusy] = useState(false);
  const [newExcerpt, setNewExcerpt] = useState<string | null>(null);

  useEffect(() => {
    // 换章节时重置
    setScope("full");
    setInstruction("");
    setExcerpt("");
    setNewExcerpt(null);
  }, [job?.id]);

  async function submitPartial() {
    if (!job) return;
    setBusy(true);
    try {
      const r = await aiFactoryM6.rewritePartial(project.id, job.id, excerpt, instruction);
      setNewExcerpt(r.new_excerpt);
      toast.success(`局部重写完成（全文现 ${r.word_count.toLocaleString()} 字）`);
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "局部重写失败");
    } finally {
      setBusy(false);
    }
  }

  return (
    <Dialog open={job !== null} onOpenChange={(v) => !v && onClose()}>
        {/* 同 FIX-7：显式三行模板，语义自明、不依赖工具类顺序 */}
        <DialogContent className="grid max-h-[85vh] grid-rows-[auto_minmax(0,1fr)_auto] sm:max-w-lg">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2">
              <RefreshCw className="h-4 w-4" />
              重写 · {job?.chapter_title}
            </DialogTitle>
            <DialogDescription>整章推翻重来，或只改某一段。</DialogDescription>
          </DialogHeader>

          <div className="min-h-0 space-y-3 overflow-y-auto">
          <div className="flex gap-2">
            {(
              [
                { k: "full", label: "整章重写" },
                { k: "partial", label: "局部重写" },
              ] as const
            ).map((o) => (
              <button
                key={o.k}
                onClick={() => setScope(o.k)}
                className={`rounded-md border px-3 py-1.5 text-xs transition-colors ${
                  scope === o.k
                    ? "border-primary bg-primary/10 text-primary"
                    : "border-border text-muted-foreground hover:border-primary/40"
                }`}
              >
                {o.label}
              </button>
            ))}
          </div>

          {scope === "partial" && (
            <div>
              <label className="text-xs text-muted-foreground">从正文原样复制要改的一段（含标点，≥10 字）</label>
              <Textarea
                className="mt-1 min-h-20 text-sm"
                value={excerpt}
                onChange={(e) => setExcerpt(e.target.value)}
                placeholder="粘贴正文中要重写的原段…"
              />
            </div>
          )}

          <div>
            <label className="text-xs text-muted-foreground">
              {scope === "full" ? "重写指示（可选，如：加重感情戏、换个开局钩子）" : "这段要怎么改（可选）"}
            </label>
            <Textarea
              className="mt-1 min-h-16 text-sm"
              value={instruction}
              onChange={(e) => setInstruction(e.target.value)}
              placeholder={scope === "full" ? "不填则按大纲重新生成" : "如：把这段打斗写得更紧张，加入环境细节"}
            />
          </div>

          {newExcerpt && (
            <div className="rounded-md border border-green-500/30 bg-green-500/5 p-3">
              <p className="mb-1 text-xs font-medium text-green-600 dark:text-green-400">重写后（已落库）</p>
              <p className="whitespace-pre-wrap text-sm leading-relaxed">{newExcerpt}</p>
            </div>
          )}
        </div>

        <div className="flex justify-end gap-2 border-t border-border pt-3">
          {scope === "full" ? (
            <Button size="sm" type="button" onClick={() => onFullRewrite(instruction)}>
              <Sparkles className="mr-1 h-3.5 w-3.5" />
              开始整章重写
            </Button>
          ) : newExcerpt ? (
            <Button size="sm" type="button" onClick={onPartialDone}>
              完成
            </Button>
          ) : (
            <Button size="sm" type="button" disabled={busy || excerpt.trim().length < 10} onClick={() => void submitPartial()}>
              {busy ? <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" /> : <Wand2 className="mr-1 h-3.5 w-3.5" />}
              重写这一段
            </Button>
          )}
        </div>
      </DialogContent>
    </Dialog>
  );
}
