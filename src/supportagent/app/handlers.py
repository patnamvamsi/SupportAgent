"""Action handlers (WP-006, 01 §7.5): one executor step per ActionKind.

A ``Handler`` turns one outbox row into one external write through the
``TicketSink`` port. Journal kinds (``work_note``, ``customer_comment``) append
an entry whose **last line** is the idempotency marker ``[sa:<key>]``
(01 §7.5) — the reconciliation read (``find_marker``) keys on exactly that
line. Field-update kinds (``ticket_update``) carry no marker: their
idempotency comes from the sink's read-compare no-op (01 §7.5), so they skip
the reconciliation read.

Only the three executable v0.0 kinds are registered (10-wp WP-006);
``build_handlers(paging)`` adds ``enrich_page`` (11-wp WP-112). The other
``ActionKind`` members (``create_page`` ...) are never executable.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Protocol

from supportagent.domain.errors import DomainValidationError
from supportagent.domain.kinds import ActionKind
from supportagent.domain.model.external import ExternalRef
from supportagent.domain.runbook_run import OPERATIONS, done, precondition
from supportagent.ports.control import ContainerControl, Operation
from supportagent.ports.paging import PagingIntegration
from supportagent.ports.tickets import NoteVisibility, RecordType, TicketSink


class Handler(Protocol):
    """Executes one outbox row against one ticket (01 §7.5)."""

    def execute(
        self,
        *,
        sink: TicketSink,
        table: RecordType,
        external_id: str,
        payload: Mapping[str, object],
        idempotency_key: str,
    ) -> ExternalRef:
        """Apply the action; return the external reference of the write."""
        ...


def marker(idempotency_key: str) -> str:
    """The journal marker line (01 §7.5): ``[sa:<key>]``."""
    return f"[sa:{idempotency_key}]"


def _journal_text(payload: Mapping[str, object], idempotency_key: str) -> str:
    """The journal entry: the payload text plus the marker as last line."""
    text = payload.get("text")
    if not isinstance(text, str) or not text.strip():
        raise DomainValidationError(  # noqa: TRY003
            "journal payload must carry a non-empty 'text' string (01 §7.5)"
        )
    return f"{text}\n{marker(idempotency_key)}"


def _fields(payload: Mapping[str, object]) -> Mapping[str, str]:
    fields = payload.get("fields")
    if (
        not isinstance(fields, Mapping)
        or not fields
        or not all(isinstance(k, str) and isinstance(v, str) for k, v in fields.items())
    ):
        raise DomainValidationError(  # noqa: TRY003
            "ticket_update payload must carry a non-empty 'fields' mapping of str to str"
        )
    return fields


class WorkNoteHandler:
    """Append to ``work_notes`` (01 §7.5)."""

    def execute(
        self,
        *,
        sink: TicketSink,
        table: RecordType,
        external_id: str,
        payload: Mapping[str, object],
        idempotency_key: str,
    ) -> ExternalRef:
        return sink.append_journal(
            table, external_id, NoteVisibility.INTERNAL, _journal_text(payload, idempotency_key)
        )


class CustomerCommentHandler:
    """Append to ``comments`` (01 §7.5)."""

    def execute(
        self,
        *,
        sink: TicketSink,
        table: RecordType,
        external_id: str,
        payload: Mapping[str, object],
        idempotency_key: str,
    ) -> ExternalRef:
        return sink.append_journal(
            table, external_id, NoteVisibility.CUSTOMER, _journal_text(payload, idempotency_key)
        )


class TicketUpdateHandler:
    """Set fields (idempotent read-compare; no marker, 01 §7.5)."""

    def execute(
        self,
        *,
        sink: TicketSink,
        table: RecordType,
        external_id: str,
        payload: Mapping[str, object],
        idempotency_key: str,  # part of the Handler contract signature
    ) -> ExternalRef:
        return sink.update_fields(table, external_id, _fields(payload))


#: ``enrich_page`` found no open page: done, with nothing attached (ARCH §14).
NO_OPEN_PAGE = ExternalRef(system="paging", ref="no-open-page")


class EnrichPageHandler:
    """Attach a note to the *existing* page for the case (ARCH §14, T1).

    The payload names the catalog ``integration`` and the alert's dedup
    ``source_ref``. No open page is a no-op (``paging:no-open-page``), never a
    new page. The note's last line is the marker, and a note already carrying
    it is returned instead of a second one (INV-04 effectively-once).
    """

    def __init__(self, paging: PagingIntegration) -> None:
        self._paging = paging

    def execute(
        self,
        *,
        sink: TicketSink,  # part of the Handler contract; a page isn't a ticket
        table: RecordType,
        external_id: str,
        payload: Mapping[str, object],
        idempotency_key: str,
    ) -> ExternalRef:
        integration, source_ref = payload.get("integration"), payload.get("source_ref")
        if not isinstance(integration, str) or not isinstance(source_ref, str):
            raise DomainValidationError(  # noqa: TRY003
                "enrich_page payload must carry 'integration' and 'source_ref' strings"
            )
        text = _journal_text(payload, idempotency_key)
        page = self._paging.find_open_page(integration, source_ref)
        if page is None:
            return NO_OPEN_PAGE
        existing = self._paging.find_note(page, marker(idempotency_key))
        if existing is not None:
            return existing
        return self._paging.add_note(page, text)


#: The executable v0.0 actions (10-wp WP-006) and their handlers.
HANDLERS: Mapping[ActionKind, Handler] = {
    ActionKind.WORK_NOTE: WorkNoteHandler(),
    ActionKind.CUSTOMER_COMMENT: CustomerCommentHandler(),
    ActionKind.TICKET_UPDATE: TicketUpdateHandler(),
}


def build_handlers(paging: PagingIntegration | None = None) -> dict[ActionKind, Handler]:
    """The v0.0 handlers, plus ``enrich_page`` when a paging integration is wired."""
    handlers: dict[ActionKind, Handler] = dict(HANDLERS)
    if paging is not None:
        handlers[ActionKind.ENRICH_PAGE] = EnrichPageHandler(paging)
    return handlers


class SystemHandler(Protocol):
    """Executes one outbox row of a system kind (ADR-0027): no ticket involved."""

    def reconcile(self, payload: Mapping[str, object]) -> ExternalRef | None:
        """The effect, if a previous attempt already had it (INV-04); else ``None``."""
        ...

    def execute(self, payload: Mapping[str, object], idempotency_key: str) -> ExternalRef:
        """Check the preconditions, then act. A failed precondition is a
        ``DomainValidationError``: the step fails and a person looks again."""
        ...


class ContainerHandler:
    """``service_restart``/``stop``/``start`` through the control proxy (ADR-0027 §3).

    The payload's ``dry_run`` names the container, the operation and the state the
    approver saw. The state must still match when it runs; afterwards the effect is
    what reconciliation and the runbook's verification look for.
    """

    def __init__(self, control: ContainerControl, kind: ActionKind) -> None:
        self._control = control
        self._kind = kind

    def _dry(self, payload: Mapping[str, object]) -> tuple[str, Mapping[str, object]]:
        dry = payload.get("dry_run")
        if not isinstance(dry, Mapping) or not isinstance(dry.get("container"), str):
            raise DomainValidationError("a container step's payload carries its dry run")  # noqa: TRY003
        if dry.get("operation") != OPERATIONS[self._kind]:
            raise DomainValidationError("the dry run's operation isn't this kind's")  # noqa: TRY003
        return str(dry["container"]), dry

    def _ref(self, container: str, how: str) -> ExternalRef:
        return ExternalRef(system="docker", ref=f"{container}:{OPERATIONS[self._kind]}:{how}")

    def reconcile(self, payload: Mapping[str, object]) -> ExternalRef | None:
        container, dry = self._dry(payload)
        if done(self._kind, dry, self._control.state(container)):
            return self._ref(container, "already")
        return None

    def execute(self, payload: Mapping[str, object], idempotency_key: str) -> ExternalRef:
        container, dry = self._dry(payload)
        why = precondition(self._kind, dry, self._control.state(container))
        if why is not None:
            raise DomainValidationError(f"precondition failed: {why}")  # noqa: TRY003
        operation: Operation = "restart"
        if self._kind is ActionKind.SERVICE_STOP:
            operation = "stop"
        elif self._kind is ActionKind.SERVICE_START:
            operation = "start"
        self._control.act(container, operation)
        return self._ref(container, "accepted")


def build_system_handlers(control: ContainerControl | None) -> dict[ActionKind, SystemHandler]:
    """ADR-0027: the container kinds, once a control credential is bound.

    ``service_stop`` needs two approvers; it is wired once the two-person rule is
    enforced at the database edge (WP-218).
    """
    if control is None:
        return {}
    return {
        kind: ContainerHandler(control, kind)
        for kind in (ActionKind.SERVICE_RESTART, ActionKind.SERVICE_START)
    }


#: Kinds whose effect is a journal entry — reconciled via ``find_marker``
#: (INV-04). ``ticket_update`` reconciles via the sink's read-compare instead.
JOURNAL_KINDS: frozenset[ActionKind] = frozenset(
    {ActionKind.WORK_NOTE, ActionKind.CUSTOMER_COMMENT}
)


__all__ = [
    "HANDLERS",
    "JOURNAL_KINDS",
    "NO_OPEN_PAGE",
    "ContainerHandler",
    "CustomerCommentHandler",
    "EnrichPageHandler",
    "Handler",
    "SystemHandler",
    "TicketUpdateHandler",
    "WorkNoteHandler",
    "build_handlers",
    "build_system_handlers",
    "marker",
]
