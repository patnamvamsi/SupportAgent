"""Server-rendered admin UI (02 §3): login, setup, approvals, proposal, case, grants.

Plain HTML forms, no JavaScript: every form carries a hidden ``csrf_token``
(checked by ``csrf.verify_form``) and the approve/reject forms carry the
``payload_hash`` of the exact payload rendered on the page, so the approver
approves exactly what they saw (02 §3). Jinja autoescaping is on, so payload
text always renders as text. Signed-out GETs redirect to ``/ui/login``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from jinja2 import Environment, FileSystemLoader, select_autoescape
from starlette.concurrency import run_in_threadpool

from supportagent.app import system_view
from supportagent.app.catalog_review import CatalogReview
from supportagent.app.detector_review import DetectorReview
from supportagent.app.graph_review import LAYER_LABELS, GraphReview
from supportagent.app.onboarding_control import OnboardingControl
from supportagent.app.queries import auto_timeline
from supportagent.app.request_review import RequestReview
from supportagent.app.runbook_versions import parse_doc
from supportagent.app.setup import SessionUser
from supportagent.app.stats import FLAP_S, parse_window
from supportagent.app.stats import Mode as StatsMode
from supportagent.app.trace_answer import TraceAnswer
from supportagent.app.tracing import TraceRun
from supportagent.domain.autopilot import NEED_LABELS
from supportagent.domain.errors import (
    AuthorizationDenied,
    ConcurrencyConflict,
    ConfigError,
    DomainValidationError,
    NotFound,
    SupportAgentError,
)
from supportagent.domain.kinds import TWO_PERSON_KINDS, ActionKind
from supportagent.domain.rbac import Permission, service_role_scope
from supportagent.domain.recovery import (
    MAX_RECOVERY_STEPS,
    RECOVERY_KINDS,
    Recovery,
    RecoveryOptions,
    recovery_from,
)
from supportagent.domain.roles import Role
from supportagent.domain.severity import Severity
from supportagent.entrypoints.api import case_story, csrf, graph_svg, session
from supportagent.entrypoints.api.context import ApiContext
from supportagent.entrypoints.api.deps import context

router = APIRouter()

_HERE = Path(__file__).resolve().parent.parent
#: The files under ``static/`` the UI may load (CSP: same origin only), read once.
#: Vendored libraries keep their licence beside them (``LICENSE``, ``OFL.txt``).
_STATIC_TYPES = {
    ".css": "text/css",
    ".js": "text/javascript",
    ".woff2": "font/woff2",
    ".txt": "text/plain; charset=utf-8",
    "": "text/plain; charset=utf-8",
}
_STATIC = {
    path.relative_to(_HERE / "static").as_posix(): (
        path.read_bytes(),
        _STATIC_TYPES[path.suffix],
    )
    for path in sorted((_HERE / "static").rglob("*"))
    if path.is_file() and path.suffix in _STATIC_TYPES and not path.name.startswith(".")
}


def _age(ts: int | None, now_ts: int) -> str:
    if ts is None:
        return "—"
    minutes = max(0, now_ts - int(ts)) // 60
    return f"{minutes // 60}h {minutes % 60}m" if minutes >= 60 else f"{minutes}m"  # noqa: PLR2004


def _ttl(ts: int | None, now_ts: int) -> str:
    if ts is None:
        return "—"
    left = int(ts) - now_ts
    return "expired" if left <= 0 else _age(now_ts - left, now_ts)


def _date(ts: int | None) -> str:
    return "—" if ts is None else datetime.fromtimestamp(int(ts), UTC).strftime("%Y-%m-%d")


def _when(ts: int | None) -> str:
    return (
        "—"
        if ts is None
        else datetime.fromtimestamp(int(ts), UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
    )


_ENV = Environment(
    loader=FileSystemLoader(_HERE / "templates"),
    autoescape=select_autoescape(["html"]),
    auto_reload=False,
)


def _pct(value: float | None) -> str:
    return "—" if value is None else f"{value * 100:.1f}%"


def _secs(value: int | None) -> str:
    return "—" if value is None else f"{value}s"


_ENV.filters.update(age=_age, ttl=_ttl, date=_date, when=_when, pct=_pct, secs=_secs)

_STATUS_TITLES = {403: "Forbidden", 404: "Not found", 409: "Conflict", 422: "Invalid"}


def _render(  # noqa: PLR0913 — the shared template context
    request: Request,
    ctx: ApiContext,
    name: str,
    user: SessionUser | None,
    *,
    status: int = 200,
    error: str | None = None,
    **values: object,
) -> HTMLResponse:
    body = _ENV.get_template(name).render(
        user=user,
        is_admin=user is not None and user.can(Permission.ADMINISTER, anywhere=True),
        can_review=user is not None and user.can(Permission.REVIEW_KNOWLEDGE, anywhere=True),
        csrf_token=request.cookies.get(csrf.COOKIE, ""),
        path=request.url.path,
        waiting=ctx.queries().waiting() if user is not None else None,
        now_ts=int(ctx.clock.now().timestamp()),
        idp_label=ctx.idp_label,
        mode=ctx.mode,
        error=error,
        **values,
    )
    return HTMLResponse(body, status_code=status)


def _error(
    request: Request, ctx: ApiContext, user: SessionUser | None, status: int, detail: str
) -> HTMLResponse:
    return _render(
        request,
        ctx,
        "error.html",
        user,
        status=status,
        title=_STATUS_TITLES.get(status, "Error"),
        detail=detail,
        trace_id=getattr(request.state, "trace_id", ""),
    )


def _message(exc: SupportAgentError) -> str:
    """What a person reads: a validation error's own sentence, not pydantic's report."""
    if isinstance(exc, DomainValidationError):
        errors = exc.errors()
        if errors:
            return "; ".join(str(e["msg"]).removeprefix("Value error, ") for e in errors)
    return str(exc)


def _status_for(exc: SupportAgentError) -> int:
    if isinstance(exc, AuthorizationDenied):
        return 409 if exc.code == "stale_proposal" else 403
    if isinstance(exc, NotFound):
        return 404
    if isinstance(exc, ConcurrencyConflict):
        return 409
    return 422


def _ui_user(request: Request, ctx: ApiContext) -> SessionUser | None:
    user_id = session.read(request, ctx).get("uid")
    return ctx.setup().user(user_id) if isinstance(user_id, str) else None


def _page(
    request: Request,
    ctx: ApiContext,
    permission: Permission,
    build: Callable[[SessionUser], Response],
) -> Response:
    """Auth + permission for a UI page; domain errors render the error page."""
    user = _ui_user(request, ctx)
    if user is None:
        return RedirectResponse("/ui/login", status_code=303)
    if not user.can(permission, anywhere=True):
        return _error(
            request, ctx, user, 403, f"This page needs the {permission.value} permission."
        )
    try:
        return build(user)
    except (NotFound, AuthorizationDenied, ConcurrencyConflict, DomainValidationError) as exc:
        return _error(request, ctx, user, _status_for(exc), _message(exc))


async def _post(
    request: Request,
    ctx: ApiContext,
    permission: Permission,
    act: Callable[[SessionUser, Mapping[str, str]], Response],
) -> Response:
    """Every UI POST: CSRF form check first, then auth, permission and the action."""
    form = await csrf.verify_form(request)
    return await run_in_threadpool(_page, request, ctx, permission, lambda user: act(user, form))


# --- pages ------------------------------------------------------------------


@router.get("/static/{name:path}")
def static_file(name: str) -> Response:
    """A packaged UI file by its exact path; anything else is a 404 (no directory walk)."""
    found = _STATIC.get(name)
    if found is None:
        return Response(status_code=404)
    body, media_type = found
    return Response(body, media_type=media_type, headers={"Cache-Control": "max-age=300"})


@router.get("/")
@router.get("/ui")
def ui_home() -> Response:
    """The approvals queue is the UI's landing page; it sends a signed-out user to login."""
    return RedirectResponse("/ui/approvals", status_code=303)


@router.get("/ui/login")
def login_page(request: Request, ctx: ApiContext = Depends(context)) -> Response:  # noqa: B008
    return _render(request, ctx, "login.html", None)


@router.get("/ui/approvals")
def approvals_page(request: Request, ctx: ApiContext = Depends(context)) -> Response:  # noqa: B008
    def build(user: SessionUser) -> Response:
        proposals = ctx.queries().proposals(status="pending_approval")
        return _render(request, ctx, "approvals.html", user, proposals=proposals)

    return _page(request, ctx, Permission.VIEW, build)


def _proposal_page(  # noqa: PLR0913 — the page plus its optional error state
    request: Request,
    ctx: ApiContext,
    user: SessionUser,
    proposal_id: str,
    *,
    status: int = 200,
    error: str | None = None,
) -> Response:
    proposal = ctx.queries().proposal(proposal_id)
    can_decide = proposal.status == "pending_approval" and user.can(
        Permission.DECIDE_PROPOSAL, service_role_scope(proposal.service)
    )
    return _render(
        request,
        ctx,
        "proposal.html",
        user,
        status=status,
        error=error,
        p=proposal,
        can_decide=can_decide,
        two_person=ActionKind(proposal.action_kind) in TWO_PERSON_KINDS,
        signatures=ctx.queries().signatures(proposal_id),
    )


@router.get("/ui/proposals/{proposal_id}")
def proposal_page(
    proposal_id: str,
    request: Request,
    ctx: ApiContext = Depends(context),  # noqa: B008
) -> Response:
    return _page(
        request, ctx, Permission.VIEW, lambda user: _proposal_page(request, ctx, user, proposal_id)
    )


@router.get("/ui/cases/{case_id}")
def case_page(
    case_id: str,
    request: Request,
    ctx: ApiContext = Depends(context),  # noqa: B008
) -> Response:
    def build(user: SessionUser) -> Response:
        view = ctx.queries().case(case_id)
        service = view.case.get("service")
        scope = service_role_scope(str(service) if service else None)
        can_hand_back = view.case.get("status") == "human_owned" and user.can(
            Permission.HAND_BACK, scope
        )
        # ADR-0014 part 2: the case's SOP auto decisions, from its decrypted trace.
        try:
            events = ctx.replay(str(view.case["trace_id"])).events
        except NotFound:  # a case whose trace has no events yet
            events = ()
        auto = auto_timeline(view, events)
        labels = _outcome_labels(ctx, view.case)
        return _render(
            request,
            ctx,
            "case.html",
            user,
            c=view,
            gates=case_story.gates(view.decision, service=str(service or "")),
            steps=case_story.timeline(events),
            can_hand_back=can_hand_back,
            auto=auto,
            can_retract=user.can(Permission.DECIDE_PROPOSAL, scope),
            can_audit=ctx.audit_report is not None
            and user.can(Permission.ADMINISTER, anywhere=True),
            outcome=None
            if not labels or not user.can(Permission.RECORD_OUTCOME, scope)
            else {
                "labels": labels,
                "severities": [s.value for s in Severity],
                "rca_cause": _supported_cause(view.rca),
                **_recovery_form(ctx, view.case),
            },
        )

    return _page(request, ctx, Permission.VIEW, build)


def _outcome_labels(ctx: ApiContext, case: Mapping[str, object]) -> list[str]:
    """ADR-0024: the labels a ticketless, unresolved case's outcome picks from (else none)."""
    if ctx.outcome_labels is None or case.get("ticket_number") or case.get("status") == "resolved":
        return []
    service = case.get("service")
    return ctx.outcome_labels(str(service) if service else None)


def _recovery_options(ctx: ApiContext, case: Mapping[str, object]) -> RecoveryOptions:
    service = case.get("service")
    if ctx.recovery_options is None:
        return RecoveryOptions(targets=(), checks=())
    return ctx.recovery_options(str(service) if service else None)


def _recovery_form(ctx: ApiContext, case: Mapping[str, object]) -> dict[str, object]:
    """ADR-0027 §1: the recovery rows, pre-filled with what the agent observed."""
    options = _recovery_options(ctx, case)
    observed = ctx.observed_steps(case) if ctx.observed_steps is not None else []
    known = [s for s in observed if s.target in options.targets]
    rows = [*known, *([None] * (MAX_RECOVERY_STEPS - len(known)))][:MAX_RECOVERY_STEPS]
    return {
        "recovery_kinds": dict(RECOVERY_KINDS),
        "targets": list(options.targets),
        "checks": list(options.checks),
        "rows": rows,
        "observed": len(known),
    }


def _recovery(ctx: ApiContext, case: Mapping[str, object], form: Mapping[str, str]) -> Recovery:
    options = _recovery_options(ctx, case)
    rows = range(MAX_RECOVERY_STEPS)
    try:
        return recovery_from(
            [form.get(f"step_kind_{i}", "") for i in rows],
            [form.get(f"step_target_{i}", "") for i in rows],
            {i for i in rows if form.get(f"step_observed_{i}") == "1"},
            confirmed_by=form.get("confirmed_by", ""),
            check=form.get("check", ""),
            services=options.targets,
            checks=options.checks,
        )
    except ValueError as exc:
        raise DomainValidationError(str(exc)) from None


def _supported_cause(rca: Mapping[str, object] | None) -> str | None:
    """The hypothesis the case's RCA supported, if it supported one."""
    if not rca or rca.get("outcome") != "SUPPORTED":
        return None
    evidence = rca.get("evidence")
    steps = evidence if isinstance(evidence, list) else []
    return next(
        (
            str(e.get("hypothesis"))
            for e in steps
            if isinstance(e, dict) and e.get("step") == rca.get("supported_by")
        ),
        None,
    )


@router.post("/ui/cases/{case_id}/outcome")
async def outcome_form(
    case_id: str,
    request: Request,
    ctx: ApiContext = Depends(context),  # noqa: B008
) -> Response:
    """ADR-0024: a person resolves a ticketless case with its outcome."""

    def act(user: SessionUser, form: Mapping[str, str]) -> Response:
        view = ctx.queries().case(case_id)
        false_alarm = form.get("false_alarm") == "on"
        try:
            severity = None if false_alarm else Severity(form.get("severity", ""))
        except ValueError:
            raise DomainValidationError("pick the severity it really was") from None  # noqa: TRY003
        verdict = form.get("cause", "")
        cause: Literal["right", "wrong"] | None = (
            "right" if verdict == "right" else "wrong" if verdict == "wrong" else None
        )
        if cause is None and not false_alarm and _supported_cause(view.rca) is not None:
            raise DomainValidationError(  # noqa: TRY003
                "say whether the RCA's cause was the real one"
            )
        ctx.lifecycle().record_outcome(
            case_id,
            user.id,
            grants=user.grants,
            labels=_outcome_labels(ctx, view.case),
            classification=form.get("classification", ""),
            severity=severity,
            cause=cause,
            drill=form.get("drill") == "on",
            false_alarm=false_alarm,
            recovery=_recovery(ctx, view.case, form),
        )
        return RedirectResponse(f"/ui/cases/{case_id}", status_code=303)

    return await _post(request, ctx, Permission.RECORD_OUTCOME, act)


@router.get("/ui/cases")
def cases_page(
    request: Request,
    service: str = "",
    status: str = "",
    ctx: ApiContext = Depends(context),  # noqa: B008
) -> Response:
    """WP-225: every case, newest first: what each alert or ticket became."""

    def build(user: SessionUser) -> Response:
        rows = ctx.queries().cases(service=service or None, status=status or None)
        return _render(
            request, ctx, "cases.html", user, cases=rows, service=service, status_filter=status
        )

    return _page(request, ctx, Permission.VIEW, build)


# --- the system (ADR-0023 §3, WP-225) ------------------------------------------------


@router.get("/ui/system")
def system_page(request: Request, ctx: ApiContext = Depends(context)) -> Response:  # noqa: B008
    def build(user: SessionUser) -> Response:
        facts = _review(ctx).facts()
        return _render(
            request,
            ctx,
            "system.html",
            user,
            o=system_view.overview(facts, _observed(ctx)),
            groups=list(system_view.GROUPS),
            counts=ctx.queries().case_counts(),
            pressing=_lead_case(ctx),
            summaries=_summaries(ctx),
            svg=graph_svg.render(facts, link=graph_svg.system_link) if facts else "",
        )

    return _page(request, ctx, Permission.VIEW, build)


_SEVERITY_RANK = {"P1": 0, "P2": 1, "P3": 2, "P4": 3}


def _open_cases(ctx: ApiContext, limit: int = 10) -> list[dict[str, object]]:
    """The open cases on a known service, most severe first, then newest."""
    found = [
        c
        for c in ctx.queries().cases(limit=100)
        if c.get("service") and c.get("status") not in ("resolved", "closed")
    ]
    found.sort(
        key=lambda c: (
            _SEVERITY_RANK.get(str(c.get("severity")), 9),
            -int(str(c.get("last_alert_ts") or 0)),
        )
    )
    return found[:limit]


def _lead_case(ctx: ApiContext) -> dict[str, object]:
    """The System page's right panel opens on the most pressing case, if there is one."""
    open_cases = _open_cases(ctx)
    if not open_cases:
        return {"open_cases": [], "lead": None, "lead_gates": []}
    lead = ctx.queries().case(str(open_cases[0]["id"]))
    service = str(lead.case.get("service") or "")
    return {
        "open_cases": open_cases,
        "lead": lead,
        "lead_gates": case_story.gates(lead.decision, service=service),
    }


@router.get("/ui/system/graph.json")
def system_graph(request: Request, ctx: ApiContext = Depends(context)) -> Response:  # noqa: B008
    """The graph explorer's data: every live node and edge, with each component's cases."""
    user = _ui_user(request, ctx)
    if user is None:
        return JSONResponse({"detail": "sign in required"}, status_code=401)
    if not user.can(Permission.VIEW, anywhere=True):
        return JSONResponse({"detail": "requires the view permission"}, status_code=403)
    try:
        facts = _review(ctx).facts()
    except NotFound:
        facts = []
    data = system_view.graph_data(facts, _observed(ctx))
    counts = ctx.queries().case_counts()
    summaries = _summaries(ctx)
    for node in data["nodes"]:
        node_id = str(node["id"])
        service = node_id.partition(":")[2]
        cases = counts.get(service, {}) if node["component"] else {}
        node["open"] = int(cases.get("open", 0))
        node["cases"] = int(cases.get("total", 0))
        summary = summaries.get(node_id)
        sentences = summary.get("sentences") if isinstance(summary, dict) else None
        node["gist"] = str(sentences[0].get("text", "")) if sentences else ""
    ids = {str(n["id"]) for n in data["nodes"]}
    paths: list[dict[str, object]] = []
    for case in _open_cases(ctx):
        service = str(case["service"])
        candidates = (f"{prefix}{service}" for prefix in system_view.COMPONENT_PREFIXES)
        target = next((c for c in candidates if c in ids), None)
        if target is None:
            continue
        rca = ctx.queries().case(str(case["id"])).rca or {}
        evidence = rca.get("evidence") if isinstance(rca, dict) else None
        steps = evidence if isinstance(evidence, list) else []
        paths.append(
            {
                "id": case["id"],
                "node": target,
                "alert": str(
                    case.get("source") or case.get("ticket_number") or case.get("origin") or ""
                ),
                "label": case.get("classification") or "not classified",
                "severity": case.get("severity"),
                "exhibits": len(steps),
                "held": sum(1 for e in steps if isinstance(e, dict) and e.get("ok")),
            }
        )
    return JSONResponse({**data, "cases": paths})


@router.get("/ui/system/component")
def component_page(
    request: Request,
    id: str = "",
    ctx: ApiContext = Depends(context),  # noqa: B008
) -> Response:
    def build(user: SessionUser) -> Response:
        facts = _review(ctx).facts()
        found = system_view.components(facts, _observed(ctx)).get(id)
        if found is None:
            raise NotFound(f"no component {id!r} in the system graph")  # noqa: TRY003
        around = system_view.neighbourhood(facts, id)
        return _render(
            request,
            ctx,
            "component.html",
            user,
            c=found,
            groups=list(system_view.GROUPS),
            summary=_summaries(ctx).get(id),
            svg=graph_svg.render(around, focus=id, link=graph_svg.system_link),
            cases=ctx.queries().cases(service=found.service, limit=50),
            detectors=_component_detectors(ctx, found.service),
        )

    return _page(request, ctx, Permission.VIEW, build)


@router.post("/ui/cases/{case_id}/hand-back")
async def hand_back_form(
    case_id: str,
    request: Request,
    ctx: ApiContext = Depends(context),  # noqa: B008
) -> Response:
    def act(user: SessionUser, _form: Mapping[str, str]) -> Response:
        ctx.lifecycle().hand_back(case_id, user.id, grants=user.grants)
        return RedirectResponse(f"/ui/cases/{case_id}", status_code=303)

    return await _post(request, ctx, Permission.HAND_BACK, act)


@router.get("/ui/setup")
def setup_page(request: Request, ctx: ApiContext = Depends(context)) -> Response:  # noqa: B008
    def build(user: SessionUser) -> Response:
        setup = ctx.setup()
        return _render(
            request,
            ctx,
            "setup.html",
            user,
            state=setup.state(),
            automation=setup.automation_actors(),
            doctor=ctx.queries().doctor_report(),
        )

    return _page(request, ctx, Permission.ADMINISTER, build)


@router.get("/ui/grants")
def grants_page(request: Request, ctx: ApiContext = Depends(context)) -> Response:  # noqa: B008
    def build(user: SessionUser) -> Response:
        return _render(request, ctx, "grants.html", user, grants=ctx.queries().grants())

    return _page(request, ctx, Permission.ADMINISTER, build)


@router.get("/ui/runbooks")
def runbooks_page(request: Request, ctx: ApiContext = Depends(context)) -> Response:  # noqa: B008
    """ADR-0027 §2: distilled runbooks, their holdout checks, deploy and rollback."""

    def build(user: SessionUser) -> Response:
        rows = []
        if ctx.runbook_versions is not None:
            for v in ctx.runbook_versions().versions():
                try:
                    matter = parse_doc(v.content)
                    steps = matter.sop.steps if matter.sop is not None else []
                except DomainValidationError:
                    steps = []
                rows.append({**asdict(v), "problems": v.problems, "steps": steps})
        return _render(request, ctx, "runbooks.html", user, versions=rows)

    return _page(request, ctx, Permission.ADMINISTER, build)


@router.post("/ui/runbooks/{version_id}/deploy")
async def runbook_deploy(
    version_id: str,
    request: Request,
    ctx: ApiContext = Depends(context),  # noqa: B008
) -> Response:
    def act(user: SessionUser, _: Mapping[str, str]) -> Response:
        if ctx.runbook_versions is None:
            raise NotFound("runbooks aren't distilled here")  # noqa: TRY003
        ctx.runbook_versions().deploy(version_id, user.id)
        return RedirectResponse("/ui/runbooks", status_code=303)

    return await _post(request, ctx, Permission.ADMINISTER, act)


@router.post("/ui/runbooks/{version_id}/rollback")
async def runbook_rollback(
    version_id: str,
    request: Request,
    ctx: ApiContext = Depends(context),  # noqa: B008
) -> Response:
    def act(user: SessionUser, _: Mapping[str, str]) -> Response:
        if ctx.runbook_versions is None:
            raise NotFound("runbooks aren't distilled here")  # noqa: TRY003
        versions = ctx.runbook_versions()
        found = next((v for v in versions.versions() if v.id == version_id), None)
        if found is None or not found.active:
            raise DomainValidationError("only the live version is rolled back")  # noqa: TRY003
        versions.rollback(found.artifact)
        return RedirectResponse("/ui/runbooks", status_code=303)

    return await _post(request, ctx, Permission.ADMINISTER, act)


@router.get("/ui/tools")
def tools_page(request: Request, ctx: ApiContext = Depends(context)) -> Response:  # noqa: B008
    """ADR-0029: each bound tool's evals, trust review and approval."""

    def build(user: SessionUser) -> Response:
        tools = ctx.tool_reviews().views() if ctx.tool_reviews is not None else []
        return _render(request, ctx, "tools.html", user, tools=tools)

    return _page(request, ctx, Permission.ADMINISTER, build)


@router.post("/ui/tools/{capability}/{decision}")
async def tool_decide(
    capability: str,
    decision: str,
    request: Request,
    ctx: ApiContext = Depends(context),  # noqa: B008
) -> Response:
    def act(user: SessionUser, form: Mapping[str, str]) -> Response:
        if ctx.tool_reviews is None:
            raise NotFound("no tool is bound here")  # noqa: TRY003
        reviews = ctx.tool_reviews()
        if decision == "review":
            reviews.review(capability, note=form.get("note", ""), by=user.id)
        elif decision == "approve":
            reviews.approve(capability, by=user.id)
        elif decision == "revoke":
            reviews.revoke(capability, by=user.id)
        else:
            raise NotFound(f"no such decision {decision!r}")  # noqa: TRY003
        return RedirectResponse("/ui/tools", status_code=303)

    return await _post(request, ctx, Permission.ADMINISTER, act)


@router.get("/ui/stats")
def stats_page(
    request: Request,
    mode: str = "shadow",
    window: str = "30d",
    ctx: ApiContext = Depends(context),  # noqa: B008
) -> Response:
    def build(user: SessionUser) -> Response:
        chosen: StatsMode = "assisted" if mode == "assisted" else "shadow"
        stats = ctx.stats()
        span = parse_window(window)
        report = stats.report(window=span, mode=chosen)
        return _render(
            request,
            ctx,
            "stats.html",
            user,
            r=report,
            window=window,
            gate=stats.promotion(ctx.promotion_gate, window=span) if chosen == "shadow" else None,
            fatigue=stats.fatigue(window=span),
            holds=stats.readiness_holds(window=span),
            noise=stats.alert_noise(window=span),
            flap_minutes=FLAP_S // 60,
            calibration=ctx.calibration_in_use() if ctx.calibration_in_use else None,
        )

    return _page(request, ctx, Permission.VIEW, build)


# --- form posts -------------------------------------------------------------


@router.post("/ui/proposals/{proposal_id}/approve")
async def approve_form(
    proposal_id: str,
    request: Request,
    ctx: ApiContext = Depends(context),  # noqa: B008
) -> Response:
    def act(user: SessionUser, form: Mapping[str, str]) -> Response:
        ctx.approvals().approve(
            proposal_id,
            user.id,
            seen_hash=form.get("payload_hash", ""),
            reason=form.get("reason") or None,
            grants=user.grants,
        )
        return RedirectResponse(f"/ui/proposals/{proposal_id}", status_code=303)

    return await _post(request, ctx, Permission.DECIDE_PROPOSAL, act)


@router.post("/ui/proposals/{proposal_id}/retract")
async def retract_form(
    proposal_id: str,
    request: Request,
    ctx: ApiContext = Depends(context),  # noqa: B008
) -> Response:
    """ADR-0014 part 2: propose the retraction of an auto action; it waits for approval."""

    def act(user: SessionUser, _form: Mapping[str, str]) -> Response:
        retraction = ctx.approvals().retract(proposal_id, user.id, grants=user.grants)
        return RedirectResponse(f"/ui/proposals/{retraction}", status_code=303)

    return await _post(request, ctx, Permission.DECIDE_PROPOSAL, act)


@router.post("/ui/proposals/{proposal_id}/reject")
async def reject_form(
    proposal_id: str,
    request: Request,
    ctx: ApiContext = Depends(context),  # noqa: B008
) -> Response:
    def act(user: SessionUser, form: Mapping[str, str]) -> Response:
        reason = form.get("reason", "")
        if not reason.strip():
            return _proposal_page(
                request, ctx, user, proposal_id, status=422, error="A reason is required to reject."
            )
        ctx.approvals().reject(
            proposal_id,
            user.id,
            seen_hash=form.get("payload_hash", ""),
            reason=reason,
            grants=user.grants,
        )
        return RedirectResponse(f"/ui/proposals/{proposal_id}", status_code=303)

    return await _post(request, ctx, Permission.DECIDE_PROPOSAL, act)


@router.post("/ui/setup/approve")
async def setup_form(request: Request, ctx: ApiContext = Depends(context)) -> Response:  # noqa: B008
    def act(user: SessionUser, _form: Mapping[str, str]) -> Response:
        ctx.setup().run_setup(approver_id=user.id, requested_by=ctx.config_marker)
        return RedirectResponse("/ui/setup", status_code=303)

    return await _post(request, ctx, Permission.ADMINISTER, act)


@router.post("/ui/grants/{grant_id}/approve")
async def grant_approve_form(
    grant_id: str,
    request: Request,
    ctx: ApiContext = Depends(context),  # noqa: B008
) -> Response:
    def act(user: SessionUser, form: Mapping[str, str]) -> Response:
        raw = form.get("valid_days", "365")
        if not raw.isdigit() or not 1 <= int(raw) <= 365:  # noqa: PLR2004 — 02 §2 bound
            raise DomainValidationError("valid_days must be between 1 and 365")  # noqa: TRY003
        days = int(raw)
        ctx.setup().approve_grant(grant_id, approver_id=user.id, valid_days=days)
        return RedirectResponse("/ui/grants", status_code=303)

    return await _post(request, ctx, Permission.ADMINISTER, act)


@router.post("/ui/grants/{grant_id}/revoke")
async def grant_revoke_form(
    grant_id: str,
    request: Request,
    ctx: ApiContext = Depends(context),  # noqa: B008
) -> Response:
    def act(user: SessionUser, _form: Mapping[str, str]) -> Response:
        ctx.setup().revoke_grant(grant_id, actor_id=user.id)
        return RedirectResponse("/ui/grants", status_code=303)

    return await _post(request, ctx, Permission.ADMINISTER, act)


@router.get("/ui/users")
def users_page(request: Request, ctx: ApiContext = Depends(context)) -> Response:  # noqa: B008
    def build(user: SessionUser) -> Response:
        return _render(
            request,
            ctx,
            "users.html",
            user,
            users=ctx.queries().users(),
            roles=[r.value for r in Role],
            services=ctx.setup().service_names(),
        )

    return _page(request, ctx, Permission.ADMINISTER, build)


@router.post("/ui/users/{user_id}/roles")
async def role_assign_form(
    user_id: str,
    request: Request,
    ctx: ApiContext = Depends(context),  # noqa: B008
) -> Response:
    def act(user: SessionUser, form: Mapping[str, str]) -> Response:
        try:
            role = Role(form.get("role", ""))
        except ValueError as exc:
            raise DomainValidationError(f"unknown role {form.get('role')!r}") from exc  # noqa: TRY003
        ctx.setup().assign_role(
            actor_id=user.id, user_id=user_id, role=role, scope=form.get("scope", "*")
        )
        return RedirectResponse("/ui/users", status_code=303)

    return await _post(request, ctx, Permission.ADMINISTER, act)


@router.post("/ui/users/{user_id}/roles/{role}/revoke")
async def role_revoke_form(
    user_id: str,
    role: Role,
    request: Request,
    ctx: ApiContext = Depends(context),  # noqa: B008
) -> Response:
    def act(user: SessionUser, _form: Mapping[str, str]) -> Response:
        ctx.setup().revoke_role(actor_id=user.id, user_id=user_id, role=role)
        return RedirectResponse("/ui/users", status_code=303)

    return await _post(request, ctx, Permission.ADMINISTER, act)


@router.post("/ui/setup/automation/{sys_user}")
async def automation_form(
    sys_user: str,
    request: Request,
    ctx: ApiContext = Depends(context),  # noqa: B008
) -> Response:
    def act(user: SessionUser, form: Mapping[str, str]) -> Response:
        decision = form.get("decision", "")
        if decision not in ("automation", "human"):
            raise DomainValidationError("decision must be 'automation' or 'human'")  # noqa: TRY003
        ctx.setup().decide_automation_actor(
            actor_id=user.id, sys_user=sys_user, automation=decision == "automation"
        )
        return RedirectResponse("/ui/setup", status_code=303)

    return await _post(request, ctx, Permission.ADMINISTER, act)


# --- onboarding review (ADR-0015 §3, WP-O3b) -----------------------------------------


def _review(ctx: ApiContext) -> GraphReview:
    if ctx.graph_review is None:
        raise NotFound("the graph review is not configured")  # noqa: TRY003
    return ctx.graph_review()


def _summaries(ctx: ApiContext) -> dict[str, Any]:
    """Each component's summary (WP-222); none before onboarding writes them."""
    if ctx.component_summaries is None:
        return {}
    stored = ctx.component_summaries().load() or {}
    found = stored.get("components", {})
    return found if isinstance(found, dict) else {}


def _requests(ctx: ApiContext) -> RequestReview:
    if ctx.request_review is None:
        raise NotFound("the request review is not configured")  # noqa: TRY003
    return ctx.request_review()


def _trace_page(  # noqa: PLR0913 — the page plus its optional result and error
    request: Request,
    ctx: ApiContext,
    user: SessionUser,
    *,
    flow: str = "",
    object_id: str = "",
    result: tuple[TraceRun, TraceAnswer | None] | None = None,
    error: str | None = None,
    status: int = 200,
) -> Response:
    flows = ctx.flows() if ctx.flows is not None else {}
    run, answer = result if result is not None else (None, None)
    return _render(
        request,
        ctx,
        "trace.html",
        user,
        status=status,
        error=error,
        flows=flows,
        flow=flow,
        object_id=object_id,
        run=run,
        answer=answer,
        stages={s.id: s for f in flows.values() for s in f.stages if f.flow == flow},
    )


@router.get("/ui/trace")
def trace_page(request: Request, ctx: ApiContext = Depends(context)) -> Response:  # noqa: B008
    """ADR-0021: where is this business object, and is that where it should be?"""
    return _page(request, ctx, Permission.TRACE, lambda user: _trace_page(request, ctx, user))


@router.post("/ui/trace")
async def trace_form(request: Request, ctx: ApiContext = Depends(context)) -> Response:  # noqa: B008
    """One trace, audited as the signed-in user; a refusal shows on the form."""

    def act(user: SessionUser, form: Mapping[str, str]) -> Response:
        flow, object_id = form.get("flow", "").strip(), form.get("object_id", "").strip()
        if ctx.trace is None:
            raise NotFound("transaction tracing is not configured")  # noqa: TRY003
        try:
            result = ctx.trace(flow, object_id, f"user:{user.id}")
        except (ConfigError, DomainValidationError) as exc:
            return _trace_page(
                request, ctx, user, flow=flow, object_id=object_id, error=str(exc), status=422
            )
        return _trace_page(request, ctx, user, flow=flow, object_id=object_id, result=result)

    return await _post(request, ctx, Permission.TRACE, act)


@router.get("/ui/onboarding")
def onboarding_page(request: Request, ctx: ApiContext = Depends(context)) -> Response:  # noqa: B008
    def build(user: SessionUser) -> Response:
        asks = _requests(ctx).progress() if ctx.request_review is not None else None
        ready = ctx.readiness().load() if ctx.readiness is not None else None
        run = ctx.onboarding_status().load() if ctx.onboarding_status is not None else None
        activity = ctx.onboarding_history() if ctx.onboarding_history is not None else []
        control = ctx.onboarding_control().state() if ctx.onboarding_control else None
        return _render(
            request,
            ctx,
            "onboarding.html",
            user,
            p=_review(ctx).progress(),
            asks=asks,
            ready=ready,
            run=run,
            need_labels=NEED_LABELS,
            activity=activity,
            control=control,
        )

    return _page(request, ctx, Permission.REVIEW_KNOWLEDGE, build)


#: ADR-0023 §2: what /ui/onboarding/system offers before a manifest exists.
_STARTER_MANIFEST = """\
system:
  id: my-system            # lower case, digits and hyphens
  name: My system
sources:
  git:
    # A checkout mounted read-only into the instance (file:<dir>), or GitHub:
    # - repo: github:<owner>/<repository glob>
    #   token_env: GITHUB_TOKEN   # a read-only token, from the environment
    - repo: file:/mnt/system
      paths: ["**/*.py", "**/*compose*.y*ml", "**/Dockerfile*", "**/requirements*.txt",
              "**/pyproject.toml", "**/*.sql", "**/*.yaml", "**/*.yml", "**/*.md"]
      # Never read: archived copies, vendored trees (dependencies and secret files
      # are never read anyway).
      exclude: ["backups/**", "**/archive*/**"]
"""


def _control(ctx: ApiContext) -> OnboardingControl:
    if ctx.onboarding_control is None:
        raise NotFound("onboarding from the instance is not configured")  # noqa: TRY003
    return ctx.onboarding_control()


@router.get("/ui/onboarding/system")
def onboarding_system(
    request: Request,
    saved: str = "",
    ctx: ApiContext = Depends(context),  # noqa: B008
) -> Response:
    """ADR-0023 §2: the manifest, edited here and stored by the instance."""

    def build(user: SessionUser) -> Response:
        control = _control(ctx)
        return _render(
            request,
            ctx,
            "onboarding_system.html",
            user,
            manifest=control.manifest() or _STARTER_MANIFEST,
            state=control.state(),
            saved=saved,
            can_run=True,
        )

    return _page(request, ctx, Permission.REVIEW_KNOWLEDGE, build)


@router.post("/ui/onboarding/system")
async def onboarding_system_save(request: Request, ctx: ApiContext = Depends(context)) -> Response:  # noqa: B008
    def act(user: SessionUser, form: Mapping[str, str]) -> Response:
        control = _control(ctx)
        text = form.get("manifest", "").replace("\r\n", "\n")
        try:
            system = control.save_manifest(text, actor=user.id)
        except DomainValidationError as exc:
            return _render(
                request,
                ctx,
                "onboarding_system.html",
                user,
                status=422,
                error=str(exc),
                manifest=text,
                state=control.state(),
                saved="",
                can_run=True,
            )
        return RedirectResponse(f"/ui/onboarding/system?saved={system}", status_code=303)

    return await _post(request, ctx, Permission.ADMINISTER, act)


@router.post("/ui/onboarding/run")
async def onboarding_run_now(request: Request, ctx: ApiContext = Depends(context)) -> Response:  # noqa: B008
    """ADR-0023 §2: ask the worker to run onboarding now (it continues where it stopped)."""

    def act(user: SessionUser, form: Mapping[str, str]) -> Response:
        del form
        _control(ctx).request_run(actor=user.id)
        return RedirectResponse("/ui/onboarding", status_code=303)

    return await _post(request, ctx, Permission.REVIEW_KNOWLEDGE, act)


def _detectors(ctx: ApiContext) -> DetectorReview:
    if ctx.detector_review is None:
        raise NotFound("detector review is not configured")  # noqa: TRY003
    return ctx.detector_review()


def _observed(ctx: ApiContext) -> list[str] | None:
    """The components the deployment sees running, from the last measurement (WP-221)."""
    if ctx.detector_review is None:
        return None
    found = _detectors(ctx).state().get("observed")
    return [str(o) for o in found] if isinstance(found, list) else None


def _component_detectors(ctx: ApiContext, service: str) -> list[Mapping[str, Any]]:
    """The detectors measured for one component, each marked enabled or not."""
    if ctx.detector_review is None:
        return []
    state = _detectors(ctx).state()
    return [d for d in state.get("detectors", []) if d.get("subject") == service]


def _catalog_review(ctx: ApiContext) -> CatalogReview:
    if ctx.catalog_review is None:
        raise NotFound("catalog review is not configured")  # noqa: TRY003
    return ctx.catalog_review()


@router.get("/ui/onboarding/catalog")
def onboarding_catalog(request: Request, ctx: ApiContext = Depends(context)) -> Response:  # noqa: B008
    """ADR-0023 §2: the services onboarding drafted, to accept into the catalog."""

    def build(user: SessionUser) -> Response:
        return _render(
            request,
            ctx,
            "onboarding_catalog.html",
            user,
            state=_catalog_review(ctx).state(),
            saved=request.query_params.get("saved"),
        )

    return _page(request, ctx, Permission.VIEW, build)


@router.post("/ui/onboarding/catalog")
async def onboarding_catalog_save(
    request: Request,
    ctx: ApiContext = Depends(context),  # noqa: B008
) -> Response:
    def act(user: SessionUser, form: Mapping[str, str]) -> Response:
        review = _catalog_review(ctx)
        default = form.get("paging_all", "")
        if form.get("all"):
            names = review.unreviewed()
        else:
            # A ticked row, or a row someone gave a pager: either says "accept this one".
            names = sorted(
                {k.removeprefix("accept:") for k in form if k.startswith("accept:")}
                | {
                    k.removeprefix("paging:")
                    for k, v in form.items()
                    if k.startswith("paging:") and v.strip()
                }
            )
        accept = {n: form.get("paging:" + n, "").strip() or default for n in names}
        withdraw = [k.removeprefix("withdraw:") for k in form if k.startswith("withdraw:")]
        try:
            changed = review.accept(accept, actor=user.id) if accept else 0
            changed += review.withdraw(withdraw, actor=user.id) if withdraw else 0
        except DomainValidationError as exc:
            return _render(
                request,
                ctx,
                "onboarding_catalog.html",
                user,
                status=422,
                error=str(exc),
                state=review.state(),
                saved=None,
            )
        return RedirectResponse(f"/ui/onboarding/catalog?saved={changed}", status_code=303)

    return await _post(request, ctx, Permission.ADMINISTER, act)


_CLASS_LABELS = {
    "container_down": "Container down",
    "crash_loop": "Crash loop",
    "log_silence": "Log silence",
    "progress_stopped": "Progress stopped",
    "host_restart": "Host restart",
}


@router.get("/ui/onboarding/detectors")
def onboarding_detectors(request: Request, ctx: ApiContext = Depends(context)) -> Response:  # noqa: B008
    """ADR-0023 §2: what onboarding measured, to enable or leave off."""

    def build(user: SessionUser) -> Response:
        state = _detectors(ctx).state()
        return _render(
            request,
            ctx,
            "onboarding_detectors.html",
            user,
            state=state,
            labels=_CLASS_LABELS,
            enabled=state.get("enabled", {}),
            watches=ctx.detector_watches() if ctx.detector_watches is not None else {},
            saved=request.query_params.get("saved"),
        )

    return _page(request, ctx, Permission.VIEW, build)


@router.post("/ui/onboarding/detectors")
async def onboarding_detectors_save(
    request: Request,
    ctx: ApiContext = Depends(context),  # noqa: B008
) -> Response:
    def act(user: SessionUser, form: Mapping[str, str]) -> Response:
        review = _detectors(ctx)
        if form.get("all") in ("on", "off"):
            every = [d["id"] for d in review.state().get("detectors", [])]
            ids = every if form["all"] == "on" else []
        else:
            ids = [k.removeprefix("on:") for k in form if k.startswith("on:")]
        changed = review.decide(ids, actor=user.id)
        return RedirectResponse(f"/ui/onboarding/detectors?saved={changed}", status_code=303)

    return await _post(request, ctx, Permission.ADMINISTER, act)


@router.get("/ui/onboarding/readiness")
def onboarding_readiness(request: Request, ctx: ApiContext = Depends(context)) -> Response:  # noqa: B008
    """WP-O6b: which incident classes the history proved, and why the others aren't ready."""

    def build(user: SessionUser) -> Response:
        if ctx.readiness is None:
            raise NotFound("readiness is not configured")  # noqa: TRY003
        return _render(
            request, ctx, "onboarding_readiness.html", user, report=ctx.readiness().load()
        )

    return _page(request, ctx, Permission.REVIEW_KNOWLEDGE, build)


@router.get("/ui/onboarding/graph")
def onboarding_graph(
    request: Request,
    status: str = "",
    layer: str = "",
    focus: str = "",
    ctx: ApiContext = Depends(context),  # noqa: B008
) -> Response:
    def build(user: SessionUser) -> Response:
        review = _review(ctx)
        chosen = int(layer) if layer.isdigit() else None
        cards = review.facts(status=status or None, layer=chosen, focus=focus or None)
        drawing = graph_svg.render(review.facts(), focus=focus or None)
        back = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        return _render(
            request,
            ctx,
            "onboarding_graph.html",
            user,
            facts=cards,
            svg=drawing,
            status_filter=status,
            layer=chosen,
            focus=focus,
            layers=LAYER_LABELS,
            back=back,
        )

    return _page(request, ctx, Permission.REVIEW_KNOWLEDGE, build)


@router.get("/ui/onboarding/questions")
def onboarding_questions(request: Request, ctx: ApiContext = Depends(context)) -> Response:  # noqa: B008
    def build(user: SessionUser) -> Response:
        return _render(
            request, ctx, "onboarding_questions.html", user, questions=_review(ctx).questions()
        )

    return _page(request, ctx, Permission.REVIEW_KNOWLEDGE, build)


@router.post("/ui/onboarding/facts")
async def onboarding_decide(request: Request, ctx: ApiContext = Depends(context)) -> Response:  # noqa: B008
    """One card's button (``one=<id>|<decision>``), the checked cards and a bulk decision,
    or ``every=<decision>`` for every fact still to review under the page's filters."""

    def act(user: SessionUser, form: Mapping[str, str]) -> Response:
        if form.get("one"):
            fid, _, decision = form["one"].partition("|")
            ids = [fid]
        elif form.get("every"):
            decision = form["every"]
            layer = form.get("layer", "")
            ids = [
                f.id
                for f in _review(ctx).facts(
                    status="proposed",
                    layer=int(layer) if layer.isdigit() else None,
                    focus=form.get("focus") or None,
                )
            ]
        else:
            decision = form.get("decision", "")
            ids = [k.removeprefix("id_") for k in form if k.startswith("id_")]
        _review(ctx).decide(ids, decision, actor=user.id)  # type: ignore[arg-type]
        back = form.get("back", "")
        target = back if back.startswith("/ui/onboarding") else "/ui/onboarding/graph"
        return RedirectResponse(target, status_code=303)

    return await _post(request, ctx, Permission.REVIEW_KNOWLEDGE, act)


@router.post("/ui/onboarding/layer")
async def onboarding_decide_layer(request: Request, ctx: ApiContext = Depends(context)) -> Response:  # noqa: B008
    def act(user: SessionUser, form: Mapping[str, str]) -> Response:
        raw = form.get("layer", "")
        if not raw.isdigit():
            raise DomainValidationError("layer must be a number")  # noqa: TRY003
        _review(ctx).decide_layer(int(raw), form.get("decision", ""), actor=user.id)  # type: ignore[arg-type]
        return RedirectResponse("/ui/onboarding", status_code=303)

    return await _post(request, ctx, Permission.REVIEW_KNOWLEDGE, act)


@router.post("/ui/onboarding/questions/{question_id}")
async def onboarding_resolve(
    question_id: str,
    request: Request,
    ctx: ApiContext = Depends(context),  # noqa: B008
) -> Response:
    def act(user: SessionUser, form: Mapping[str, str]) -> Response:
        raw = form.get("choice", "")
        if not raw.isdigit():
            raise DomainValidationError("choose one of the options")  # noqa: TRY003
        _review(ctx).resolve(question_id, int(raw), actor=user.id)
        return RedirectResponse("/ui/onboarding/questions", status_code=303)

    return await _post(request, ctx, Permission.REVIEW_KNOWLEDGE, act)


# --- onboarding requests (ADR-0015 §4, WP-O5) -----------------------------------------


@router.get("/ui/onboarding/requests")
def onboarding_requests(request: Request, ctx: ApiContext = Depends(context)) -> Response:  # noqa: B008
    def build(user: SessionUser) -> Response:
        return _render(
            request, ctx, "onboarding_requests.html", user, requests=_requests(ctx).requests()
        )

    return _page(request, ctx, Permission.REVIEW_KNOWLEDGE, build)


@router.post("/ui/onboarding/requests/{request_id}")
async def onboarding_request_decide(
    request_id: str,
    request: Request,
    ctx: ApiContext = Depends(context),  # noqa: B008
) -> Response:
    def act(user: SessionUser, form: Mapping[str, str]) -> Response:
        _requests(ctx).decide(request_id, form.get("decision", ""), actor=user.id)  # type: ignore[arg-type]
        return RedirectResponse("/ui/onboarding/requests", status_code=303)

    return await _post(request, ctx, Permission.REVIEW_KNOWLEDGE, act)
