"""Per-request host aliases. Keep original evidence intact and resolve names only at local boundaries."""
from collections.abc import Iterable
from ipaddress import IPv6Address
import json
import re
from typing import Protocol
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.assets.models import AssetHost, EnvironmentType
from app.security.vault import scrub_sensitive_text


# An SSH port is also a perfectly ordinary counter, status, version or business ID.
# Match it only in endpoints, SSH options or labelled port fields, never as a bare number.
_PORT = re.compile(
    r'''(?ix)(?P<label>(?:(?<![a-z])(?:ssh[_ -]?)?port|端口|(?<!\S)-p)["']?\s*[:=：]?\s*["']?'''
    r'''|(?:\]|\*|::|(?:\d{1,3}\.){3}\d{1,3}|h\d+):)(?P<number>\d{1,5})(?!\d)'''
)
_CONNECTION = re.compile(r'''(?i)\b(?:ssh|sftp)://[^\s"'<>，。]+|\b[\w+.-]+://[^/\s"'<>]+@[^/\s"'<>]+''')
_SSH_ENV = re.compile(r'''(?i)\b(SSH_(?:CLIENT|CONNECTION|AUTH_SOCK)|passphrase|secret_material)["']?\s*[:=]\s*'''
                      r'''(?:"[^"\n]*"|'[^'\n]*'|\S+ \d+ (?:\S+ )?\d+|[^\s,;}]+)''')
_PRIVATE_FIELD = re.compile(r'(?i)^(?:ssh[_-]?(?:user(?:name)?|port|key|host)|host_key_fingerprint|'
                            r'password|passwd|passphrase|secret|secret_material|token|api[_-]?key|private[_-]?key|authorization)$')


REPORT_ALIAS = re.compile(r'(?<![a-z0-9_.-])h[0-9]+(?![a-z0-9_-]|\.[a-z0-9])', re.ASCII | re.I)

# Skip quoted expressions and comments before considering exact PromQL matchers.
_MATCHER = re.compile(
    r'''(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`[^`]*`|\#[^\n]*)'''
    r'''|(?<=[{,])\s*(?P<label>[a-zA-Z_][a-zA-Z_0-9]*)\s*=\s*(?P<quote>["'`])'''
    r'''(?P<host>[\w.-]+|\[[\w.:-]+\])(?P<port>:[0-9]{1,5})?(?P=quote)(?=\s*[,}])'''
)


class _Host(Protocol):
    id: UUID
    name: str
    env: EnvironmentType
    ip: str
    port: int
    username: str
    host_key_fingerprint: str | None
    secret_id: UUID


class ModelContext:
    def __init__(self, hosts: Iterable[_Host] = (), *, snapshots: dict[UUID, str] | None = None):
        aliases = {}
        identities: dict[str, dict[str, None]] = {}
        replacements = {}
        labels, private = set(), set()
        self.ports = set()
        self.host_hint = ''
        self._instances: dict[str, str] = {}
        self._label_refs: dict[tuple[str, str], str] = {}
        self._names: dict[str, str] = {}
        self._mentioned: set[str] | None = None
        for host in hosts:
            alias = aliases.setdefault(host.id, f'h{len(aliases) + 1}')
            self._instances[alias] = host.ip
            self._names[alias] = host.name
            if len(aliases) == 1:
                self.host_hint = f'主机别名 {alias}，环境 {host.env}。'
            for value in (host.name, host.ip, str(host.id)):
                identities.setdefault(value.strip().casefold(), {})[alias] = None
            if ':' in host.ip:
                try:
                    address = IPv6Address(host.ip)
                except ValueError:
                    pass  # AssetHost also accepts DNS names and noncanonical address strings.
                else:
                    for value in (address.compressed, address.exploded):
                        identities.setdefault(value, {})[alias] = None
            labels.update((host.name.strip().casefold(), host.username.strip().casefold()))
            private.update((host.ip.strip().casefold(), str(host.id), str(host.secret_id)))
            replacements.setdefault(host.username.strip().casefold(), '[SSH用户]')
            if host.host_key_fingerprint:
                private.add(host.host_key_fingerprint.casefold())
                replacements[host.host_key_fingerprint.casefold()] = '[指纹]'
            replacements[str(host.secret_id)] = '[凭据]'
            self.ports.add(str(host.port))
        for key, name in (snapshots or {}).items():
            alias = aliases.setdefault(key, f'h{len(aliases) + 1}')
            self._names[alias] = name
            identities.setdefault(name.strip().casefold(), {})[alias] = None
        # Keep masking the whole inventory, but never cite a machine outside the inspection.
        if snapshots is not None:
            aliases = {key: aliases[key] for key in snapshots}
            allowed = set(aliases.values())
            for codes in identities.values():
                for code in codes.keys() - allowed:
                    del codes[code]
        self._aliases = aliases
        replacements.update((name, '、'.join(codes) or '[主机]') for name, codes in identities.items())
        # ASCII token boundaries allow adjacent Chinese prose, but keep e.g. ops-worker intact for user ops.
        tokens = sorted((s for s in replacements if s and not s.isdecimal()), key=len, reverse=True)
        self._pattern = re.compile(r'(?<![a-z0-9_-])(?:' + '|'.join(map(re.escape, tokens)) + r')(?![a-z0-9_-])',
                                   re.I | re.ASCII) if tokens else None
        self._replacements = replacements
        # Names and logins may occur inside identifiers. Addresses and credentials stay private.
        self._resource_labels = {name for name in labels - private if re.fullmatch(r'\w[\w.$-]{0,127}', name)}

    @classmethod
    async def inventory(cls, session: AsyncSession, snapshots: dict[UUID, str] | None = None):
        # Reviews and daily digests can mention multiple assets in free-form records.
        rows = await session.execute(select(AssetHost.id, AssetHost.name, AssetHost.env, AssetHost.ip, AssetHost.port,
            AssetHost.username, AssetHost.host_key_fingerprint, AssetHost.secret_id).order_by(AssetHost.id))
        context = cls(rows, snapshots=snapshots)
        context._mentioned = set()
        return context

    def _replace(self, match: re.Match) -> str:
        replacement = self._replacements[match[0].casefold()]
        if self._mentioned is not None and replacement.startswith('h'):
            self._mentioned.update(replacement.split('、'))
        return replacement

    def alias_for(self, host_id: UUID) -> str | None:
        """Record a host referenced by ID without expanding other hosts sharing its name."""
        alias = self._aliases.get(host_id)
        if alias and self._mentioned is not None:
            self._mentioned.add(alias)
        return alias

    def report_text(self, value: str) -> str:
        """Expand only aliases actually emitted for this report, not guesses about the inventory."""
        if not self._mentioned:
            return value

        def display(match: re.Match) -> str:
            alias = match[0].lower()
            if alias not in self._mentioned:
                return match[0]
            return self._names[alias].strip() or match[0]

        return REPORT_ALIAS.sub(display, value)

    def text(self, value: str) -> str:
        value = _SSH_ENV.sub(r'\1=[REDACTED]', _CONNECTION.sub('[连接]', value))
        value = scrub_sensitive_text(value)
        if self._pattern:
            if self._mentioned is None and self._instances and '{' in value and '=' in value:
                value = _MATCHER.sub(self._project_label, value)
            value = self._pattern.sub(self._replace, value)
        if self.ports:
            value = _PORT.sub(lambda m: m['label'] + '[SSH端口]' if m['number'] in self.ports else m[0], value)
        return value

    def _project_label(self, match: re.Match) -> str:
        host = match['host']
        if not host:
            return match[0]
        alias = self._replacements.get(host.strip('[]').casefold())
        if alias not in self._instances or (match['port'] and match['port'][1:] in self.ports):
            return match[0]
        # h1 denotes the address for new queries. An explicit host name can identify a
        # different time series, even on the same port. Keep its spelling and label key.
        if match['label'] == 'instance' and host.strip('[]') == self._instances[alias]:
            return match[0]
        key = (match['label'], host)
        ref = self._label_refs.setdefault(key, f'__label_{len(self._label_refs) + 1}__')
        start, end = match.span('host')
        return match.string[match.start():start] + ref + match.string[end:match.end()]

    def prometheus_query(self, query: str) -> str:
        """Resolve only exact matchers; never rewrite regexes, comments or quoted expressions."""
        if not self._instances or '=' not in query:
            return query

        labels = {(label, ref): original for (label, original), ref in self._label_refs.items()} if self._label_refs else None

        def resolve(match: re.Match) -> str:
            host = match['host']
            if not host:
                return match[0]
            address = labels and labels.get((match['label'], host))
            if address is None:
                if match['label'] != 'instance' or not (address := self._instances.get(host.strip('[]'))):
                    return match[0]
                if ':' in address and (match['port'] or host.startswith('[')):
                    address = f'[{address}]'
            start, end = match.span('host')
            return match.string[match.start():start] + address + match.string[end:match.end()]

        return _MATCHER.sub(resolve, query)

    def resource(self, value: str) -> str:
        """Only for identifiers in known resource fields, never user prose, logs or arbitrary tool arguments."""
        if self._pattern and re.fullmatch(r'\w[\w.$-]{0,127}', value):
            return self._pattern.sub(lambda m: m[0] if m[0].casefold() in self._resource_labels else self._replace(m),
                                     scrub_sensitive_text(value))
        return self.text(value)

    def data(self, value, *, protocol: bool = False, resource_fields: dict | bool = False):
        """Project structured values before JSON encoding, preserving numeric evidence and schema keys."""
        if isinstance(value, str):
            return self.resource(value) if resource_fields is True else self.text(value)
        if isinstance(value, list):
            return [self.data(item, protocol=protocol, resource_fields=resource_fields) for item in value]
        if isinstance(value, dict):
            projected = {}
            for key, item in value.items():
                # Only our own envelopes have fixed labels; never exempt arbitrary tool arguments.
                if protocol and key in {'code', 'kind', 'env', 'host_alias', 'role', 'available_specialists', 'depends_on'}:
                    projected[key] = item
                elif _PRIVATE_FIELD.fullmatch(key) or (key == 'port' and str(item) in self.ports):
                    projected[key] = '[REDACTED]'
                else:
                    fields = resource_fields.get(key, False) if isinstance(resource_fields, dict) else False
                    projected[key] = self.data(item, protocol=protocol, resource_fields=fields)
            return projected
        return value

    def json(self, value) -> str:
        return json.dumps(self.data(value, protocol=True), ensure_ascii=False)


NO_HOST = ModelContext()
