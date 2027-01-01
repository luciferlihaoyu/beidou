import { useCallback, useEffect, useRef } from "react";
import { EditorContent, useEditor, type Editor } from "@tiptap/react";
import StarterKit from "@tiptap/starter-kit";
import { Placeholder } from "@tiptap/extension-placeholder";
import { CharacterCount } from "@tiptap/extension-character-count";
import { Reference } from "@/extensions/Reference";
import AIBubbleMenu from "@/components/editor/AIBubbleMenu";
import { type EditorTheme, buildImageBackground, buildLineBackground, DEFAULT_THEME, textColorForBg } from "@/lib/editorTheme";
import { resolveTyped } from "@/lib/punctRules";
import { buildPlainIndex, findWordRange, type DocLike } from "@/lib/plainIndex";

/** 章内标题大纲条目：pos 为文档绝对位置，供跳转与缩进展示 */
export interface OutlineItem {
  level: 1 | 2 | 3;
  title: string;
  pos: number;
}

export interface EditorHandle {
  insertAtCursor: (text: string) => void;
  /** 行内插入纯文本（不包段落，常用词/人名插入用；保留光标在插入文本之后） */
  insertInline: (text: string) => void;
  appendContent: (html: string) => void;
  getText: () => string;
  /** 跳转到指定标题位置（大纲面板点击用） */
  jumpToHeading: (pos: number) => void;
  /** 按「去标签正文（纯文本）」偏移定位并选中一段（敏感词检测点击命中项用）。
   *  offset/word 来自后端 censor-check；正文已改动导致对不上时按 word 首次出现兜底，
   *  仍找不到返回 false（调用方提示重检，绝不跳到错误位置）。 */
  selectPlainText: (offset: number, word: string) => boolean;
  /** 插入块引用：人物 / 设定 / 伏笔，渲染为带色 chip + 浮卡预览 */
  insertReference: (kind: "char" | "setting" | "foreshadow", target: string) => void;
  /** 取底层 Tiptap Editor 实例（章内搜索替换 / 光标拆分等高级操作用；销毁后返回 null） */
  getEditor: () => Editor | null;
}

/** 遍历文档收集标题（pos 为文档绝对位置） */
function collectOutline(editor: Editor): OutlineItem[] {
  const items: OutlineItem[] = [];
  editor.state.doc.descendants((node, pos) => {
    if (node.type.name === "heading") {
      items.push({
        level: Number(node.attrs.level) as OutlineItem["level"],
        title: node.textContent.trim(),
        pos,
      });
    }
  });
  return items;
}

export default function TiptapEditor({
  content,
  placeholder = "从这里开始，写下第一个字…",
  onUpdate,
  onReady,
  onOutlineChange,
  typewriter = false,
  novelId,
  chapterId,
  theme = DEFAULT_THEME,
  autoPunct = false,
}: {
  content: string;
  placeholder?: string;
  onUpdate: (html: string) => void;
  onReady?: (handle: EditorHandle) => void;
  onOutlineChange?: (items: OutlineItem[]) => void;
  typewriter?: boolean;
  novelId?: number;
  chapterId?: number | null;
  theme?: EditorTheme;
  /** 输入时自动转标点：敲半角 , . ! ? ; : 且前一字符是中文时替换为全角 */
  autoPunct?: boolean;
}) {
  // useEditor 的回调在创建时闭包捕获一次 props，经 ref 转发保证始终拿到最新值
  // （ref 写入放 effect 中同步，遵守渲染期不可触碰 ref 的约束）
  const callbacksRef = useRef({ onUpdate, onOutlineChange });
  const typewriterRef = useRef(typewriter);
  const autoPunctRef = useRef(autoPunct);
  useEffect(() => {
    callbacksRef.current = { onUpdate, onOutlineChange };
    typewriterRef.current = typewriter;
    autoPunctRef.current = autoPunct;
  });

  // 滚动容器（打字机模式需要读取/设置 scrollTop）
  const scrollRef = useRef<HTMLDivElement | null>(null);
  // 大纲上报的去抖定时器
  const outlineTimer = useRef<ReturnType<typeof setTimeout> | null>(null);

  // 大纲去抖上报：编辑器创建后与每次文档更新时各调度一次（300ms 合并）
  const scheduleOutline = useCallback((editor: Editor) => {
    if (outlineTimer.current) clearTimeout(outlineTimer.current);
    outlineTimer.current = setTimeout(() => {
      outlineTimer.current = null;
      callbacksRef.current.onOutlineChange?.(collectOutline(editor));
    }, 300);
  }, []);

  // 打字机回中：光标偏离滚动容器中线超过 ±15% 容器高才调 scrollTop，
  // 供「选区更新」与「开启打字机瞬间」两处复用，避免每击键抖动
  const recenterCursor = useCallback((ed: Editor) => {
    if (!scrollRef.current) return;
    try {
      const box = scrollRef.current.getBoundingClientRect();
      const coords = ed.view.coordsAtPos(ed.state.selection.head);
      const drift = coords.top - box.top - box.height / 2;
      if (Math.abs(drift) > box.height * 0.15) {
        scrollRef.current.scrollTop += drift;
      }
    } catch {
      // 光标坐标不可用（如极端文档状态）时静默跳过
    }
  }, []);

  const editor = useEditor({
    extensions: [
      StarterKit.configure({ heading: { levels: [1, 2, 3] } }),
      Placeholder.configure({ placeholder }),
      CharacterCount,
      Reference,
    ],
    content,
    editorProps: {
      // 内边距由 .prose-beidou 的 CSS 变量提供（--bd-pad-x/y），与背景线相位同源
      attributes: { class: "prose-beidou" },
      // 输入时自动转标点（规则统一在 lib/punctRules.ts，与「一键排版」同一口径）：
      // 半角标点转全角、直引号按奇偶配对成 “ ”、连打三点转省略号、双连字符转破折号。
      // 返回 true 阻止默认输入，改用 tr.insertText 一次性替换（不递归触发本钩子）
      handleTextInput: (view, from, to, text) => {
        if (!autoPunctRef.current || text.length !== 1) return false;
        // 取同段上下文（供引号奇偶、省略号归并判断），不跨段落
        const $from = view.state.doc.resolve(from);
        const blockStart = $from.start();
        const blockEnd = $from.end();
        const before = view.state.doc.textBetween(Math.max(blockStart, from - 16), from);
        const after = view.state.doc.textBetween(to, Math.min(blockEnd, to + 16));
        const hit = resolveTyped(text, before, after);
        if (!hit) return false;
        if (hit.kind === "insert") {
          view.dispatch(view.state.tr.insertText(hit.text, from, to).scrollIntoView());
          return true;
        }
        // replace：回退 back 个字符后再插入（省略号要吞掉已输入的两个句点）
        const backFrom = Math.max(blockStart, from - hit.back);
        view.dispatch(view.state.tr.insertText(hit.text, backFrom, to).scrollIntoView());
        return true;
      },
    },
    onUpdate: ({ editor }) => {
      callbacksRef.current.onUpdate(editor.getHTML());
      scheduleOutline(editor);
    },
    onCreate: ({ editor }) => scheduleOutline(editor),
    onSelectionUpdate: ({ editor }) => {
      // 打字机增强：选区变化时按需回中（内部含 ±15% 阈值，防每击键抖动）
      if (!typewriterRef.current) return;
      recenterCursor(editor);
    },
  });

  // 切换章节由父级通过 key={chapterId} 触发整体重挂载，无需同步 content

  // 卸载时清理未触发的去抖定时器
  useEffect(() => {
    return () => {
      if (outlineTimer.current) clearTimeout(outlineTimer.current);
    };
  }, []);

  // 开启打字机的瞬间立即做一次回中校正（思源行为），不必等到下一次选区变化；
  // 此时 DOM 已带 padding 提交（声明式 style 先于 effect 生效），测量即准确。
  // 编辑器 selection 恒存在（有光标即可校正），未就绪时由后续 selection 更新兜底
  useEffect(() => {
    if (!typewriter || !editor || editor.isDestroyed) return;
    recenterCursor(editor);
  }, [typewriter, editor, recenterCursor]);

  useEffect(() => {
    if (editor && onReady) {
      onReady({
        insertAtCursor: (text: string) => {
          const paragraphs = text
            .split(/\n+/)
            .filter((l) => l.trim())
            .map((l) => `<p>${l.replace(/</g, "&lt;")}</p>`)
            .join("");
          editor.chain().focus().insertContent(paragraphs).run();
        },
        insertInline: (text: string) => {
          if (!editor || editor.isDestroyed || !text) return;
          // 用 text 节点对象插入，避免 insertContent(string) 走 HTML 解析吞掉 <
          editor.chain().focus().insertContent({ type: "text", text }).run();
        },
        appendContent: (html: string) => {
          if (!editor || editor.isDestroyed) return;
          // 追加到文档末尾（moveToEnd + insertContent）
          // 用 insertContentAt 显式插到 docSize 位置
          const end = editor.state.doc.content.size;
          editor
            .chain()
            .focus()
            .insertContentAt(end, html)
            .scrollIntoView()
            .run();
        },
        getText: () => editor.getText(),
        jumpToHeading: (pos: number) => {
          // 重挂载窗口内 handle 可能仍指向已销毁实例，向销毁 view dispatch 会抛错
          if (!editor || editor.isDestroyed) return;
          editor.chain().setTextSelection(pos).scrollIntoView().focus().run();
        },
        selectPlainText: (offset: number, word: string) => {
          if (!editor || editor.isDestroyed || !word) return false;
          // 换算逻辑在 lib/plainIndex.ts（纯函数，有脚本单测）；这里只负责选区与滚动
          const range = findWordRange(
            buildPlainIndex(editor.state.doc as unknown as DocLike),
            offset,
            word
          );
          if (!range) return false;
          editor.chain().setTextSelection(range).scrollIntoView().focus().run();
          return true;
        },
        insertReference: (kind, target) => {
          if (!editor || editor.isDestroyed || !target) return;
          editor
            .chain()
            .focus()
            .insertContent({ type: "reference", attrs: { kind, target } })
            .insertContent(" ")
            .run();
        },
        getEditor: () => (editor && !editor.isDestroyed ? editor : null),
      });
    }
  }, [editor, onReady]);

  // 打字机基础（思源 getPadding 同款）：滚动容器垫半屏底部空白、内容区改用
  // min-h-full 让文档撑出滚动余量，使文末写入时光标行可稳定视口中部。
  // 全部走声明式 class/style，不命令式修改编辑器 DOM。
  // 主题：背景图作为 ::before 伪元素（在文字下方）
  // 文字容器本身 = 背景色 + 横线（lineType）
  const lineBg = buildLineBackground(theme);
  const imgBg = buildImageBackground(theme);
  // 把横线和底色应用到「外层 scrollRef 容器」，背景图作为容器 ::before
  // 但 Tiptap 的 ProseMirror content 是放在 EditorContent 内的；
  // 给外层 div 加 inline style + ::before 注入
  const wrapperStyle: React.CSSProperties = {
    backgroundColor: theme.bgColor,
    backgroundImage: lineBg?.image,
    backgroundSize: lineBg?.size,
    backgroundRepeat: lineBg?.repeat,
    backgroundPosition: lineBg?.position,
    backgroundAttachment: "local",
    position: "relative",
    // A3：按背景亮度自动选正文颜色，避免「暗色模式 + 亮主题背景 = 浅字白底」
    color: textColorForBg(theme.bgColor),
    ...(typewriter ? { paddingBottom: "50vh" } : {}),
  };

  // ::before 样式（背景图）：用唯一类名 + 注入 <style>
  const beforeStyleId = "beidou-editor-bg-before";

  return (
    <div ref={scrollRef} className="h-full overflow-y-auto" style={wrapperStyle}>
      {imgBg && (
        <style>{`
          #${beforeStyleId}::before {
            content: "";
            position: absolute;
            inset: 0;
            background-image: ${imgBg};
            opacity: ${theme.bgImageOpacity};
            filter: blur(${theme.bgImageBlur}px);
            pointer-events: none;
            z-index: 0;
          }
        `}</style>
      )}
      <div
        id={imgBg ? beforeStyleId : undefined}
        className={typewriter ? "min-h-full" : "h-full"}
        style={imgBg ? { position: "relative" } : undefined}
      >
        <EditorContent editor={editor} className="h-full" />
      </div>
      {novelId && editor && <AIBubbleMenu editor={editor} novelId={novelId} chapterId={chapterId ?? null} />}
    </div>
  );
}

export { CharacterCount };
