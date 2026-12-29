"""Per-node LangChain usage. Never accept token counts from model-authored JSON."""
from contextlib import contextmanager
from contextvars import ContextVar

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.outputs import LLMResult
from langchain_core.tracers.context import register_configure_hook


class TokenMeter(BaseCallbackHandler):
    run_inline = True

    def __init__(self):
        self.input_tokens = self.output_tokens = self.total_tokens = None
        self._missing = False

    def on_llm_end(self, response: LLMResult, **kwargs):
        for generations in response.generations:
            message = getattr(generations[0], 'message', None) if generations else None
            usage = getattr(message, 'usage_metadata', None)
            if not usage or self._missing:
                self._unreported()
                return
            for key in ('input_tokens', 'output_tokens', 'total_tokens'):
                value = usage.get(key)
                if type(value) is not int or value < 0:
                    self._unreported()
                    return
                setattr(self, key, (getattr(self, key) or 0) + value)

    def on_llm_error(self, error: BaseException, **kwargs):
        self._unreported()

    def _unreported(self):
        # A partial sum would understate the cost of the whole node/turn.
        self._missing = True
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
