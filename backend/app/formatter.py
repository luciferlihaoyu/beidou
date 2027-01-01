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
另一条契约：total==0 ⇔ 正文逐字节不变（前端按 total 决定「应用」按钮是否可用，
不允许「changes 全 0 但正文会变」）。

**HTML 处理口径（c3 返工，2026-01-01）**：**文本节点级替换**——把 HTML 切成
「标签 / 文本节点 / 保护区」三类 token，只对**文本节点**做规范化，标签逐字节原样输出。
绝不切块重建外壳、绝不展开行内格式：
- 嵌套块天然安全（<ul><li><p>…</p></li></ul>、<blockquote><p>…</p></blockquote> 的
  标签一个不动，只改里面的文本节点）；
- 块外散落的文本节点（``前言<p>…</p>``）原地规范化，不会被复制进块内；
- 行内 <code>、块级 <pre>（含其内部的裸 ``<``，如 ``if (a<b)``）、<script>/<style>
  整段跳过（tokenizer 认保护区后连内部字符都不解析）；
- <br> 保留（不删不并），只规范化它两侧的文本节点；
- 段落首尾空白按「段落单元」（块边界之间的一段文本+行内标签）裁：单元首个文本节点
  裁左侧、末个文本节点裁右侧，单元中间的空白文本节点逐字保留（避免吃掉词间空格）；
- 半角→全角的「中文语境」判断跨行内标签延续（取同一单元内前一个文本节点的末字符），
  不会因为 ``<em>`` 断开而漏转；
- 空段折叠（连续空段只留一个）与块间字面空行压缩（≥2 换行压成恰好一个空行）仍保留，
  它们是结构规则、与标签重建无关，且只动「内容为纯空白」的块与块间空白。
行内格式（strong/em）**不展开**——旧实现「变化块重建为纯文本」会把行内格式吃掉，
已废弃（见 tests/test_c3_formatter.py 的 test_inline_formatting_inside_changed_block_is_preserved）。

保守边界（反例已入测试）：
- half→full 仅在「前一个非空字符是 CJK/全角标点」时发生 → 3.14 / 10:30 / 1,000 /
  Hello, world / e.g. 天然不动；行首标点不转（避免段落以「。」开头，前端同款）；
- URL 区间（https?:// 或 www. 起，止于空白或中文标点）整段保护（含 URL 内紧跟中文的
  半角标点，如 ``https://a.com/中文,尾``）；
- 代码块整段保护：纯文本 ``` 围栏**整块原样**（含内部换行，不进段落的 "\\n\\n" 拼接）；
  HTML <pre>/<code>/<script>/<style> 整段跳过；
- 直双引号按对转换：仅「内含 CJK」或「配对前一个字符是 CJK/全角标点」的对才转
  （纯英文句子的直引号、不成对的引号不动）；配对判断在单个文本节点内做，
  跨标签断开的引号对不转（保守）；
- 直单引号按对转换且要求中文语境 → don't / rock 'n' roll 的撇号绝不被误伤；
- ！？叠用 ≤3 个保留（网文强调手法），≥4 收敛为该轮**前两个字符**——此处修正了
  前端 punctRules「任意 4+ 混叠一律替换为 ！?」的边角（收敛结果保留原字符顺序）；
- 仅含图片/仅有标签的段不算空段（绝不删图、绝不删只有标签的段）。
"""

import re
from bisect import bisect_right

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
#: 纯文本围栏代码块的开合行
_FENCE_RE = re.compile(r"^\s*```")
#: 标签头（<name / </name）：名字后允许冒号与数字（如 h1、svg:path）
_TAG_HEAD_RE = re.compile(r"<(/?)([A-Za-z][A-Za-z0-9:-]*)")
#: 内容逐字保留的标签：认到开标签后整段（含闭合标签）当原子 token，内部字符一概不解析
_PROTECTED_TAGS = ("pre", "code", "script", "style")
_CLOSE_TAG_RES = {
    name: re.compile(r"</\s*" + name + r"\s*>", re.IGNORECASE) for name in _PROTECTED_TAGS
}
#: 空元素（无闭合标签）
_VOID_TAGS = frozenset(
    {"br", "img", "hr", "input", "meta", "link", "col", "area", "base", "wbr", "source", "track", "embed", "param"}
)
#: 块级标签：用于划分「段落单元」、判断块间字面空白、折叠连续空段
_BLOCK_TAGS = frozenset(
    {
        "p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "li", "ul", "ol", "blockquote",
        "pre", "table", "thead", "tbody", "tfoot", "tr", "td", "th", "hr", "figure",
        "figcaption", "section", "article", "aside", "header", "footer", "main", "nav",
        "dl", "dt", "dd",
    }
)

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


def _last_nonspace(s: str) -> str:
    """s 的最后一个非空白字符（无则空串）。跨行内标签延续中文语境用。"""
    j = len(s) - 1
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
    成对但无中文语境，均原样保留）。配对在单个文本节点内做：跨标签断开的引号对
    不转（保守，避免把一个段落的引号挪进另一个标签）。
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


def _normalize_paragraph(
    s: str,
    prev_ctx: str = "",
    trim_leading: bool = True,
    trim_trailing: bool = True,
) -> tuple[str, dict]:
    """单段文本规范化（前端 normalizeParagraph 的同口径移植 + 处数统计）。

    返回 (规范化文本, 统计)：统计含 punctuation / punct_normalize 计数与
    leading / trailing / space_before 三个空白清理信号（调用方折算 paragraph_trim）。

    三个可选参数服务于「HTML 文本节点级替换」：
    - ``prev_ctx``：同一段落单元内前一个文本节点的最后一个非空字符。用来把
      「半角→全角」的中文语境判断跨行内标签延续下去（``<em>`` 断开不该漏转）；
    - ``trim_leading`` / ``trim_trailing``：只有段落单元的首/末文本节点才裁左右空白，
      单元中间的文本节点（``<em>a</em> <em>b</em>`` 的那个空格）逐字保留，
      免得把词间空格吃掉。

    **跑到不动点**（_NORMALIZE_PASSES 轮）：几条规则之间有先后依赖——例如
    ``?...:`` 里 ``...`` 先归一成 ``……``，后面那个 ``:`` 才会落进中文语境转成全角；
    只跑一轮就会「第二遍还会变」（非幂等）。每轮计数独立累加，收敛轮计 0，
    所以 total 与正文变化始终一致。
    """
    flags = {"punctuation": 0, "punct_normalize": 0, "leading": False, "trailing": False, "space_before": 0}
    # 行首空格清理（前端同款：全角/半角空格 + Tab）
    if trim_leading:
        stripped = s.lstrip(" \t\u3000\r")
        if stripped != s:
            flags["leading"] = True
        s = stripped

    for _ in range(_NORMALIZE_PASSES):
        nxt = _normalize_pass(s, prev_ctx, flags)
        if nxt == s:
            break
        s = nxt

    # 行尾空格清理
    if trim_trailing:
        stripped = s.rstrip(" \t\u3000\r")
        if stripped != s:
            flags["trailing"] = True
        s = stripped
    return s, flags


#: 规则链跑到不动点的最大轮数（实测 2 轮即收敛；留余量，防极端输入）
_NORMALIZE_PASSES = 5


def _normalize_pass(s: str, prev_ctx: str, flags: dict) -> str:
    """单轮规则（引号配对 → 半角全角 → 省略号/破折号 → 重复标点 → 标点周围空格）。

    计数直接累加到 ``flags``（处数按每次真实替换累加，替换前后相同不计）。
    """
    # 引号配对（双/单各按对转换，见 _pair_quotes 的保守条件）
    s = _pair_quotes(s, '"', "“", "”", flags)
    s = _pair_quotes(s, "'", "‘", "’", flags)

    # 半角 → 全角：仅中文语境（前一个非空字符为 CJK/全角标点）；
    # URL 区间整段保护；转换时顺手收掉标点前空格（前端同款行为）
    url_spans = [m.span() for m in _URL_RE.finditer(s)]
    url_starts = [a for a, _ in url_spans]

    def _in_url(i: int) -> bool:
        # 二分定位 O(log n)：原先 any() 线性扫，2MB 章节 × 数千 URL 时实测 17.9s
        # （120KB 病态输入），会把事件循环堵住。span 由 finditer 产出且互不重叠。
        k = bisect_right(url_starts, i) - 1
        return k >= 0 and i < url_spans[k][1]

    out: list[str] = []
    prev = prev_ctx  # 前一个非空白已产出字符（段内延续 + 跨标签延续）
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

    return s


# ---------- HTML tokenizer（文本节点级替换的基础设施） ----------


class _Tok:
    """HTML token：kind ∈ text（文本节点）/ tag（标签）/ raw（保护区整段）/ other（注释、声明）。"""

    __slots__ = ("kind", "start", "end", "text", "name", "closing", "self_closing")

    def __init__(
        self,
        kind: str,
        start: int,
        end: int,
        text: str,
        name: str = "",
        closing: bool = False,
        self_closing: bool = False,
    ) -> None:
        self.kind = kind
        self.start = start
        self.end = end
        self.text = text
        self.name = name
        self.closing = closing
        self.self_closing = self_closing

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"_Tok({self.kind!r}, {self.name!r}, {self.text!r})"


def _find_tag_end(s: str, i: int) -> int:
    """从标签名之后找 '>'（跳过引号内的），返回 '>' 下标；找不到返回 -1。"""
    quote = ""
    n = len(s)
    while i < n:
        ch = s[i]
        if quote:
            if ch == quote:
                quote = ""
        elif ch in "\"'":
            quote = ch
        elif ch == ">":
            return i
        i += 1
    return -1


def _protected_end(s: str, i: int, name: str) -> int:
    """保护区（pre/code/script/style）的结束下标：找配对的闭合标签，找不到就到文末。"""
    m = _CLOSE_TAG_RES[name].search(s, i)
    return m.end() if m else len(s)


def _tokenize(s: str) -> list[_Tok]:
    """把 HTML 切成 token 列表。容忍畸形输入：认不出的 '<' 退化为文本，绝不抛异常。"""
    tokens: list[_Tok] = []
    n = len(s)
    i = 0
    while i < n:
        j = s.find("<", i)
        if j < 0:
            tokens.append(_Tok("text", i, n, s[i:]))
            break
        if j > i:
            tokens.append(_Tok("text", i, j, s[i:j]))
        if s.startswith("<!--", j):
            k = s.find("-->", j + 4)
            end = n if k < 0 else k + 3
            tokens.append(_Tok("other", j, end, s[j:end]))
            i = end
            continue
        if s.startswith("<!", j) or s.startswith("<?", j):
            k = s.find(">", j)
            end = n if k < 0 else k + 1
            tokens.append(_Tok("other", j, end, s[j:end]))
            i = end
            continue
        m = _TAG_HEAD_RE.match(s, j)
        if m is None:
            # 孤立的 '<'（如 "a < b"）：当普通文本
            tokens.append(_Tok("text", j, j + 1, "<"))
            i = j + 1
            continue
        name = m.group(2).lower()
        closing = bool(m.group(1))
        k = _find_tag_end(s, m.end())
        if k < 0:
            # 标签没闭合：剩下全当文本（不做任何结构假设）
            tokens.append(_Tok("text", j, n, s[j:]))
            break
        end = k + 1
        raw = s[j:end]
        self_closing = raw.endswith("/>") or (not closing and name in _VOID_TAGS)
        if not closing and name in _PROTECTED_TAGS and not self_closing:
            span_end = _protected_end(s, end, name)
            tokens.append(_Tok("raw", j, span_end, s[j:span_end], name=name))
            i = span_end
            continue
        tokens.append(
            _Tok("tag", j, end, raw, name=name, closing=closing, self_closing=self_closing)
        )
        i = end
    return tokens


def _is_block_token(tok: _Tok) -> bool:
    """是否块级边界（块级标签或块级保护区，如 <pre>）。"""
    if tok.kind == "tag":
        return tok.name in _BLOCK_TAGS
    if tok.kind == "raw":
        return tok.name in _BLOCK_TAGS
    return False


def _looks_like_html(text: str) -> bool:
    """含标签样式的输入按 HTML 处理（诚实边界：正文实际存储形态即 HTML）。"""
    return bool(
        re.search(
            r"</?(?:p|div|h[1-6]|li|blockquote|ol|ul|pre|code|br|img|strong|em|span)\b",
            text,
            re.IGNORECASE,
        )
    )


# ---------- 结构规则①：连续空段折叠（只动「内容为纯空白」的块） ----------


def _empty_block_spans(tokens: list[_Tok]) -> list[tuple[int, int]]:
    """找出「内容为纯空白」的块级元素区间（起始开标签起点 → 闭合标签终点）。

    判定保守：块内只要有任何非空白文本、任何子元素/保护区/自闭合标签，就不算空段
    （<p><br></p>、<p><img></p> 都不删）。
    """
    stack: list[dict] = []
    spans: list[tuple[int, int]] = []
    for tok in tokens:
        if tok.kind == "text":
            if tok.text.strip(_STRIP_CHARS) and stack:
                stack[-1]["has_content"] = True
            continue
        if tok.kind == "raw" or tok.kind == "other":
            if stack:
                stack[-1]["has_content"] = True
            continue
        if tok.closing:
            # 找最近的同名开标签；找不到就忽略这个孤立闭合标签
            for idx in range(len(stack) - 1, -1, -1):
                if stack[idx]["name"] == tok.name:
                    break
            else:
                continue
            entry = stack[idx]
            del stack[idx:]
            if entry["name"] in _BLOCK_TAGS and not entry["has_content"]:
                spans.append((entry["start"], tok.end))
            # 任何子元素（空的也算元素）都让父元素「有内容」，避免把外层块一并判空
            if stack:
                stack[-1]["has_content"] = True
            continue
        # 开标签
        if tok.name in _BLOCK_TAGS and not tok.self_closing:
            stack.append({"name": tok.name, "start": tok.start, "has_content": False})
        elif stack:
            stack[-1]["has_content"] = True
    return spans


def _collapse_empty_blocks(core: str, counts: dict) -> str:
    """连续空段只留一个（其后每个被删的空段计 1 处 blank_lines）。

    只删「上一个空段结束 → 本空段结束」之间全是空白的情形，所以不同层级的空段
    （<p></p> 与 <blockquote><p></p></blockquote> 里的那个）不会被误判为连续。
    """
    tokens = _tokenize(core)
    spans = _empty_block_spans(tokens)
    if len(spans) < 2:
        return core
    deletions: list[tuple[int, int]] = []
    last_end: int | None = None
    for start, end in spans:
        if last_end is not None and core[last_end:start].strip(_STRIP_CHARS) == "":
            # 与上一个空段之间全是空白 ⇒ 连续空段：只留链上第一个，本段连它前面的
            # 分隔一起删。last_end 必须跟到本段末尾（不能停在保留的那个空段上），
            # 否则 <p></p><p></p><p></p> 一轮只删一个、第二轮还要再删（非幂等）。
            deletions.append((last_end, end))
            counts["blank_lines"] += 1
        last_end = end
    if not deletions:
        return core
    out: list[str] = []
    cursor = 0
    for start, end in deletions:
        out.append(core[cursor:start])
        cursor = end
    out.append(core[cursor:])
    return "".join(out)


# ---------- 结构规则②：块间字面空白（≥2 换行压成恰好一个空行） ----------


def _norm_sep(sep: str, counts: dict) -> str:
    """块间字面空白规范：≥2 个换行压成恰好一个空行（\\n\\n），其余保持原样。

    HTML 渲染本身有段距，不做「凑空行」——只压多、不动少（诚实边界）。
    """
    if sep.count("\n") >= 2:
        if sep != "\n\n":
            counts["blank_lines"] += 1
        return "\n\n"
    return sep


# ---------- HTML 主流程：文本节点级规范化 ----------


def _unit_ranges(tokens: list[_Tok]) -> list[list[int]]:
    """把 token 切成「段落单元」：块级边界之间的一段（文本节点 + 行内标签）。"""
    units: list[list[int]] = []
    cur: list[int] = []
    for i, tok in enumerate(tokens):
        if _is_block_token(tok):
            if cur:
                units.append(cur)
                cur = []
        else:
            cur.append(i)
    if cur:
        units.append(cur)
    return units


def _between_blocks(tokens: list[_Tok], i: int) -> bool:
    """下标 i 的空白文本节点是否夹在两个块级边界之间（块间字面空白）。"""
    if i <= 0 or i >= len(tokens) - 1:
        return False
    prev, nxt = tokens[i - 1], tokens[i + 1]
    prev_is_block_close = _is_block_token(prev) and (prev.closing or prev.self_closing or prev.kind == "raw")
    next_is_block_open = _is_block_token(nxt) and not nxt.closing
    return prev_is_block_close and next_is_block_open


def _normalize_html_text(core: str, counts: dict, pairs: list) -> str:
    """只替换文本节点：标签、保护区、块间空白一律原样（除声明过的两条结构规则）。"""
    tokens = _tokenize(core)
    units = _unit_ranges(tokens)
    replacements: dict[int, str] = {}

    for unit in units:
        # 单元里只有「一个纯空白文本节点」= 块间字面空白（不是段落内容）
        if len(unit) == 1 and tokens[unit[0]].kind == "text" and _between_blocks(tokens, unit[0]):
            tok = tokens[unit[0]]
            if tok.text.strip(_STRIP_CHARS) == "":
                new = _norm_sep(tok.text, counts)
                if new != tok.text:
                    replacements[unit[0]] = new
                continue

        prev_ctx = ""
        trimmed = False
        text_indices = [i for i in unit if tokens[i].kind == "text"]
        first_text = text_indices[0] if text_indices else None
        last_text = text_indices[-1] if text_indices else None
        for idx in unit:
            tok = tokens[idx]
            if tok.kind != "text":
                continue
            # 首/尾按「单元内首个/末个文本节点」判（原先按 unit[0]/unit[-1]，单元以行内
            # 标签起止时两端空白裁不到，与头注口径不符）
            is_first = idx == first_text
            is_last = idx == last_text
            if tok.text.strip(_STRIP_CHARS) == "" and not (is_first or is_last):
                continue  # 单元中间的纯空白文本节点：逐字保留（词间空格）
            new_text, flags = _normalize_paragraph(
                tok.text, prev_ctx=prev_ctx, trim_leading=is_first, trim_trailing=is_last
            )
            counts["punctuation"] += flags["punctuation"]
            counts["punct_normalize"] += flags["punct_normalize"]
            if flags["leading"] or flags["trailing"] or flags["space_before"]:
                trimmed = True
            if new_text != tok.text:
                replacements[idx] = new_text
                pairs.append((tok.text, new_text))
            ctx = _last_nonspace(new_text)
            if ctx:
                prev_ctx = ctx
        if trimmed:
            counts["paragraph_trim"] += 1  # 一段至多计 1

    if not replacements:
        return core
    return "".join(replacements.get(i, tok.text) for i, tok in enumerate(tokens))


def _format_html(text: str, counts: dict, pairs: list) -> str:
    """HTML 模式：全篇首尾 trim → 连续空段折叠 → 文本节点级规范化。"""
    core = text.strip(_STRIP_CHARS)
    if core != text:
        counts["text_trim"] += 1
    core = _collapse_empty_blocks(core, counts)
    return _normalize_html_text(core, counts, pairs)


# ---------- 纯文本模式：逐行=逐段，``` 围栏整块原样 ----------


def _format_plain(text: str, counts: dict, pairs: list) -> str:
    """纯文本模式：逐行=逐段；``` 围栏**整块原样**（含内部换行）；段间隔恰好一个空行。

    围栏块不进段落的 "\\n\\n" 拼接——旧实现把围栏行当普通段落 join，围栏内部每行
    之间都被插了空行，且每跑一轮翻倍（既破坏代码又非幂等）。
    """
    lines = text.split("\n")
    units: list[tuple[str, list[str]]] = []  # (kind: para|fence, 该单元的行)
    seps: list[int] = []  # 单元之间的空行数
    pending = 0  # 已累积的、尚未归属的空行数
    leading_blanks: int | None = None
    in_fence = False
    fence_buf: list[str] = []

    def push(kind: str, unit_lines: list[str]) -> None:
        nonlocal pending, leading_blanks
        if leading_blanks is None:
            leading_blanks = pending
        if units:
            seps.append(pending)
        pending = 0
        units.append((kind, unit_lines))

    for line in lines:
        if _FENCE_RE.match(line):
            if in_fence:
                fence_buf.append(line)
                push("fence", fence_buf)  # 围栏整块（开合行 + 内部行）原样保留
                fence_buf = []
                in_fence = False
            else:
                in_fence = True
                fence_buf = [line]
            continue
        if in_fence:
            fence_buf.append(line)  # 围栏内部：逐字保留，不 trim、不转标点、不参与空行规范
            continue
        if line.strip(_STRIP_CHARS) == "":
            pending += 1
            continue
        cleaned, flags = _normalize_paragraph(line)
        if flags["punctuation"]:
            counts["punctuation"] += flags["punctuation"]
        if flags["punct_normalize"]:
            counts["punct_normalize"] += flags["punct_normalize"]
        if flags["leading"] or flags["trailing"] or flags["space_before"]:
            counts["paragraph_trim"] += 1
        if cleaned != line:
            pairs.append((line, cleaned))
        push("para", [cleaned])
    if in_fence and fence_buf:
        push("fence", fence_buf)  # 未闭合的围栏：到文末整段原样

    if units:
        trailing_blanks = pending
        leading = leading_blanks or 0
    else:
        leading = pending  # 全是空行：整篇被裁空
        trailing_blanks = 0

    parts: list[str] = []
    for i, (kind, unit_lines) in enumerate(units):
        if i:
            sep_n = seps[i - 1]
            if units[i - 1][0] == "para" and kind == "para":
                if sep_n != 1:
                    counts["blank_lines"] += 1  # 段间隔必须恰好一个空行
                sep_n = 1
            # 围栏相邻：保持原有空行数（保守，不动围栏周边的排版）
            parts.append("\n" * (sep_n + 1))
        parts.append("\n".join(unit_lines))
    formatted = "".join(parts)
    # 全篇首尾 trim：只有首/尾空行真的被裁掉才计（空文档、仅首行缩进等不计——
    # 保证 total==0 ⇔ 正文不变，前端不会「显示 0 处却真改」）
    if (leading or trailing_blanks) and formatted != text:
        counts["text_trim"] += 1
    return formatted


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

    对纯文本与 Tiptap HTML 均可安全处理：HTML 只改文本节点，标签逐字节保留。
    幂等：format(format(x)) == format(x) 且第二遍 changes 全 0；并且
    total==0 ⇔ formatted 与输入逐字节相同。
    """
    formatted, changes, _ = _format_impl(text)
    return {"formatted": formatted, "changes": changes}


def format_text_detail(text: str) -> dict:
    """同 format_text，额外返回 pairs：[(变化文本原文, 变化文本新文), …]（示例对照用）。"""
    formatted, changes, pairs = _format_impl(text)
    return {"formatted": formatted, "changes": changes, "pairs": pairs}


#: 规格书里的名字（``formatter(text)``）与实现名 ``format_text`` 同一函数，避免两套叫法歧义
formatter = format_text
