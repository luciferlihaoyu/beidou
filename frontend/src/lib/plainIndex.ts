/** 「去标签正文（纯文本）」偏移 ↔ 编辑器文档位置的换算（批次六 c7 敏感词检测定位用）。
 *
 * 为什么单独抽成纯模块：后端 `POST .../censor-check` 给的 pos 是**去标签正文**（后端
 * `utils.strip_html`）的字符偏移，不是 HTML 偏移；要把它变成 Tiptap 的文档位置必须
 * 按同一口径重建纯文本。这段换算错了会「跳到错误位置」，所以抽出来用脚本单测
 * （`scripts/test-censor-locate.ts`，跑法 `node scripts/test-censor-locate.ts`）。
 *
 * 口径（**与后端 utils.strip_html 不完全一致**，这是已知事实，不是 bug）：
 * - 块级节点之间插一个 "\n"（等价于 `doc.textBetween(0, size, "\n")`）；
 * - 行内文本逐字对应；分隔符没有文档位置（positions 里记 -1）；
 * - 只读遍历，不改文档。
 *
 * 与后端的 4 处已知分歧（后端 strip_html 是全仓共用函数，本批不动它）：
 * 1. `<br>` / hard_break：后端转成 "\n"（`_BR_RE`），本函数**整个丢弃**（既非 text 也非 block）；
 * 2. 空块 / 嵌套块：后端每个块级闭合标签都出一个 "\n"，本函数只在"已有文本且真的来了文本"时出一个；
 *    于是 `<p>a</p><p></p><p>b</p>` 后端是 `a\n\nb`、本函数是 `a\nb`；
 * 3. 行尾空白：后端逐行 rstrip，本函数原样保留；
 * 4. 首尾换行：后端 strip("\n")，本函数不处理。
 *
 * 兜底：偏移对不上时 findWordRange 退到"按词首次出现"，再找不到返回 null（调用方提示"请重新检测"）。
 * 因为 censor.check 对每个词只报**首次出现**，回退取到的通常正是同一处；偏移不符是预期路径，不是异常。
 * 记录分歧的用例见 `scripts/test-censor-locate.ts`。
 */

/** 文档节点里我们真正用到的两个属性（ProseMirror Node 的子集） */
export interface PlainNodeLike {
  isText: boolean;
  isBlock: boolean;
  text?: string | null;
}

/** 只需要 descendants 的文档接口（`editor.state.doc` 满足它） */
export interface DocLike {
  descendants(f: (node: PlainNodeLike, pos: number) => boolean | void): void;
}

export interface PlainIndex {
  /** 去标签正文（与后端 strip_html 同口径） */
  text: string;
  /** positions[i] = text[i] 在文档里的位置；-1 = 分隔符/无位置 */
  positions: number[];
}

/** 遍历文档重建纯文本与位置映射。 */
export function buildPlainIndex(doc: DocLike): PlainIndex {
  const chars: string[] = [];
  const positions: number[] = [];
  let pendingSep = false;
  let seenText = false;
  doc.descendants((node, pos) => {
    if (node.isText) {
      if (pendingSep && seenText) {
        chars.push("\n");
        positions.push(-1);
      }
      pendingSep = false;
      const text = node.text ?? "";
      for (let i = 0; i < text.length; i++) {
        chars.push(text[i]);
        positions.push(pos + i);
      }
      if (text.length) seenText = true;
      return false;
    }
    if (node.isBlock) pendingSep = true;
    return true;
  });
  return { text: chars.join(""), positions };
}

export interface DocRange {
  from: number;
  to: number;
}

/**
 * 在纯文本里找 `word` 并换算成文档选区。
 * 先按后端给的 `offset` 对（正文没被改过时最准），对不上再退到「首次出现」；
 * 仍然找不到返回 null（调用方提示重检，绝不跳到错误位置）。
 */
export function findWordRange(index: PlainIndex, offset: number, word: string): DocRange | null {
  if (!word) return null;
  const { text, positions } = index;
  let at = offset >= 0 && text.slice(offset, offset + word.length) === word ? offset : -1;
  if (at < 0) at = text.indexOf(word);
  if (at < 0) return null;
  const from = positions[at];
  const last = positions[at + word.length - 1];
  if (from === undefined || last === undefined || from < 0 || last < 0) return null;
  return { from, to: last + 1 };
}
