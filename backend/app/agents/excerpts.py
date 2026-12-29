"""Bound long observations without dropping the only error between healthy samples."""
from itertools import groupby
import re


_ALERT = re.compile(r'\b(?:error|fatal|panic|fail(?:ed|ure)?|timeout|exception|denied|warn(?:ing)?|oomkilled|[45]\d\d)\b'
                    r'|异常|失败|错误|超时|告警|未核实', re.I)


def excerpt(text: str, limit: int) -> str:
    """Keep the start, recent state and windows around the first and last anomalies."""
    if len(text) <= limit:
        return text
    lines = []
    for line, group in groupby(text.split('\n')):
        count = sum(1 for _ in group)
        lines.append(line if count == 1 else f'{line} [×{count}]')
    text = '\n'.join(lines)
    if len(text) <= limit:
        return text
    centers = [0]
    for match in _ALERT.finditer(text):
        if len(centers) == 3:
            centers.pop()
        centers.append(match.start())
    centers.append(len(text))
    gap = '\n…\n'
    width = (limit - (len(centers) - 1) * len(gap)) // len(centers)
    windows = []
    end = 0
    for center in centers:
        start = min(max(0, center - width // 2), len(text) - width)
        if start > end:
            windows.append(gap)
        windows.append(text[max(start, end):start + width])
        end = start + width
    return ''.join(windows)
