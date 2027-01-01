/** 批次六 c7：敏感词检测「点击定位」的纯文本偏移换算单测。
 *
 * 被测：src/lib/plainIndex.ts（buildPlainIndex / findWordRange）——
 * 后端 censor-check 的 pos 是**去标签正文**（strip_html）偏移，这里验证换算成
 * Tiptap 文档位置是否逐字对齐。跑法：`node scripts/test-censor-locate.ts`
 *
 * 假文档（FakeDoc）按 ProseMirror 的位置口径手搭：块级节点 pos 占 1 位（开标签），
 * 文本节点的字符位置从 node pos 起逐字 +1，块末再占 1 位（闭标签）。
 */

import {
  buildPlainIndex,
  findWordRange,
  type DocLike,
  type PlainNodeLike,
} from "../src/lib/plainIndex.ts";

let pass = 0;
let fail = 0;
function eq(actual: unknown, expected: unknown, label: string) {
  const a = JSON.stringify(actual);
  const b = JSON.stringify(expected);
  if (a === b) pass++;
  else {
    fail++;
    console.log(`✗ ${label}\n   得到 ${a}\n   期望 ${b}`);
  }
}

/** 假文档：顶层若干 paragraph，每个段落一个 text 节点 */
function makeDoc(paragraphs: string[]): DocLike {
  return {
    descendants(f: (node: PlainNodeLike, pos: number) => boolean | void) {
      let pos = 0;
      for (const p of paragraphs) {
        const para: PlainNodeLike = { isText: false, isBlock: true, text: null };
        f(para, pos);
        const textNode: PlainNodeLike = { isText: true, isBlock: false, text: p };
        f(textNode, pos + 1);
        pos += 1 + p.length + 1;
      }
    },
  };
}

// ---- 1. 纯文本口径：块间以 "\n" 分隔（与后端 strip_html 的 </p> → \n 对齐）----
{
  const idx = buildPlainIndex(makeDoc(["他学会了制毒配方。", "求收藏"]));
  eq(idx.text, "他学会了制毒配方。\n求收藏", "块间插 \\n，与 strip_html 同口径");
  eq(idx.text.length, idx.positions.length, "text 与 positions 等长");
}

// ---- 2. 位置映射：文本字符逐字对应，分隔符记 -1 ----
{
  const idx = buildPlainIndex(makeDoc(["他学会了制毒配方。", "求收藏"]));
  // 第一段：para@0，文本节点@1 → 9 个字符占 1..9
  eq(idx.positions[0], 1, "首字在文档位置 1（段落开标签之后）");
  eq(idx.positions[8], 9, "首段末字在文档位置 9");
  eq(idx.positions[9], -1, "块间 \\n 没有文档位置");
  // 第二段：第一段占 1+9+1=11 → para@11，文本节点@12
  eq(idx.positions[10], 12, "第二段首字在文档位置 12");
  eq(idx.text.slice(10, 13), "求收藏", "第二段文本");
}

// ---- 3. 命中词选区：pos/length（后端口径）→ from/to ----
{
  const idx = buildPlainIndex(makeDoc(["他学会了制毒配方。", "求收藏"]));
  const word = "制毒配方";
  const offset = idx.text.indexOf(word); // = 4
  eq(offset, 4, "「制毒配方」在纯文本里的偏移");
  const range = findWordRange(idx, offset, word);
  eq(range, { from: 5, to: 9 }, "选区 from/to 与文档位置逐字对齐");
  eq(idx.text.slice(offset, offset + word.length), word, "偏移+长度正好框住命中词");
}

// ---- 4. 跨段找不到：不返回半截选区 ----
{
  const idx = buildPlainIndex(makeDoc(["求收藏", "求推荐票"]));
  eq(findWordRange(idx, 0, "收藏求"), null, "词跨段（含 \\n）不成立");
}

// ---- 5. 正文被改过：偏移对不上 → 退到首次出现，仍找不到才 null ----
{
  const idx = buildPlainIndex(makeDoc(["他抽着大麻。", "又抽大麻。"]));
  eq(findWordRange(idx, 999, "大麻"), { from: 4, to: 6 }, "偏移失效时退到首次出现");
  eq(findWordRange(idx, 0, "海洛因"), null, "词已不在正文 → null（调用方提示重检）");
  eq(findWordRange(idx, 0, ""), null, "空词不定位");
}

// ---- 6. 空文档 ----
{
  const idx = buildPlainIndex(makeDoc([]));
  eq(idx.text, "", "空文档纯文本为空");
  eq(findWordRange(idx, 0, "大麻"), null, "空文档找不到词");
}

// ---- 7. 记录已知分歧：空块（后端多一个 \n）→ 偏移对不上时靠首次出现回退 ----
// 这不是 bug 断言，而是把「前后端口径不完全一致」钉成证据。
// 注意：空段落**没有文本节点**时（真实 Tiptap 的形状），前端只在"已有文本且真的来了文本"
// 才出一个 \n → 得到 "大麻\n大麻"；后端 strip_html("<p>大麻</p><p></p><p>大麻</p>") 是
// "大麻\n\n大麻"，第二处 pos=4。
{
  const doc: DocLike = {
    descendants(f) {
      let pos = 0;
      for (const p of ["大麻", "", "大麻"]) {
        f({ isText: false, isBlock: true, text: null }, pos);
        if (p.length > 0) f({ isText: true, isBlock: false, text: p }, pos + 1);
        pos += 1 + p.length + 1;
      }
    },
  };
  const idx = buildPlainIndex(doc);
  eq(idx.text, "大麻\n大麻", "前端：空块（无文本节点）不出多余 \n；后端 strip_html 是 大麻\\n\\n大麻");
  eq(findWordRange(idx, 4, "大麻"), { from: 1, to: 3 }, "偏移不符 → 回退到首次出现，不跳错位置");
}

console.log(`\n${pass} passed, ${fail} failed`);
process.exit(fail === 0 ? 0 : 1);
