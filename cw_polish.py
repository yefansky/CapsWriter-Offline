"""离线听写局部清理，只在白名单内删除，超出预算保留原文。"""
import re
from functools import lru_cache
from pathlib import Path
import sys

WORDS = sorted("变成 有个 我的 那种 这种 它是 它就 经常 这个 那个 我想 我们 可以 刚才 然后 就是 需要 可能 这里 因为 所以 但是 觉得 其实 应该 已经 现在 重新 帮我 一个是 我觉得 我想要".split(), key=len, reverse=True)
W = "|".join(map(re.escape, WORDS))
DUP = re.compile(
    r'(?!(?:可以[，,]?可以(?:[！!。？?]|$)))'
    r'(?!(?!(?:然后|就是|但是|所以|因为))(?:' + W + r')[，,])'
    r'(?P<w>(?:' + W + r'))(?:(?P=w)|[，,](?P=w))'
)

# 改口标记两侧须为同类的短语，保留标记外的上下文。
SEP = r"[ \t]*[，,][ \t]*(?:不对|哦不|说错了)[ \t]*[，,][ \t]*"
WEEK = r"(?<![下这上])(?:周|星期)[一二三四五六日天]"
QUALIFIED_WEEK = r"[下这上](?:周|星期)[一二三四五六日天]"
TODAY = r"(?:今天|明天|后天)"
DAY = r"(?:上午|下午|晚上)"
XING = "赵钱孙李周吴郑王冯陈褚卫蒋沈韩杨朱秦尤许何吕施张孔曹严华金魏陶姜戚谢邹喻柏水窦章云苏潘葛奚范彭郎鲁韦昌马苗凤花方俞任袁柳酆鲍史唐费廉岑薛雷贺倪汤滕殷罗毕郝邬安常乐于时傅皮卞齐康伍余元卜顾孟平黄和穆萧尹姚邵湛汪祁毛禹狄米贝明臧计伏成戴谈宋茅庞熊纪舒屈项祝董梁杜阮蓝闵席季麻强贾路娄危江童颜郭梅盛林刁钟徐邱骆高夏蔡田樊胡凌霍虞万支柯昝管卢莫经房裘缪干解应宗丁宣贲邓郁单杭洪包诸左石崔吉钮龚程嵇邢滑裴陆荣翁荀羊於惠甄曲家封芮羿储靳汲邴糜松井段富巫乌焦巴弓牧隗山谷车侯宓蓬全郗班仰秋仲伊宫宁仇栾暴甘钭厉戎祖武符刘景詹束龙叶幸司韶郜黎蓟薄印宿白怀蒲邰从鄂索咸籍赖卓蔺屠蒙池乔阴鬱胥能苍双闻莘党翟谭贡劳逄姬申扶堵冉宰郦雍却璩桑桂濮牛寿通边扈燕冀郏浦尚农温别庄晏柴瞿阎充慕连茹习宦艾鱼容向古易慎戈廖庾终暨居衡步都耿满弘匡国文寇广禄阙东欧殳沃利蔚越夔隆师巩厍聂晁勾敖融冷訾辛阚那简饶空曾毋沙乜养鞠须丰巢关蒯相查后荆红游竺权逯盖益桓公肖"
SEND = r"发给小[" + XING + r"]"
CATS = [QUALIFIED_WEEK, WEEK, TODAY, DAY, SEND]
CHANGE = [re.compile(rf"({p}){SEP}({p})") for p in CATS]
PROT = re.compile(r'(`[^`]*`|"[^"]*"|\'[^\']*\'|“[^”]*”|「[^」]*」|『[^』]*』|[A-Za-z]:[\\/][^\s，。！？；、]+|‘.*?’|https?://[^\s"\'`<>，。！？；、]+)')
DIRECT = [
    ("得得有", "得有"),
    ("我我觉得", "我觉得"),
    ("又又重新", "又重新"),
    ("说说错了", "说错了"),
    ("去去掉", "去掉"),
    ("把把文件", "把文件"),
    ("删删除", "删除"),
    ("应应应该", "应该"),
    ("但但大多", "但大多"),
    ("它它就是", "它就是"),
    ("肯肯定", "肯定"),
    ("变成图图像", "变成图像"),
    ("窗窗口", "窗口"),
    ("记记录", "记录"),
    ("都都是", "都是"),
    ("特特别", "特别"),
    ("其其实", "其实"),
    ("那那个", "那个"),
    ("路路径", "路径"),
    ("应应该", "应该"),
    ("去去除", "去除"),
    ("回回收站", "回收站"),
]


def _collapse_runs(s: str) -> str:
    # 仅折叠常见功能字的三连及以上，保留强调、应答和拟声词。
    c = "给把我你他她它这那然去又在就也都很的得地了着过和跟与及或而但要会能让被到想用"
    s = re.sub(rf"([{c}])\1{{2,}}", r"\1", s)
    s = re.sub(r"(?<!交)(?<!留)给给(?=[点个你我他])", "给", s)
    return s


def _fix(s):
    s = _collapse_runs(s)
    # 紧邻的主语和情态动词重启，仅接受原样复现且中间只有强调副词。
    s = re.sub(r"([我你他她它]们?)(想|要|会|能)\1(就是|其实|还是|只是)\2", r"\1\3\2", s)
    s = re.sub(r"(?<![优领祖先])先先(?=简单|直接|检查|确认|运行|处理|把|去|做|看|试)", "先", s)
    s = s.replace("录进录进去", "录进去")
    s = s.replace("整个文整个我", "整个我")
    for a, b in DIRECT:
        s = s.replace(a, b)

    for _ in range(2):
        s = DUP.sub(lambda m: m.group("w"), s)
    for _ in range(4):
        t = s
        for r in CHANGE:
            s = r.sub(r"\2", s)
        if s == t:
            break
    return s


@lru_cache(maxsize=1)
def _polish_words():
    paths = []
    mp = getattr(sys, "_MEIPASS", None)
    if mp:
        paths.append(Path(mp) / "core" / "polish_words.txt")
    paths.append(Path(__file__).resolve().parent / "core" / "polish_words.txt")
    if getattr(sys, "frozen", False):
        paths.append(Path(sys.executable).resolve().parent / "core" / "polish_words.txt")
    for p in paths:
        try:
            with p.open("r", encoding="utf-8") as f:
                return frozenset(x.strip() for x in f if x.strip())
        except (OSError, UnicodeError):
            continue
    return frozenset()


_KEEP_RE = re.compile(
    r"(?m)(?:^\s*(?:sudo|git|cd|ls|cat|python|pip|npm|node|docker|curl|wget|bash|sh|grep|sed|awk|chmod|mkdir|rm|cp|mv|echo|export|make|cmake)\b"
    r"|\b(?:def|class|function|const|let|var|struct|interface|enum|type|return|import|from)\b"
    r"|(?<![A-Za-z0-9_])[A-Za-z_][A-Za-z0-9_]*\s*[:=]\s*"
    r"|(?:^|\s)(?:main|master|dev|feat|fix|release)[/\w-]*\b"
    r"|\b[\w-]+\.(?:py|js|ts|tsx|jsx|go|rs|java|c|cpp|h|json|yml|yaml|toml|md|txt|sh)\b"
    r"|[{};]|==|!=|:=|&&|\|\|)"
)

# 只处理局部重启。保留完整词、量词、拟声词、叠词与条件。
_NOUN = re.compile(
    r"(日志|接口|字段|模块|目录|函数|变量|路径|进程|线程|窗口|程序|参数|按钮|文件|分支)\1(?!端|夹|名|器|库|号|表|类|化|型|包|集|站|群|管理|系统)"
)
_HALF = re.compile(r"([\u4e00-\u9fff]{3,6})[，,]?\1(?=[\u4e00-\u9fff])")
_DOUBLE = re.compile(r"(?=([\u4e00-\u9fff])\1([\u4e00-\u9fff]))")
_KEEP_CHAR = frozenset(
    "零一二三四五六七八九十百千万亿做以出不没无别莫未非否是到对好行能可要会有来去走看说听想试找玩吃喝睡等聊谈写读学练洗擦扫买卖开关拿放动摸拍打踢跳跑唱笑哭喊叫转摇晃推拉提抬哈呵嘿嘻砰咚哗沙嗡呜汪喵叽喳叮当滴嗒呼唰噼啪咕噜呱"
)
_LITERAL = re.compile(
    r"(?:标识符|字段名|函数名|变量名|分支名|文件名|路径为|命令行|[\\/]|(?:^|\s)\d+[.、]\s|[=<>]|\x60{3})"
)


def _clean_segment(s, words, stats):
    def half(m):
        a = m[1]
        if (
            a[-1] + s[m.end()] in words
            and a not in words
            and a[-2:] not in words
            and not re.search(r"[一二三四五六七八九十每个逐]", a)
            and not re.search(r"[不没非无别勿]", s[max(0, m.start() - 3) : m.start()])
        ):
            return a
        return m[0]

    # 三连仅处理后面能组成词的非叠词，避开连续的拟声和强调。
    def triple(m):
        x = m[1]
        if (
            x not in _KEEP_CHAR
            and x not in "喂嗯啊哎哦呀真太大小快慢棒冲赞零一二三四五六七八九十"
            and x + x not in words
            and (x + m[2] in words or s[m.end() : m.end() + 2] in words)
        ):
            return x
        return m[0]

    s = re.sub(r"([\u4e00-\u9fff])\1{2}(?=([\u4e00-\u9fff]))", triple, s)
    s = _HALF.sub(half, s)
    for _ in range(2):
        s = _NOUN.sub(r"\1", s)
    dels = set()
    for m in _DOUBLE.finditer(s):
        i = m.start()
        x, y = m.groups()
        if (
            x == y
            or x in _KEEP_CHAR
            or y in "的地得"
            or x + x in words
            or stats.get(x + x, 0) >= 8
        ):
            continue
        if i and (
            s[i - 1 : i + 1] in words
            or (stats.get(s[i - 1 : i + 1], 0) >= 3 and s[i - 1] not in "的了在把")
            or s[i - 1] in "一每逐" + x
        ):
            continue
        if (i >= 2 and s[i - 2] == s[i - 1]) or (i + 3 < len(s) and y == s[i + 3]):
            continue
        if any(w in words or stats.get(w, 0) >= 3 for w in (x + y, s[i + 1 : i + 4])):
            dels.add(i)
    return "".join(ch for j, ch in enumerate(s) if j not in dels) if dels else s


def polish(text: str, stats=None) -> str:
    if not text or len(text) > 4096 or _LITERAL.search(text) or _KEEP_RE.search(text):
        return text
    parts = PROT.split(text)
    for i in range(0, len(parts), 2):
        if re.search(r"""["'“”‘’「」『』\x60]""", parts[i]):
            return text
        parts[i] = _clean_segment(_fix(parts[i]), _polish_words(), stats or {})
    out = "".join(parts)
    it = iter(text)
    if (
        not out.strip()
        or len(text) - len(out) > max(8, len(text) // 5)
        or not all(c in it for c in out)
    ):
        return text
    return out
