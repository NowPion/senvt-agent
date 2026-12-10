import os
import re

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


class VaultService:
    def __init__(self, master_key: bytes):
        if len(master_key) != 32:
            raise ValueError('AES-256 requires a 32-byte master key')
        self._cipher = AESGCM(master_key)

    def encrypt(self, plaintext: str) -> bytes:
        nonce = os.urandom(12)
        return nonce + self._cipher.encrypt(nonce, plaintext.encode(), None)

    def decrypt(self, blob: bytes) -> str:
        try:
            return self._cipher.decrypt(blob[:12], blob[12:], None).decode()
        except (InvalidTag, ValueError) as exc:
            raise ValueError('Invalid encrypted credential') from exc


_PRIVATE_KEY = re.compile(r'-----BEGIN [^\n-]*PRIVATE KEY-----.*?(?:-----END [^\n-]*PRIVATE KEY-----|\Z)', re.S)
_AUTH = re.compile(r'(?i)\b(Bearer|Basic)\s+[\w+/=.~:-]+')
_FIELD = re.compile(r'''(?ix)([\w.-]*(?:password|passwd|secret|token|api[_-]?key|private[_-]?key|client-key-data|client-certificate-data)[\w.-]*["']?\s*[:=]\s*)(?:"(?:\\.|[^"])*"|'(?:\\.|[^'])*'|[^\s,;}]+)''')
_TOKEN = re.compile(r'\b(?:sk-[\w-]{12,}|gh[pousr]_[\w]{12,}|AKIA[A-Z0-9]{16}|eyJ[\w-]+\.[\w-]+\.[\w-]+)\b')


def scrub_sensitive_text(text: str) -> str:
    text = _PRIVATE_KEY.sub('[REDACTED]', text)
    text = _AUTH.sub(r'\1 [REDACTED]', text)
    text = _FIELD.sub(r'\1[REDACTED]', text)
    text = re.sub(r'(://[^/\s:@]+:)[^@/\s]+@', r'\1[REDACTED]@', text)
    text = re.sub(r'(?<!\d)1[3-9]\d{9}(?!\d)', '[REDACTED]', text)
    return _TOKEN.sub('[REDACTED]', text)
