"""The scoring projection of CopilotMessageRead. Avoid importing the application at CLI startup."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue


class _Input(BaseModel):
    model_config = ConfigDict(strict=True, hide_input_in_errors=True, allow_inf_nan=False)


class ToolRun(_Input):
    tool_name: str = Field(min_length=1)
    target_host_id: str | None = None
    args: dict[str, JsonValue]
    output: str
    succeeded: bool


class Clarification(_Input):
    model_config = ConfigDict(extra='forbid')
    options: list[str]


class Turn(_Input):
    role: Literal['assistant']
    content: str
    tool_runs: list[ToolRun]
    clarification: Clarification | None = None
    proposed_ticket: dict[str, JsonValue] | None = None
    # UI only. Never use row values as evidence of what the model saw.
    query_results: list[dict[str, JsonValue]] = Field(default_factory=list)
    duration_ms: int | None = Field(default=None, ge=0)

    @classmethod
    def parse(cls, message: BaseModel | dict) -> 'Turn':
        if isinstance(message, BaseModel):
            skip = set() if 'duration_ms' in message.model_fields_set else {'duration_ms'}
            message = message.model_dump(mode='json', exclude=skip)
        # Some service revisions also repeat the question in the card. Only content is authoritative.
        if isinstance(message, dict) and isinstance(card := message.get('clarification'), dict):
            if 'question' in card and card['question'] == message.get('content'):
                message = dict(message, clarification={k: v for k, v in card.items() if k != 'question'})
        return cls.model_validate(message)
