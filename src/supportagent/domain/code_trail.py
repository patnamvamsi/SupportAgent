"""Code-aware RCA (ADR-0022 §5, WP-216): follow a logged error into the system's code.

Two pure steps, so RCA and its tests share them:

1. :func:`errors_in` reads log lines (oldest first) and finds the errors in them:
   - **stack traces**: Python tracebacks (``File "…", line N, in f``), Java
     (``at a.b.C.m(C.java:12)``) and Node (``at f (/app/x.js:12:3)``), with the
     exception line that names what was raised;
   - **logged errors**: a line at ERROR, CRITICAL or FATAL level, with the logger
     name when the format shows one (``[ERROR] app.ingest.feed: …``).

   The same error repeated is one error with a count.
2. :func:`locate` finds an error in the code onboarding read (the workspace's
   snapshot of each repository, ADR-0023), among the files of the component
   that logged it (:class:`CodeRoot`, from the Compose build context and the
   Dockerfile's ``COPY``):
   - a **frame** maps its path in the container to a repository file, through the
     ``COPY`` destination when known, else by the longest unique path suffix.
     Frames in installed libraries (``site-packages``, ``node_modules``) are
     never the system's code;
   - a **logged message** is matched against the string literals in the
     component's code, with placeholders (``{x}``, ``%s``) matching anything,
     preferring the logger's module.

A located error carries the excerpt around its line and the commit the
snapshot was read at. Nothing here guesses: an error that can't be placed on
exactly one line stays unlocated, and says why.
"""

from __future__ import annotations

import posixpath
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

#: Lines of code shown either side of a located line.
EXCERPT_RADIUS = 3
#: A logged message is matched on at most this many characters.
_MESSAGE_CHARS = 300
#: A literal must have this much fixed text to identify a message.
_MIN_LITERAL = 8

_PY_FRAME = re.compile(r'^\s*File "(?P<path>[^"]+)", line (?P<line>\d+), in (?P<fn>\S+)')
_JAVA_FRAME = re.compile(
    r"^\s*at (?P<cls>[\w$.]+)\.(?P<fn>[\w$<>]+)"
    r"\((?P<file>[\w$-]+\.(?:java|kt|scala)):(?P<line>\d+)\)"
)
_NODE_FRAME = re.compile(
    r"^\s*at (?:(?P<fn>[^\s(]+) \()?(?P<path>/[^\s():]+\.[cm]?[jt]sx?):(?P<line>\d+):\d+\)?\s*$"
)
_PY_START = "Traceback (most recent call last):"
#: ``KeyError: 'data'``, ``app.auth.LoginError: denied``, ``java.lang.IllegalStateException``.
_EXCEPTION = re.compile(
    r"^(?P<type>(?:[A-Za-z_][\w]*\.)*[A-Za-z_]\w*(?:Error|Exception|Exit|Interrupt|Fault|Failure))"
    r"(?::\s*(?P<message>.*))?$"
)
_LEVEL = re.compile(r"\b(?P<level>ERROR|CRITICAL|FATAL|SEVERE)\b")
#: ``app.ingest.feed: message`` after the level, as Python's logging formats it.
_LOGGER = re.compile(
    r"\b(?:ERROR|CRITICAL|FATAL|SEVERE)\]?\s*[-:]?\s*"
    r"(?P<logger>[A-Za-z_][\w]*(?:\.[\w]+)*)\s*[:-]\s+(?P<message>.+)$"
)
#: Leading timestamps and levels, so the message itself is what's matched.
_PREFIX = re.compile(
    r"^\s*(?:\d{4}-\d{2}-\d{2}[ T][\d:.,]+(?:Z|[+-]\d{2}:?\d{2})?\s*)?"
    r"(?:\[?(?:ERROR|CRITICAL|FATAL|SEVERE)\]?\s*[-:]?\s*)?"
)
#: Path segments that mean an installed library, never the system's own code.
_LIBRARY = ("site-packages/", "dist-packages/", "node_modules/", "/lib/python", "/usr/lib/")
_STRING = re.compile(r"""(?P<prefix>[rbfRBF]{0,2})(?P<q>"(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*')""")
_PLACEHOLDER = re.compile(r"\{[^{}]*\}|%[-+ #0]*\d*(?:\.\d+)?[sdifrxXeEgGcoa%]")


@dataclass(frozen=True, slots=True)
class Frame:
    """One stack frame as logged: ``path`` is as the process saw it (container path)."""

    path: str
    line: int
    function: str = ""


@dataclass(slots=True)
class LoggedError:
    """One distinct error in the logs, oldest occurrence first."""

    #: The exception line (``KeyError: 'data'``) or the logged message.
    text: str
    kind: str  # "trace" | "logged"
    frames: list[Frame] = field(default_factory=list)
    logger: str | None = None
    #: The log line it was read from (the exception line, or the logged line).
    line: str = ""
    count: int = 1

    def key(self) -> tuple[str, str, tuple[tuple[str, int], ...]]:
        return (self.kind, self.text, tuple((f.path, f.line) for f in self.frames))


def errors_in(lines: Sequence[str]) -> list[LoggedError]:
    """The distinct errors in ``lines`` (oldest first), most recent last."""
    found: list[LoggedError] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if _PY_START in line:
            error, i = _python_trace(lines, i + 1)
            if error is not None:
                found.append(error)
            continue
        java = _java_trace(lines, i)
        if java is not None:
            error, i = java
            found.append(error)
            continue
        node = _node_trace(lines, i)
        if node is not None:
            error, i = node
            found.append(error)
            continue
        logged = _logged(line)
        if logged is not None:
            found.append(logged)
        i += 1
    return _distinct(found)


def _python_trace(lines: Sequence[str], start: int) -> tuple[LoggedError | None, int]:
    frames: list[Frame] = []
    i = start
    while i < len(lines):
        frame = _PY_FRAME.match(lines[i])
        if frame is not None:
            frames.append(Frame(frame["path"], int(frame["line"]), frame["fn"]))
            i += 1
            continue
        text = lines[i].strip()
        exception = _EXCEPTION.match(text)
        if exception is not None and frames:
            return LoggedError(text[:_MESSAGE_CHARS], "trace", frames, line=lines[i]), i + 1
        if lines[i].startswith((" ", "\t")) or not text:
            i += 1  # the source line Python prints under each frame
            continue
        break
    return (LoggedError("", "trace", frames) if frames else None), i


def _java_trace(lines: Sequence[str], i: int) -> tuple[LoggedError, int] | None:
    exception = _EXCEPTION.match(_strip_prefix(lines[i]))
    if exception is None or i + 1 >= len(lines) or not _JAVA_FRAME.match(lines[i + 1]):
        return None
    frames: list[Frame] = []
    j = i + 1
    while j < len(lines) and (frame := _JAVA_FRAME.match(lines[j])) is not None:
        package = frame["cls"].rsplit(".", 1)[0].replace(".", "/") if "." in frame["cls"] else ""
        frames.insert(
            0, Frame(posixpath.join(package, frame["file"]), int(frame["line"]), frame["fn"])
        )
        j += 1
    text = _strip_prefix(lines[i]).strip()[:_MESSAGE_CHARS]
    return LoggedError(text, "trace", frames, line=lines[i]), j


def _node_trace(lines: Sequence[str], i: int) -> tuple[LoggedError, int] | None:
    exception = _EXCEPTION.match(_strip_prefix(lines[i]))
    if exception is None or i + 1 >= len(lines) or not _NODE_FRAME.match(lines[i + 1]):
        return None
    frames: list[Frame] = []
    j = i + 1
    while j < len(lines) and (frame := _NODE_FRAME.match(lines[j])) is not None:
        frames.insert(0, Frame(frame["path"], int(frame["line"]), frame["fn"] or ""))
        j += 1
    text = _strip_prefix(lines[i]).strip()[:_MESSAGE_CHARS]
    return LoggedError(text, "trace", frames, line=lines[i]), j


def _logged(line: str) -> LoggedError | None:
    if _LEVEL.search(line) is None:
        return None
    named = _LOGGER.search(line)
    if named is not None:
        message, logger = named["message"].strip(), named["logger"]
    else:
        message, logger = _strip_prefix(line).strip(), None
    if not message:
        return None
    return LoggedError(message[:_MESSAGE_CHARS], "logged", logger=logger, line=line)


def _strip_prefix(line: str) -> str:
    match = _PREFIX.match(line)
    return line[match.end() :] if match else line


def _distinct(found: Sequence[LoggedError]) -> list[LoggedError]:
    """One entry per distinct error, at the position of its latest occurrence."""
    latest: dict[tuple[str, str, tuple[tuple[str, int], ...]], LoggedError] = {}
    for error in found:
        key = error.key()
        if key in latest:
            seen = latest.pop(key)
            error.count += seen.count
        latest[key] = error
    return list(latest.values())


# --- locating -------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CodeRoot:
    """Where a component's code is: a directory in the snapshot, and its path in the image."""

    #: ``<repo>/<dir>`` in the workspace snapshot ("" for the repository's root).
    directory: str
    #: The ``COPY`` destination in the image (``/app``), when the Dockerfile says.
    container: str | None = None


@dataclass(frozen=True, slots=True)
class Located:
    """An error placed on one line of the system's code."""

    #: ``<repo>/<path>`` in the snapshot.
    file: str
    line: int
    function: str
    #: ``(line number, text)`` around ``line``.
    excerpt: tuple[tuple[int, str], ...]
    how: str  # "frame" | "message"
    commit: str | None = None

    def ref(self) -> str:
        at = f"@{self.commit[:12]}" if self.commit else ""
        return f"{self.file}:{self.line}{at}"


@dataclass(frozen=True, slots=True)
class Placement:
    """Where an error is in the code, or why it couldn't be placed."""

    located: tuple[Located, ...] = ()
    why: str = ""


def locate(
    error: LoggedError,
    roots: Sequence[CodeRoot],
    files: Mapping[str, str],
    commits: Mapping[str, str] | None = None,
    *,
    max_frames: int = 3,
) -> Placement:
    """``error`` in the component's code: its innermost system frames, or its message's line."""
    if not roots:
        return Placement(why="onboarding found no code for this component")
    own = {k: v for k, v in files.items() if _under(k, roots)}
    if not own:
        return Placement(why="none of this component's code was read")
    if error.kind == "trace":
        placed = _frames(error, roots, own, commits or {}, max_frames)
        if placed:
            return Placement(tuple(placed))
        if error.frames:
            return Placement(why="no frame is in this component's code")
    return _message(error, roots, own, commits or {})


def _under(key: str, roots: Sequence[CodeRoot]) -> bool:
    return any(r.directory in ("", key) or key.startswith(r.directory + "/") for r in roots)


def _frames(
    error: LoggedError,
    roots: Sequence[CodeRoot],
    own: Mapping[str, str],
    commits: Mapping[str, str],
    max_frames: int,
) -> list[Located]:
    """Innermost first: the frame that raised, then its callers."""
    placed: list[Located] = []
    for frame in reversed(error.frames):
        if any(marker in frame.path for marker in _LIBRARY):
            continue
        key = _file_for(frame.path, roots, own)
        if key is None:
            continue
        found = _at(key, frame.line, function=frame.function, how="frame", own=own, commits=commits)
        if found is not None:
            placed.append(found)
        if len(placed) >= max_frames:
            break
    return placed


def _file_for(path: str, roots: Sequence[CodeRoot], own: Mapping[str, str]) -> str | None:
    """The snapshot file a container path is: by ``COPY`` destination, else unique suffix."""
    clean = posixpath.normpath(path)
    for root in roots:
        if root.container and (
            clean == root.container or clean.startswith(root.container.rstrip("/") + "/")
        ):
            rel = clean[len(root.container.rstrip("/")) :].lstrip("/")
            key = posixpath.join(root.directory, rel) if root.directory else rel
            if key in own:
                return key
    parts = clean.strip("/").split("/")
    for size in range(len(parts), 0, -1):
        suffix = "/".join(parts[-size:])
        matches = [k for k in own if k == suffix or k.endswith("/" + suffix)]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            return None  # ambiguous at the longest suffix: shorter ones only widen it
    return None


def _message(
    error: LoggedError,
    roots: Sequence[CodeRoot],
    own: Mapping[str, str],
    commits: Mapping[str, str],
) -> Placement:
    text = error.text
    if error.kind == "trace":
        text = text.split(":", 1)[1].strip() if ":" in text else ""
    if len(text) < _MIN_LITERAL:
        return Placement(why="the message is too short to find in the code")
    preferred = _module_files(error.logger, own) if error.logger else []
    hits: list[tuple[str, int]] = []
    for key in preferred or sorted(own):
        hits.extend((key, n) for n in _literal_lines(own[key], text))
        if preferred and hits:
            break
    if not hits and preferred:
        for key in sorted(own):
            if key not in preferred:
                hits.extend((key, n) for n in _literal_lines(own[key], text))
    if not hits:
        return Placement(why="no string in this component's code matches the message")
    if len(hits) > 1:
        return Placement(why=f"the message matches {len(hits)} places in the code")
    key, line = hits[0]
    found = _at(
        key, line, function=_function_at(own[key], line), how="message", own=own, commits=commits
    )
    return (
        Placement((found,)) if found is not None else Placement(why="the line is outside the file")
    )


def _module_files(logger: str, own: Mapping[str, str]) -> list[str]:
    """``app.ingest.feed`` → the snapshot files that are that module."""
    rel = logger.replace(".", "/")
    return sorted(
        k
        for k in own
        if k.endswith(f"/{rel}.py") or k.endswith(f"/{rel}/__init__.py") or k in (f"{rel}.py",)
    )


def _literal_lines(source: str, message: str) -> list[int]:
    """The lines of ``source`` holding a string literal that could have produced ``message``."""
    found: list[int] = []
    for number, text in enumerate(source.splitlines(), start=1):
        for match in _STRING.finditer(text):
            body = match["q"][1:-1]
            if _matches(body, message):
                found.append(number)
                break
    return found


def _matches(literal: str, message: str) -> bool:
    parts = _PLACEHOLDER.split(literal)
    fixed = "".join(parts)
    if len(fixed.strip()) < _MIN_LITERAL:
        return False
    pattern = ".*?".join(re.escape(p) for p in parts)
    # A literal that ends in a placeholder may be followed by more text; one that ends in
    # fixed text must end the message, or be its prefix in a longer formatted line.
    return re.search(pattern, message) is not None


def _function_at(source: str, line: int) -> str:
    """The innermost ``def`` or ``class`` that encloses ``line`` (Python), else ""."""
    lines = source.splitlines()
    for text in reversed(lines[: max(0, line - 1)]):
        match = re.match(r"\s*(?:async\s+)?(?:def|class)\s+(\w+)", text)
        if match:
            return match.group(1)
    return ""


def _at(  # noqa: PLR0913 — where, and what to read it from
    key: str,
    line: int,
    *,
    function: str,
    how: str,
    own: Mapping[str, str],
    commits: Mapping[str, str],
) -> Located | None:
    lines = own[key].splitlines()
    if not 1 <= line <= len(lines):
        return None
    start, end = max(1, line - EXCERPT_RADIUS), min(len(lines), line + EXCERPT_RADIUS)
    excerpt = tuple((n, lines[n - 1]) for n in range(start, end + 1))
    return Located(key, line, function, excerpt, how, commit_for(key, commits))


def commit_for(key: str, commits: Mapping[str, str]) -> str | None:
    """The commit of the deepest checkout holding ``key`` (``commits``: directory → sha)."""
    best: tuple[int, str | None] = (-1, None)
    for directory, sha in commits.items():
        if (directory == "" or key.startswith(directory + "/")) and len(directory) > best[0]:
            best = (len(directory), sha)
    return best[1]


def code_roots(document: Mapping[str, object], service: str) -> list[CodeRoot]:
    """The roots ``code_map.json`` gives the component a catalog service names."""
    components = document.get("components")
    if not isinstance(components, dict):
        return []
    wanted = [k for k in components if k == f"service:{service}" or k.split(":", 1)[-1] == service]
    roots: list[CodeRoot] = []
    for key in sorted(wanted):
        for entry in components[key] if isinstance(components[key], list) else []:
            if isinstance(entry, dict) and isinstance(entry.get("directory"), str):
                container = entry.get("container")
                roots.append(
                    CodeRoot(entry["directory"], container if isinstance(container, str) else None)
                )
    return roots


__all__ = [
    "EXCERPT_RADIUS",
    "CodeRoot",
    "Frame",
    "Located",
    "LoggedError",
    "Placement",
    "code_roots",
    "commit_for",
    "errors_in",
    "locate",
]
