"""本机工作树的只读静态分析，不导入待分析的模块。"""

import ast
import asyncio
import os
import re
import stat
from collections import Counter
from pathlib import Path

_ROOT = Path(__file__).absolute().parents[3]
_WEB = {'.ts', '.tsx', '.js', '.jsx', '.vue', '.css'}
_SCOPES = {
    'backend/app': ('后端服务', {'.py'}),
    'backend/tests': ('后端测试', {'.py'}),
    'frontend/src': ('前端界面', _WEB),
    'frontend/tests': ('前端测试', _WEB),
    'desktop/src-tauri/src': ('桌面端', {'.rs'}),
    'desktop/launcher': ('桌面启动页', {'.html', '.css', '.js'}),
}
_EXCLUDE = re.compile(
    r'secret|password|passwd|credential|token|private|api[_-]?key|keyfile|keypair|密钥|密码|凭据|generated|'
    r'(^|[._-])(env|keys?|pem|pfx|cert|id_(rsa|dsa|ecdsa|ed25519)|pb2|venv|__pycache__|node_modules|vendor|dist|'
    r'build|target|coverage|out|min|bundle|gen)([._-]|$)|\.d\.ts$', re.I,
)
_MAX_FILE = 128 * 1024
_MAX_BYTES = 16 * 1024 * 1024
_MAX_ENTRIES = 8000
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_BRANCHES = (ast.If, ast.IfExp, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler, ast.match_case)


async def analyze_project() -> str:
    return await asyncio.to_thread(_analyze_project, _ROOT)


def _linked(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _walk(root: Path, directory: Path, scope: str, stats: Counter):
    if not directory.resolve(strict=True).is_relative_to(root / scope):
        return
    with os.scandir(directory) as entries:
        for entry in entries:
            if stats['entries'] >= _MAX_ENTRIES or stats['bytes'] >= _MAX_BYTES:
                stats['limited'] = 1
                return
            stats['entries'] += 1
            if not re.fullmatch(r'[\w-][\w.-]*', entry.name) or _EXCLUDE.search(entry.name):
                continue
            path = directory / entry.name
            relative = path.relative_to(root).as_posix()
            if len(relative) > 140:
                continue
            try:
                info = path.lstat()
                if _linked(info):
                    continue
                if stat.S_ISDIR(info.st_mode):
                    yield from _walk(root, path, scope, stats)
                    continue
                if path.suffix.lower() not in _SCOPES[scope][1] or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    continue
                if info.st_size > _MAX_FILE:
                    stats['large'] += 1
                    continue
                if info.st_size + stats['bytes'] > _MAX_BYTES:
                    stats['limited'] = 1
                    continue
                if not path.resolve(strict=True).is_relative_to(root / scope):
                    continue
                with path.open('rb') as stream:
                    if not os.path.samestat(info, os.fstat(stream.fileno())):
                        continue
                    data = stream.read(_MAX_FILE + 1)
                stats['bytes'] += len(data)
                if len(data) <= _MAX_FILE and b'\x00' not in data:
                    yield scope, relative, data.decode('utf-8-sig')
            except (OSError, UnicodeError, RuntimeError):
                stats['read'] += 1


def _sources(root: Path, stats: Counter):
    for scope in _SCOPES:
        # 白名单入口的中间目录也可能是指向其他位置的 junction。
        directory = root
        try:
            for name in ('', *Path(scope).parts):
                directory /= name
                info = directory.lstat()
                if _linked(info) or not stat.S_ISDIR(info.st_mode):
                    break
            else:
                yield from _walk(root, directory, scope, stats)
        except FileNotFoundError:
            continue
        except (OSError, RuntimeError):
            stats['read'] += 1


def _functions(text: str):
    for fn in ast.walk(ast.parse(text)):
        if not isinstance(fn, _FUNCTIONS):
            continue
        complexity = 1
        pending = list(fn.body)
        while pending:
            node = pending.pop()
            if isinstance(node, (*_FUNCTIONS, ast.ClassDef, ast.Lambda)):
                continue
            if isinstance(node, _BRANCHES):
                complexity += 1
            elif isinstance(node, ast.BoolOp):
                complexity += len(node.values) - 1
            pending.extend(ast.iter_child_nodes(node))
        yield fn.lineno, fn.end_lineno - fn.lineno + 1, complexity


def _recommendations(counts, tests, stats, modules, hotspots, big_files):
    if hotspots:
        yield '- 优先为上述函数的边界条件和异常分支补充测试，再提取独立步骤，降低分支复杂度。'
    if big_files:
        yield '- 核对上述大文件的职责，将可独立测试的逻辑按职责拆分。'
    for scope, label in [('backend/app', '后端'), ('frontend/src', '前端')]:
        if counts[scope] and not tests[scope.split('/')[0] + '/tests']:
            yield f'- 未识别到{label}测试文件，先核对测试位置与命名，再为主要模块补充回归测试。'
    if not modules or stats['parse'] or stats['read'] or stats['limited']:
        yield '- 请核对源码目录、文件可读性和解析范围，再评估未统计的部分。'


def _analyze_project(root: Path) -> str:
    stats, counts, lines, modules, tests = (Counter() for _ in range(5))
    largest = {}
    big_files, hotspots = [], []
    for scope, path, text in _sources(root.absolute(), stats):
        size = len(text.splitlines())
        counts[scope] += 1
        lines[scope] += size
        if scope.endswith('/tests'):
            if re.fullmatch(r'test_.*\.py|.*_test\.py|.*\.(test|spec)\.[jt]sx?', Path(path).name):
                tests[scope] += 1
            continue
        depth = 4 if path.startswith('frontend/src/features/') else 3
        module = '/'.join(Path(path).parent.parts[:depth])
        modules[module] += size
        largest[module] = max(largest.get(module, (0, '')), (size, path))
        if size >= 400:
            big_files.append((size, path))
        if scope != 'backend/app':
            continue
        try:
            for line, length, complexity in _functions(text):
                stats['functions'] += 1
                stats['longest'] = max(stats['longest'], length)
                stats['peak'] = max(stats['peak'], complexity)
                if length >= 80 or complexity >= 10:
                    hotspots.append((complexity, length, path, line))
        except (SyntaxError, ValueError, RecursionError, OverflowError, MemoryError):
            stats['parse'] += 1

    report = [
        '# senvt-agent 源码分析报告',
        f'本机离线静态扫描，共 {counts.total()} 个文件，{lines.total()} 行（含空行、注释和测试）。',
        '## 1. 目录结构',
    ]
    for scope, (label, _) in _SCOPES.items():
        report.append(f'- `{scope}` {label} · {counts[scope]} 个文件，{lines[scope]} 行')
    report.append('## 2. 主要模块（按源码行数列前 4 项）')
    for name in sorted(modules, key=lambda key: (-modules[key], key))[:4]:
        size, path = largest[name]
        example = f'，最大文件 `{path}:1`（{size} 行）' if size else ''
        report.append(f'- `{name}` · {modules[name]} 行{example}')
    if not modules:
        report.append('未发现可分析的业务源码。')
    report.extend([
        '## 3. 质量度量',
        f'- 后端 Python 函数 {stats["functions"]} 个，最长 {stats["longest"]} 行，最高复杂度 {stats["peak"]}。',
        '- 复杂度按函数起点 1 加条件、循环、异常分支、匹配分支和布尔运算估算，不重复计算内嵌函数的分支。',
        f'- 按测试目录及文件名统计，后端测试 {tests["backend/tests"]} 个，前端测试 {tests["frontend/tests"]} 个。',
        '## 4. 潜在可维护性问题',
        f'- 函数 ≥80 行或复杂度 ≥10 共 {len(hotspots)} 个，文件 ≥400 行共 {len(big_files)} 个（不含测试，各列前 3 项）。',
    ])
    for complexity, length, path, line in sorted(hotspots, reverse=True)[:3]:
        report.append(f'- `{path}:{line}` · {length} 行，复杂度 {complexity}')
    for size, path in sorted(big_files, reverse=True)[:3]:
        report.append(f'- `{path}:1` · 文件共 {size} 行')
    report.append('## 5. 建议')
    advice = list(_recommendations(counts, tests, stats, modules, hotspots, big_files))
    report.extend(advice or ['- 当前样本未触发规模阈值，建议结合变更频率复核主要模块的回归测试。'])
    report.extend([
        '## 6. 局限',
        f'- 仅统计上述目录内受支持的 UTF-8 源文件，跳过链接、敏感命名、生成物和超过 {_MAX_FILE // 1024} KiB 的文件。',
        f'- 超限文件 {stats["large"]} 个，读取失败 {stats["read"]} 项，Python 解析失败 {stats["parse"]} 个。'
        + ('扫描已达预算，结果不完整。' if stats['limited'] else ''),
        '- 仅对后端业务 Python 做 AST 度量。未执行源码或测试，文件数无法推断覆盖率，阈值仅供人工复核。',
    ])
    return '\n'.join(report)
