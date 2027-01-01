/** 专注模式测试：一键无干扰写作态——快捷键决策 / localStorage 持久 / 退出还原（node 直接跑 TS，零依赖）
 *
 * 背景（批次六 c6）：编辑器已有专注模式雏形（按钮 / Esc 退出 / 面板隐藏 / 浮动退出钮），
 * 但状态是内存 useState——刷新即丢；且 Ctrl+Shift+F 被全文搜索占用，规格要求它进专注。
 *
 * 本测试盖三层：
 * 1. 纯函数层（src/lib/focusMode.ts）：存储解析 / 读写往返 / 快捷键三态决策；
 * 2. 接线层（读源码断言）：Editor.tsx 初始读持久态 + 变更写回 + 快捷键走决策函数；
 * 3. 还原层（读源码断言）：顶栏/章节栏/大纲栏/AI 面板的隐藏都以 focus 条件驱动——
 *    focus=false 时全部还原；浮动退出钮只在专注态出现。
 *
 * 运行：npm run test:focus
 */

import { readFileSync } from "node:fs";
import {
  FOCUS_STORAGE_KEY,
  focusShortcutAction,
  loadFocusMode,
  parseFocusMode,
  saveFocusMode,
  type StorageLike,
} from "../src/lib/focusMode.ts";

let pass = 0;
let fail = 0;

function ok(name: string, cond: boolean, extra = "") {
  if (cond) {
    pass++;
    console.log(`  ✓ ${name}`);
  } else {
    fail++;
    console.log(`  ✗ ${name}${extra ? " → " + extra : ""}`);
  }
}

/** 内存版 Storage 桩（localStorage 的最小形状，node 环境无真 localStorage） */
function memStorage(initial: Record<string, string> = {}): StorageLike {
  const map = new Map(Object.entries(initial));
  return {
    getItem: (k) => map.get(k) ?? null,
    setItem: (k, v) => void map.set(k, v),
    removeItem: (k) => void map.delete(k),
  };
}

console.log("存储解析：localStorage 原始值 → 布尔（容错垃圾值）");
ok('key 名为 beidou_focus_mode', FOCUS_STORAGE_KEY === "beidou_focus_mode", FOCUS_STORAGE_KEY);
ok('"1" → 开', parseFocusMode("1") === true);
ok('"0" → 关', parseFocusMode("0") === false);
ok("null（无记录）→ 关", parseFocusMode(null) === false);
ok('空串 → 关', parseFocusMode("") === false);
ok('垃圾值 "yes" → 关（只认 "1"）', parseFocusMode("yes") === false);
ok('"true" → 关（只认 "1"，与 beidou_typewriter 的 "1"/"0" 口径一致）', parseFocusMode("true") === false);

console.log("\n持久化读写：写后读得回，互不串扰");
{
  const s = memStorage();
  ok("新存储读 → 关（默认不进专注）", loadFocusMode(s) === false);
  saveFocusMode(true, s);
  ok("写开 → 读得开", loadFocusMode(s) === true);
  saveFocusMode(false, s);
  ok("写关 → 读得关", loadFocusMode(s) === false);
  ok("写入值序列化为 \"1\"/\"0\"", s.getItem(FOCUS_STORAGE_KEY) === "0", s.getItem(FOCUS_STORAGE_KEY));
  saveFocusMode(true, s);
  ok("写入值 \"1\"", s.getItem(FOCUS_STORAGE_KEY) === "1", s.getItem(FOCUS_STORAGE_KEY));
}

console.log("\n快捷键三态决策：Ctrl+Shift+F 在不同界面态下的行为（focusShortcutAction）");
// 专注态优先退出；全文搜索开着先关弹窗（弹窗优先原则，与 Esc handler 同序）；否则进入专注
ok("未专注+全文搜索关 → 进专注", focusShortcutAction({ focus: false, fullTextOpen: false }) === "enter-focus");
ok("未专注+全文搜索开 → 先关全文搜索", focusShortcutAction({ focus: false, fullTextOpen: true }) === "close-fulltext");
ok("已专注+全文搜索关 → 退专注（再按同快捷键退出）", focusShortcutAction({ focus: true, fullTextOpen: false }) === "exit-focus");
ok("已专注（全文搜索态不存在于专注内）→ 退专注", focusShortcutAction({ focus: true, fullTextOpen: true }) === "exit-focus");

console.log("\n接线层：Editor.tsx 必须真的接上持久化与快捷键（读源码断言，防止纯函数绿了但页面没接）");
{
  const editor = readFileSync(new URL("../src/pages/Editor.tsx", import.meta.url), "utf8");
  ok("初始 state 从持久层读（useState(() => loadFocusMode())，刷新不忘）", /useState\(\(\) => loadFocusMode\(\)\)/.test(editor));
  ok("focus 变更写回持久层（useEffect + saveFocusMode(focus)）", /useEffect\(\(\) => \{\s*\n?\s*saveFocusMode\(focus\);/.test(editor));
  ok("ctrl+shift+f 走决策函数 focusShortcutAction", /"ctrl\+shift\+f":\s*\(e\) => \{[^}]*focusShortcutAction\(/.test(editor));
  ok("快捷键进入前强制保存（flushSave，与专注按钮行为一致）", /const action = focusShortcutAction[^]*?flushSave/.test(editor) || /"ctrl\+shift\+f":[^]*?flushSave/.test(editor));
  ok("退出分支 setFocus(false)", /action === "exit-focus"[^]*?setFocus\(false\)/.test(editor));
  ok("进入分支 setFocus(true)", /else \{\s*void flushSave\(\);\s*setFocus\(true\);/.test(editor));
  ok("关全文搜索分支 setFtsOpen(false)", /action === "close-fulltext"[^]*?setFtsOpen\(false\)/.test(editor));
  ok("ctrl+alt+f 成为全文搜索新快捷键", /"ctrl\+alt\+f":\s*\(e\) => \{[^}]*setFtsOpen\(true\)/.test(editor));
}

console.log("\n速查单一事实源：SHORTCUTS 清单与实际绑定一致（速查面板直接渲染它）");
{
  const sc = readFileSync(new URL("../src/lib/shortcuts.ts", import.meta.url), "utf8");
  ok("ctrl+shift+f 条目为专注模式", /key: "ctrl\+shift\+f"[^}]*label: "专注模式"/.test(sc));
  ok("ctrl+alt+f 条目为全文搜索（被专注接管后挪的家）", /key: "ctrl\+alt\+f"[^}]*label: "全文搜索"/.test(sc));
  ok("f11 条目文案对齐「专注模式」（旧名「沉浸模式」已统一）", !sc.includes("沉浸模式"));
  ok("escape 条目描述含退出专注", /key: "escape"[^}]*退出专注/.test(sc));
}

console.log("\n退出还原：专注态隐藏的所有面板都以 focus 条件驱动，focus=false 全部还原（读源码断言）");
{
  const editor = readFileSync(new URL("../src/pages/Editor.tsx", import.meta.url), "utf8");
  const shell = readFileSync(new URL("../src/components/AppShell.tsx", import.meta.url), "utf8");
  ok("顶栏：AppShell focus ? hidden（专注藏顶栏）", shell.includes('focus ? "hidden" : ""'));
  ok("章节栏（侧栏）：focus ? hidden : flex", editor.includes('focus ? "hidden" : "flex"'));
  ok("大纲栏：outlineOpen && !focus（专注不渲染）", /outlineOpen && !focus && \(/.test(editor));
  ok("AI 面板：aiOpen && !focus（专注不渲染）", /aiOpen && !focus && \(/.test(editor));
  ok("浮动退出钮只在专注态出现（{focus && …退出专注…}）", /\{focus && \(\s*\n\s*<button[^]*?退出专注/.test(editor));
  ok("专注按钮存在（工具栏入口）", /title="专注模式（[^"]*）"\s*\n\s*onClick/.test(editor));
  ok("按钮进入前强制保存（flushSave）", /title="专注模式（[^"]*）"[^]*?void flushSave\(\);/.test(editor));
}

console.log(`\n${pass} passed, ${fail} failed`);
if (fail > 0) process.exit(1);
