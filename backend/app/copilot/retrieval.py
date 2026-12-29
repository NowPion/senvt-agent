"""Local retrieval over confirmed case topics. No external model or raw evidence index."""
from dataclasses import dataclass
from math import sqrt
import re
from unicodedata import normalize


# Canonicalize symptoms, not just asset names. A word like “容器” alone is not a diagnosis.
_PATTERNS = {
    'disk': r'磁盘|硬盘|根分区|盘符|文件系统|(?a:\bdisk\b)|no space left on device',
    'inode': r'(?a:\binodes?\b)|索引节点',
    'memory': r'内存|(?a:\b(?:memory|oom(?:killed)?)\b)|out of memory',
    'container': r'容器|(?a:\b(?:docker|pods?|container|crashloopbackoff)\b)',
    'connection': r'连接(?:数|池)?|(?a:\bconnections?\b)',
    'database': r'数据库|(?a:\b(?:postgres(?:ql)?|mysql|redis|database)\b)',
    'http': r'接口|网关|(?a:\b(?:https?|api)\b)',
    'dns': r'域名|(?a:\bdns\b)|name resolution',
    'full': r'耗尽|用尽|用光|爆满|已满|快满|占满|上限|超限|不足|空间告警|容量告警|空间紧张|不够|无剩余|'
            r'no space left on device|too many connections|out of memory|(?a:\b(?:oom(?:killed)?|enospc)\b)',
    'loop': r'(?:反复|不断|一直|频繁|循环|多次|不停).{0,5}重启|crashloopbackoff|restart loop',
    'timeout': r'超时|timed?\s*out',
    'resolve': r'无法解析|解析(?:失败|不出|不了|错误)|name resolution|nxdomain',
    'refused': r'拒绝连接|连接被拒|connection refused',
}
_TERMS = {name: re.compile(pattern) for name, pattern in _PATTERNS.items()}
_STATUS = re.compile(r'(?<![a-z0-9_])(?:https?\s*)?([45]\d{2})(?![a-z0-9_])')
_GENERIC = re.compile('告警|报警|异常|故障|问题|排查|检查|请问|帮我|服务|怎么办|一下|出现|发生')
_TOKEN = re.compile(r'[a-z][a-z0-9_.-]*|[\u3400-\u9fff]{2,}')
_SYMPTOMS = {'full', 'loop', 'timeout', 'resolve', 'refused'}


def normalized(text):
    return ' '.join(normalize('NFKC', text).casefold().split())


def matches(topic, goal):
    if topic not in goal:
        return None
    left = r'(?<![a-z0-9_])' if topic[0].isascii() else ''
    right = r'(?![a-z0-9_])' if topic[-1].isascii() else ''
    return re.search(left + re.escape(topic) + right, goal)


def _tokens(text):
    for word in _TOKEN.findall(_GENERIC.sub(' ', text)):
        if word.isascii():
            yield word
        else:
            for i in range(len(word) - 1):
                yield word[i:i + 2]


@dataclass(frozen=True)
class Symptoms:
    text: str
    concepts: set[str]
    status: set[str]
    words: set[str]

    @classmethod
    def parse(cls, text):
        text = normalized(text)
        concepts = {key for key, pattern in _TERMS.items() if pattern.search(text)}
        status_text = re.sub(r'(?:端口|port)\s*:?\s*\d+|(?<=[\d.\]]):\d+|\d+\s*(?:端口|ms|毫秒)', ' ', text)
        return cls(text, concepts, set(_STATUS.findall(status_text)), set(_tokens(text)))

    def similarity(self, topic):
        case = Symptoms.parse(topic)
        if case.status and not case.status & self.status:
            return 0
        specific = _GENERIC.sub(' ', case.text).strip()
        if not specific:
            return 0
        if matches(case.text, self.text):
            return 2
        if len(specific) >= 2 and matches(specific, self.text):
            return 1.9
        shared = self.concepts & case.concepts
        # Match the resource and the failure together. Never infer disk exhaustion from inode exhaustion.
        if 'inode' in self.concepts ^ case.concepts and 'disk' in shared:
            return 0
        overlap = len(self.words & case.words)
        lexical = overlap / sqrt(max(1, len(self.words) * len(case.words)))
        if case.status and (overlap or shared):
            return 1.5 + 0.3 * lexical
        if shared & _SYMPTOMS and shared - _SYMPTOMS:
            coverage = len(shared) / len(case.concepts)
            return 1 + 0.3 * coverage + 0.2 * lexical
        # Preserve less common symptoms not yet represented in the vocabulary.
        if overlap >= 3 and lexical >= 0.58 and not (case.concepts & _SYMPTOMS) - self.concepts:
            return lexical
        return 0
