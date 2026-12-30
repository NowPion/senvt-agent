"""Per-node LangChain usage. Never accept token counts from model-authored JSON."""
from contextlib import contextmanager
from contextvars import ContextVar

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.callbacks.base import BaseCallbackManager
from langchain_core.language_models import BaseChatModel
from langchain_core.outputs import LLMResult
from langchain_core.tracers.context import register_configure_hook


def with_callback(llm, handler: BaseCallbackHandler):
    """Keep existing application callbacks without modifying a reusable model instance."""
    if not isinstance(llm, BaseChatModel):
        return llm
    if isinstance(llm.callbacks, BaseCallbackManager):
        callbacks = llm.callbacks.copy()
        callbacks.add_handler(handler)
    else:
        callbacks = [*(llm.callbacks or []), handler]
    return llm.model_copy(update={'callbacks': callbacks})


def reported_counts(response: LLMResult | None):
    """One generation per invocation. A failed stream may append an error-only group."""
    if not response or not response.generations or not response.generations[0]:
        return None, None, None
    message = getattr(response.generations[0][0], 'message', None)
    if message is None:
        return None, None, None
    raw = message.response_metadata.get('token_usage')
    if raw is not None:
        values = (raw.get('prompt_tokens'), raw.get('completion_tokens'), raw.get('total_tokens'))
    else:
        usage = getattr(message, 'usage_metadata', None) or {}
        values = (usage.get('input_tokens'), usage.get('output_tokens'), usage.get('total_tokens'))
    return tuple(value if type(value) is int and 0 <= value < 2**63 else None for value in values)


class TokenMeter(BaseCallbackHandler):
    run_inline = True

    def __init__(self):
        self.input_tokens = self.output_tokens = self.total_tokens = None
        self._observed = False

    def on_llm_end(self, response: LLMResult, **kwargs):
        # Keep each counter unknown if any invocation omitted it. Never add a guessed zero.
        for key, value in zip(('input_tokens', 'output_tokens', 'total_tokens'), reported_counts(response)):
            previous = getattr(self, key) if self._observed else 0
            setattr(self, key, previous + value if previous is not None and value is not None else None)
        self._observed = True

    def on_llm_error(self, error: BaseException, **kwargs):
        self._observed = True
        self.input_tokens = self.output_tokens = self.total_tokens = None


# Register once; each parallel branch sets its own value, including any format correction.
_current: ContextVar[TokenMeter | None] = ContextVar('diagnosis_usage', default=None)
register_configure_hook(_current, inheritable=True)


@contextmanager
def measure_tokens():
    meter = TokenMeter()
    binding = _current.set(meter)
    try:
        yield meter
    finally:
        _current.reset(binding)
