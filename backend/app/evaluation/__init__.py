"""Offline, evidence-based evaluation of redacted Copilot turns and incident workflows."""

from .diagnosis import DIAGNOSES

from .runner import compare, run, score
from .scenarios import SCENARIOS

__all__ = ['DIAGNOSES', 'SCENARIOS', 'compare', 'run', 'score']
