from dataclasses import dataclass
from enum import StrEnum
from pathlib import PurePosixPath
import re
from typing import Any

import bashlex

from app.assets.models import EnvironmentType
from app.security.vault import scrub_sensitive_text


class LocalPolicyDenied(PermissionError):
    """Rejected locally, before a host command was dispatched."""


class RiskLevel(StrEnum):
    L0_READONLY = 'L0'
    L1_LOW_RISK = 'L1'
    L2_HIGH_RISK = 'L2'
    L3_FORBIDDEN = 'L3'


class RemediationActionType(StrEnum):
    APP_ROLLBACK_RELEASE = 'app_rollback_release'
    K8S_ROLLOUT_RESTART = 'k8s_rollout_restart'
    K8S_SCALE_DEPLOYMENT = 'k8s_scale_deployment'
    K8S_DELETE_POD = 'k8s_delete_pod'
    K8S_CORDON_NODE = 'k8s_cordon_node'
    DOCKER_RESTART_CONTAINER = 'docker_restart_container'
    HOST_SYSTEMCTL_RESTART = 'host_systemctl_restart'
    HOST_CLEAN_LOG_DIR = 'host_clean_log_dir'
    HOST_CUSTOM_COMMAND = 'host_custom_command'


@dataclass(frozen=True)
class PolicyDecision:
    risk: RiskLevel
    allowed_immediately: bool
    requires_approval: bool
    reason: str


READONLY_BINARIES = frozenset({
    'df', 'free', 'uptime', 'uname', 'ps', 'ss', 'dmesg', 'journalctl', 'stat', 'ls',
})

FORBIDDEN_FLAGS: dict[str, tuple[str, ...]] = {
    'journalctl': ('--vacuum', '--rotate', '--flush', '--relinquish-var', '--sync'),
    'dmesg': ('-c', '-C', '--clear', '--read-clear', '-D', '-E', '-n', '--console-level'),
}

PROTECTED_NAMESPACES = frozenset({'kube-system', 'kube-public', 'kube-node-lease'})

DEV_L1_ELIGIBLE_ACTIONS = frozenset({
    RemediationActionType.DOCKER_RESTART_CONTAINER,
    RemediationActionType.K8S_DELETE_POD,
    RemediationActionType.K8S_ROLLOUT_RESTART,
})

L0_READONLY_TOOLS = frozenset({
    'get_app_topology',
    'get_recent_deployments_and_diff',
    'search_similar_incident_cases',
    'prom_list_metrics',
    'prom_label_values',
    'prom_query_instant',
    'prom_query_range',
    'prom_get_active_alerts',
    'k8s_get_resource',
    'k8s_describe',
    'k8s_list_events',
    'k8s_get_pod_logs',
    'k8s_check_service_endpoints',
    'k8s_top_pods_nodes',
    'host_overview_stats',
    'host_disk_inode',
    'host_top_processes',
    'host_network_ports',
    'host_dmesg_journal_logs',
    'docker_ps_inspect',
    'docker_logs_stats',
    'docker_inspect_container',
    'docker_stats_snapshot',
    'host_http_probe',
    'host_read_config_file',
})

L3_CUSTOM_COMMAND_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r'(?i)\brm\s+-[^\s]*r[^\s]*f[^\s]*\s+/(?:\*|\s|$)'),
    re.compile(r'(?i)\brm\s+-[^\s]*f[^\s]*r[^\s]*\s+/(?:\*|\s|$)'),
    re.compile(r'(?i)\brm\s+-rf\s+/(?:etc|usr|bin|sbin|lib|var|boot|root|home)?(?:\s|/|$)'),
    re.compile(r'(?i)\bmkfs(?:\.[a-z0-9]+)?\b'),
    re.compile(r'(?i)\bdd\s+.*of=/dev/'),
    re.compile(r'(?i)>\s*/dev/(?:sd|vd|nvme|hd)'),
    re.compile(r'(?i)\b(?:shutdown|reboot|poweroff|halt|init\s+0|init\s+6)\b'),
    re.compile(r'(?i)\b(?:curl|wget)\b[^|]*\|\s*(?:ba|z|da)?sh\b'),
    re.compile(r'(?i):\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;'),
    re.compile(r'(?i)\bchmod\s+-R\s+777\s+/'),
    re.compile(r'(?i)/etc/shadow\b'),
    re.compile(r'(?i)/\.ssh/'),
)


def _deny(reason: str) -> PolicyDecision:
    return PolicyDecision(
        risk=RiskLevel.L3_FORBIDDEN,
        allowed_immediately=False,
        requires_approval=False,
        reason=reason,
    )


def _walk_ast_nodes(node) -> list:
    nodes = [node]
    for part in getattr(node, 'parts', None) or ():
        nodes.extend(_walk_ast_nodes(part))
    return nodes


class PolicyEngine:
    @staticmethod
    def classify_readonly_shell(command: str) -> PolicyDecision:
        if not command or not command.strip():
            return _deny('Empty shell command is forbidden')
        if any(ch in command for ch in ('\n', '\r', '\x00', '`', '$(', '<(', '>(')):
            return _deny('Shell control characters, newlines, or substitutions are forbidden')

        try:
            trees = bashlex.parse(command)
        except Exception as exc:
            return _deny(f'Shell AST parsing failed: {exc}')

        if len(trees) != 1 or trees[0].kind != 'command':
            return _deny('Only a single simple command is permitted')

        root = trees[0]
        words: list[str] = []
        for node in _walk_ast_nodes(root):
            if node is root:
                continue
            if node.kind != 'word':
                return _deny(f'Forbidden shell AST node kind: {node.kind}')
            if getattr(node, 'parts', None):
                return _deny('Parameter expansion or nested substitution is forbidden')
            words.append(node.word)

        if not words:
            return _deny('Command has no executable word')

        executable = PurePosixPath(words[0]).name
        if executable not in READONLY_BINARIES or '=' in words[0]:
            return _deny(f'Executable "{words[0]}" is not in the L0 read-only allowlist')

        banned_prefixes = FORBIDDEN_FLAGS.get(executable, ())
        for arg in words[1:]:
            for prefix in banned_prefixes:
                if arg == prefix or arg.startswith(prefix + '=') or arg.startswith(prefix + '-'):
                    return _deny(f'Flag "{arg}" is forbidden for {executable}')

        return PolicyDecision(
            risk=RiskLevel.L0_READONLY,
            allowed_immediately=True,
            requires_approval=False,
            reason=f'Whitelisted single AST read-only command: {executable}',
        )

    @staticmethod
    def classify_tool_call(
        tool_name: str,
        args: dict[str, Any],
        env: EnvironmentType,
        allow_dev_l1_autofix: bool = False,
    ) -> PolicyDecision:
        name = str(tool_name)
        if name == 'ssh_readonly_exec':
            return PolicyEngine.classify_readonly_shell(str(args.get('command', '')))

        if name in L0_READONLY_TOOLS:
            return PolicyDecision(
                risk=RiskLevel.L0_READONLY,
                allowed_immediately=True,
                requires_approval=False,
                reason=f'L0 read-only diagnostic tool: {name}',
            )

        try:
            action = RemediationActionType(name)
        except ValueError:
            return _deny(f'Tool "{name}" is not in the permitted L0 or structured L2 catalog')

        namespace = str(args.get('namespace', '')).strip().lower()
        if namespace in PROTECTED_NAMESPACES:
            return _deny(f'Mutations in protected namespace "{namespace}" are forbidden')

        if action == RemediationActionType.HOST_CLEAN_LOG_DIR:
            raw_path = str(args.get('log_dir', '')).strip()
            normalized = PurePosixPath(raw_path)
            if not raw_path.startswith('/var/log/') or '..' in normalized.parts:
                return _deny('Log cleanup is strictly restricted to subdirectories under /var/log/')

        if action == RemediationActionType.HOST_CUSTOM_COMMAND:
            raw_cmd = str(args.get('command', '')).strip()
            if not raw_cmd:
                return _deny('Custom command cannot be empty')
            if '\x00' in raw_cmd or '\n' in raw_cmd or '\r' in raw_cmd:
                return _deny('Multi-line or control characters are forbidden in custom command')
            for pattern in L3_CUSTOM_COMMAND_PATTERNS:
                if pattern.search(raw_cmd):
                    return _deny(f'Destructive or credential-exposing command blocked (L3): {raw_cmd[:80]}')
            return PolicyDecision(
                risk=RiskLevel.L2_HIGH_RISK,
                allowed_immediately=False,
                requires_approval=True,
                reason='Custom host command strictly requires L2 human approval in all environments',
            )

        if env == EnvironmentType.PROD:
            return PolicyDecision(
                risk=RiskLevel.L2_HIGH_RISK,
                allowed_immediately=False,
                requires_approval=True,
                reason='Production mutations strictly require L2 human approval',
            )

        if env == EnvironmentType.DEV and allow_dev_l1_autofix and action in DEV_L1_ELIGIBLE_ACTIONS:
            return PolicyDecision(
                risk=RiskLevel.L1_LOW_RISK,
                allowed_immediately=True,
                requires_approval=False,
                reason='Explicitly enabled L1 auto-remediation in dev environment',
            )

        return PolicyDecision(
            risk=RiskLevel.L2_HIGH_RISK,
            allowed_immediately=False,
            requires_approval=True,
            reason=f'Structured mutation "{action.value}" requires L2 human approval',
        )


def sanitize_and_wrap_tool_output(
    raw_output: str,
    max_lines: int = 200,
    max_bytes: int = 16384,
) -> str:
    cleaned = scrub_sensitive_text(raw_output)
    cleaned = re.sub(r'(?is)<\s*/?\s*untrusted_tool_output\b[^>]*>', '[ESCAPED_TAG]', cleaned)
    lines = cleaned.splitlines()
    if len(lines) > max_lines:
        lines = lines[-max_lines:]
    clipped = '\n'.join(lines)
    encoded = clipped.encode('utf-8')
    if len(encoded) > max_bytes:
        clipped = encoded[-max_bytes:].decode('utf-8', errors='ignore')
    return f'<untrusted_tool_output>\n{clipped}\n</untrusted_tool_output>'
