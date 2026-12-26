"""保守清理中文语音填充词，保留引号、代码、路径和固定词。"""
import re

_QUOTE = re.compile(
    r"```.*?```|`[^`\n]*`|https?://[^\s，。！？；：)）]+"
    r"|/(?:[^\s，。！？；：,!?;:/\\]+/)*[^\s，。！？；：,!?;:/\\]+\.[A-Za-z0-9]{1,16}"
    r"|(?:[A-Za-z0-9._-]+[/\\])*[^\s，。！？；：,!?;:/\\]+\.[A-Za-z0-9]{1,16}"
    r"|[A-Za-z]:[\\/][^\s，。！？；：,.!?;:]*|\\\\[^\s，。！？；：]+"
    r"|“[^”\n]*”|‘[^’\n]*’|「[^」\n]*」|『[^』\n]*』"
    r'|"[^"\n]*"|\'[^\'\n]*\'', re.S)
_KEEP = ("语气词啊这个字", "语气词啊", "啊这个字", "啊哈", "啊呀", "啊哟", "嗯哼", "呃逆")
_RUN_AH = re.compile(r"[啊呃]+")
_RUN_UM = re.compile(r"(?<![\u4e00-\u9fffA-Za-z0-9])嗯+(?![\u4e00-\u9fffA-Za-z0-9])")
_STANDALONE_E = re.compile(r"(?<![\u4e00-\u9fffA-Za-z0-9])额(?![\u4e00-\u9fffA-Za-z0-9])")
_COMMA = re.compile(r"[，,](?:[ \t]*[，,])+")
_EDGE_COMMA = re.compile(
    r"^[ \t]*[，,][ \t]*|[ \t]*[，,][ \t]*(?=\r?\n|$)|[，,][ \t]*(?=[。！？；：!?;:.])"
    r"|(?<=[。！？.!?…])[，,][ \t]*",
    re.M)
_EDGE_SPACE = re.compile(r"^[ \t]+|[ \t]+$", re.M)
_SPACES = re.compile(r"[ \t]{2,}")
_PUNCT = set("，。！？、；：,.!?;:…—–-~～（）()[]【】《》〈〉「」『』“”‘’\"'`·/\\")
_SENT = "\ue000{}\ue001"


def _protect(text: str, pattern: re.Pattern, store: list[str]) -> str:
    def sub(match: re.Match) -> str:
        store.append(match.group(0))
        return _SENT.format(len(store) - 1)
    return pattern.sub(sub, text)


def _protect_words(text: str, store: list[str]) -> str:
    for word in _KEEP:
        if word in text:
            store.append(word)
            text = text.replace(word, _SENT.format(len(store) - 1))
    return text


def _restore(text: str, store: list[str]) -> str:
    for idx in range(len(store) - 1, -1, -1):
        text = text.replace(_SENT.format(idx), store[idx])
    return text


def clean_fillers(text: str) -> str:
    if not text:
        return ""
    store: list[str] = []
    s = _protect(text, _QUOTE, store)
    s = _protect_words(s, store)
    cleaned = _STANDALONE_E.sub("", _RUN_UM.sub("", _RUN_AH.sub("", s)))
    if cleaned == s:
        return text
    cleaned = _COMMA.sub("，", cleaned)
    cleaned = _EDGE_COMMA.sub("", cleaned)
    cleaned = _restore(cleaned, store)
    if all(ch in _PUNCT or ch.isspace() for ch in cleaned):
        return ""
    return cleaned
