"""Shared validation for short, manually entered notes and confirmed review cases."""
import re
from unicodedata import normalize

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.security.vault import scrub_sensitive_text


_PRIVATE = re.compile(
    r'密码|私钥|密钥|令牌|口令|验证码|身份证|passw|pwd|token|cookie|api[ _-]?key|credential|secret|'
    r'private[ _-]?key|authorization|bearer|://|[<>@]|-----BEGIN|[\x00-\x1f\x7f]|[\u200b-\u200f\u2028-\u202e\ufeff]', re.I)


def clean(value: str) -> bool:
    text = normalize('NFKC', value)
    return not _PRIVATE.search(text) and scrub_sensitive_text(text) == text


class ManualText(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True, hide_input_in_errors=True)
    topic: str = Field(min_length=2, max_length=48)
    detail: str = Field(min_length=2, max_length=240)

    @field_validator('topic', 'detail')
    @classmethod
    def safe_text(cls, value):
        if not clean(value):
            raise ValueError('请勿填写敏感信息')
        return value
