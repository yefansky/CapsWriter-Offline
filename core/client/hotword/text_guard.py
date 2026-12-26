# coding: utf-8
"""文本边界保护与已登记词的保守修复。"""

import re
from typing import Iterable, List, Tuple


_DIGIT_TO_ZH = str.maketrans("0123456789", "零一二三四五六七八九")
_DECIMAL_ARTIFACT_RE = re.compile(r"(?<=[\u4e00-\u9fff])\.(\d+)")
_PATH_CHARS = frozenset("/\\:")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
# 紧跟在 CUDA 后面、表明它是真实技术名词而非“库的”残留的上下文。
_CUDA_GENUINE_SUFFIXES = (
    "编程",
    "加速",
    "版本",
    "开发",
    "训练",
    "推理",
    "内核",
    "核函数",
    "架构",
    "显卡",
    "平台",
    "相关",
    "应用",
    "接口",
)


def _is_cjk(ch: str) -> bool:
    return bool(ch) and _CJK_RE.match(ch) is not None


def _is_path_like_prefix(text: str, dot_start: int) -> bool:
    """点号前若处于路径片段中，则不做中文小数还原。"""
    seg_start = dot_start
    while seg_start > 0 and not text[seg_start - 1].isspace():
        seg_start -= 1
    return any(ch in _PATH_CHARS for ch in text[seg_start:dot_start])


def _is_blocked_following(text: str, end: int) -> bool:
    following = text[end:end + 1]
    return bool(following) and following.isascii() and (
        following.isalnum() or following in "./\\:_-"
    )


def _repair_decimal_artifacts(text: str, terms: Tuple[str, ...]) -> Tuple[str, List[Tuple[int, int, str]]]:
    """仅把能落入已登记常用词的中文“点+数字”小数还原。

    返回值包含处理后的文本以及 prefix-completion 产生的额外匹配区间，
    用于在结果中保留热词命中信息。
    """
    if not text or "." not in text or not terms:
        return text, []

    replacements: List[Tuple[int, int, str]] = []
    for match in _DECIMAL_ARTIFACT_RE.finditer(text):
        dot_start = match.start()
        if _is_path_like_prefix(text, dot_start):
            continue
        if _is_blocked_following(text, match.end()):
            continue

        piece = "点" + match.group(1).translate(_DIGIT_TO_ZH)
        replaced = text[:dot_start] + piece + text[match.end():]
        restored_end = dot_start + len(piece)

        # 1. 还原后完整命中某个已登记词（例如 盘.1下 -> 盘点一下）
        exact_hit = False
        for term in terms:
            if not term:
                continue
            start = 0
            while True:
                idx = replaced.find(term, start)
                if idx < 0:
                    break
                if idx <= dot_start and idx + len(term) >= restored_end:
                    exact_hit = True
                    break
                start = idx + 1
            if exact_hit:
                break
        if exact_hit:
            replacements.append((dot_start, match.end(), piece))
            continue

        # 2. 保守补全：还原结果是已登记词的前缀，且点号前的完整中文片段
        # 正好是该词“点”前的部分（例如 盘.1 -> 盘点一下），避免硬盘.1 误伤。
        if _is_cjk(text[match.end():match.end() + 1]):
            continue
        run_start = dot_start
        while run_start > 0 and _is_cjk(text[run_start - 1]):
            run_start -= 1
        left_text = text[run_start:dot_start]
        if not left_text:
            continue
        candidates = set()
        for term in terms:
            if not term:
                continue
            dot_in_term = term.find("点")
            if dot_in_term <= 0 or term[:dot_in_term] != left_text:
                continue
            if not term.startswith(left_text + piece):
                continue
            remainder = len(term) - len(left_text) - len(piece)
            if 1 <= remainder <= 2:
                candidates.add(term)
        # 补全存在多个候选时会改变原意，只有唯一候选才修。
        if len(candidates) != 1:
            continue
        replacements.append((run_start, match.end(), candidates.pop()))

    if not replacements:
        return text, []

    pieces: List[str] = []
    last = 0
    extra_matches: List[Tuple[int, int, str]] = []
    for start, end, repl in sorted(replacements):
        pieces.append(text[last:start])
        out_start = sum(len(p) for p in pieces)
        pieces.append(repl)
        extra_matches.append((out_start, out_start + len(repl), repl))
        last = end
    pieces.append(text[last:])
    return "".join(pieces), extra_matches


def _is_in_path_like_token(text: str, start: int, end: int) -> bool:
    """匹配区间所在的非空白片段若含路径分隔符，则视为路径并保持原样。"""
    seg_start = start
    while seg_start > 0 and not text[seg_start - 1].isspace():
        seg_start -= 1
    seg_end = end
    while seg_end < len(text) and not text[seg_end].isspace():
        seg_end += 1
    return any(ch in _PATH_CHARS for ch in text[seg_start:seg_end])


def _is_genuine_cuda_following(text: str, end: int) -> bool:
    """判断 CUDA 后是否紧跟真实 CUDA 上下文（空格、英文、编程/加速等）。"""
    if end >= len(text):
        return False
    following = text[end]
    if following.isspace():
        return True
    if following.isascii() and (
        following.isalnum() or following in "./\\:_-+#"
    ):
        return True
    tail = text[end:]
    return any(tail.startswith(suffix) for suffix in _CUDA_GENUINE_SUFFIXES)


def _cuda_eligible_terms(terms: Iterable[str]) -> List[str]:
    """登记词中至少三个汉字且以“库”结尾的正确词，去重并按长度倒序。"""
    eligible: List[str] = []
    seen = set()
    for term in terms:
        if not term or term in seen:
            continue
        seen.add(term)
        if len(term) >= 3 and term.endswith("库") and all(
            _is_cjk(ch) for ch in term
        ):
            eligible.append(term)
    eligible.sort(key=len, reverse=True)
    return eligible


def _repair_legacy_cuda_artifact(text: str, terms: Iterable[str]) -> str:
    """修复旧别名遗留的“前缀CUDA”碎片，恢复为登记的“……库的”。

    只对登记词中至少三个汉字、以“库”结尾的词生效；直接相连才算，
    保留带空格的真实 CUDA、常见 CUDA 技术上下文、英文及路径。
    """
    eligible = _cuda_eligible_terms(terms)
    if not eligible or "CUDA" not in text:
        return text

    prefix_to_term = {term[:-1]: term for term in eligible}
    # 交替分支按前缀长度倒序，重叠时优先长词。
    prefixes = sorted(prefix_to_term, key=len, reverse=True)
    pattern = re.compile(
        "(?:" + "|".join(re.escape(prefix) for prefix in prefixes) + ")CUDA"
    )

    pieces: List[str] = []
    last = 0
    for match in pattern.finditer(text):
        start = match.start()
        end = match.end()
        if _is_in_path_like_token(text, start, end):
            continue
        if _is_genuine_cuda_following(text, end):
            continue
        prefix = match.group(0)[:-4]
        term = prefix_to_term[prefix]
        replace_end = end + 1 if text[end:end + 1] == "的" else end
        pieces.append(text[last:start])
        pieces.append(term + "的")
        last = replace_end

    if not pieces:
        return text
    pieces.append(text[last:])
    return "".join(pieces)


_SVN_DEV_CONTEXT = (
    "提交",
    "更新",
    "检出",
    "冲突",
    "版本库",
    "日志",
    "回滚",
)
_SENTENCE_BREAKS = "，,。.!！?？;；\n"
_SVN_LATIN_RE = re.compile(
    r"(?<![A-Za-z0-9_.$])[Ss]\s*[.．]?\s*[Vv]\s*[.．]?\s*[Nn](?![A-Za-z0-9_.$])"
)
_SVN_PHONETIC_RE = re.compile(r"(?<![A-Za-z0-9_$])(?:艾斯维恩|艾斯微恩)(?![A-Za-z0-9_$])")
_SVN_S_CONTEXT_RE = re.compile(
    r"(?<![A-Za-z0-9_$])[Ss][ \t]*(?:布恩|文|端|点)(?![A-Za-z0-9_$])"
)
_AGENT_CONTEXT = (
    "识别", "说", "调用", "分派", "派工", "去干活", "任务", "派", "开",
)
_AGENT_DISPATCH_VERBS = (
    "去干活", "去做", "去处理", "去执行", "去完成", "去干",
    "去办", "去查", "去写", "去改", "去跑", "去弄", "干活", "做事",
)
_AGENT_STANDALONE_ALIASES = frozenset(("Z一群", "z一群", "字眼群"))
_AGENT_STANDALONE_STRIP_RE = re.compile(r"[\s，,。.!！?？;；]+")
_AGENT_ALIAS_RE = re.compile(
    r"(?<![A-Za-z0-9_$])"
    r"(?P<prefix>[子字Zz主])[ \t]*"
    r"(?:"
    r"[Aa][ \t]*[Gg][ \t]*[Ee][ \t]*[Nn][ \t]*[Tt]"
    r"|一[ \t]*群"
    r"|眼[ \t]*群"
    r"|诶[ \t]*劲[ \t]*特"
    r"|[Aa][ \t]*君"
    r"|[Ii][ \t]*[Nn][ \t]*[Jj][ \t]*[Ee][ \t]*[Cc][ \t]*[Tt]"
    r")"
    r"(?P<head>[ \t]*头)?"
)
_MIXED_PREV_CJK_ALLOWED = frozenset(
    "派开用让给由请和与的是个为把将叫使找看"
)
_MIXED_PREV_CJK_BLOCKED = frozenset("电量子原分种例男女子孩妻桌椅柜架盒袋瓶厂公婆")


def _nearby_sentence_text(text: str, start: int, end: int, span: int = 12) -> str:
    """取匹配区间前后同一句内的近邻文本，截止到标点。"""
    left = text[max(0, start - span):start]
    right = text[end:end + span]
    for idx in range(len(left) - 1, -1, -1):
        if left[idx] in _SENTENCE_BREAKS:
            left = left[idx + 1:]
            break
    for idx, ch in enumerate(right):
        if ch in _SENTENCE_BREAKS:
            right = right[:idx]
            break
    return left + " " + right


def _has_nearby_keyword(
    text: str, start: int, end: int, keywords: Iterable[str]
) -> bool:
    window = _nearby_sentence_text(text, start, end)
    return any(keyword in window for keyword in keywords)


def _svn_replacement(text: str, end: int) -> str:
    following = text[end:end + 1]
    if following and not following.isspace() and _is_cjk(following):
        return "SVN "
    return "SVN"


def _apply_replacements(
    text: str, replacements: List[Tuple[int, int, str]]
) -> str:
    if not replacements:
        return text
    replacements.sort(key=lambda item: (item[0], -(item[1] - item[0])))
    pieces: List[str] = []
    last = 0
    last_end = -1
    for start, end, repl in replacements:
        if start < last_end:
            continue
        pieces.append(text[last:start])
        pieces.append(repl)
        last = end
        last_end = end
    pieces.append(text[last:])
    return "".join(pieces)


_SVN_SBN_RE = re.compile(
    r"(?<![A-Za-z0-9_.$-])[Ss][ \t]*[Bb][ \t]*[Nn](?![A-Za-z0-9_.$-])"
)
_SVN_SBN_CONTEXT = (
    "提交记录",
    "提交日志",
    "提交",
    "版本库",
    "检出",
    "更新",
    "冲突",
    "回滚",
)
_SVN_SBN_CONNECTOR_RE = re.compile(r"[ \t]*的?[ \t]*")
_SVN_SBN_REPEAT_DISTANCE = 20


def _sbn_right_context(text: str, end: int) -> bool:
    tail = text[end:]
    connector = _SVN_SBN_CONNECTOR_RE.match(tail)
    rest = tail[connector.end():] if connector else tail
    return any(rest.startswith(keyword) for keyword in _SVN_SBN_CONTEXT)


def _sbn_direct_context(text: str, start: int, end: int) -> bool:
    """SBN 紧邻明确开发语境（前后可带空白或“的”）。"""
    if _sbn_right_context(text, end):
        return True
    left = text[:start].rstrip(" \t")
    if left.endswith("的"):
        left = left[:-1].rstrip(" \t")
    if not any(left.endswith(keyword) for keyword in _SVN_SBN_CONTEXT):
        return False
    # 避免“提交 SBN公司”这类左邻关键词但右侧是名称的情况。
    rest = text[end:].lstrip(" \t")
    return not rest or not _is_cjk(rest[0])


def _repair_registered_sbn(text: str) -> List[Tuple[int, int, str]]:
    """仅从紧邻开发语境的独立 SBN 出发，扩散到同一短句内的重复指代。"""
    matches = [
        match
        for match in _SVN_SBN_RE.finditer(text)
        if not _is_in_path_like_token(text, match.start(), match.end())
    ]
    anchors = [
        idx
        for idx, match in enumerate(matches)
        if _sbn_direct_context(text, match.start(), match.end())
    ]
    if not anchors:
        return []
    chosen = set(anchors)
    for idx, match in enumerate(matches):
        if idx in chosen:
            continue
        # 紧接中文名称（如“SBN公司”）的片段不做重复指代扩散。
        if _is_cjk(text[match.end():match.end() + 1]):
            continue
        for anchor_idx in anchors:
            anchor = matches[anchor_idx]
            span_start = min(match.start(), anchor.start())
            span_end = max(match.end(), anchor.end())
            if any(ch in _SENTENCE_BREAKS for ch in text[span_start:span_end]):
                continue
            gap = max(
                match.start() - anchor.end(),
                anchor.start() - match.end(),
                0,
            )
            if gap <= _SVN_SBN_REPEAT_DISTANCE:
                chosen.add(idx)
                break
    return [
        (match.start(), match.end(), _svn_replacement(text, match.end()))
        for idx, match in enumerate(matches)
        if idx in chosen
    ]


def _repair_registered_svn(text: str, terms: Tuple[str, ...]) -> str:
    """SVN 已登记时修复大小写/点分/中文误识与开发语境下的 S 前缀误识。"""
    if "SVN" not in terms or not text:
        return text

    replacements: List[Tuple[int, int, str]] = []

    for match in _SVN_LATIN_RE.finditer(text):
        if _is_in_path_like_token(text, match.start(), match.end()):
            continue
        if match.group(0) == "SVN":
            continue
        # 连续英文 svn 变体保留原有后续空格，不额外插入空格。
        replacements.append((match.start(), match.end(), "SVN"))

    for match in _SVN_PHONETIC_RE.finditer(text):
        if _is_in_path_like_token(text, match.start(), match.end()):
            continue
        replacements.append(
            (match.start(), match.end(), _svn_replacement(text, match.end()))
        )

    for match in _SVN_S_CONTEXT_RE.finditer(text):
        piece = match.group(0)
        word = piece[-1] if piece[-1] not in " " else piece.rstrip()[-1]
        # 只处理 S 后紧跟的误识字词。
        for candidate in ("布恩", "文", "端", "点"):
            if piece.rstrip().endswith(candidate):
                word = candidate
                break
        if word == "文" and text[match.end():match.end() + 1] in (
            "档", "件", "学", "章", "本", "化", "字", "明", "艺", "献"
        ):
            continue
        if word == "点" and text[max(0, match.start() - 2):match.start()].endswith(
            "普通"
        ):
            continue
        if _is_in_path_like_token(text, match.start(), match.end()):
            continue
        if not _has_nearby_keyword(text, match.start(), match.end(), _SVN_DEV_CONTEXT):
            continue
        replacements.append(
            (match.start(), match.end(), _svn_replacement(text, match.end()))
        )

    replacements.extend(_repair_registered_sbn(text))
    return _apply_replacements(text, replacements)


def _build_mixed_term_pattern(term: str):
    """构造中英混合登记词的大小写与空格容错正则。"""
    has_cjk = any(_is_cjk(ch) for ch in term)
    has_ascii = any(ch.isascii() and ch.isalnum() for ch in term)
    if not (has_cjk and has_ascii):
        return None
    parts: List[str] = []
    previous = ""
    for ch in term:
        if previous and (previous.isascii() or ch.isascii()):
            parts.append(r"[ \t]*")
        parts.append(re.escape(ch))
        previous = ch
    body = "".join(parts)
    return re.compile(
        r"(?<![A-Za-z0-9_$])" + body + r"(?![A-Za-z0-9_$])",
        re.IGNORECASE,
    )


def _mixed_prefix_blocked(text: str, start: int, term: str) -> bool:
    """中英混合词以中文开头时，避免把“电子 agent”等复合词误并入。"""
    if not term or not _is_cjk(term[0]) or start <= 0:
        return False
    previous = text[start - 1]
    if not _is_cjk(previous):
        return False
    if previous in _MIXED_PREV_CJK_BLOCKED:
        return True
    return previous not in _MIXED_PREV_CJK_ALLOWED


def _repair_mixed_registered_words(text: str, terms: Tuple[str, ...]) -> str:
    """已登记的中英混合词按大小写与空格归一为规范写法。"""
    if not text:
        return text
    replacements: List[Tuple[int, int, str]] = []
    for term in terms:
        pattern = _build_mixed_term_pattern(term)
        if pattern is None:
            continue
        for match in pattern.finditer(text):
            if match.group(0) == term:
                continue
            if _is_in_path_like_token(text, match.start(), match.end()):
                continue
            if _mixed_prefix_blocked(text, match.start(), term):
                continue
            replacements.append((match.start(), match.end(), term))
    return _apply_replacements(text, replacements)


def _agent_prefix_blocked(text: str, start: int) -> bool:
    if start <= 0:
        return False
    previous = text[start - 1]
    if previous.isascii():
        return previous.isalnum() or previous in "_$"
    return _is_cjk(previous) and previous in _MIXED_PREV_CJK_BLOCKED


def _agent_standalone(text: str) -> bool:
    return _AGENT_STANDALONE_STRIP_RE.sub("", text) in _AGENT_STANDALONE_ALIASES


def _agent_dispatch_follows(text: str, end: int) -> bool:
    tail = text[end:].lstrip(" \t")
    return any(tail.startswith(verb) for verb in _AGENT_DISPATCH_VERBS)


def _repair_agent_aliases(text: str, terms: Tuple[str, ...]) -> str:
    """登记子/主 agent 时，在强上下文修复组合前缀、近音与尾部“头”。"""
    has_zi = "子agent" in terms
    has_zhu = "主agent" in terms
    if not (has_zi or has_zhu) or not text:
        return text
    replacements: List[Tuple[int, int, str]] = []
    for match in _AGENT_ALIAS_RE.finditer(text):
        prefix = match.group("prefix")
        target = "子agent" if prefix in "子字Zz" else "主agent"
        if target == "子agent":
            if not has_zi:
                continue
        elif not has_zhu:
            continue
        if _is_in_path_like_token(text, match.start(), match.end()):
            continue
        if _agent_prefix_blocked(text, match.start()):
            continue
        head = match.group("head")
        if head:
            if not _agent_dispatch_follows(text, match.end()):
                continue
        else:
            following = text[match.end():match.end() + 1]
            if following and following.isascii() and (
                following.isalnum() or following in "_.$-"
            ):
                continue
            # “Z一群人”“主一群人”不是在说 agent。
            if match.group(0).rstrip().endswith("群") and following == "人":
                continue
            if not _agent_standalone(text) and not _has_nearby_keyword(
                text, match.start(), match.end(), _AGENT_CONTEXT
            ):
                continue
            if text[match.start():match.end()] == target:
                continue
        replacements.append((match.start(), match.end(), target))
    return _apply_replacements(text, replacements)


_REPEAT_CONNECTORS = ("我说的那个", "就是那个", "那个")
_REPEAT_PARTICLES = "啊呀吧呢吗嘛哦哈啦呗咯么"
_REPEAT_TAIL_RE = re.compile(
    r"[ \t]*(?:[，,][ \t]*)?(?:$|[。.!！?？;；\n]|[" + _REPEAT_PARTICLES + r"])"
)


def _repeat_repair_verbs(terms: Iterable[str]) -> List[str]:
    """登记词中“2-4 字中文动词 + 一下”的动词部分，去重并按长度倒序。"""
    verbs: List[str] = []
    seen = set()
    for term in terms:
        if not term or not term.endswith("一下"):
            continue
        verb = term[:-2]
        if not (2 <= len(verb) <= 4) or not all(_is_cjk(ch) for ch in verb):
            continue
        if verb not in seen:
            seen.add(verb)
            verbs.append(verb)
    verbs.sort(key=len, reverse=True)
    return verbs


def _repair_registered_repeats(text: str, terms: Iterable[str]) -> str:
    """补全“动词一下+限定复述+同动词”句末截断的“一下”。"""
    verbs = _repeat_repair_verbs(terms)
    if not verbs or "一下" not in text:
        return text
    connectors = "|".join(re.escape(item) for item in _REPEAT_CONNECTORS)
    replacements: List[Tuple[int, int, str]] = []
    for verb in verbs:
        verb_re = re.escape(verb)
        pattern = re.compile(
            verb_re
            + r"一下[ \t]*(?:"
            + connectors
            + r")[ \t]*"
            + verb_re
        )
        for match in pattern.finditer(text):
            if not _REPEAT_TAIL_RE.match(text, match.end()):
                continue
            if _is_in_path_like_token(text, match.start(), match.end()):
                continue
            replacements.append((match.end(), match.end(), "一下"))
    return _apply_replacements(text, replacements)


def repair_registered_artifacts(
    text: str, terms: Iterable[str]
) -> Tuple[str, List[Tuple[int, int, str]]]:
    """在已登记常用词范围内做保守修复，不触碰未登记词的“中文.数字”。"""
    terms_tuple = tuple(dict.fromkeys(t for t in terms if t))
    if not text or not terms_tuple:
        return text, []
    text = _repair_registered_svn(text, terms_tuple)
    text = _repair_mixed_registered_words(text, terms_tuple)
    text = _repair_agent_aliases(text, terms_tuple)
    text = _repair_legacy_cuda_artifact(text, terms_tuple)
    text = _repair_registered_repeats(text, terms_tuple)
    return _repair_decimal_artifacts(text, terms_tuple)


def find_literal_spans(
    text: str, terms: Iterable[str]
) -> List[Tuple[int, int, str]]:
    """查找所有热词目标词的精确字面出现区间。"""
    if not text:
        return []
    spans: List[Tuple[int, int, str]] = []
    seen = set()
    for term in terms:
        if not term or term in seen:
            continue
        seen.add(term)
        start = 0
        while True:
            idx = text.find(term, start)
            if idx < 0:
                break
            spans.append((idx, idx + len(term), term))
            start = idx + 1
    spans.sort(key=lambda item: (item[0], -(item[1] - item[0])))
    return spans


def overlaps_protected_span(
    start: int,
    end: int,
    hotword: str,
    protected_spans: List[Tuple[int, int, str]],
) -> bool:
    """判断候选替换是否跨越或改写了受保护的完整词。

    仅允许与保护区完全相同且目标词一致的候选通过；任何部分重叠、
    包裹或跨边界的候选都拒绝，避免完整词被部分改写。
    """
    for p_start, p_end, p_term in protected_spans:
        if end <= p_start or start >= p_end:
            continue
        if start == p_start and end == p_end and hotword == p_term:
            continue
        return True
    return False
