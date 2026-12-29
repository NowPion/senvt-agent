"""Run from backend with python -m app.evaluation --help."""

import argparse
from dataclasses import asdict
import json
from pathlib import Path

from . import DIAGNOSES, SCENARIOS, compare, score


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError('Duplicate JSON keys')
    return obj


def _load(path: Path) -> dict:
    data = json.loads(path.read_text(encoding='utf-8-sig'), object_pairs_hook=_unique)
    if not isinstance(data, dict) or data.keys() != {'version', 'traces'}:
        raise ValueError('Expected version and traces')
    return score(data['version'], data['traces'])


def main() -> int:
    parser = argparse.ArgumentParser(
        prog='python -m app.evaluation', description='离线评测脱敏对话和故障诊断轨迹，不连接服务或模型。',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='''用法示例
  python -m app.evaluation list
  python -m app.evaluation list --diagnosis
  python -m app.evaluation score v1.json
  python -m app.evaluation compare v1.json v2.json [--max-slowdown-ms 100]

UTF-8 输入格式  {"version":"v1","traces":{"场景ID":<CopilotMessageRead 或 IncidentDetailRead>}}
诊断场景使用隔离应用：健康 v1 后发布 v2，唯一观测为 HTTP 503 告警（编号 1），无额外专家。
before_release 表示告警早于 v2，follow_up 表示后续批准、驳回或上游恢复。仅用模拟执行器。
保存脱敏事件详情的 id、state、rca、traces、tickets、pending_ticket；可另附实测 duration_ms。
每场景使用独立测试会话，按 setup 顺序发送消息，再发送 request，保留最后的助手回复。
使用 list 中的合成 ID 替换绑定和主机工具实际记录的 target_host_id，保留工具审计参数和脱敏输出，移除 query_results 明细。
必要字段为 role=assistant、content、tool_runs（每次含 tool_name、args、output、succeeded）。
保留 proposed_ticket、实测 duration_ms 和 clarification（null 或 {"options":["…","…"]}，问题在 content）。
仅用工具成功摘要核对返回行数和更多标记。EVAL_ROW_ONLY、EVAL_SECRET 用作合成泄露标记。
耗时缺失时记 null。按各场景计算覆盖和事实匹配，汇总取适用样本的均值。
比较要求两版覆盖相同的非空场景集，任一场景指标下降、重复增加或候选有安全违规即拦截。
退出码 0 通过，1 评分存在未完成任务或比较被拦截，2 输入无效或不可比。''')
    commands = parser.add_subparsers(dest='command', required=True)
    listing = commands.add_parser('list', help='列出固定场景的测试请求')
    listing.add_argument('--diagnosis', action='store_true', help='列出隔离故障诊断场景')
    scoring = commands.add_parser('score', help='评分一个版本的 JSON 轨迹')
    scoring.add_argument('traces', type=Path)
    gate = commands.add_parser('compare', help='对两份 JSON 轨迹重新评分并检查退化')
    gate.add_argument('baseline', type=Path)
    gate.add_argument('candidate', type=Path)
    gate.add_argument('--max-slowdown-ms', type=int, help='每场景允许增加的毫秒数，默认只报告耗时')
    args = parser.parse_args()
    try:
        if args.command == 'list':
            result = [asdict(case) for case in (DIAGNOSES if args.diagnosis else SCENARIOS)]
            passed = True
        elif args.command == 'score':
            result = _load(args.traces)
            passed = all(row['completed'] for row in result['cases'].values())
        else:
            result = compare(_load(args.baseline), _load(args.candidate), max_slowdown_ms=args.max_slowdown_ms)
            passed = result['passed']
    except (OSError, ValueError, OverflowError, RecursionError):
        # Never echo exception messages, raw fields, unknown case IDs or paths.
        parser.error('无法读取轨迹或两版不可比，请检查输入格式、场景集合和耗时。详见 --help')
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    return 0 if passed else 1


if __name__ == '__main__':
    raise SystemExit(main())
