"""FYPA against answers known independently.

Small boards built in code, solved with the production solver, and compared
with closed-form or published results. See ``docs/validation.md`` for the
tables these produce and ``docs/roadmap-validation.md`` for the plan.
"""
from .core import Check

__all__ = ["Check"]
