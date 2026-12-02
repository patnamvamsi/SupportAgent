"""A bound tool's eval case (WP-302, ADR-0029): ``tools.bindings.<capability>.evals``."""

from __future__ import annotations

from typing import Literal

from pydantic import Field

from supportagent.domain.hashing import JsonValue
from supportagent.domain.model.base import DomainModel


class ToolEvalCase(DomainModel):
    """One eval case for a bound tool (``tools.bindings.<capability>.evals``).

    ``service`` gives the fields ``$service.*`` arguments bind from; ``args`` is
    the argument template, as an RCA check would write it.

    - ``works``: the call succeeds, the result matches the capability's
      schema, and has each of ``has`` (top-level keys);
    - ``fails``: the call is refused or errors as a tool error (a failure mode:
      an unknown target, a bad argument), never a crash or a result.
    """

    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,62}$")
    kind: Literal["works", "fails"]
    service: dict[str, JsonValue] = Field(default_factory=dict)
    args: dict[str, JsonValue] = Field(default_factory=dict)
    has: list[str] = Field(default_factory=list)


__all__ = ["ToolEvalCase"]
