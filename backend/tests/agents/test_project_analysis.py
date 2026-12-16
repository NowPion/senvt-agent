import asyncio
import inspect
import io
import os
import threading
from pathlib import Path


def _write(root, name, text='pass\n'):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')
    return path


def _report(root):
    from app.copilot.project import _analyze_project

    return _analyze_project(root)


def test_async_entry_only_uses_the_server_root_off_the_event_loop(tmp_path, monkeypatch):
    from app.copilot import project

    assert not inspect.signature(project.analyze_project).parameters
    assert project._ROOT == Path(project.__file__).absolute().parents[3]
    _write(tmp_path, 'backend/app/main.py')
    main_thread = threading.get_ident()
    scan = project._analyze_project

    def isolated_scan(root):
        assert root == tmp_path
        assert threading.get_ident() != main_thread
        return scan(root)

    monkeypatch.setattr(project, '_ROOT', tmp_path)
    monkeypatch.setattr(project, '_analyze_project', isolated_scan)
    assert '共 1 个文件' in asyncio.run(project.analyze_project())


def test_report_measures_real_modules_functions_and_tests_without_executing_code(tmp_path):
    marker = tmp_path / 'executed'
    _write(tmp_path, 'backend/app/jobs/process.py', (
        'from pathlib import Path\n'
        f'Path({str(marker)!r}).touch()\n'
        'async def hidden_name(value):\n' + '    if value: pass\n' * 9
    ))
    _write(tmp_path, 'backend/tests/jobs/test_process.py', 'def test_one(): pass\n')
    _write(tmp_path, 'frontend/src/features/fleet/List.vue', '<template>private_text</template>\n' * 405)
    _write(tmp_path, 'frontend/tests/features/fleet/list.spec.ts', 'it("example", () => {})\n')
    _write(tmp_path, 'desktop/src-tauri/src/main.rs', 'fn main() {}\n')
    _write(tmp_path, 'desktop/launcher/index.html', '<main></main>\n')

    report = _report(tmp_path)

    assert not marker.exists()
    assert 'senvt-agent' in report and '离线' in report
    assert '共 6 个文件，421 行' in report
    for part in ('目录结构', '主要模块', '质量度量', '可维护性', '建议', '局限'):
        assert part in report
    assert '`backend/app/jobs`' in report and '`frontend/src/features/fleet`' in report
    assert '后端测试 1' in report and '前端测试 1' in report
    assert 'Python 函数 1 个' in report
    assert '`backend/app/jobs/process.py:3`' in report and '10 行，复杂度 10' in report
    assert '`frontend/src/features/fleet/List.vue:1`' in report and '405 行' in report
    assert '分支' in report and '拆分' in report and '覆盖率' in report
    for hidden in ('hidden_name', 'private_text', 'Path(', str(tmp_path), tmp_path.as_posix()):
        assert hidden not in report


def test_nested_branches_are_not_charged_to_parent_and_long_functions_are_located(tmp_path):
    _write(tmp_path, 'backend/app/one.py', (
        'def outer():\n'
        '    if True: pass\n'
        '    def inner(x, y):\n'
        '        if x and y: pass\n' + '    pass\n' * 80
    ))
    _write(tmp_path, 'backend/tests/conftest.py', 'def helper(): pass\n')

    report = _report(tmp_path)

    assert 'Python 函数 2 个' in report and '最高复杂度 3' in report
    assert '`backend/app/one.py:1`' in report and '84 行，复杂度 2' in report
    assert '后端测试 0' in report and '补充' in report


def test_never_opens_sensitive_generated_unsupported_or_oversized_files(tmp_path, monkeypatch):
    allowed = _write(tmp_path, 'backend/app/only.py')
    for name in (
        '.env', 'secrets.py', 'backend/scripts/misc.py', 'backend/app/.env', 'backend/app/.env.local.py',
        'backend/app/private_key.py', 'backend/app/APIKey.py', 'backend/app/credentials/reader.py',
        'backend/app/secrets.py', 'backend/app/tokens.py', 'backend/app/.hidden/work.py',
        'backend/app/keyfile.py', 'backend/app/id_ed25519.py', 'backend/app/service_pb2_grpc.py',
        'backend/app/venv/other.py', 'backend/app/__pycache__/other.py', 'backend/app/unsafe`name.py',
        'backend/app/generated/mod.py', 'backend/app/secret.pem', 'backend/app/note.txt',
        'frontend/src/node_modules/lib/index.ts', 'frontend/src/dist/ui.ts', 'frontend/src/vendor/lib.js',
        'frontend/src/__generated__/client.ts', 'frontend/src/map.generated.ts', 'frontend/src/app.min.js',
        'frontend/src/account.password.ts', 'desktop/src-tauri/src/target/main.rs', 'other/app/extra.py',
    ):
        _write(tmp_path, name)
    _write(tmp_path, 'backend/app/huge.py', 'x' * (1024 * 1024))
    real_open = io.open

    def guarded_open(path, *args, **kwargs):
        assert Path(path) == allowed
        return real_open(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(io, 'open', guarded_open)
        patch.setattr('builtins.open', guarded_open)
        report = _report(tmp_path)
    assert '共 1 个文件，1 行' in report


def _link_directory(target, link):
    link.parent.mkdir(parents=True, exist_ok=True)
    if os.name == 'nt':
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


def test_rejects_linked_root_ancestors_subdirectories_and_hardlinks(tmp_path):
    root = tmp_path / 'repo'
    other = tmp_path / 'outside'
    _write(other, 'app/escaped.py')
    _write(other, 'escaped.ts')
    _write(root, 'frontend/src/ui/safe.ts', 'export const ok = true\n')
    _link_directory(other, root / 'backend')
    _link_directory(other, root / 'frontend/src/external')
    _link_directory(root / 'frontend/src/ui', root / 'frontend/src/duplicate')
    _link_directory(root, tmp_path / 'alias')
    (root / 'frontend/src/linked.ts').hardlink_to(other / 'escaped.ts')
    if os.name != 'nt':
        (root / 'frontend/src/pointer.ts').symlink_to(other / 'escaped.ts')

    assert '共 1 个文件，1 行' in _report(root)
    assert '共 0 个文件' in _report(tmp_path / 'alias')


def test_invalid_or_unreadable_input_is_counted_without_error_details(tmp_path, monkeypatch):
    _write(tmp_path, 'backend/app/invalid.py', 'def do_not_publish(:\n')
    _write(tmp_path, 'backend/app/invalid_bytes.py').write_bytes(b'\xff')
    denied = _write(tmp_path, 'backend/app/denied.py')
    _write(tmp_path, 'backend/app/plain.py', 'def ok(): pass\n')
    real_open = io.open

    def open_except_denied(path, *args, **kwargs):
        if Path(path) == denied:
            raise PermissionError('raw_error_details')
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(io, 'open', open_except_denied)
    report = _report(tmp_path)

    assert 'Python 函数 1 个' in report and '解析失败 1' in report
    assert '读取失败 2' in report
    assert all(text not in report for text in ('do_not_publish', 'raw_error_details', 'SyntaxError', str(tmp_path)))


def test_missing_sources_do_not_produce_a_clean_bill_of_health(tmp_path):
    report = _report(tmp_path)
    assert '共 0 个文件' in report and '未发现可分析' in report
    assert '局限' in report and '建议' in report


def test_small_module_has_a_checkable_example_even_without_hotspots(tmp_path):
    _write(tmp_path, 'backend/app/task/small.py')
    _write(tmp_path, 'backend/app/task/process.py', 'def step():\n    pass\n')
    report = _report(tmp_path)
    assert '`backend/app/task`' in report and '`backend/app/task/process.py:1`' in report
    assert '拆分' not in report


def test_scan_budget_marks_partial_results_and_still_finishes_the_report(tmp_path, monkeypatch):
    from app.copilot import project

    _write(tmp_path, 'backend/app/one.py')
    _write(tmp_path, 'backend/app/two.py')
    monkeypatch.setattr(project, '_MAX_BYTES', 7)
    report = _report(tmp_path)
    assert '共 1 个文件' in report and '结果不完整' in report and '覆盖率' in report


def test_many_findings_keep_the_report_complete_bounded_and_reproducible(tmp_path):
    for n in range(35):
        _write(tmp_path, f'backend/app/module_{n:02d}/worker.py', 'def work():\n' + '    pass\n' * 410)
    report = _report(tmp_path)
    assert '共 35 个文件' in report and 'Python 函数 35 个' in report
    assert len(report) < 3500 and '局限' in report and '覆盖率' in report
    assert report == _report(tmp_path)
