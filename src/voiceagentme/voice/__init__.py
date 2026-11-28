"""Real-time voice: the Pipecat pipeline every channel feeds into. Needs the `voice` extra."""

from .pipeline import run_call

__all__ = ["run_call"]
