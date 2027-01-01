/** 专注模式：localStorage 持久 + 快捷键三态决策（纯函数，供 Editor.tsx 与测试用）
 *
 * 设计：所有可变逻辑都在这里做成纯函数（storage 注入，node 测试无 DOM 也能跑）；
 * Editor.tsx 只做接线（初始读 / 变更写 / 快捷键走决策）。
 *
 * 存储口径与 beidou_typewriter 一致："1"=开 / "0"=关，只认 "1" 为开（垃圾值一律当关，
 * 宁可少进一次专注，不可卡死在无干扰态）。
 */

export const FOCUS_STORAGE_KEY = "beidou_focus_mode";

/** localStorage 的最小形状（node 测试用内存桩即可） */
export interface StorageLike {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
}

/** localStorage 原始值 → 布尔。只认 "1" 为开；null/空串/垃圾值一律关。 */
export function parseFocusMode(raw: string | null): boolean {
  return raw === "1";
}

/** 从持久层读专注态（默认关）。storage 缺省用浏览器 localStorage。 */
export function loadFocusMode(storage: StorageLike = localStorage): boolean {
  return parseFocusMode(storage.getItem(FOCUS_STORAGE_KEY));
}

/** 把专注态写回持久层。storage 缺省用浏览器 localStorage。 */
export function saveFocusMode(on: boolean, storage: StorageLike = localStorage): void {
  storage.setItem(FOCUS_STORAGE_KEY, on ? "1" : "0");
}

/** Ctrl+Shift+F 在不同界面态下的行为决策（单一事实源，Editor 的快捷键 handler 直接消费）。
 *
 * 优先级：专注态优先退出（规格：退出 Esc 或再按同快捷键）；
 * 全文搜索弹窗开着则先关弹窗（弹窗优先原则，与 Esc handler 的关弹窗顺序一致）；
 * 否则进入专注。
 */
export type FocusShortcutAction = "enter-focus" | "exit-focus" | "close-fulltext";

export function focusShortcutAction(s: { focus: boolean; fullTextOpen: boolean }): FocusShortcutAction {
  if (s.focus) return "exit-focus";
  if (s.fullTextOpen) return "close-fulltext";
  return "enter-focus";
}
