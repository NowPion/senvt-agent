"""Offline, evidence-based evaluation of redacted CopilotMessageRead turns."""

from .runner import compare, run, score
from .scenarios import SCENARIOS

__all__ = ['SCENARIOS', 'compare', 'run', 'score']
