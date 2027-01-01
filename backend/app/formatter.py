"""批次六 c3：一键排版——纯函数规则集（与前端 punctRules.ts 同口径的 Python 移植）。

单一事实来源的分工：
- ``frontend/src/lib/punctRules.ts`` 是前端输入时即时转换 + 旧客户端排版的口径；
- 本模块是服务端批量排版（POST /chapters/{id}/format）的口径，规则语义与其对齐，
  差异点（更保守处与修正处）在下方逐条注明，tests/test_c3_formatter.py 的反例即边界清单。

五条规则（changes 契约，恒按此顺序返回）：
1. punctuation     半角标点转全角字符数（, . : ; ? ! ( ) 及配对成功的直引号，按字符计）
2. punct_normalize 省略号/破折号归一 + 重复标点收敛的「处数」（每处一次替换计 1；
   ``——`` → ``——`` 这类替换前后相同的模式匹配不计，避免虚报）
3. blank_lines     段间空行规范处数：纯文本=被修正的段间隔（多压一/无补一，每处计 1）；
   HTML=被删除的多余空段 + 被压缩的多余字面空行，每处计 1
4. paragraph_trim  首尾空白被清理的段落数（一段至多计 1；段内「标点前多余空格」
   的清理也归入本条，与前端「顺手收掉标点前空格」同口径）
5. text_trim       全篇首尾 trim，发生计 1

硬要求：幂等。format(format(x)) == format(x)，且第二遍 changes 全 0（不动点）。

保守边界（反例已入测试）：
- half→full 仅在「前一个非空字符是 CJK/全角标点」时发生 → 3.14 / 10:30 / 1,000 /
  Hello, world / e.g. 天然不动；行首标点不转（避免段落以「。」开头，前端同款）；
- URL 区间（https?:// 或 www. 起，止于空白或中文标点）整段保护；
- 代码块整段保护：纯文本 ``` 围栏内逐字保留；HTML <pre>/<code> 块整块跳过；
- 直双引号按对转换：仅「内含 CJK」或「配对前一个字符是 CJK/全角标点」的对才转
  （纯英文句子的直引号、不成对的引号不动）；
- 直单引号按对转换且要求中文语境 → don't / rock 'n' roll 的撇号绝不被误伤；
- ！？叠用 ≤3 个保留（网文强调手法），≥4 收敛为该轮**前两个字符**——此处修正了
  前端 punctRules「任意 4+ 混叠一律替换为 ！?」的边角（收敛结果保留原字符顺序）；
- HTML 未变化的块逐字节保留（行内加粗/斜体/图片不动）；发生变化的块按前端客户端
  排版既有口径重建为纯文本（行内格式随排版展开，可经「一键排版前」快照整体撤销）；
- 仅含图片的段不算空段（绝不删图，比前端文本块口径更保守）。
"""

import re

# ---------- 常量（与前端 punctRules.ts 对齐） ----------

#: 半角 → 全角映射（一一对应且中文写作常用；不含 <>[]{} 这类歧义符号）
HALF_TO_FULL: dict[str, str] = {
    ",": "，",
    ".": "。",
    "?": "？",
    "!": "！",
    ";": "；",
    ":": "：",
    "(": "（",
    ")": "）",
}

_CJK_RE = re.compile(r"[\u4e00-\u9fff\u3040-\u309f\u30a0-\u30ff\uac00-\ud7af]")
#: 全角标点（已处于中文语境的显式信号，前端同款集合）
_FULL_PUNCT_RE = re.compile(r"[，。！？；：、（）【】《》“”‘’…—～·]")
#: URL：止于空白或中文标点/引号/括号，避免把后文中文一并吞进保护区间
_URL_RE = re.compile(r"(?:https?://|www\.)[^\s，。！？；：、“”‘’（）<>]+", re.IGNORECASE)
_TAG_RE = re.compile(r"<[^>]+>")
_BR_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)
_BLOCK_SPLIT_RE = re.compile(r"(</(?:p|h1|h2|h3|h4|h5|h6|li|blockquote|div)>)", re.IGNORECASE)
_LEAD_WS_RE = re.compile(r"[ \t\r\n\u3000]+")
_CODE_TAG_RE = re.compile(r"<(pre|code)\b", re.IGNORECASE)
#: 完整的 pre/code 区间（块内分段保护用）
_CODE_SPAN_RE = re.compile(r"<(pre|code)\b[^>]*>.*?</\1\s*>", re.IGNORECASE | re.DOTALL)
_IMG_RE = re.compile(r"<img\b", re.IGNORECASE)
#: 纯文本围栏代码块
_FENCE_RE = re.compile(r"^\s*```")

_STRIP_CHARS = " \t\r\n\u3000"

#: changes 契约模板：五条规则、固定顺序、count 恒从 0 起
RULE_NAMES: list[dict] = [
    {"rule": "punctuation", "count": 0},
    {"rule": "punct_normalize", "count": 0},
    {"rule": "blank_lines", "count": 0},
    {"rule": "paragraph_trim", "count": 0},
    {"rule": "text_trim", "count": 0},
]
_RULE_IDS = [r["rule"] for r in RULE_NAMES]


def _in_cn_ctx(prev: str) -> bool:
    """是否中文语境：前一个非空字符是 CJK 或已是全角标点（前端同款判断）。"""
    return bool(prev) and bool(_CJK_RE.search(prev) or _FULL_PUNCT_RE.search(prev))


def _prev_nonspace(s: str, idx: int) -> str:
    """s[idx] 之前最近的一个非空白字符（无则空串）。"""
    j = idx - 1
    while j >= 0 and s[j] in _STRIP_CHARS:
        j -= 1
    return s[j] if j >= 0 else ""


def _sub_count(s: str, pattern: re.Pattern, repl: str | object) -> tuple[str, int]:
    """带处数计数的替换；替换结果与命中文本相同时不计处数（——→—— 不虚报）。"""
    n = 0

    def _r(m: re.Match) -> str:
        nonlocal n
        out = repl(m) if callable(repl) else repl
        if out != m.group(0):
            n += 1
            return out
        return m.group(0)

    return pattern.sub(_r, s), n


def _pair_quotes(s: str, ch: str, open_f: str, close_f: str, counts: dict) -> str:
    """直引号按奇偶配对；仅「内含 CJK」或「配对前字符是 CJK/全角标点」的对转换。

    单引号的中文语境要求天然挡住英文撇号（don't 奇数个不成对；rock 'n' roll
    成对但无中文语境，均原样保留）。
    """
    idxs = [i for i, c in enumerate(s) if c == ch]
    if len(idxs) < 2:
        return s
    chars = list(s)
    converted = 0
    for k in range(0, len(idxs) - 1, 2):
        o, c = idxs[k], idxs[k + 1]
        enclosure = s[o + 1 : c]
        if _CJK_RE.search(enclosure) or _in_cn_ctx(_prev_nonspace(s, o)):
            chars[o] = open_f
            chars[c] = close_f
            converted += 2
    if converted:
        counts["punctuation"] += converted
        return "".join(chars)
    return s


def _normalize_paragraph(s: str) -> tuple[str, dict]:
    """单段文本规范化（前端 normalizeParagraph 的同口径移植 + 处数统计）。

    返回 (规范化文本, 统计)：统计含 punctuation / punct_normalize 计数与
    leading / trailing / space_before 三个空白清理信号（调用方折算 paragraph_trim）。
    """
    flags = {"punctuation": 0, "punct_normalize": 0, "leading": False, "trailing": False, "space_before": 0}
    # 行首空格清理（前端同款：全角/半角空格 + Tab）
    stripped = s.lstrip(" \t\u3000\r")
    if stripped != s:
        flags["leading"] = True
    s = stripped

    # 引号配对（双/单各按对转换，见 _pair_quotes 的保守条件）
    s = _pair_quotes(s, '"', "“", "”", flags)
    s = _pair_quotes(s, "'", "‘", "’", flags)

    # 半角 → 全角：仅中文语境（前一个非空字符为 CJK/全角标点）；
    # URL 区间整段保护；转换时顺手收掉标点前空格（前端同款行为）
    url_spans = [m.span() for m in _URL_RE.finditer(s)]

    def _in_url(i: int) -> bool:
        return any(a <= i < b for a, b in url_spans)

    out: list[str] = []
    prev = ""  # 前一个非空白已产出字符
    for i, ch in enumerate(s):
        if ch in " \t\u3000":
            out.append(ch)
            continue
        full = HALF_TO_FULL.get(ch)
        if full and not _in_url(i) and _in_cn_ctx(prev):
            while out and out[-1] in " \t\u3000":
                out.pop()
                flags["space_before"] += 1
            out.append(full)
            flags["punctuation"] += 1
            prev = full
            continue
        out.append(ch)
        prev = ch
    s = "".join(out)

    # 省略号/破折号归一（前端同款模式；替换前后相同的不计处数）
    sites = 0
    for pat, repl in (
        (re.compile(r"\.{3,}"), "……"),
        (re.compile(r"。{3,}"), "……"),
        (re.compile(r"…{2,}"), "……"),
        (re.compile(r"-{2,}"), "——"),
        (re.compile(r"—{2,}"), "——"),
        (re.compile(r"(?<!—)[—–](?!—)"), "——"),
    ):
        s, n = _sub_count(s, pat, repl)
        sites += n
    flags["punct_normalize"] += sites

    # 重复标点收敛：，。；：、 叠用合并为 1；！？ ≤3 保留强调，≥4 收敛为本轮
    # 前两个字符（保留原字符顺序——修正前端「任意 4+ 混叠一律 ！?」的边角）
    sites = 0
    for pat, repl in (
        (re.compile(r"([，。；：、])\1+"), lambda m: m.group(1)),
        (re.compile(r"[！？]{4,}"), lambda m: m.group(0)[:2]),
        (re.compile(r"！{3,}"), "！！"),
        (re.compile(r"？{3,}"), "？？"),
    ):
        s, n = _sub_count(s, pat, repl)
        sites += n
    flags["punct_normalize"] += sites

    # 标点前的多余空格清理（前端同款集合）
    def _strip_before(m: re.Match) -> str:
        flags["space_before"] += 1
        return m.group(1)

    s = re.compile(r"[ \t\u3000]+([，。！？；：、）”’…—》】])").sub(_strip_before, s)

    # 全角标点后的多余空格清理（后端批量排版口径，比前端输入时路径更彻底：
    # 全角标点自带字距，后接空格属排版噪声；幂等安全——清完后不再命中）
    def _strip_after(m: re.Match) -> str:
        flags["space_before"] += 1
        return m.group(1)

    s = re.compile(r"([，。！？；：、）”’…—》】])[ \t\u3000]+").sub(_strip_after, s)

    # 行尾空格清理
    stripped = s.rstrip(" \t\u3000\r")
    if stripped != s:
        flags["trailing"] = True
    return stripped, flags


def _looks_like_html(text: str) -> bool:
    """含块级标签样式的输入按 HTML 处理（诚实边界：正文实际存储形态即 HTML）。"""
    return bool(re.search(r"</?(?:p|div|h[1-6]|li|blockquote|ol|ul|pre|br|img)\b", text, re.IGNORECASE))


def _block_plain(chunk: str) -> str:
    """块级 HTML → 可见纯文本（<br> 透明、去标签、实体还原；textContent 同口径）。"""
    t = _BR_RE.sub("", chunk)
    t = _TAG_RE.sub("", t)
    return (
        t.replace("&nbsp;", " ")
        .replace("&amp;", "&")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&quot;", '"')
        .replace("&#39;", "'")
    )


def _escape_plain(plain: str) -> str:
    """重建块内容时对纯文本做最小 HTML 转义（& < >；引号在文本节点合法）。"""
    return plain.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _rebuild_chunk(chunk: str, plain: str) -> str:
    """把发生变化的块重建为「保留块级外壳 + 纯文本内容」。

    前端客户端排版的既有口径即如此（tr.replaceWith(text) 会展开所选文本块内的
    行内格式），未变化的块不经此路径、逐字节保留。
    """
    esc = _escape_plain(plain)
    head_end = chunk.find(">")
    if head_end == -1:
        # 无任何标签：纯文本，直接转义输出
        return esc
    tail_start = chunk.rfind("<")
    if tail_start > head_end:
        # 标准「开标签 + 内容 + 闭标签」：保留外壳，替换内容
        return chunk[: head_end + 1] + esc + chunk[tail_start:]
    # 只有开标签、无闭标签（pre/code 分段保护的切段产物）：保留开标签 + 转义文本
    return chunk[: head_end + 1] + esc


def _transform_plain_segment(seg: str, counts: dict, pairs: list) -> str:
    """对不含 pre/code 的段节做纯文本规范化，变化时按块外壳重建。"""
    plain = _block_plain(seg)
    if plain.strip(_STRIP_CHARS) == "":
        return seg  # 纯空白的段节保持原样（空段语义归结构规则管）
    new_plain, flags = _normalize_paragraph(plain)
    if flags["punctuation"]:
        counts["punctuation"] += flags["punctuation"]
    if flags["punct_normalize"]:
        counts["punct_normalize"] += flags["punct_normalize"]
    if flags["leading"] or flags["trailing"] or flags["space_before"]:
        counts["paragraph_trim"] += 1
    if new_plain != plain:
        new_seg = _rebuild_chunk(seg, new_plain)
        pairs.append((seg, new_seg))
        return new_seg
    return seg


def _transform_chunk_html(chunk: str, counts: dict, pairs: list) -> str:
    """块内变换：<pre>/<code> 区间逐字保护，其余分段按纯文本规范化后重建。

    代码块与后续块常处同一切段产物（如 ``<pre>…</pre><p>文.</p>``），
    必须按区间分段而不是整块跳过，否则代码块后的正文会漏排版。
    """
    if not _CODE_TAG_RE.search(chunk):
        return _transform_plain_segment(chunk, counts, pairs)
    parts: list[str] = []
    last = 0
    for m in _CODE_SPAN_RE.finditer(chunk):
        if m.start() > last:
            parts.append(_transform_plain_segment(chunk[last : m.start()], counts, pairs))
        parts.append(m.group(0))  # 代码区间逐字保留
        last = m.end()
    if last < len(chunk):
        parts.append(_transform_plain_segment(chunk[last:], counts, pairs))
    return "".join(parts)


def _format_plain(text: str, counts: dict, pairs: list) -> str:
    """纯文本模式：逐行=逐段；``` 围栏内逐字保留；段间隔恰好一个空行。"""
    lines = text.split("\n")
    in_fence = False
    paras: list[str] = []
    seen_para = False
    blanks_run = 0
    for line in lines:
        if _FENCE_RE.match(line):
            # 围栏开合行本身逐字保留（内部行同样逐字保留），但仍参与段间隔规范
            if blanks_run and seen_para:
                counts["blank_lines"] += 1 if blanks_run != 1 else 0
            blanks_run = 0
            seen_para = True
            paras.append(line)
            in_fence = not in_fence
            continue
        if in_fence:
            # 代码块内部：逐字保留，不 trim、不转标点
            if blanks_run and seen_para:
                counts["blank_lines"] += 1 if blanks_run != 1 else 0
            blanks_run = 0
            seen_para = True
            paras.append(line)
            continue
        if line.strip(_STRIP_CHARS) == "":
            blanks_run += 1
            continue
        if seen_para and blanks_run != 1:
            counts["blank_lines"] += 1  # 空行数 ≠1 的段间隔都要修正（多压一/无补一）
        blanks_run = 0
        seen_para = True
        cleaned, flags = _normalize_paragraph(line)
        if flags["punctuation"]:
            counts["punctuation"] += flags["punctuation"]
        if flags["punct_normalize"]:
            counts["punct_normalize"] += flags["punct_normalize"]
        if flags["leading"] or flags["trailing"] or flags["space_before"]:
            counts["paragraph_trim"] += 1
        if cleaned != line:
            pairs.append((line, cleaned))
        paras.append(cleaned)
    # 全篇首尾 trim：原文本首尾有任何空白被去掉即计 1（含首尾空行）
    formatted = "\n\n".join(paras)
    if text != text.strip(_STRIP_CHARS):
        counts["text_trim"] += 1
    return formatted


def _norm_sep(sep: str, counts: dict) -> str:
    """块间字面空白规范：≥2 个换行压成恰好一个空行（\\n\\n），其余保持原样。

    HTML 渲染本身有段距，不做「凑空行」——只压多、不动少（诚实边界）。
    """
    if sep.count("\n") >= 2:
        if sep != "\n\n":
            counts["blank_lines"] += 1
        return "\n\n"
    return sep


def _format_html(text: str, counts: dict, pairs: list) -> str:
    """HTML 模式：块级标签切段（含空段），连续空段只留一个，块内文本规范化。"""
    core = text.strip(_STRIP_CHARS)
    if core != text:
        counts["text_trim"] += 1

    parts = _BLOCK_SPLIT_RE.split(core)
    chunks: list[tuple[str, str]] = []  # (块前字面分隔, 块 HTML)
    sep = ""
    buf = ""
    for part in parts:
        if _BLOCK_SPLIT_RE.fullmatch(part):
            chunks.append((sep, buf + part))
            sep = ""
            buf = ""
        else:
            if buf == "":
                m = _LEAD_WS_RE.match(part)
                if m:
                    sep += m.group(0)
                    part = part[m.end() :]
            buf += part
    if buf:
        chunks.append((sep, buf))

    out_parts: list[tuple[str, str]] = []  # (待定分隔, 块 HTML)
    prev_empty = False
    pending_sep: str | None = None
    for sep, chunk in chunks:
        plain = _block_plain(chunk)
        has_img = bool(_IMG_RE.search(chunk))
        is_code = bool(_CODE_TAG_RE.search(chunk))
        is_empty = plain.strip(_STRIP_CHARS) == "" and not has_img and not is_code
        if is_empty:
            if prev_empty:
                counts["blank_lines"] += 1  # 连续空段：只留一个，其余删除
                pending_sep = (pending_sep if pending_sep is not None else "") + sep
                continue
            prev_empty = True
            out_parts.append((pending_sep if pending_sep is not None else sep, chunk))
            pending_sep = None
            continue
        prev_empty = False
        use_sep = pending_sep if pending_sep is not None else sep
        pending_sep = None
        new_chunk = _transform_chunk_html(chunk, counts, pairs)
        if new_chunk != chunk:
            out_parts.append((use_sep, new_chunk))
        else:
            out_parts.append((use_sep, chunk))  # 未变化：逐字节保留（行内格式不动）

    result: list[str] = []
    for i, (use_sep, chunk) in enumerate(out_parts):
        if i == 0:
            result.append(chunk)  # 首块前不留分隔（前导空白已计入 text_trim）
        else:
            result.append(_norm_sep(use_sep, counts) + chunk)
    return "".join(result)


def _format_impl(text: str) -> tuple[str, list[dict], list]:
    counts = dict.fromkeys(_RULE_IDS, 0)
    pairs: list = []
    if _looks_like_html(text):
        formatted = _format_html(text, counts, pairs)
    else:
        formatted = _format_plain(text, counts, pairs)
    changes = [{"rule": rid, "count": counts[rid]} for rid in _RULE_IDS]
    return formatted, changes, pairs


def format_text(text: str) -> dict:
    """一键排版纯函数：text → {formatted, changes}。

    对纯文本与 Tiptap HTML 均可安全处理（含标签样式即按 HTML 分块，标签本身
    是保护区）。幂等：format(format(x)) == format(x) 且第二遍 changes 全 0。
    """
    formatted, changes, _ = _format_impl(text)
    return {"formatted": formatted, "changes": changes}


def format_text_detail(text: str) -> dict:
    """同 format_text，额外返回 pairs：[(变化块原文, 变化块新文), …]（示例对照用）。"""
    formatted, changes, pairs = _format_impl(text)
    return {"formatted": formatted, "changes": changes, "pairs": pairs}
