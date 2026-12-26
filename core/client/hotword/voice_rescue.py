# coding: utf-8
"""弱证据热词的声学确认救援。

只在候选词已登记为目标词、存在对应发音模板且局部文本安全时，
才调用 ``voice_match.score`` 做声学确认；没有声学证据或模块异常时保持原文本。
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np


DEFAULT_THRESHOLD = 0.8
# 实测校准后的按词阈值；未列出的词用默认 0.8。
WORD_THRESHOLDS: Dict[str, float] = {
    "子agent": 0.80,
    "主agent": 0.72,
    "design": 0.66,
    "SVN": 0.74,
}
THRESHOLDS = WORD_THRESHOLDS

DEFAULT_RADIUS = 0.22
# 短句里文字位置对音频时间中心的估计更不可靠，适当放宽搜索半径。
SHORT_CJK_COUNT = 6
SHORT_RADIUS = 0.42
MEDIUM_CJK_COUNT = 10
MEDIUM_RADIUS = 0.30

MAX_CANDIDATES_PER_TARGET = 3
MAX_ACOUSTIC_CHECKS = 8
MAX_TEMPLATES_PER_TARGET = 4

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_PATH_CHARS = frozenset("/\\:@=?&#$")
_TAIL_SUFFIX_RE = re.compile(r"[ \t]*(?:去做|去干)")

_DESIGN_CONTEXT = ("留痕文件", "文档", "里面", "留痕")
# “点赞”容易误伤普通文本，只在明确的设计/文档语境（在/里面/留痕）下才改写。
_DESIGN_LIKE_CONTEXT = ("在", "里面", "留痕")
_SVN_CONTEXT = (
    "提交",
    "更新",
    "检出",
    "冲突",
    "版本库",
    "日志",
    "记录",
    "回滚",
    "仓库",
    "SVN",
    "svn",
)
_SVN_SKIP_FOLLOWING = frozenset("档学章本化字明艺献件")


@dataclass(frozen=True)
class _Candidate:
    target: str
    start: int
    end: int
    tail_consumed: bool = False

    @property
    def span(self) -> Tuple[int, int]:
        return self.start, self.end


def _cjk_count(text: str) -> int:
    return sum(1 for ch in text if _CJK_RE.match(ch))


def _is_cjk(ch: str) -> bool:
    return bool(ch) and _CJK_RE.match(ch) is not None


def _rough_center(text: str, start: int, end: int) -> float:
    """按候选在句中的汉字位置粗略估计音频归一化中心。"""
    cjk_positions = [idx for idx, ch in enumerate(text) if _CJK_RE.match(ch)]
    if not cjk_positions:
        length = max(1, len(text))
        return min(1.0, max(0.0, (start + end) / (2.0 * length)))

    inside = [idx for idx, pos in enumerate(cjk_positions) if start <= pos < end]
    total = len(cjk_positions)
    if inside:
        center_index = (inside[0] + inside[-1] + 1) / 2.0
    else:
        # 纯英文/数字候选（如 SBN、dictan）按它前后已有的汉字数占位。
        before = sum(1 for pos in cjk_positions if pos < start)
        center_index = before + 0.5
    return min(1.0, max(0.0, center_index / float(total)))


def _rough_radius(text: str) -> float:
    """长句默认 0.22，短句逐级放宽。"""
    count = _cjk_count(text)
    if count == 0:
        count = len(text.strip())
    if count <= SHORT_CJK_COUNT:
        return SHORT_RADIUS
    if count <= MEDIUM_CJK_COUNT:
        return MEDIUM_RADIUS
    return DEFAULT_RADIUS


def _threshold_for(target: str) -> float:
    try:
        return float(WORD_THRESHOLDS.get(target, DEFAULT_THRESHOLD))
    except (TypeError, ValueError):
        return DEFAULT_THRESHOLD


def _is_path_like(text: str, start: int, end: int) -> bool:
    """匹配片段处在路径/URL/标识符样式的非空白片段中时跳过。"""
    seg_start = start
    while seg_start > 0 and not text[seg_start - 1].isspace():
        seg_start -= 1
    seg_end = end
    while seg_end < len(text) and not text[seg_end].isspace():
        seg_end += 1
    segment = text[seg_start:seg_end]
    if any(ch in _PATH_CHARS for ch in segment):
        return True
    if "." in segment and re.search(r"[A-Za-z0-9_]\.[A-Za-z0-9_]", segment):
        return True
    # ASCII 标识符相邻边界：foo_SBN、SBN2、SBN-test 等保持原样。
    if start > 0 and (text[start - 1].isascii() and (
        text[start - 1].isalnum() or text[start - 1] in "_.$-"
    )):
        return True
    if end < len(text) and (text[end].isascii() and (
        text[end].isalnum() or text[end] in "_.$-"
    )):
        return True
    return False


def _has_local_context(
    text: str, start: int, end: int, keywords: Sequence[str], radius: int = 24
) -> bool:
    window = text[max(0, start - radius):min(len(text), end + radius)]
    return any(keyword in window for keyword in keywords)


def _design_context_ok(
    text: str, start: int, end: int, alias_text: str = ""
) -> bool:
    if alias_text == "点赞":
        return _has_local_context(text, start, end, _DESIGN_LIKE_CONTEXT)
    return _has_local_context(text, start, end, _DESIGN_CONTEXT)


def _svn_context_ok(text: str, start: int, end: int, alias_text: str) -> bool:
    """SVN 候选保护公司名/文档等误伤，单独词与空白后的中文仍可确认。"""
    if alias_text.upper().startswith("SBN"):
        raw_after = text[end:]
        had_space = bool(raw_after) and raw_after[0] in " \t"
        rest = raw_after.lstrip(" \t")
        if rest.startswith("的"):
            rest = rest[1:].lstrip(" \t")
        if rest.startswith(("公司", "集团", "企业", "品牌", "组织", "机构", "团队")):
            return False
        if rest and _is_cjk(rest[0]):
            # 与后文有空白分隔（如“SBN 它”）视为独立词，不再要求紧跟语境词。
            if had_space:
                return True
            if not any(rest.startswith(word) for word in _SVN_CONTEXT if word not in ("SVN", "svn")):
                return False
        return True
    if alias_text.upper().startswith("S") and "文" in alias_text:
        following = text[end:end + 1]
        if following and following in _SVN_SKIP_FOLLOWING:
            return False
    return True


def _compile_alias(
    body: str,
    *,
    allow_extra_tail: bool = False,
    flags: int = 0,
) -> re.Pattern:
    if allow_extra_tail:
        body = body + r"(?:头(?=" + _TAIL_SUFFIX_RE.pattern + r"))?"
    return re.compile(body, flags)


# (目标词, 正向别名正则, 是否允许额外尾部的“头”, 正则 flags)
# 尾部“头”只在后接“去做/去干”时随别名一并消费。
_ALIAS_DEFS: Tuple[Tuple[str, str, bool, int], ...] = (
    # 子agent
    ("子agent", r"[Zz][ \t]*一群", True, 0),
    ("子agent", r"字眼群", True, 0),
    ("子agent", r"职业群", True, 0),
    ("子agent", r"职业头", False, 0),
    ("子agent", r"自拍镜头", False, 0),
    ("子agent", r"子一群", True, 0),
    ("子agent", r"子眼群", True, 0),
    # 主agent
    ("主agent", r"做安全头", False, 0),
    ("主agent", r"做眼群头", False, 0),
    ("主agent", r"主镜头", False, 0),
    # design
    ("design", r"叠字案", True, 0),
    ("design", r"提案", True, 0),
    ("design", r"dictan", True, re.IGNORECASE),
    ("design", r"DZAN", True, re.IGNORECASE),
    ("design", r"点赞", True, 0),
    # SVN
    ("SVN", r"SBN", False, re.IGNORECASE),
    ("SVN", r"[Ss][ \t]*文", False, 0),
)


def _aliases_for_target(target: str) -> List[Tuple[re.Pattern, str]]:
    return [
        (_compile_alias(body, allow_extra_tail=tail, flags=flags), target)
        for name, body, tail, flags in _ALIAS_DEFS
        if name == target
    ]


_ALIAS_CACHE: Dict[str, List[Tuple[re.Pattern, str]]] = {
    target: _aliases_for_target(target)
    for target in {item[0] for item in _ALIAS_DEFS}
}


def templates_by_target(templates) -> Dict[str, List[np.ndarray]]:
    """按目标词分组模板，支持同词的 #2、#3 等多样本后缀。"""
    grouped: Dict[str, List[np.ndarray]] = {}
    if not isinstance(templates, dict):
        return grouped
    for key, value in templates.items():
        if not isinstance(key, str) or value is None:
            continue
        base = key.split("#", 1)[0]
        if not base:
            continue
        grouped.setdefault(base, []).append(value)
    for values in grouped.values():
        values.sort(key=lambda item: getattr(item, "shape", (0, 0))[0])
    return grouped


def _templates_for_target(grouped: Dict[str, List[np.ndarray]], target: str):
    values = grouped.get(target) or []
    return values[:MAX_TEMPLATES_PER_TARGET]


def _valid_features(features_array) -> bool:
    if features_array is None:
        return False
    if isinstance(features_array, np.ndarray):
        if features_array.ndim != 2 or features_array.shape[0] <= 0:
            return False
    return True


def _match_score(features_array, template, center: float, radius: float) -> float:
    from core.client.audio import voice_match  # 延迟导入，模块异常时降级

    result = voice_match.score(
        features_array, template, center=center, radius=radius
    )
    if isinstance(result, (tuple, list)) and result:
        value = float(result[0])
        if np.isfinite(value):
            return min(1.0, max(0.0, value))
    return 0.0


def _apply_replacements(text: str, replacements: List[Tuple[int, int, str]]) -> str:
    if not replacements:
        return text
    pieces: List[str] = []
    last = 0
    for start, end, repl in sorted(replacements, key=lambda item: item[0]):
        if start < last:
            continue
        pieces.append(text[last:start])
        pieces.append(repl)
        last = end
    pieces.append(text[last:])
    return "".join(pieces)


def _collect_candidates(text: str) -> List[_Candidate]:
    matches: Dict[Tuple[int, int, str], _Candidate] = {}
    for target in _ALIAS_CACHE:
        for pattern, _ in _ALIAS_CACHE[target]:
            for match in pattern.finditer(text):
                start, end = match.start(), match.end()
                if start >= end or _is_path_like(text, start, end):
                    continue
                if target == "design" and not _design_context_ok(
                    text, start, end, match.group(0)
                ):
                    continue
                if target == "SVN" and not _svn_context_ok(
                    text, start, end, match.group(0)
                ):
                    continue
                key = (start, end, target)
                if key not in matches:
                    matches[key] = _Candidate(target, start, end)
    result = list(matches.values())
    # 同起点时更长的候选优先，避免“主镜头”被更短候选抢占。
    result.sort(key=lambda item: (item.start, -(item.end - item.start), item.target))
    return result


def rescue(
    text: str,
    terms: Iterable[str],
    features_array,
    templates,
) -> str:
    """对原始 ASR 文本中的弱证据候选做声学确认并保守替换。

    固定签名：``rescue(text, terms, features_array, templates)``。
    只替换已登记在 ``terms`` 且存在模板、局部上下文安全、声学分数达到阈值的候选。
    任何模块/数组异常都返回原文本。
    """
    if not isinstance(text, str) or not text:
        return text
    try:
        if not _valid_features(features_array):
            return text
        if terms is None:
            term_set = set()
        else:
            try:
                term_set = {
                    term for term in terms
                    if isinstance(term, str) and term
                }
            except TypeError:
                return text
        if not term_set:
            return text
        grouped = templates_by_target(templates)
        if not grouped:
            return text

        candidates = [
            item
            for item in _collect_candidates(text)
            if item.target in term_set and grouped.get(item.target)
        ]
        if not candidates:
            return text

        replacements: List[Tuple[int, int, str]] = []
        accepted_spans: List[Tuple[int, int]] = []
        checks_per_target: Dict[str, int] = {}
        total_checks = 0

        for candidate in candidates:
            if any(
                not (candidate.end <= s or candidate.start >= e)
                for s, e in accepted_spans
            ):
                continue
            if total_checks >= MAX_ACOUSTIC_CHECKS:
                break
            used = checks_per_target.get(candidate.target, 0)
            if used >= MAX_CANDIDATES_PER_TARGET:
                continue

            checks_per_target[candidate.target] = used + 1
            total_checks += 1
            center = _rough_center(text, candidate.start, candidate.end)
            radius = _rough_radius(text)
            threshold = _threshold_for(candidate.target)
            best = 0.0
            for template in _templates_for_target(grouped, candidate.target):
                try:
                    value = _match_score(
                        features_array, template, center, radius
                    )
                except Exception:
                    value = 0.0
                if value > best:
                    best = value
                # 同词多模板时一旦达标立即停止，避免无谓的重复计算。
                if best >= threshold:
                    break
            if best < threshold:
                continue

            replacement = candidate.target
            if (
                replacement == "SVN"
                and candidate.end < len(text)
                and not text[candidate.end].isspace()
                and _is_cjk(text[candidate.end])
            ):
                replacement = "SVN "
            replacements.append((candidate.start, candidate.end, replacement))
            accepted_spans.append((candidate.start, candidate.end))

        return _apply_replacements(text, replacements)
    except Exception:
        return text


# ---------------------------------------------------------------------------
# 模板缓存：文件 mtime/size 变化时刷新
# ---------------------------------------------------------------------------

_template_lock = threading.RLock()
_templates_cache: Dict[str, np.ndarray] = {}
_templates_signature = None


def _voice_match_module():
    try:
        from core.client.audio import voice_match
        return voice_match
    except Exception:
        return None


def _template_source_path(module=None) -> Optional[Path]:
    module = module or _voice_match_module()
    if module is None:
        return None
    try:
        rel = getattr(module, "TEMPLATES_PATH", None)
        if rel is None:
            rel = getattr(
                module,
                "TEMPLATES_RELPATH",
                Path("logs") / "voice-templates.npz",
            )
        if callable(rel):
            rel = rel()
        root = getattr(module, "ROOT_DIR", None)
        if root is None:
            try:
                from core.runtime_settings import ROOT_DIR as root
            except Exception:
                root = Path(__file__).resolve().parents[3]
        path = Path(rel)
        if not path.is_absolute():
            path = Path(root) / path
        return path
    except Exception:
        return None


def _template_signature_for(path: Optional[Path]):
    if path is None:
        return ("none",)
    try:
        stat = path.stat()
        return (str(path), int(stat.st_mtime_ns), int(stat.st_size))
    except OSError:
        return ("missing", str(path))


def load_templates_cached() -> Dict[str, np.ndarray]:
    """加载模板并缓存；模板文件 mtime 或大小变化时重新读取。"""
    global _templates_cache, _templates_signature
    module = _voice_match_module()
    if module is None:
        return {}
    path = _template_source_path(module)
    signature = _template_signature_for(path)
    with _template_lock:
        if signature == _templates_signature and _templates_cache is not None:
            return _templates_cache
        try:
            loaded = module.load_templates()
        except Exception:
            return {}
        if not isinstance(loaded, dict):
            loaded = {}
        _templates_cache = loaded
        _templates_signature = signature
        return _templates_cache


def reset_template_cache() -> None:
    """清空模板缓存（测试/资源清理用）。"""
    global _templates_cache, _templates_signature
    with _template_lock:
        _templates_cache = {}
        _templates_signature = None
