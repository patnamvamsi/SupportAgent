"""The plugin manifest (ADR-0015 §2, WP-O1): one model for everything pluggable.

A plugin is ``plugins/<id>/plugin.yaml``. It may provide any of:

- a **pack** (ADR-0011 §1), by id under ``paths.packs``: taxonomy, hypotheses,
  probes, runbooks, prompt fragments, lab scenarios;
- **capabilities**: read-only evidence, each with one result schema;
- **backends**: how a capability is served, a first-party adapter (signed,
  in-process) or an MCP server (out of process);
- **extractors**: what it can read off a system during onboarding (WP-O3);
- **detectors**: the signals that say a system needs it (§2: how an instance
  knows what to ask for);
- **requires**: one least-privilege access contract per backend, quoted
  verbatim in an onboarding request and verified at provision (WP-O5).

What a manifest may never do is fixed here, at load: add authority. Every
plugin is ``T0-read``; a third-party plugin can't ship in-process code; a
backend can only serve a capability the plugin declares; a contract that
grants writes doesn't load.
"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import Field, field_validator, model_validator

from supportagent.domain.model.base import DomainModel

#: The plugin API this core implements; a manifest's ``core_api`` must admit it.
CORE_API = (1, 0)
_ID = r"^[a-z0-9][a-z0-9-]{1,40}$"
_SEMVER = r"^\d+\.\d+\.\d+$"
_CAPABILITY = r"^[a-z0-9_]+(\.[a-z0-9_]+)+$"
_CORE_API = re.compile(r"^>=(\d+)\.(\d+),<(\d+)$")
#: Grant text that means more than read-only; a contract containing it doesn't load.
_WRITE_GRANT = re.compile(
    r"\b(INSERT|UPDATE|DELETE|ALTER|DROP|CREATE\s+TABLE|TRUNCATE|GRANT\s+DBA|"
    r"ACCOUNTADMIN|SYSADMIN|SECURITYADMIN|OPERATE|cluster-admin|write|admin)\b",
    re.IGNORECASE,
)


class CapabilitySpec(DomainModel):
    """One read-only capability. A built-in tool serves it, or (ADR-0016) the plugin
    declares its ``result_schema`` and an MCP server serves it: no core code."""

    description: str = Field(min_length=1)
    #: ADR-0016: the result's JSON schema (an object with ``required`` properties).
    #: Runbook checks compile against it; every result is validated against it.
    result_schema: dict[str, object] | None = None
    #: Argument keys passed literally (a reviewed query), not bound from the catalog.
    literal_args: list[str] = Field(default_factory=list)

    @field_validator("result_schema")
    @classmethod
    def _an_object(cls, value: dict[str, object] | None) -> dict[str, object] | None:
        if value is None:
            return value
        props = value.get("properties")
        required = value.get("required", [])
        if value.get("type") != "object" or not isinstance(props, dict):
            raise ValueError("result_schema must be an object schema with properties")  # noqa: TRY003
        if not isinstance(required, list) or not set(map(str, required)) <= set(props):
            raise ValueError("result_schema: every required key must be a property")  # noqa: TRY003
        return value


class McpBackend(DomainModel):
    image: str = Field(min_length=1)
    tools: list[str] = Field(min_length=1)


class Backend(DomainModel):
    """One way to serve the capabilities matching ``capability`` (a glob such as ``oracle.*``)."""

    capability: str = Field(min_length=1)
    first_party: str | None = None
    mcp: McpBackend | None = None
    #: The ``requires`` contract this backend's credential satisfies.
    access: str | None = None

    @model_validator(mode="after")
    def _one_kind(self) -> Backend:
        if (self.first_party is None) == (self.mcp is None):
            raise ValueError("a backend is either first_party or mcp")  # noqa: TRY003
        return self


_TEMPLATE = re.compile(r"\{(\w+)\}")
GraphKind = Literal["Service", "Job", "UI", "Database", "Datastore", "Topic", "Runtime", "External"]
#: The relationships a declared rule may assert (the system graph's vocabulary).
RULE_EDGES = frozenset(
    {"calls", "uses", "reads", "writes", "consumes", "publishes", "runs_on", "depends_on"}
)


class NodeTemplate(DomainModel):
    """A graph node a rule yields. ``{name}`` (and any named group) fill ``id``, lowercased."""

    id: str = Field(pattern=r"^[a-z]+:[^\s]+$")
    kind: GraphKind
    tech: list[str] = Field(default_factory=list)


class ExtractRule(DomainModel):
    """ADR-0016: one declarative rule over a config file's flattened keys.

    A leaf whose dotted key matches ``key`` and whose string value matches
    ``value`` (named groups in either fill the templates) yields, from the
    repository's component:

    - ``own``: ``node`` *is* the component (``name`` in a ``package.json``);
    - ``node`` (+ ``edge``): a node it relates to (``uses database:{name}``);
    - ``to`` + ``edge``: a relationship to a node found elsewhere (``calls service:{name}``);
    - ``tech``: technology the component has (a dependency it declares).

    ``component`` (ADR-0022, WP-214) makes another node the subject instead of
    the repository's component, for a file that describes many components (a
    Compose file, Kubernetes manifests): ``services.(?P<svc>[^.]+).depends_on``
    with ``component: service:{svc}`` relates each service, not the repository.

    ``container`` (ADR-0027 §4, BL-058) names ``component``'s container, the one
    a recovery step acts on: ``{name}`` from a ``container_name``, say. Besides
    the groups it may use the extractor's ``vars`` and ``{dir}`` (the file's
    directory, as a name). An ``inferred`` name (a default the runtime would
    pick) gives way to a declared one in the same file, and a person confirms it.
    """

    key: str = Field(min_length=1)
    value: str = "(?P<name>.+)"
    own: bool = False
    node: NodeTemplate | None = None
    edge: str | None = None
    to: str | None = None
    tech: list[str] = Field(default_factory=list)
    component: NodeTemplate | None = None
    #: ADR-0023 §3: the matched value says where ``component``'s code comes from:
    #: its build ``context`` (relative to the file) or the ``dockerfile`` inside
    #: it. The Dockerfile's ``COPY``/``ADD`` sources are the code it runs.
    code_root: Literal["context", "dockerfile"] | None = None
    container: str | None = None
    inferred: bool = False

    @model_validator(mode="after")
    def _well_formed(self) -> ExtractRule:
        for pattern in (self.key, self.value):
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(f"bad regex {pattern!r}: {exc}") from exc  # noqa: TRY003
        groups = set(re.compile(self.value).groupindex) | set(re.compile(self.key).groupindex)
        for template in (
            self.node.id if self.node else None,
            self.to,
            self.component.id if self.component else None,
        ):
            if template and not set(_TEMPLATE.findall(template)) <= groups:
                raise ValueError(f"{template!r} names a group {self.value!r} lacks")  # noqa: TRY003
        if self.edge is not None and self.edge not in RULE_EDGES:
            raise ValueError(f"edge {self.edge!r} is not one of {sorted(RULE_EDGES)}")  # noqa: TRY003
        if self.own and (self.node is None or self.edge or self.to or self.component):
            raise ValueError("an own rule names the component's node and nothing else")  # noqa: TRY003
        if self.to is not None and (self.edge is None or self.node is not None):
            raise ValueError("a to rule needs an edge and no node")  # noqa: TRY003
        if self.code_root and (self.component is None or "name" not in groups):
            raise ValueError("a code_root rule names its component and a 'name' group")  # noqa: TRY003
        if self.container is not None and self.component is None:
            raise ValueError("a container rule names its component")  # noqa: TRY003
        if self.inferred and self.container is None:
            raise ValueError("only a container can be inferred")  # noqa: TRY003
        if not (self.own or self.node or self.to or self.tech or self.code_root or self.container):
            raise ValueError("a rule yields a node, an edge, tech, a code root or a container")  # noqa: TRY003
        return self


class ExtractVar(DomainModel):
    """A value one file gives every rule's ``container``: its leaf at ``key``, else ``default``.

    ``default`` may use ``{dir}``, the file's directory as a name (lowercased,
    with only letters, digits, ``_`` and ``-`` kept), or the repository's name
    for a file at its root.
    """

    key: str = Field(min_length=1)
    default: str = Field(min_length=1)

    @model_validator(mode="after")
    def _well_formed(self) -> ExtractVar:
        try:
            re.compile(self.key)
        except re.error as exc:
            raise ValueError(f"bad regex {self.key!r}: {exc}") from exc  # noqa: TRY003
        if not set(_TEMPLATE.findall(self.default)) <= {"dir"}:
            raise ValueError(f"{self.default!r}: a default may use only {{dir}}")  # noqa: TRY003
        return self


#: What a code rule matches in a Python module (ADR-0023 §3, WP-221).
CodeMatch = Literal["call", "decorator", "assign", "string", "import"]
#: The relationships a code rule may assert; ``part_of`` points the node at its component.
CODE_EDGES = RULE_EDGES | {"part_of", "scheduled_by"}


class CodeRule(DomainModel):
    """ADR-0023 §3: one library fact read off source code, with no code executed.

    ``match`` picks the construct and ``name`` (a regex, matched in full) which one:

    - ``call``: a call to a function or method named ``name``; the value is
      argument ``arg`` (an index) or keyword ``kwarg``, resolved through
      constants, ``os.getenv`` defaults and imports (an f-string becomes a
      ``*`` pattern; a list yields each item);
    - ``decorator``: a function decorated by ``name`` (``task``, ``get``); the
      value is the function's name, or the decorator's ``arg``/``kwarg``;
    - ``assign``: an assignment to ``name`` (``__tablename__``, ``db_table``);
      the value is what is assigned;
    - ``string``: a string literal matching ``value`` (SQL ``INSERT INTO t``);
    - ``import``: an imported top-level package named ``name`` (a vendor's SDK).

    ``value`` (named groups allowed) filters and captures the value; ``node``
    (``{value}``, the groups and ``{owner}``, the component's name, fill it) is
    what the rule finds, and ``edge``
    relates the code's component to it (``publishes topic:{value}``), or the
    node to the component when ``reverse`` (a job ``part_of`` its service).
    ``imports`` limits the rule to modules importing one of those packages, and
    ``receiver`` (a regex, searched) a ``call`` to methods on a matching object
    (``self.kafka_producer.send``: ``producer``). With ``callable``, the argument
    is a function reference and its name is the value (``add_job(sync_bars)``).
    """

    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{1,60}$")
    match: CodeMatch
    name: str = ".*"
    value: str = "(?P<value>.+)"
    arg: int | None = Field(default=None, ge=0)
    kwarg: str | None = None
    imports: list[str] = Field(default_factory=list)
    receiver: str | None = None
    callable: bool = False
    node: NodeTemplate
    edge: str
    reverse: bool = False

    @model_validator(mode="after")
    def _well_formed(self) -> CodeRule:
        for pattern in (self.name, self.value, self.receiver or ""):
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(f"bad regex {pattern!r}: {exc}") from exc  # noqa: TRY003
        if self.receiver is not None and self.match != "call":
            raise ValueError("receiver applies to call rules only")  # noqa: TRY003
        groups = set(re.compile(self.value).groupindex) | {"value", "owner"}
        if not set(_TEMPLATE.findall(self.node.id)) <= groups:
            raise ValueError(f"{self.node.id!r} names a group {self.value!r} lacks")  # noqa: TRY003
        if self.edge not in CODE_EDGES:
            raise ValueError(f"edge {self.edge!r} is not one of {sorted(CODE_EDGES)}")  # noqa: TRY003
        if self.match == "call" and self.arg is None and self.kwarg is None:
            raise ValueError("a call rule names the argument it reads (arg or kwarg)")  # noqa: TRY003
        return self


class Extractor(DomainModel):
    """A discovery rule for WP-O3: a file glob or ``cmdb:<class>``, and what it yields.

    ``extract`` names a built-in extractor (documentation of what core code
    reads). ADR-0016 makes the rest declarative, with no core code:

    - a file glob with a ``format`` and ``rules`` (:class:`ExtractRule`);
    - ``cmdb:<class>`` with a ``node``: installed CIs of that class become that
      node (``{name}`` is the CI's name).
    """

    match: str = Field(min_length=1)
    extract: str | None = None
    #: ``lines``: one ``key value`` per line, split at the first space (``go.mod``, ``Gemfile``).
    format: Literal["json", "yaml", "env", "properties", "lines", "python"] | None = None
    rules: list[ExtractRule] = Field(default_factory=list)
    #: BL-058: values each matching file gives its rules' ``container`` templates.
    vars: dict[str, ExtractVar] = Field(default_factory=dict)
    node: NodeTemplate | None = None
    #: ADR-0023 §3: with ``format: python``, the library facts read off the code.
    code: list[CodeRule] = Field(default_factory=list)

    @model_validator(mode="after")
    def _one_kind(self) -> Extractor:
        if (self.format == "python") != bool(self.code):
            raise ValueError("code rules go with format: python, and only there")  # noqa: TRY003
        if self.code and (self.rules or self.extract or self.node):
            raise ValueError("a python extractor declares code rules and nothing else")  # noqa: TRY003
        declared = bool(self.rules) or self.node is not None or bool(self.code)
        if (self.extract is None) == (not declared):
            raise ValueError("an extractor names a built-in (extract) or declares rules or a node")  # noqa: TRY003
        if self.rules and (self.format is None or self.match.startswith("cmdb:")):
            raise ValueError("rules need a file glob and a format")  # noqa: TRY003
        if self.node is not None and not self.match.startswith("cmdb:"):
            raise ValueError("a node extractor matches a cmdb:<class>")  # noqa: TRY003
        if self.vars and not self.rules:
            raise ValueError("vars fill rules' container names; declare rules too")  # noqa: TRY003
        known = {"dir", *self.vars}
        for rule in self.rules:
            if rule.container is None:
                continue
            groups = set(re.compile(rule.value).groupindex) | set(re.compile(rule.key).groupindex)
            if not set(_TEMPLATE.findall(rule.container)) <= groups | known:
                raise ValueError(  # noqa: TRY003
                    f"{rule.container!r} names a value neither the rule nor vars give"
                )
        return self


class Signal(DomainModel):
    """One piece of evidence a system needs the plugin. Exactly one kind is set.

    - ``files`` (+ ``contains``): a repository file matching the glob (and the regex);
    - ``incidents`` (+ ``min_share``): the share of incidents whose text matches;
    - ``docs`` (+ ``min_pages``): current pages (not labelled legacy or draft) that
      mention the regex;
    - ``cmdb_class``: an installed CI of that class;
    - ``git_host``: the manifest's repositories live there;
    - ``changes_caused`` : at least this share of incidents was caused by a change.
    """

    files: str | None = None
    contains: str | None = None
    incidents: str | None = None
    min_share: float = Field(default=0.05, gt=0, le=1)
    docs: str | None = None
    min_pages: int = Field(default=2, ge=1)
    cmdb_class: str | None = None
    git_host: str | None = None
    changes_caused: float | None = Field(default=None, gt=0, le=1)
    weight: float = Field(default=1.0, gt=0, le=1)

    @model_validator(mode="after")
    def _one_kind(self) -> Signal:
        kinds = [
            self.files,
            self.incidents,
            self.docs,
            self.cmdb_class,
            self.git_host,
            self.changes_caused,
        ]
        if sum(k is not None for k in kinds) != 1:
            raise ValueError("a signal has exactly one kind")  # noqa: TRY003
        if self.contains is not None and self.files is None:
            raise ValueError("contains needs files")  # noqa: TRY003
        for pattern in (self.contains, self.incidents, self.docs):
            if pattern is not None:
                try:
                    re.compile(pattern)
                except re.error as exc:
                    raise ValueError(f"bad regex {pattern!r}: {exc}") from exc  # noqa: TRY003
        return self

    @property
    def kind(self) -> str:
        for name in ("files", "incidents", "docs", "cmdb_class", "git_host", "changes_caused"):
            if getattr(self, name) is not None:
                return name
        raise AssertionError("validated")  # pragma: no cover


class Detectors(DomainModel):
    signals: list[Signal] = Field(min_length=1)
    #: The summed weight of fired signals that selects the plugin.
    min_score: float = Field(default=1.0, gt=0)


class TargetFinder(DomainModel):
    """Where onboarding finds the entities a contract is requested for (WP-O5). One kind:

    - ``graph`` (+ ``tech``): system-graph nodes of that kind (and technology);
    - ``repos``: the manifest's repositories on that host (``github``);
    - ``cmdb_class`` (+ ``name``): installed CIs of that class, named by the
      regex's group (``^(.+) \\(Snowflake\\)$``);
    - ``docs``: a regex whose group names the target in a current page.
    """

    graph: str | None = None
    tech: str | None = None
    repos: str | None = None
    cmdb_class: str | None = None
    name: str | None = None
    docs: str | None = None

    @model_validator(mode="after")
    def _one_kind(self) -> TargetFinder:
        kinds = [k for k in (self.graph, self.repos, self.cmdb_class, self.docs) if k is not None]
        if len(kinds) != 1:
            raise ValueError("a target finder has exactly one of graph, repos, cmdb_class, docs")  # noqa: TRY003
        for pattern in (self.name, self.docs):
            if pattern is None:
                continue
            try:
                groups = re.compile(pattern).groups
            except re.error as exc:
                raise ValueError(f"bad regex {pattern!r}: {exc}") from exc  # noqa: TRY003
            if groups != 1:
                raise ValueError(f"regex {pattern!r} needs exactly one group: the target")  # noqa: TRY003
        return self


class AccessContract(DomainModel):
    """The least-privilege grant a backend needs, quoted verbatim in a request."""

    description: str = Field(min_length=1)
    grant: str = Field(min_length=1)
    #: The kind of system entity the access is for (one request per entity).
    target: Literal["Database", "Runtime", "Cluster", "Repository", "Observability", "Account"]
    #: Probes run at provision (WP-O5): what must work, and what must be refused.
    verify_can: list[str] = Field(min_length=1)
    verify_cannot: list[str] = Field(min_length=1)
    #: ADR-0019 (WP-O5b): the built-in verifier that runs these probes (``oracle``,
    #: ``mongodb``, ``rabbitmq``). Without one a credential can't be proven read-only,
    #: so it isn't bound. Verifiers are core code: a plugin names one, never ships one.
    verifier: str | None = Field(default=None, pattern=_ID)
    #: Where the targets are found; one request per target.
    find: TargetFinder

    @field_validator("grant")
    @classmethod
    def _read_only(cls, value: str) -> str:
        match = _WRITE_GRANT.search(value)
        if match is not None:
            raise ValueError(  # noqa: TRY003
                f"grant {value!r} asks for more than read-only ({match.group(0)!r})"
            )
        return value


class LabelSpec(DomainModel):
    """A taxonomy label this plugin's stack adds (``<domain>/<signal>``)."""

    id: str = Field(pattern=r"^[a-z0-9_]+/[a-z0-9_]+$")
    description: str = Field(min_length=1)


class CauseSpec(DomainModel):
    """A known cause in this stack (WP-O4): what onboarding maps past incidents to.

    Ids are ``<area>/<cause>`` (``oracle/lock_contention``); the built-in
    causes (``recent_change_push``, ``upstream_provider``) have no area.
    """

    id: str = Field(pattern=r"^[a-z0-9_]+(/[a-z0-9_]+)?$")
    description: str = Field(min_length=1)

    @property
    def hypothesis(self) -> str:
        """WP-O6a: the pack hypothesis that tests it (``oracle/lock_contention`` ->
        ``oracle_lock_contention``; a built-in cause is a common hypothesis already)."""
        return cause_hypothesis(self.id)


def cause_hypothesis(cause: str) -> str:
    return cause.replace("/", "_")


#: ``{path|filter:arg|...}`` in a discovery template.
PLACEHOLDER = re.compile(r"\{([^{}]+)\}")
#: What a discovery template's filters may do to a value.
DISCOVERY_FILTERS = frozenset({"lower", "after_last", "strip_prefix"})
#: Discovery's relationships: a declared rule's, plus containment.
DISCOVERY_EDGES = RULE_EDGES | {"part_of"}
_PATH = re.compile(r"^[a-z_][a-z0-9_]*(\.[a-z_][a-z0-9_]*)*$")


def template_paths(template: str) -> list[str]:
    """The value paths a template reads, in order (filters stripped)."""
    return [p.split("|", 1)[0].strip() for p in PLACEHOLDER.findall(template)]


class DiscoveryNode(DomainModel):
    """A node a discovery rule yields. ``id`` is a template (``topic:{t}``), not lowercased."""

    id: str = Field(min_length=3)
    kind: GraphKind
    tech: list[str] = Field(default_factory=list)


class DiscoveryRule(DomainModel):
    """One rule over a live capability's result (ADR-0016 follow-up).

    ``each`` binds names in order, each to a list in the result or in an
    earlier binding (``{g: result.groups, t: g.topics}`` iterates both). A
    mapping iterates as entries, each with ``.key`` and ``.value``.
    Templates read ``target`` (the part after ``@`` in the result's key),
    ``result.<field>`` and bound names, through ``lower``,
    ``after_last:<sep>`` and ``strip_prefix:<text>``. The rule yields a
    ``node``, or an ``edge`` as ``[from, relationship, to]``, for each
    binding. A value a template can't read skips that one yield.
    """

    each: dict[str, str] = Field(default_factory=dict)
    node: DiscoveryNode | None = None
    edge: list[str] | None = Field(default=None, min_length=3, max_length=3)

    @model_validator(mode="after")
    def _well_formed(self) -> DiscoveryRule:
        if (self.node is None) == (self.edge is None):
            raise ValueError("a discovery rule yields a node or an edge")  # noqa: TRY003
        bound: list[str] = []
        for name, path in self.each.items():
            if name in {"target", "result"} or not re.match(r"^[a-z_][a-z0-9_]*$", name):
                raise ValueError(f"each: {name!r} can't be bound")  # noqa: TRY003
            if not _PATH.match(path) or path.split(".")[0] not in {"result", *bound}:
                raise ValueError(f"each: {name}: {path!r} must start at result or an earlier name")  # noqa: TRY003
            bound.append(name)
        templates = (
            [self.node.id] if self.node else [self.edge[0], self.edge[2]] if self.edge else []
        )
        for template in templates:
            for placeholder in PLACEHOLDER.findall(template):
                path, *filters = (part.strip() for part in placeholder.split("|"))
                if not _PATH.match(path) or path.split(".")[0] not in {"target", "result", *bound}:
                    raise ValueError(f"{template!r}: {path!r} reads nothing bound")  # noqa: TRY003
                for f in filters:
                    name, _, arg = f.partition(":")
                    if name not in DISCOVERY_FILTERS or (name != "lower") != bool(arg):
                        raise ValueError(f"{template!r}: unknown filter {f!r}")  # noqa: TRY003
        if self.edge is not None and self.edge[1] not in DISCOVERY_EDGES:
            raise ValueError(f"edge {self.edge[1]!r} is not one of {sorted(DISCOVERY_EDGES)}")  # noqa: TRY003
        return self


class Discovery(DomainModel):
    """How one live capability's result becomes graph facts (layer 2)."""

    #: The provenance its facts carry (``live_k8s``); default ``live_<plugin id>``.
    by: str | None = Field(default=None, pattern=r"^[a-z0-9_]+$")
    rules: list[DiscoveryRule] = Field(min_length=1)


class Provides(DomainModel):
    pack: str | None = Field(default=None, pattern=_ID)
    #: WP-O4: the labels and causes the incident map can use when the plugin applies.
    labels: list[LabelSpec] = Field(default_factory=list)
    causes: list[CauseSpec] = Field(default_factory=list)
    capabilities: dict[str, CapabilitySpec] = Field(default_factory=dict)
    backends: list[Backend] = Field(default_factory=list)
    extractors: list[Extractor] = Field(default_factory=list)
    #: Capabilities other plugins provide that this one's knowledge uses.
    needs: list[str] = Field(default_factory=list)
    #: ADR-0016 follow-up: live capability results to graph facts, by capability name.
    discovery: dict[str, Discovery] = Field(default_factory=dict)

    @field_validator("discovery")
    @classmethod
    def _discovery_names(cls, value: dict[str, Discovery]) -> dict[str, Discovery]:
        bad = [name for name in value if not re.match(_CAPABILITY, name)]
        if bad:
            raise ValueError(f"discovery capability names must look like a.b: {bad}")  # noqa: TRY003
        return value

    @field_validator("capabilities")
    @classmethod
    def _capability_names(cls, value: dict[str, CapabilitySpec]) -> dict[str, CapabilitySpec]:
        bad = [name for name in value if not re.match(_CAPABILITY, name)]
        if bad:
            raise ValueError(f"capability names must look like a.b: {bad}")  # noqa: TRY003
        return value


class PluginManifest(DomainModel):
    """One ``plugins/<id>/plugin.yaml``."""

    id: str = Field(pattern=_ID)
    version: str = Field(pattern=_SEMVER)
    description: str = Field(min_length=1)
    core_api: str
    publisher: Literal["first-party", "third-party"] = "first-party"
    #: A skeleton declares its contracts but has no evaluated knowledge yet:
    #: it can be detected and requested, never leave shadow mode.
    status: Literal["skeleton", "evaluated"] = "skeleton"
    provides: Provides = Field(default_factory=Provides)
    detectors: Detectors
    requires: dict[str, AccessContract] = Field(default_factory=dict)
    trust: Literal["T0-read"] = "T0-read"

    @field_validator("core_api")
    @classmethod
    def _admits_this_core(cls, value: str) -> str:
        match = _CORE_API.match(value.replace(" ", ""))
        if match is None:
            raise ValueError(f"core_api {value!r} must look like '>=1.0,<2'")  # noqa: TRY003
        low = (int(match.group(1)), int(match.group(2)))
        if not low <= CORE_API < (int(match.group(3)), 0):
            raise ValueError(  # noqa: TRY003
                f"core_api {value!r} doesn't admit this core ({CORE_API[0]}.{CORE_API[1]})"
            )
        return value

    @model_validator(mode="after")
    def _no_added_authority(self) -> PluginManifest:
        backends = self.provides.backends
        if self.publisher == "third-party" and any(b.first_party for b in backends):
            raise ValueError(  # noqa: TRY003
                "a third-party plugin ships MCP servers or data only, never in-process code"
            )
        declared = list(self.provides.capabilities)
        for backend in backends:
            if not any(_glob(backend.capability, c) for c in declared):
                raise ValueError(  # noqa: TRY003
                    f"backend for {backend.capability!r} serves no declared capability"
                )
            if backend.access is not None and backend.access not in self.requires:
                raise ValueError(f"backend access {backend.access!r} is not in requires")  # noqa: TRY003
        return self


def _glob(pattern: str, name: str) -> bool:
    return name == pattern or (pattern.endswith(".*") and name.startswith(pattern[:-1]))


__all__ = [
    "CODE_EDGES",
    "CORE_API",
    "RULE_EDGES",
    "AccessContract",
    "Backend",
    "CapabilitySpec",
    "CauseSpec",
    "CodeMatch",
    "CodeRule",
    "Detectors",
    "ExtractRule",
    "ExtractVar",
    "Extractor",
    "GraphKind",
    "LabelSpec",
    "McpBackend",
    "NodeTemplate",
    "PluginManifest",
    "Provides",
    "Signal",
    "TargetFinder",
    "cause_hypothesis",
]
