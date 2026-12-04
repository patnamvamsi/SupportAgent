"""Comms plan templates and message templates (11-wp WP-102).

``templates/comms/plans.yaml`` defines the plan templates a routing row's
``comms:`` names; ``templates/comms/<template_id>.txt`` are the message
bodies. Every plan is checked at load: valid sources, and a template whose
placeholders are all allowed fields.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from supportagent.adapters.files._yaml import load_yaml_file
from supportagent.domain.comms import AllowedField, PlanSpec, TeamUpdateSpec, check_template
from supportagent.domain.errors import ConfigError, DomainValidationError


@dataclass(frozen=True, slots=True)
class CommsCatalog:
    plans: dict[str, PlanSpec]
    templates: dict[str, str]
    #: ADR-0033: team updates a routing row's ``team_updates:`` names.
    team_updates: dict[str, TeamUpdateSpec] = field(default_factory=dict)


def load_comms_catalog(directory: Path) -> CommsCatalog:
    data = load_yaml_file(directory / "plans.yaml")
    raw = data.get("plans", {})
    if not isinstance(raw, dict):
        raise ConfigError(f"{directory}/plans.yaml: 'plans' must be a mapping")  # noqa: TRY003
    plans: dict[str, PlanSpec] = {}
    templates: dict[str, str] = {}
    for plan_id, body in raw.items():
        where = f"{directory}/plans.yaml: {plan_id}"
        try:
            fields = body.get("allowed_fields", {})
            spec = PlanSpec(
                audience=body["audience"],
                channel=body["channel"],
                template_id=body["template_id"],
                allowed_fields=tuple(AllowedField(n, s) for n, s in sorted(fields.items())),
                cadence_minutes=body.get("cadence_minutes"),
            )
        except (KeyError, TypeError, AttributeError) as exc:
            raise ConfigError(f"{where}: missing or malformed {exc}") from exc  # noqa: TRY003
        except DomainValidationError as exc:
            raise ConfigError(f"{where}: {exc}") from exc  # noqa: TRY003
        path = directory / f"{spec.template_id}.txt"
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ConfigError(f"{where}: template {path} unreadable: {exc}") from exc  # noqa: TRY003
        try:
            check_template(text, spec.fields)
        except DomainValidationError as exc:
            raise ConfigError(f"{where}: {exc}") from exc  # noqa: TRY003
        plans[str(plan_id)] = spec
        templates[spec.template_id] = text
    team = _team_updates(directory, data.get("team_updates", {}), templates)
    return CommsCatalog(plans=plans, templates=templates, team_updates=team)


def _team_updates(
    directory: Path, raw: object, templates: dict[str, str]
) -> dict[str, TeamUpdateSpec]:
    """ADR-0033: ``team_updates:`` entries, each a template over case fields and a cadence."""
    if not isinstance(raw, dict):
        raise ConfigError(f"{directory}/plans.yaml: 'team_updates' must be a mapping")  # noqa: TRY003
    out: dict[str, TeamUpdateSpec] = {}
    for name, body in raw.items():
        where = f"{directory}/plans.yaml: team_updates.{name}"
        try:
            spec = TeamUpdateSpec(
                template_id=str(body["template_id"]),
                cadence_minutes=int(body["cadence_minutes"]),
                fields=frozenset(str(f) for f in body.get("fields", [])),
            )
        except (KeyError, TypeError, AttributeError, ValueError) as exc:
            raise ConfigError(f"{where}: missing or malformed {exc}") from exc  # noqa: TRY003
        except DomainValidationError as exc:
            raise ConfigError(f"{where}: {exc}") from exc  # noqa: TRY003
        path = directory / f"{spec.template_id}.txt"
        try:
            text = path.read_text(encoding="utf-8")
            check_template(text, spec.allowed)
        except OSError as exc:
            raise ConfigError(f"{where}: template {path} unreadable: {exc}") from exc  # noqa: TRY003
        except DomainValidationError as exc:
            raise ConfigError(f"{where}: {exc}") from exc  # noqa: TRY003
        out[str(name)] = spec
        templates[spec.template_id] = text
    return out


__all__ = ["CommsCatalog", "load_comms_catalog"]
