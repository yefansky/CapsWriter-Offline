# coding: utf-8
"""基于局部上下文的轻量同音/近音候选排序器。

只接收正确词（2-12 个汉字），自动建立无调拼音、声母韵母和前缀索引。
``observe`` 只统计原文中正确词左右 1-3 字的局部前后缀频率，不保存句子，
也不读取任何日志或词库文件；内存通过有界字典控制，并对并发调用加锁。
``correct`` 用正确词本身与原文竞争，保留原句先验，证据不足或并列时拒绝修改。

另外支持通用词库短语自举：已登记长短语和其中一个正确短词时，若原文片段与长
短语整段完全同音、首部或尾部至少连续 2 个字与长短语完全一致、其余部分正好
是另一个已登记短词的完全同音，且候选唯一，则无需历史即可只改写那一段短词。
该过程可以穿过已登记正确词的保护区，但绝不改动任何已正确的字。
"""

from __future__ import annotations

import math
import threading
from collections import OrderedDict
from functools import lru_cache
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

from pypinyin import Style, pinyin


_MIN_TERM_LEN = 2
_MAX_TERM_LEN = 12
_CONTEXT_MAX = 3

# 短语自举：锚点至少连续一致的字数。
_MIN_ANCHOR = 2

# 平滑条件概率参数
_ALPHA = 0.5
_ORIGINAL_PRIOR = 0.35
_CONFIDENCE_MARGIN = 0.05
_MIN_SEPARATION = 0.1
_STRONG_CONTEXT_HITS = 2

# 与原文基线一致的中性概率：用于另一侧从未观察到的情形。
_UNSEEN_PROB = 0.5

# 短语自举提案的优先级低于有历史证据的普通提案。
_BOOTSTRAP_SCORE = -1e9

# 有界内存：局部上下文条目总数上限；超限时淘汰最久未更新的条目。
MAX_CONTEXT_ENTRIES = 10000
_MAX_CANDIDATES = 48

_CONTEXT_WEIGHTS = {1: 0.5, 2: 1.0, 3: 1.5}

# 常见的近音声母/韵母组（与项目既有模糊音规则保持一致）。
_INITIAL_GROUPS = (
    {"z", "zh"},
    {"c", "ch"},
    {"s", "sh"},
    {"l", "n"},
    {"f", "h"},
    {"p", "b"},
    {"p", "t"},
    {"t", "d"},
    {"k", "g"},
)
_FINAL_GROUPS = (
    {"an", "ang"},
    {"en", "eng"},
    {"in", "ing"},
    {"ian", "iang"},
    {"uan", "uang"},
    {"ai", "ei"},
    {"o", "uo"},
    {"e", "ie"},
)


def _build_substitutions(groups: Sequence[Set[str]]) -> Dict[str, Tuple[str, ...]]:
    table: Dict[str, Set[str]] = {}
    for group in groups:
        for item in group:
            table.setdefault(item, set()).update(group)
            table[item].discard(item)
    return {key: tuple(sorted(values)) for key, values in table.items()}


_NEAR_INITIALS = _build_substitutions(_INITIAL_GROUPS)
_NEAR_FINALS = _build_substitutions(_FINAL_GROUPS)


def _is_cjk(ch: str) -> bool:
    return "\u4e00" <= ch <= "\u9fff"


@lru_cache(maxsize=8192)
def _char_phonetics(ch: str) -> Optional[Tuple[str, str, str]]:
    """返回单字的 (无调拼音, 声母, 韵母)，非汉字或失败返回 None。"""
    if not ch or not _is_cjk(ch):
        return None
    try:
        full = pinyin(ch, style=Style.NORMAL, heteronym=False, errors="ignore")
        if not full or not full[0] or not full[0][0]:
            return None
        full_syl = full[0][0].lower()
        initials = pinyin(
            ch, style=Style.INITIALS, strict=False, heteronym=False, errors="ignore"
        )
        finals = pinyin(
            ch, style=Style.FINALS, strict=False, heteronym=False, errors="ignore"
        )
        ini = initials[0][0].lower() if initials and initials[0] else ""
        fin = finals[0][0].lower() if finals and finals[0] else ""
        return full_syl, ini, fin
    except Exception:
        return None


def _near_syllables(full: str, ini: str, fin: str) -> Set[str]:
    """生成与给定音节仅声母或韵母近似的有限音节集合。"""
    result: Set[str] = set()
    for alt_ini in _NEAR_INITIALS.get(ini, ()):
        candidate = alt_ini + fin
        if candidate and candidate != full:
            result.add(candidate)
    for alt_fin in _NEAR_FINALS.get(fin, ()):
        candidate = ini + alt_fin
        if candidate and candidate != full:
            result.add(candidate)
    return result


def _context_weight(length: int) -> float:
    return _CONTEXT_WEIGHTS.get(length, 1.5)


class ContextRanker:
    """基于局部前后缀命中频率的同音/近音候选排序器。"""

    def __init__(self, terms: Iterable[str]) -> None:
        self._lock = threading.RLock()
        self._terms: List[str] = []
        self._term_set: Set[str] = set()
        self._term_phonetics: Dict[
            str, Tuple[Tuple[str, ...], Tuple[Tuple[str, str], ...]]
        ] = {}
        self._full_index: Dict[Tuple[str, ...], List[str]] = {}
        self._if_index: Dict[Tuple[Tuple[str, str], ...], List[str]] = {}
        self._prefix_index: Dict[Tuple[int, Tuple[str, ...]], List[str]] = {}
        # 供短语自举使用的长短语完整拼音索引（至少一个锚点 + 一个短词长度）。
        self._long_full_index: Dict[Tuple[str, ...], List[str]] = {}
        self._trie: Dict = {}

        seen: Set[str] = set()
        for raw in terms:
            if not isinstance(raw, str):
                continue
            term = raw.strip()
            if (
                len(term) < _MIN_TERM_LEN
                or len(term) > _MAX_TERM_LEN
                or term in seen
                or not all(_is_cjk(ch) for ch in term)
            ):
                continue
            phonos = [_char_phonetics(ch) for ch in term]
            if any(item is None for item in phonos):
                continue
            seen.add(term)
            self._terms.append(term)
            self._term_set.add(term)

            full_key = tuple(item[0] for item in phonos)  # type: ignore[index]
            if_key = tuple((item[1], item[2]) for item in phonos)  # type: ignore[index]
            self._term_phonetics[term] = (full_key, if_key)
            self._full_index.setdefault(full_key, []).append(term)
            self._if_index.setdefault(if_key, []).append(term)
            if len(term) >= _MIN_ANCHOR + _MIN_TERM_LEN:
                self._long_full_index.setdefault(full_key, []).append(term)
            if len(term) >= 4:
                prefix_key = (len(term), full_key[:-1])
                self._prefix_index.setdefault(prefix_key, []).append(term)

            node = self._trie
            for ch in term:
                node = node.setdefault(ch, {})
            node[None] = term

        # 历史局部统计：键仅为 (正确词, 方向, 长度, 最多3字前后缀)，不含句子。
        self._term_hits: Dict[str, int] = {}
        # 每个正确词左右两侧是否被观察过（有界：最多 2 * len(terms) 项）。
        self._side_hits: Dict[Tuple[str, int], int] = {}
        self._context_counts: "OrderedDict[Tuple[str, int, int, str], int]" = (
            OrderedDict()
        )

    # ------------------------------------------------------------------
    # 观察：只统计原文中正确词的局部上下文
    # ------------------------------------------------------------------
    def observe(self, text: str) -> None:
        if not text or not self._terms:
            return
        matches = list(self._iter_term_matches(text))
        if not matches:
            return
        with self._lock:
            for start, end, term in matches:
                self._term_hits[term] = self._term_hits.get(term, 0) + 1
                left = text[max(0, start - _CONTEXT_MAX):start]
                right = text[end:end + _CONTEXT_MAX]
                left_len = min(_CONTEXT_MAX, len(left))
                right_len = min(_CONTEXT_MAX, len(right))
                if left_len:
                    self._side_hits[(term, 0)] = (
                        self._side_hits.get((term, 0), 0) + 1
                    )
                    for k in range(1, left_len + 1):
                        self._bump_context((term, 0, k, left[-k:]))
                if right_len:
                    self._side_hits[(term, 1)] = (
                        self._side_hits.get((term, 1), 0) + 1
                    )
                    for k in range(1, right_len + 1):
                        self._bump_context((term, 1, k, right[:k]))

    def _bump_context(self, key: Tuple[str, int, int, str]) -> None:
        counts = self._context_counts
        if key in counts:
            counts[key] += 1
            counts.move_to_end(key)
            return
        while len(counts) >= MAX_CONTEXT_ENTRIES:
            counts.popitem(last=False)
        counts[key] = 1

    # ------------------------------------------------------------------
    # 纠错：原文与正确词竞争
    # ------------------------------------------------------------------
    def correct(self, text: str) -> str:
        if not text or not self._terms:
            return text
        length = len(text)
        protected = bytearray(length)
        for start, end, _term in self._iter_term_matches(text):
            protected[start:end] = b"\x01" * (end - start)

        protected_prefix = [0] * (length + 1)
        running = 0
        for idx, flag in enumerate(protected):
            running += flag
            protected_prefix[idx + 1] = running

        proposals: List[Tuple[int, int, str, float]] = []
        with self._lock:
            for run_start, run_end in self._cjk_runs(text):
                phonos = [_char_phonetics(ch) for ch in text[run_start:run_end]]
                for pos in range(run_start, run_end - 1):
                    offset = pos - run_start
                    max_len = min(_MAX_TERM_LEN, run_end - pos)
                    full_list: List[str] = []
                    if_list: List[Tuple[str, str]] = []
                    span_phonos: List[Tuple[str, str, str]] = []
                    for span_len in range(1, max_len + 1):
                        info = phonos[offset + span_len - 1]
                        if info is None:
                            break
                        full_list.append(info[0])
                        if_list.append((info[1], info[2]))
                        span_phonos.append(info)
                        if span_len < _MIN_TERM_LEN:
                            continue
                        end = pos + span_len
                        segment = text[pos:end]
                        if segment in self._term_set:
                            continue
                        if self._token_is_protected(text, pos, end):
                            continue
                        full_key = tuple(full_list)
                        if_key = tuple(if_list)
                        has_protected = (
                            protected_prefix[end] - protected_prefix[pos] > 0
                        )
                        proposal_made = False
                        if not has_protected:
                            candidates = self._lookup_candidates(
                                full_key, if_key, span_phonos
                            )
                            if candidates:
                                proposal = self._rank_span(
                                    text, pos, end, segment, candidates
                                )
                                if proposal is not None:
                                    term, score = proposal
                                    proposals.append((pos, end, term, score))
                                    proposal_made = True
                        if not proposal_made:
                            # 短语自举允许穿过已知正确子串，但只改未受保护的那一段。
                            boot = self._bootstrap_span(
                                segment, full_key, pos, protected_prefix
                            )
                            if boot is not None:
                                boot_start, boot_end, boot_term = boot
                                proposals.append(
                                    (
                                        pos + boot_start,
                                        pos + boot_end,
                                        boot_term,
                                        _BOOTSTRAP_SCORE,
                                    )
                                )

        if not proposals:
            return text

        # 长词优先，其次靠前，避免把一个普通词截成更短的片段。
        proposals.sort(key=lambda item: (-(item[1] - item[0]), item[0], -item[3]))
        selected: List[Tuple[int, int, str]] = []
        occupied = bytearray(length)
        for start, end, term, _score in proposals:
            if any(occupied[start:end]):
                continue
            occupied[start:end] = b"\x01" * (end - start)
            selected.append((start, end, term))

        if not selected:
            return text
        selected.sort(key=lambda item: item[0])
        pieces: List[str] = []
        last = 0
        for start, end, term in selected:
            pieces.append(text[last:start])
            pieces.append(term)
            last = end
        pieces.append(text[last:])
        return "".join(pieces)

    # ------------------------------------------------------------------
    # 通用词库短语自举
    # ------------------------------------------------------------------
    def _bootstrap_span(
        self,
        segment: str,
        full_key: Tuple[str, ...],
        base: int,
        protected_prefix: Sequence[int],
    ) -> Optional[Tuple[int, int, str]]:
        """原文片段与已登记长短语全同音时，尝试只替换其中一段已登记短词。"""
        length = len(segment)
        if length < _MIN_ANCHOR + _MIN_TERM_LEN:
            return None
        long_terms = self._long_full_index.get(full_key)
        if not long_terms:
            return None

        found: Set[Tuple[int, int, str]] = set()
        for long_term in long_terms:
            if long_term == segment:
                continue
            # 前缀锚点：开头至少连续 2 字一致，剩余部分查已登记短词。
            for anchor_len in range(_MIN_ANCHOR, length - _MIN_TERM_LEN + 1):
                if segment[:anchor_len] != long_term[:anchor_len]:
                    break
                for short in self._full_index.get(full_key[anchor_len:], ()):
                    found.add((anchor_len, length, short))
            # 后缀锚点：结尾至少连续 2 字一致，剩余部分查已登记短词。
            for anchor_len in range(_MIN_ANCHOR, length - _MIN_TERM_LEN + 1):
                cut = length - anchor_len
                if segment[cut:] != long_term[cut:]:
                    break
                for short in self._full_index.get(full_key[:cut], ()):
                    found.add((0, cut, short))

        if len(found) != 1:
            return None
        comp_start, comp_end, short = next(iter(found))
        if len(short) != comp_end - comp_start:
            return None
        if short == segment[comp_start:comp_end]:
            return None
        # 可以穿过保护区，但绝不能改动任何已正确（受保护）的字。
        if protected_prefix[base + comp_end] - protected_prefix[base + comp_start] > 0:
            return None
        return comp_start, comp_end, short

    # ------------------------------------------------------------------
    # 候选生成与打分
    # ------------------------------------------------------------------
    def _lookup_candidates(
        self,
        full_key: Tuple[str, ...],
        if_key: Tuple[Tuple[str, str], ...],
        phonos: Sequence[Tuple[str, str, str]],
    ) -> List[Tuple[str, bool]]:
        """返回有限个 (候选词, 是否近音) 对。"""
        length = len(full_key)
        exact: Dict[str, None] = {}
        for term in self._full_index.get(full_key, ()):
            exact[term] = None
        for term in self._if_index.get(if_key, ()):
            exact[term] = None

        near: Dict[str, None] = {}
        if length <= 3:
            for index, (full_syl, ini, fin) in enumerate(phonos):
                for alt in _near_syllables(full_syl, ini, fin):
                    alt_key = (
                        full_key[:index] + (alt,) + full_key[index + 1:]
                    )
                    for term in self._full_index.get(alt_key, ()):
                        if term not in exact:
                            near[term] = None
                if len(near) >= _MAX_CANDIDATES:
                    break
        else:
            prefix_terms = self._prefix_index.get((length, full_key[:-1]), ())
            if prefix_terms:
                last_full, last_ini, last_fin = phonos[-1]
                last_alts = _near_syllables(last_full, last_ini, last_fin)
                if last_alts:
                    for term in prefix_terms:
                        if term in exact:
                            continue
                        term_full, _ = self._term_phonetics[term]
                        if term_full[-1] in last_alts:
                            near[term] = None
                        if len(near) >= _MAX_CANDIDATES:
                            break

        result: List[Tuple[str, bool]] = []
        for term in exact:
            result.append((term, False))
            if len(result) >= _MAX_CANDIDATES:
                return result
        for term in near:
            result.append((term, True))
            if len(result) >= _MAX_CANDIDATES:
                break
        return result

    def _rank_span(
        self,
        text: str,
        start: int,
        end: int,
        segment: str,
        candidates: Sequence[Tuple[str, bool]],
    ) -> Optional[Tuple[str, float]]:
        left = text[max(0, start - _CONTEXT_MAX):start]
        right = text[end:end + _CONTEXT_MAX]
        baseline = self._original_score(left, right)

        best_term: Optional[str] = None
        best_score = -math.inf
        second_score = -math.inf

        for term, is_near in candidates:
            if term == segment:
                continue
            score, max_hits = self._candidate_score(term, left, right)
            # 短同音或任何近音必须由重复出现过的强上下文支撑。
            if (is_near or len(term) <= 3) and max_hits < _STRONG_CONTEXT_HITS:
                continue
            if score > best_score:
                second_score = best_score
                best_score = score
                best_term = term
            elif score > second_score:
                second_score = score

        if best_term is None:
            return None
        if best_score <= baseline + _ORIGINAL_PRIOR + _CONFIDENCE_MARGIN:
            return None
        if second_score != -math.inf and best_score - second_score < _MIN_SEPARATION:
            return None
        return best_term, best_score

    def _candidate_score(
        self, term: str, left: str, right: str
    ) -> Tuple[float, int]:
        total = self._term_hits.get(term, 0)
        denominator = total + _ALPHA * 2.0
        score = 0.0
        max_hits = 0
        pieces: List[Tuple[int, int, int]] = []
        side_max = [0, 0]
        for side, context in ((0, left), (1, right)):
            limit = min(_CONTEXT_MAX, len(context))
            for k in range(1, limit + 1):
                piece = context[-k:] if side == 0 else context[:k]
                count = self._context_counts.get((term, side, k, piece), 0)
                if count > max_hits:
                    max_hits = count
                if count > side_max[side]:
                    side_max[side] = count
                pieces.append((side, k, count))

        # 一侧多次稳定命中而另一侧从未被观察时，未观察侧使用与原文基线
        # 一致的中性概率，避免被 0.5 平滑分母压低而永远无法命中。
        neutral_sides: Set[int] = set()
        if self._side_hits.get((term, 0), 0) == 0 and (
            side_max[1] >= _STRONG_CONTEXT_HITS
        ):
            neutral_sides.add(0)
        if self._side_hits.get((term, 1), 0) == 0 and (
            side_max[0] >= _STRONG_CONTEXT_HITS
        ):
            neutral_sides.add(1)

        for side, k, count in pieces:
            if count == 0 and side in neutral_sides:
                probability = _UNSEEN_PROB
            else:
                probability = (count + _ALPHA) / denominator
            score += _context_weight(k) * math.log(probability)
        return score, max_hits

    @staticmethod
    def _original_score(left: str, right: str) -> float:
        """原文未命中任何历史上下文时的平滑基线。"""
        score = 0.0
        baseline_p = _ALPHA / (_ALPHA * 2.0)
        for context in (left, right):
            limit = min(_CONTEXT_MAX, len(context))
            for k in range(1, limit + 1):
                score += _context_weight(k) * math.log(baseline_p)
        return score

    # ------------------------------------------------------------------
    # 文本扫描与保护区
    # ------------------------------------------------------------------
    def _iter_term_matches(self, text: str):
        """从左到右按最长匹配返回正确词的原文出现区间（不重叠）。"""
        if not text or not self._terms:
            return
        n = len(text)
        i = 0
        while i < n:
            node = self._trie
            j = i
            best_end = -1
            best_term = None
            while j < n and j - i < _MAX_TERM_LEN:
                node = node.get(text[j])
                if node is None:
                    break
                j += 1
                terminal = node.get(None)
                if terminal is not None:
                    best_end = j
                    best_term = terminal
            if best_term is not None:
                yield i, best_end, best_term
                i = best_end
            else:
                i += 1

    @staticmethod
    def _cjk_runs(text: str):
        i = 0
        n = len(text)
        while i < n:
            if not _is_cjk(text[i]):
                i += 1
                continue
            start = i
            while i < n and _is_cjk(text[i]):
                i += 1
            yield start, i

    @staticmethod
    def _token_is_protected(text: str, start: int, end: int) -> bool:
        """含英文/数字/路径分隔符的非空白片段整体受保护，不改写其中汉字。"""
        left = start
        while left > 0 and not text[left - 1].isspace():
            left -= 1
        right = end
        n = len(text)
        while right < n and not text[right].isspace():
            right += 1
        for ch in text[left:right]:
            if ch in "/\\:":
                return True
            if ch.isascii() and ch.isalnum():
                return True
        return False
