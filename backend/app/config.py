from base64 import b64decode
from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=Path(__file__).resolve().parents[2] / '.env', extra='ignore')
    database_url: SecretStr
    test_database_url: SecretStr | None = None
    redis_url: SecretStr
    master_encryption_key_b64: SecretStr
    approval_signing_key: SecretStr
    webhook_token: SecretStr
    external_worker: bool = False
    prometheus_url: str = 'http://127.0.0.1:9090'
    alertmanager_url: str = 'http://127.0.0.1:9093'
    llm_base_url: str = 'https://api.openai.com/v1'
    llm_api_key: SecretStr = SecretStr('')
    llm_model: str = 'gpt-4o-mini'
    prometheus_mcp_cmd: str = 'uvx'
    kubernetes_mcp_cmd: str = 'npx'

    @property
    def master_key(self) -> bytes:
        return b64decode(self.master_encryption_key_b64.get_secret_value(), validate=True)
