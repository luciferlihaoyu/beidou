import type { ReactNode } from "react";

/** Python html.escape 产出的实体集合（前端按一次还原，展示原文而非实体字面量）。 */
const ESCAPED_ENTITIES: Record<string, string> = {
  "&lt;": "<",
  "&gt;": ">",
  "&quot;": '"',
  "&#x27;": "'",
  "&amp;": "&",
};

const ENTITY_RE = /&(?:lt|gt|quot|#x27|amp);/g;

function decodeEscapedText(text: string): string {
  return text.replace(ENTITY_RE, (m) => ESCAPED_ENTITIES[m] ?? m);
}

/**
 * 把后端 FTS snippet 渲染为 React 节点（安全入口，替代 dangerouslySetInnerHTML）。
 *
 * 契约：后端已把摘要正文做 HTML 转义，只保留 `<mark>` / `</mark>` 两个高亮标记。
 * 这里按标记切段：纯文本段即便还原了实体，也只作为 React 文本节点渲染（DOM 自动
 * 转义）；仅 `<mark>` 段生成真正的 <mark> 元素。任何其它标签都不可能成为 DOM 元素。
 */
export function renderSnippet(snippet: string): ReactNode[] {
  const nodes: ReactNode[] = [];
  let highlighted = false;
  snippet.split(/(<mark>|<\/mark>)/g).forEach((part, i) => {
    if (part === "<mark>") {
      highlighted = true;
      return;
    }
    if (part === "</mark>") {
      highlighted = false;
      return;
    }
    if (!part) return;
    const text = decodeEscapedText(part);
    nodes.push(highlighted ? <mark key={i}>{text}</mark> : text);
  });
  return nodes;
}
