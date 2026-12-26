# coding: utf-8
"""个人词表的保守匹配策略。

把 hot.txt 中的词条分级处理，而不是把所有词条都以 0.85 的模糊阈值灌入：

* 别名：最长字面精确匹配，优先于单个短词保护；保留黑名单和局部语境限制。
* 英文/数字技术词：只做大小写、空格分词的边界安全规范化，不做音近替换。
* 中文词：只有 3 字及以上、非人名、全长同音、大部分字相同且候选唯一时
  才做纠错；两字词只保留字面保护/显式别名。
* 人名、英文、数字不参与中文音近模糊匹配。

所有索引在 update() 时一次性预编译，correct 时只做 O(文本长度) 的查表。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .algo_phoneme import get_phoneme_info


# 常见姓氏：用于排除 2-3 字人名，避免“账号 -> 张浩”一类音近误替换。
_COMMON_SURNAMES = set(
    "赵钱孙李周吴郑王冯陈褚卫蒋沈韩杨朱秦尤许何吕施张孔曹严华金魏陶姜"
    "戚谢邹喻柏水窦章云苏潘葛奚范彭郎鲁韦昌马苗凤花方俞任袁柳酆鲍史唐"
    "费廉岑薛雷贺倪汤滕殷罗毕郝邬安常乐于时傅皮卞齐康伍余元卜顾孟平黄"
    "和穆萧尹姚邵湛汪祁毛禹狄米贝明臧计伏成戴谈宋茅庞熊纪舒屈项祝董梁"
    "杜阮蓝闵席季麻强贾路娄危江童颜郭梅盛林刁钟徐邱骆高夏蔡田樊胡凌霍"
    "虞万支柯昝管卢莫经房裘缪干解应宗丁宣贲邓郁单杭洪包诸左石崔吉钮龚"
    "程嵇邢滑裴陆荣翁荀羊於惠甄曲家封芮羿储靳汲邴糜松井段富巫乌焦巴弓"
    "牧隗山谷车侯宓蓬全郗班仰秋仲伊宫宁仇栾暴甘钭厉戎祖武符刘景詹束龙"
    "叶幸司韶郜黎蓟薄印宿白怀蒲邰从鄂索咸籍赖卓蔺屠蒙池乔阴胥能苍双闻"
    "莘党翟谭贡劳逄姬申扶堵冉宰郦雍桑桂濮牛寿通边扈燕冀郏浦尚农温别庄"
    "晏柴瞿阎充慕连茹习宦艾鱼容向古易慎戈廖庾终暨居衡步都耿满弘匡国文"
    "寇广禄阙东欧殳沃利蔚越夔隆师巩厍聂晁勾敖融冷訾辛阚那简饶空曾毋沙"
    "乜养鞠须丰巢关蒯相查后荆红游竺权逯盖益桓公"
)

# 与 text_guard 中 CUDA 真实语境保持一致，避免把“很酷的”改成 CUDA。
_CUDA_FOLLOWING = (
    "编程", "加速", "版本", "开发", "训练", "推理", "内核", "核函数",
    "架构", "显卡", "平台", "相关", "应用", "接口", "编译", "运行",
)
_CUDA_LEADING = (
    "用", "安装", "配置", "调用", "基于", "支持", "运行", "开启", "关闭",
    "编译", "适配", "GPU", "显卡", "CUDA", "cuda",
)
_CLAUDE_CONTEXT = (
    "问", "让", "用", "叫", "找", "打开", "帮我", "写", "代码", "聊天",
    "对话", "回答", "生成", "分析", "AI", "ai", "模型", "助手", "Claude",
    "claude", "Codex", "codex",
)
_DESIGN_AFTER = (
    "稿", "图", "模式", "文档", "方案", "规范", "风格", "界面", "原型",
    "UI", "ui", "系统", "师", "设计", "版",
)
_BEHAVIOR_COUNT_FOLLOWING = set("据量目字值表学统")

_ASCII_WORD_RE = re.compile(r"[A-Za-z0-9_]")
_TOKEN_RE = re.compile(r"[\u4e00-\u9fa5]|[A-Za-z]+|[0-9]+")
_EN_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")
_PATH_FORBIDDEN = frozenset("/\\:@=?&#")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


@dataclass(frozen=True)
class ParsedGroup:
    target: str
    aliases: Tuple[str, ...]
    blacklist: Tuple[str, ...]


@dataclass(frozen=True)
class _ZhTarget:
    target: str
    length: int


@dataclass(frozen=True)
class _AliasRule:
    alias: str
    target: str


@dataclass(frozen=True)
class _Match:
    start: int
    end: int
    score: float
    target: str


def parse_hotword_text(text: str) -> Dict[str, ParsedGroup]:
    """解析 hot.txt，重复目标合并别名和黑名单，保留首次出现的顺序。"""
    merged: Dict[str, Tuple[List[str], Set[str]]] = {}
    order: List[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "~~~" in line:
            hot_part, black_part = line.split("~~~", 1)
        else:
            hot_part, black_part = line, ""
        parts = [p.strip() for p in hot_part.split("|") if p.strip()]
        if not parts:
            continue
        target = parts[0]
        if target not in merged:
            merged[target] = ([], set())
            order.append(target)
        aliases, blacklist = merged[target]
        for alias in parts[1:]:
            if alias != target and alias not in aliases:
                aliases.append(alias)
        for word in black_part.split("|"):
            word = word.strip()
            if word:
                blacklist.add(word)
    return {
        target: ParsedGroup(
            target=target,
            aliases=tuple(merged[target][0]),
            blacklist=tuple(sorted(merged[target][1])),
        )
        for target in order
    }


def _contains_cjk(text: str) -> bool:
    return bool(_CJK_RE.search(text or ""))


def _is_cjk_char(ch: str) -> bool:
    return bool(ch) and bool(_CJK_RE.match(ch))


def _is_ascii_word_char(ch: str) -> bool:
    return bool(ch) and ch.isascii() and (ch.isalnum() or ch == "_")


def _is_person_name(word: str) -> bool:
    """2-3 字且以常见姓氏开头的中文词按人名保护，不做音近模糊。"""
    if not (2 <= len(word) <= 3) or not all(_is_cjk_char(c) for c in word):
        return False
    return word[0] in _COMMON_SURNAMES


def _is_distinctive_english(target: str) -> bool:
    """判断英文目标是否值得做大小写/分词规范化。

    只对全大写缩写、内部含大写、含数字/符号的技术词生效；普通英文单词
    （如 design、input、head）保持原样，避免改坏普通英文。
    """
    letters = [c for c in target if c.isascii() and c.isalpha()]
    if not letters:
        return False
    if len(letters) >= 2 and all(c.isupper() for c in letters):
        return True
    if any(c.isupper() for c in letters[1:]):
        return True
    if any(c.isdigit() for c in target):
        return True
    if any(not c.isalnum() and not c.isspace() for c in target):
        return True
    return False


def _compact_ascii(text: str) -> str:
    return "".join(c.lower() for c in text if c.isascii() and c.isalnum())


class PersonalMatcher:
    """按分级策略预编译个人词表。"""

    def __init__(self) -> None:
        self.groups: Dict[str, ParsedGroup] = {}
        self.literal_targets: Tuple[str, ...] = ()
        self.blacklists: Dict[str, Set[str]] = {}
        self._aliases: List[_AliasRule] = []
        self._zh_by_key: Dict[Tuple[str, ...], List[_ZhTarget]] = {}
        self._zh_lengths: Tuple[int, ...] = ()
        self._char_key_cache: Dict[str, Tuple[str, ...]] = {}
        self._en_compact: Dict[str, List[str]] = {}
        self._en_distinctive: Set[str] = set()
        self._en_patterns: List[Tuple[re.Pattern, str, bool]] = []
        self._max_en_compact = 0

    # ------------------------------------------------------------------
    # 构建索引
    # ------------------------------------------------------------------
    def update(self, groups: Dict[str, ParsedGroup]) -> None:
        self.groups = dict(groups)
        self.literal_targets = tuple(groups.keys())
        self.blacklists = {
            target: set(group.blacklist)
            for target, group in groups.items()
        }

        aliases: List[_AliasRule] = []
        zh_index: Dict[Tuple[str, ...], List[_ZhTarget]] = {}
        zh_lengths: Set[int] = set()
        en_compact: Dict[str, List[str]] = {}
        en_distinctive: Set[str] = set()
        en_patterns: List[Tuple[re.Pattern, str, bool]] = []
        max_en_compact = 0

        for target, group in groups.items():
            for alias in group.aliases:
                aliases.append(_AliasRule(alias, target))

            # 中文模糊：仅 3 字及以上、非人名、全中文。
            if (
                len(target) >= 3
                and all(_is_cjk_char(c) for c in target)
                and not _is_person_name(target)
            ):
                key = self._text_zh_key(target)
                if key:
                    zh_index.setdefault(key, []).append(
                        _ZhTarget(target, len(target))
                    )
                    zh_lengths.add(len(target))

            # 英文/数字：无中文的目标单独建索引。
            if (
                target
                and not _contains_cjk(target)
                and any(c.isascii() and c.isalpha() for c in target)
            ):
                distinctive = _is_distinctive_english(target)
                if distinctive:
                    en_distinctive.add(target)
                has_space = any(ch.isspace() for ch in target)
                has_symbol = any(
                    not (c.isalnum() or c == "_") and not c.isspace()
                    for c in target
                )
                if has_space or has_symbol:
                    body = re.escape(target)
                    if has_space:
                        body = r"[ \t]+".join(
                            re.escape(part) for part in target.split()
                        )
                    flags = re.IGNORECASE if distinctive else 0
                    pattern = re.compile(
                        r"(?<![A-Za-z0-9_])" + body + r"(?![A-Za-z0-9_])",
                        flags,
                    )
                    en_patterns.append((pattern, target, distinctive))
                else:
                    compact = _compact_ascii(target)
                    if len(compact) >= 2:
                        en_compact.setdefault(compact, []).append(target)
                        max_en_compact = max(max_en_compact, len(compact))

        aliases.sort(key=lambda rule: (-len(rule.alias), rule.alias))
        # 特殊符号/空格目标按长度倒序，长词优先。
        en_patterns.sort(key=lambda item: -len(item[1]))

        self._aliases = aliases
        self._zh_by_key = zh_index
        self._zh_lengths = tuple(sorted(zh_lengths))
        self._en_compact = en_compact
        self._en_distinctive = en_distinctive
        self._en_patterns = en_patterns
        self._max_en_compact = max_en_compact

    def _char_zh_key(self, ch: str) -> Tuple[str, ...]:
        cached = self._char_key_cache.get(ch)
        if cached is not None:
            return cached
        phons = get_phoneme_info(ch)
        # 连同声调一起作为“全长同音”的精确键，三字词尤其严格。
        values = tuple(
            p.value for p in phons
            if p.lang == "zh"
        )
        if not values:
            values = (ch,)
        self._char_key_cache[ch] = values
        return values

    def _text_zh_key(self, text: str) -> Tuple[str, ...]:
        result: List[str] = []
        for ch in text:
            if not _is_cjk_char(ch):
                return ()
            result.extend(self._char_zh_key(ch))
        return tuple(result)

    # ------------------------------------------------------------------
    # 上下文 / 黑名单 / 边界工具
    # ------------------------------------------------------------------
    @staticmethod
    def _tokens(text: str) -> List[Tuple[str, int, int]]:
        return [
            (m.group(0), m.start(), m.end())
            for m in _TOKEN_RE.finditer(text)
        ]

    @staticmethod
    def _blacklisted(
        text: str,
        start: int,
        end: int,
        target: str,
        blacklists: Dict[str, Set[str]],
        tokens: Sequence[Tuple[str, int, int]],
        window: int,
    ) -> bool:
        blacklist = blacklists.get(target, set())
        if not blacklist:
            return False
        matched = [
            idx for idx, (_, t_start, t_end) in enumerate(tokens)
            if not (t_end <= start or t_start >= end)
        ]
        if matched:
            first, last = min(matched), max(matched)
            win_start = tokens[max(0, first - window)][1]
            win_end = tokens[min(len(tokens), last + 1 + window) - 1][2]
        else:
            win_start = max(0, start - window)
            win_end = min(len(text), end + window)
        context = text[win_start:win_end].lower()
        return any(word.lower() in context for word in blacklist)

    @staticmethod
    def _ascii_boundary_ok(text: str, start: int, end: int, literal: str) -> bool:
        if literal and _is_ascii_word_char(literal[0]):
            if start > 0 and _is_ascii_word_char(text[start - 1]):
                return False
        if literal and _is_ascii_word_char(literal[-1]):
            if end < len(text) and _is_ascii_word_char(text[end]):
                return False
        return True

    @staticmethod
    def _path_or_url(text: str, start: int, end: int) -> bool:
        seg_start = start
        while seg_start > 0 and not text[seg_start - 1].isspace():
            seg_start -= 1
        seg_end = end
        while seg_end < len(text) and not text[seg_end].isspace():
            seg_end += 1
        segment = text[seg_start:seg_end]
        if any(ch in _PATH_FORBIDDEN for ch in segment):
            return True
        # 匹配区间之外的点号视为域名/文件路径。
        for idx in range(seg_start, seg_end):
            if text[idx] == "." and not (start <= idx < end):
                return True
        return False

    @staticmethod
    def _local_text(text: str, start: int, end: int, radius: int = 8) -> str:
        return text[max(0, start - radius):min(len(text), end + radius)]

    def _alias_context_ok(
        self, text: str, start: int, end: int, alias: str, target: str
    ) -> bool:
        lower_alias = alias.lower()
        if target == "design" and alias == "点赞":
            following = text[end:end + 4]
            return any(
                following.startswith(suffix) or suffix in following
                for suffix in _DESIGN_AFTER
            )
        if target == "CUDA" and alias == "酷的":
            before = text[max(0, start - 2):start]
            if before and before[-1] in "很太好超真够最":
                return False
            local = self._local_text(text, start, end, radius=6)
            if any(
                text.startswith(suffix, end) for suffix in _CUDA_FOLLOWING
            ):
                return True
            return any(word in local for word in _CUDA_LEADING)
        if target == "Claude" and lower_alias == "cloud":
            local = self._local_text(text, start, end, radius=10)
            return any(word in local for word in _CLAUDE_CONTEXT)
        if target == "行为树" and alias == "行为数":
            following = text[end:end + 1]
            if following and following in _BEHAVIOR_COUNT_FOLLOWING:
                return False
            return True
        if target == "子agent" and alias.startswith("是 "):
            # 仅“派/调用/开/用/一个”紧邻“是 agent”时触发；
            # 普通“是 agent 吗 / 这是 agent / 他是 agent”保持原样。
            prefix = text[:start]
            if not any(
                prefix.endswith(word)
                for word in ("派", "调用", "开", "用", "一个")
            ):
                if prefix:
                    return False
                # 句首独立的“是 agent”兼容旧用法，但“是 agent 吗”不替换。
                if text[end:].lstrip().startswith("吗"):
                    return False
            return True
        return True

    # ------------------------------------------------------------------
    # 旧别名：最长字面精确
    # ------------------------------------------------------------------
    def apply_aliases(
        self,
        text: str,
        blacklists: Dict[str, Set[str]],
        window: int = 5,
    ) -> Tuple[str, List[Tuple[str, str, float]]]:
        if not text or not self._aliases:
            return text, []

        tokens = self._tokens(text)
        literal_spans = self._literal_spans(text)
        candidates: List[Tuple[int, int, str, str]] = []

        for rule in self._aliases:
            alias = rule.alias
            if not alias:
                continue
            start = 0
            while True:
                idx = text.find(alias, start)
                if idx < 0:
                    break
                end = idx + len(alias)
                start = idx + 1
                if not self._ascii_boundary_ok(text, idx, end, alias):
                    continue
                if self._path_or_url(text, idx, end):
                    continue
                # 更长的已登记目标词（如 config_client.py）优先于内部短别名。
                if any(
                    not (end <= p_start or idx >= p_end)
                    and p_term != rule.target
                    and (p_end - p_start) > (end - idx)
                    for p_start, p_end, p_term in literal_spans
                ):
                    continue
                if not self._alias_context_ok(
                    text, idx, end, alias, rule.target
                ):
                    continue
                if self._blacklisted(
                    text, idx, end, rule.target, blacklists, tokens, window
                ):
                    continue
                candidates.append((idx, end, rule.alias, rule.target))

        if not candidates:
            return text, []

        # 最长字面优先；同长度按左侧位置稳定选择，非重叠贪心。
        candidates.sort(key=lambda item: (-(item[1] - item[0]), item[0]))
        selected: List[Tuple[int, int, str, str]] = []
        for item in candidates:
            start, end = item[0], item[1]
            if any(
                not (end <= s[0] or start >= s[1]) for s in selected
            ):
                continue
            selected.append(item)

        if not selected:
            return text, []

        selected.sort(key=lambda item: item[0])
        pieces: List[str] = []
        last = 0
        matches: List[Tuple[str, str, float]] = []
        for start, end, alias, target in selected:
            pieces.append(text[last:start])
            pieces.append(target)
            matches.append((alias, target, 1.0))
            last = end
        pieces.append(text[last:])
        return "".join(pieces), matches

    def _literal_spans(self, text: str) -> List[Tuple[int, int, str]]:
        spans: List[Tuple[int, int, str]] = []
        for term in self.literal_targets:
            if not term:
                continue
            start = 0
            while True:
                idx = text.find(term, start)
                if idx < 0:
                    break
                spans.append((idx, idx + len(term), term))
                start = idx + 1
        return spans

    # ------------------------------------------------------------------
    # 分级纠错匹配
    # ------------------------------------------------------------------
    def find_matches(
        self, text: str
    ) -> Tuple[List[_Match], List[Tuple[str, str, float]]]:
        if not text:
            return [], []
        matches: List[_Match] = []
        similars: List[Tuple[str, str, float]] = []

        en_matches = self._find_english_matches(text)
        matches.extend(en_matches)

        zh_matches, zh_similars = self._find_zh_matches(text)
        matches.extend(zh_matches)
        similars.extend(zh_similars)
        return matches, similars

    def _find_english_matches(self, text: str) -> List[_Match]:
        found: List[_Match] = []

        # 1) 空格/大小写分词的普通英文技术词
        en_tokens = [
            (m.group(0), m.start(), m.end())
            for m in _EN_TOKEN_RE.finditer(text)
        ]
        if self._max_en_compact > 0 and en_tokens:
            for i in range(len(en_tokens)):
                parts: List[str] = []
                start = en_tokens[i][1]
                for j in range(i, len(en_tokens)):
                    if j > i:
                        gap = text[en_tokens[j - 1][2]:en_tokens[j][1]]
                        if not gap or any(ch not in " \t" for ch in gap):
                            break
                    parts.append(en_tokens[j][0])
                    compact = "".join(parts).lower()
                    compact = "".join(c for c in compact if c.isalnum())
                    if len(compact) > self._max_en_compact:
                        break
                    targets = self._en_compact.get(compact)
                    if not targets:
                        continue
                    end = en_tokens[j][2]
                    if not self._ascii_boundary_ok(
                        text, start, end, "a"
                    ):
                        continue
                    if self._path_or_url(text, start, end):
                        continue
                    source = text[start:end]
                    chosen = self._choose_english_target(
                        source, len(parts), targets
                    )
                    if chosen and chosen != source:
                        found.append(_Match(start, end, 1.0, chosen))

        # 2) 带符号/空格/点号的目标词（如 C++、Agents.md、process queue）
        for pattern, target, distinctive in self._en_patterns:
            for match in pattern.finditer(text):
                start, end = match.start(), match.end()
                source = match.group(0)
                if source == target:
                    continue
                if not distinctive and source.lower() == target.lower():
                    continue
                if self._path_or_url(text, start, end):
                    continue
                found.append(_Match(start, end, 1.0, target))

        # 去掉同一区间重复命中，长区间/高优先级在前。
        unique: Dict[Tuple[int, int, str], _Match] = {}
        for item in found:
            unique[(item.start, item.end, item.target)] = item
        result = sorted(
            unique.values(),
            key=lambda item: (-(item.end - item.start), item.start),
        )
        selected: List[_Match] = []
        for item in result:
            if any(
                not (item.end <= s.start or item.start >= s.end)
                for s in selected
            ):
                continue
            selected.append(item)
        return selected

    def _choose_english_target(
        self, source: str, token_count: int, targets: Sequence[str]
    ) -> Optional[str]:
        if source in targets:
            return None  # 已经正确
        if len(targets) > 1:
            # 多个同一压平形式（例如 session / Session）时不擅自选。
            return None
        target = targets[0]
        distinctive = target in self._en_distinctive
        if token_count == 1:
            # 单 token 只允许大小写规范化，且必须是技术性目标。
            if not distinctive:
                return None
            if source.lower() != target.lower():
                return None
            return target
        # 多 token 合并：只允许技术性目标，避免把普通英文短语粘连。
        if not distinctive:
            return None
        if _compact_ascii(source) != _compact_ascii(target):
            return None
        return target

    @staticmethod
    def _fuzzy_context_ok(
        text: str, start: int, end: int, source: str, target: str
    ) -> bool:
        # 行为数与“行为数据/行为数量”等词前缀冲突，必须看后一个字的局部语境。
        if target == "行为树" and source == "行为数":
            following = text[end:end + 1]
            if following and following in _BEHAVIOR_COUNT_FOLLOWING:
                return False
        return True

    def _find_zh_matches(
        self, text: str
    ) -> Tuple[List[_Match], List[Tuple[str, str, float]]]:
        if not self._zh_by_key or not self._zh_lengths:
            return [], []
        n = len(text)
        char_keys: List[Optional[Tuple[str, ...]]] = [None] * n
        for idx, ch in enumerate(text):
            if _is_cjk_char(ch):
                char_keys[idx] = self._char_zh_key(ch)

        matches: List[_Match] = []
        similars: List[Tuple[str, str, float]] = []
        max_len = max(self._zh_lengths)
        for start in range(n):
            if char_keys[start] is None:
                continue
            key_parts: List[str] = []
            for length in range(1, min(max_len, n - start) + 1):
                pos = start + length - 1
                ck = char_keys[pos]
                if ck is None:
                    break
                key_parts.extend(ck)
                if length not in self._zh_lengths:
                    continue
                candidates = self._zh_by_key.get(tuple(key_parts))
                if not candidates:
                    continue
                source = text[start:start + length]
                passing: List[_ZhTarget] = []
                for candidate in candidates:
                    if candidate.length != length:
                        continue
                    if candidate.target == source:
                        continue
                    same = sum(
                        1 for a, b in zip(source, candidate.target) if a == b
                    )
                    # 至少大部分字相同；3 字尤其严格：最多错 1 字。
                    if same <= length // 2:
                        continue
                    if length == 3 and same < 2:
                        continue
                    passing.append(candidate)
                # 同一音素与上下文只接受唯一候选。
                if len(passing) != 1:
                    continue
                target = passing[0].target
                if self._path_or_url(text, start, start + length):
                    continue
                if not self._fuzzy_context_ok(
                    text, start, start + length, source, target
                ):
                    continue
                same = sum(
                    1 for a, b in zip(source, target) if a == b
                )
                ratio = same / length
                # 分级分数：3 字严格档 0.90，4 字以上 0.95，别名/英文精确档 1.0。
                score = 0.90 if length == 3 else 0.95
                matches.append(_Match(start, start + length, score, target))
                similars.append((source, target, round(ratio, 3)))

        # 同一目标多处命中全部保留；重叠由 resolve 阶段统一处理。
        dedup: Dict[Tuple[int, int, str], _Match] = {}
        for item in matches:
            dedup[(item.start, item.end, item.target)] = item
        return list(dedup.values()), similars
