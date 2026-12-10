"""Research service — shared business logic for research start, poll, and import."""

import re
import time
from collections import defaultdict

from ..core.client import NotebookLMClient
from ..core.constants import RESULT_TYPE_DEEP_REPORT
from ..core.errors import RPCDriftError, RPCError
from ._compat import TypedDict
from ._research_import_selection import import_selected_once
from .errors import ConflictError, ServiceError, ValidationError

VALID_SOURCES = ("web", "drive")
VALID_MODES = ("fast", "deep")

# A research task that was just started can be briefly invisible to the poll RPC
# (issue #346). While blocking on a known task_id, an empty poll is retried for up
# to this many seconds before we conclude the task really does not exist.
NO_RESEARCH_GRACE_SECONDS = 90
# Delay between those retries (capped by poll_interval so callers can ask for faster).
NO_RESEARCH_RETRY_INTERVAL = 5

_CITATION_MARKER_RE = re.compile(r"\[(?:cite:\s*)?([0-9][0-9\s,;\-\u2013\u2014]*)\]", re.IGNORECASE)
_BIBLIOGRAPHY_LINE_RE = re.compile(r"^[ \t]*(\d+)\.[ \t]+(.+)[ \t]*$")
_BIBLIOGRAPHY_HEADING_RE = re.compile(
    r"(?im)^[ \t]{0,3}(?:#{1,6}[ \t]+)?"
    r"(?:sources|references|bibliography|works cited|citations)[ \t]*:?[ \t]*$"
)
_URL_RE = re.compile(r"https?://[^\s<>\])]+")
_TRAILING_URL_CHARS = ".,;:!?)]}"


class ResearchStartResult(TypedDict):
    """Result of starting a research task."""

    task_id: str
    notebook_id: str
    query: str
    source: str
    mode: str
    message: str


class _ResearchStatusOptional(TypedDict, total=False):
    """Additional status fields available when automatic import is requested."""

    imported: bool | None
    import_state: str
    import_error: str
    next_action: str | None


class ResearchStatusResult(_ResearchStatusOptional):
    """Result of polling research status."""

    status: str
    notebook_id: str
    task_id: str | None
    sources_found: int
    sources: list[object]
    report: str
    message: str | None


class ResearchImportResult(TypedDict):
    """Result of importing research sources."""

    notebook_id: str
    imported_count: int
    imported_sources: list[dict[str, object]]
    message: str


def _normalize_url(value: str) -> str:
    """Normalize URLs enough for matching report bibliography links to sources."""
    url = value.strip().strip("<>")
    while url and url[-1] in _TRAILING_URL_CHARS:
        url = url[:-1]
    return url.rstrip("/")


def _extract_urls(text: str) -> list[str]:
    """Extract normalized HTTP(S) URLs while preserving encounter order."""
    urls: list[str] = []
    seen: set[str] = set()
    for match in _URL_RE.finditer(text):
        url = _normalize_url(match.group(0))
        if url and url not in seen:
            urls.append(url)
            seen.add(url)
    return urls


def _expand_citation_numbers(raw: str) -> set[int]:
    """Expand citation expressions such as "1, 3-5" into integer IDs."""
    numbers: set[int] = set()
    for part in re.split(r"\s*[,;]\s*", raw):
        part = part.strip()
        if not part:
            continue

        range_match = re.fullmatch(r"(\d+)\s*[-\u2013\u2014]\s*(\d+)", part)
        if range_match:
            start = int(range_match.group(1))
            end = int(range_match.group(2))
            if start <= end and end - start <= 100:
                numbers.update(range(start, end + 1))
            continue

        if part.isdigit():
            numbers.add(int(part))
    return numbers


def _parse_citation_numbers(report: str) -> set[int]:
    """Return bibliography numbers referenced by inline citation markers."""
    numbers: set[int] = set()
    for match in _CITATION_MARKER_RE.finditer(report):
        numbers.update(_expand_citation_numbers(match.group(1)))
    return numbers


def _parse_bibliography_urls(
    report: str, known_urls: set[str] | None = None
) -> tuple[dict[int, str], str]:
    """Resolve only a structurally identified trailing reference section.

    A numbered narrative instruction is not bibliography authority. Require
    a recognized standalone heading or terminal horizontal rule followed by
    sequential numbered references. Exactly one URL per entry must match a
    discovered source; ambiguous or unstructured formats fail closed.
    """
    headings = list(_BIBLIOGRAPHY_HEADING_RE.finditer(report))
    # Gemini Deep Research commonly separates its numbered reference list with
    # a Markdown horizontal rule rather than a heading.
    headings.extend(re.finditer(r"(?m)^[ \t]*-{3,}[ \t]*$", report))
    if not headings:
        return {}, report

    heading = max(headings, key=lambda match: match.start())
    body = report[: heading.start()]
    tail = report[heading.end() :]
    bibliography: dict[int, str] = {}
    expected_number = 1
    for line in tail.splitlines():
        if not line.strip():
            continue
        match = _BIBLIOGRAPHY_LINE_RE.fullmatch(line)
        if not match:
            return {}, report
        number = int(match.group(1))
        urls = _extract_urls(match.group(2))
        # A Gemini Markdown link can repeat its URL in both label and href;
        # some reports include two distinct URLs. Exactly one may identify a
        # discovered source. Never authorize an ambiguous bibliography entry.
        matches = [url for url in urls if known_urls is None or url in known_urls]
        if number != expected_number or len(matches) != 1:
            return {}, report
        bibliography[number] = matches[0]
        expected_number += 1

    return bibliography, body


def _source_url(source: object) -> str:
    if not isinstance(source, dict):
        return ""
    return _normalize_url(str(source.get("url") or ""))


def _source_title(source: object) -> str:
    if not isinstance(source, dict):
        return ""
    return str(source.get("title") or "").strip()


def _source_positions_by_url(sources: list[object]) -> dict[str, list[int]]:
    positions: defaultdict[str, list[int]] = defaultdict(list)
    for position, source in enumerate(sources):
        url = _source_url(source)
        if url:
            positions[url].append(position)
    return dict(positions)


def _is_importable_source(source: object) -> bool:
    """Return whether core import_research_sources can import this source.

    The research task outputs the final Deep Report as a pseudo-source in the results,
    but it cannot be imported back into the notebook.
    """
    if not isinstance(source, dict):
        return True
    return bool(source.get("url")) and source.get("result_type") != RESULT_TYPE_DEEP_REPORT


def _derive_cited_source_positions(report: str, sources: list[object]) -> set[int]:
    """Authorize only sources identified by an unambiguous numbered citation.

    Explicit inline [n] or [cite: n] markers must resolve to exactly one
    numbered reference URL identifying one discovered source. Bare links
    elsewhere in a report or title mentions are not citation authority.
    """
    if not report or not sources:
        return set()

    url_to_positions = _source_positions_by_url(sources)
    # Only a recognized trailing references block can bind citation markers.
    # Without that structure, even a numbered narrative line is not evidence.
    bibliography, body = _parse_bibliography_urls(report, set(url_to_positions))
    cited_positions: set[int] = set()
    for citation_number in _parse_citation_numbers(body):
        url = bibliography.get(citation_number)
        if not url:
            continue
        positions = url_to_positions.get(url, [])
        if len(positions) == 1:
            cited_positions.add(positions[0])
    return cited_positions


def annotate_cited_sources(sources: list[object], report: str) -> list[object]:
    """Return sources with a `cited` flag derived from the research report."""
    cited_positions = _derive_cited_source_positions(report, sources)
    annotated_sources: list[object] = []
    for position, source in enumerate(sources):
        if isinstance(source, dict):
            annotated_source = dict(source)
            annotated_source["cited"] = position in cited_positions
            annotated_sources.append(annotated_source)
        else:
            annotated_sources.append(source)
    return annotated_sources


def start_research(
    client: NotebookLMClient,
    notebook_id: str,
    query: str,
    source: str = "web",
    mode: str = "fast",
) -> ResearchStartResult:
    """Start a research task to find new sources.

    Args:
        client: Authenticated NotebookLM client
        notebook_id: Notebook UUID
        query: What to search for
        source: "web" or "drive"
        mode: "fast" (~30s) or "deep" (~5min, web only)

    Returns:
        ResearchStartResult with task details

    Raises:
        ValidationError: If source, mode, or combination is invalid
        ServiceError: If the API call fails
    """
    if source not in VALID_SOURCES:
        raise ValidationError(
            f"Invalid source '{source}'. Must be one of: {', '.join(VALID_SOURCES)}",
        )

    if mode not in VALID_MODES:
        raise ValidationError(
            f"Invalid mode '{mode}'. Must be one of: {', '.join(VALID_MODES)}",
        )

    if mode == "deep" and source != "web":
        raise ValidationError(
            "Deep research mode is only available for web sources.",
            user_message="Deep research is web-only. Use --mode fast for Drive search.",
        )

    if not query or not query.strip():
        raise ValidationError(
            "Query is required for research.",
            user_message="Please provide a search query.",
        )

    try:
        result = client.start_research(
            notebook_id=notebook_id,
            query=query,
            source=source,
            mode=mode,
        )
    except RPCError as e:
        # Structured API error (e.g., DeepResearchErrorDetail)
        short_detail = e.detail_type.rsplit(".", 1)[-1] if e.detail_type else "unknown"
        raise ServiceError(
            f"Google API error code {e.error_code} ({short_detail})",
            user_message=(
                f"Failed to start research — Google API error code {e.error_code} ({short_detail}).\n"
                f"This is likely a transient issue. Try again in a few minutes, or use --mode fast."
            ),
        ) from e
    except RPCDriftError as e:
        # Let the actionable NOTEBOOKLM_RPC_OVERRIDES guidance reach the user verbatim.
        raise ServiceError(message=str(e), user_message=str(e)) from e
    except Exception as e:
        raise ServiceError(f"Failed to start research: {e}") from e

    if result:
        task_id = result.get("task_id")
        if isinstance(task_id, str) and task_id.strip():
            return {
                "task_id": task_id.strip(),
                "notebook_id": result.get("notebook_id", notebook_id),
                "query": query,
                "source": source,
                "mode": mode,
                "message": "Research started. Use research_status to check progress.",
            }

    raise ServiceError(
        "Research start returned no data",
        user_message="Failed to start research — no confirmation from API.",
    )


def poll_research(
    client: NotebookLMClient,
    notebook_id: str,
    task_id: str | None = None,
    query: str | None = None,
    compact: bool = True,
    poll_interval: int = 30,
    max_wait: int = 0,
    auto_import: bool = False,
    no_research_grace: float = NO_RESEARCH_GRACE_SECONDS,
) -> ResearchStatusResult:
    """Poll research progress, optionally blocking until complete or timeout.

    Args:
        client: Authenticated NotebookLM client
        notebook_id: Notebook UUID
        task_id: Specific task ID to poll
        query: Query text for fallback matching
        compact: Truncate report and limit sources
        poll_interval: Seconds between polls (default: 30)
        max_wait: Max seconds to wait (default: 0 = single check).
            When > 0, polls repeatedly until status is "completed" or
            the timeout is reached.
        auto_import: Request an automatic import. Blocked until the authenticated
            principal and immutable original research operation can both be
            verified. Manual import remains explicitly caller controlled.
        no_research_grace: Seconds to keep retrying when the poll comes back empty
            for a known task_id (a task started moments ago may not be visible
            yet). Only applies while blocking (max_wait > 0) with a task_id, and
            never extends past max_wait. 0 disables the grace period.

    Returns:
        ResearchStatusResult with current status. Note that the returned `sources`
        are annotated with a `cited` boolean flag derived from the report.

    Raises:
        ServiceError: If the poll fails
    """
    if poll_interval < 1 or max_wait < 0:
        raise ValidationError("poll_interval must be >= 1 and max_wait must be >= 0")
    # Reject explicit malformed IDs before calling any client, including
    # customized clients that may not implement core's fail-closed contract.
    # None alone signals query-only / unfiltered discovery.
    if task_id is not None and (
        not isinstance(task_id, str) or not task_id.strip() or task_id != task_id.strip()
    ):
        raise ValidationError(
            "Exact, unmodified research task ID is required.",
            user_message="Provide a nonblank, unmodified research task ID.",
        )

    blocking = max_wait > 0
    started = time.monotonic() if blocking else 0
    deadline = started + max_wait if blocking else 0

    while True:
        try:
            result = client.poll_research(
                notebook_id=notebook_id,
                target_task_id=task_id,
                target_query=query,
            )
        except Exception as e:
            raise ServiceError(f"Failed to poll research: {e}") from e

        # Right after `research start`, the task may not be visible to the poll RPC
        # yet. Retry for a short, bounded grace period instead of giving up (#346).
        if (
            blocking
            and task_id
            and no_research_grace > 0
            and (not result or result.get("status") == "no_research")
        ):
            now = time.monotonic()
            budget = min(deadline - now, started + no_research_grace - now)
            if budget > 0:
                retry_interval = min(NO_RESEARCH_RETRY_INTERVAL, max(poll_interval, 1))
                time.sleep(min(retry_interval, budget))
                continue

        if not result:
            return {
                "status": "no_research",
                "notebook_id": notebook_id,
                "task_id": None,
                "sources_found": 0,
                "sources": [],
                "report": "",
                "message": None,
            }

        status = result.get("status", "unknown")

        # If completed or not blocking, format and return immediately
        if status != "in_progress" or deadline == 0:
            break

        # Still in progress — sleep and retry if time remains
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(poll_interval, remaining))

    if result.get("error_code") == "research_task_not_found":
        # A provider may mutate research IDs, but never present a different
        # task's report as the requested task or offer its ID for import.
        response: ResearchStatusResult = {
            "status": "no_research",
            "notebook_id": notebook_id,
            "task_id": task_id,
            "error_code": "research_task_not_found",
            "sources_found": 0,
            "sources": [],
            "report": "",
            "message": "Requested research task ID was not found; no substitute was selected.",
            "next_action": (
                "Reconcile the original task ID and notebook sources before "
                "any manual import; do not import a guessed provider task."
            ),
            "imported": None,
            "import_state": "task_not_found" if auto_import else "not_requested",
        }
        if auto_import:
            response["import_error"] = "research_task_not_found"
        return response

    report = result.get("report", "")
    sources = annotate_cited_sources(result.get("sources", []), report)

    if compact:
        if len(report) > 500:
            report = report[:500] + "...[truncated]"
        if len(sources) > 5:
            total = len(sources)
            sources = sources[:5]
            sources.append({"note": f"...and {total - 5} more sources"})

    completed_task_id = result.get("task_id") if status == "completed" else None

    imported: bool | None = False
    import_state = "not_requested" if not auto_import else "not_attempted"
    import_error = None
    if auto_import and status == "completed":
        # Only the caller's original task ID is stable across deep-research
        # provider task-ID changes. Never auto-import without that binding.
        if not isinstance(task_id, str) or not task_id.strip():
            imported = None
            import_state = "identity_unresolved"
            import_error = "import_task_identity_required"
        elif not isinstance(completed_task_id, str) or completed_task_id != task_id:
            # Preserve this identity check even when core polling enforces it.
            # A custom client must never authorize a non-idempotent import
            # against a task different from the caller's original ID.
            imported = None
            import_state = "identity_unresolved"
            import_error = "import_task_mismatch"
        elif not result.get("sources"):
            # Nothing to import — avoid writing an unconfirmed claim file when no
            # import RPC is ever attempted.
            imported = False
            import_state = "not_attempted"
        else:
            # The current API exposes only a mutable local profile label, not
            # a verified authenticated principal and immutable research-start
            # operation identity. Do not risk replay after account or task-ID
            # changes. Explicit manual import remains a separate user action.
            imported = None
            import_state = "blocked_identity"
            import_error = "auto_import_provenance_unverified"

    response = {
        "status": status,
        "notebook_id": notebook_id,
        "task_id": result.get("task_id"),
        "sources_found": len(result.get("sources", [])),
        "sources": sources,
        "report": report,
        "imported": imported if auto_import else None,
        "import_state": import_state,
        "message": "Use research_import to add sources to notebook."
        if (status == "completed" and not auto_import)
        else None,
        "next_action": (
            f"Call research_import(notebook_id={notebook_id!r}, "
            f"task_id={completed_task_id!r}) to add the sources to the notebook."
            if (completed_task_id and not auto_import)
            else None
        ),
    }
    if result.get("error_code") == "research_task_not_found":
        response["error_code"] = "research_task_not_found"
        response["message"] = result.get("message")
        response["next_action"] = (
            "Reconcile the original task ID before polling or importing sources; "
            "do not select a different task."
        )
    if import_error is not None:
        response["import_error"] = import_error
        if import_error == "import_task_identity_required":
            response["message"] = "Automatic import skipped: original task ID is required."
            response["next_action"] = (
                "Poll with the original task ID without auto-import, then "
                "reconcile existing notebook sources before any manual import."
            )
        elif import_error == "import_task_mismatch":
            response["message"] = "Automatic import blocked: provider task identity changed."
            response["next_action"] = (
                "Confirm the original-to-provider research task association before "
                "using the explicitly requested manual import; do not auto-retry."
            )
        elif import_error == "auto_import_provenance_unverified":
            response["message"] = (
                "Automatic import blocked: account and original research "
                "operation identity cannot be verified."
            )
            response["next_action"] = (
                "Reconcile notebook source IDs and the initiating account, then "
                "use explicitly authorized research_import if still required."
            )
        else:
            response["message"] = (
                "Research completed, but automatic source import was not confirmed."
            )
            response["next_action"] = (
                "Check the notebook source list and reconcile existing source IDs "
                "before manually attempting another import."
            )
    return response


def _prepare_research_import(
    client: NotebookLMClient,
    notebook_id: str,
    task_id: str,
    source_indices: list[int] | None,
    cited_only: bool,
) -> list[dict]:
    """Read-only validation/selection before reserving a non-idempotent write.

    The returned provider task ID must exactly match the original caller ID;
    query/alias fallback never authorizes a mutation. This step is intentionally
    before the claim so invalid/incomplete research does not poison a journal.
    """
    if not isinstance(task_id, str) or not task_id.strip() or task_id != task_id.strip():
        raise ValidationError(
            "Exact, unmodified research task ID is required.",
            user_message="Provide the original, unmodified research task ID.",
        )

    try:
        research_result = client.poll_research(
            notebook_id=notebook_id,
            target_task_id=task_id,
        )
    except Exception as e:
        raise ServiceError(f"Failed to retrieve research results: {e}") from e

    if not isinstance(research_result, dict) or research_result.get("status") != "completed":
        raise ServiceError(
            "Research task not found or not completed.",
            user_message="Research task not found or incomplete. Wait until it completes.",
        )

    if research_result.get("task_id") != task_id:
        raise ServiceError(
            "Research task identity mismatch; import was not attempted.",
            user_message=(
                "The provider returned a different research task ID. "
                "Reconcile task identity before importing sources."
            ),
        )

    all_sources = research_result.get("sources", [])
    if not all_sources:
        raise ServiceError(
            "No sources found in research results.",
            user_message="No sources were found in the research results.",
        )

    if cited_only:
        cited_positions = _derive_cited_source_positions(
            research_result.get("report", ""),
            all_sources,
        )
        cited_sources = [
            source
            for position, source in enumerate(all_sources)
            if position in cited_positions and _is_importable_source(source)
        ]
        if not cited_sources:
            raise ValidationError(
                "No verifiable cited sources available; nothing was imported.",
                user_message=(
                    "No importable cited sources were found. "
                    "Omit cited_only to request importing all sources explicitly."
                ),
            )
        sources_to_import = cited_sources
    elif source_indices is not None:
        sources_to_import = [
            all_sources[idx] for idx in source_indices if 0 <= idx < len(all_sources)
        ]
    else:
        sources_to_import = [source for source in all_sources if _is_importable_source(source)]

    if not sources_to_import:
        raise ValidationError(
            "No valid source indices provided.",
            user_message="None of the specified indices matched available sources.",
        )
    return sources_to_import


def _dispatch_research_import(
    client: NotebookLMClient,
    notebook_id: str,
    task_id: str,
    sources: list[dict],
    timeout: float,
) -> ResearchImportResult:
    """The sole provider write path; only call from an acquired durable claim."""
    try:
        result = client.import_research_sources(
            notebook_id=notebook_id,
            task_id=task_id,
            sources=sources,
            timeout=timeout,
        )
    except Exception:
        # The caller's claim remains unconfirmed even if the mutation succeeded.
        # Avoid propagating raw provider exception text into operational logs.
        raise ServiceError("Research import provider outcome is unknown.") from None

    if not result:
        raise ServiceError(
            "Source import returned no confirmation.",
            user_message="Source import outcome is unknown; reconcile sources before retry.",
        )
    return {
        "notebook_id": notebook_id,
        "imported_count": len(result),
        "imported_sources": result,
        "message": f"Imported {len(result)} sources.",
    }


def _import_research_after_claim(
    client: NotebookLMClient,
    notebook_id: str,
    task_id: str,
) -> ResearchImportResult:
    """Internal automatic-import callback; outer poll already holds the claim."""
    sources = _prepare_research_import(client, notebook_id, task_id, None, False)
    return _dispatch_research_import(client, notebook_id, task_id, sources, 300.0)


def import_research(
    client: NotebookLMClient,
    notebook_id: str,
    task_id: str,
    source_indices: list[int] | None = None,
    timeout: float = 300.0,
    cited_only: bool = False,
) -> ResearchImportResult:
    """Import selected sources under per-source durable local reservations.

    Disjoint selections can be imported incrementally. Overlapping selections,
    unknown outcomes, and pre-existing task-wide legacy claims remain blocked.
    Profile labels never authorize a duplicate mutation; env-cookie clients
    must provide nonempty actual cookies. Cross-installation dedupe is unproven.
    """
    # All read-only preconditions precede claim creation. A valid task may
    # change between this read and the send; no fallback task is ever selected.
    sources = _prepare_research_import(client, notebook_id, task_id, source_indices, cited_only)
    first_result: list[ResearchImportResult] = []

    def _send_claimed() -> None:
        first_result.append(
            _dispatch_research_import(client, notebook_id, task_id, sources, timeout)
        )

    imported, state, _error = import_selected_once(
        client, notebook_id, task_id, sources, _send_claimed
    )
    if imported is True and first_result:
        return first_result[0]
    if state == "confirmed":
        raise ConflictError(
            "Research import was already confirmed; no new provider write attempted.",
            user_message=(
                "All selected research sources were already imported. "
                "Check notebook sources and request only new sources."
            ),
            category="conflict",
            retryable=False,
            debug_code="import_already_confirmed",
        )
    if state == "partial":
        raise ConflictError(
            "Research import selection overlaps confirmed sources; no write attempted.",
            user_message=(
                "Some requested sources were already imported, while others "
                "were not. Request only the remaining sources explicitly."
            ),
            category="conflict",
            retryable=False,
            debug_code="import_selection_partially_confirmed",
        )
    if state == "unconfirmed":
        raise ServiceError(
            "Research import result is unconfirmed; automatic replay is blocked.",
            user_message=(
                "The research import outcome is unknown. Check existing notebook "
                "sources and reconcile before attempting any other import."
            ),
            category="unknown_outcome",
            retryable=False,
            debug_code="import_unconfirmed",
        )
    raise ServiceError(
        "Durable research import claim unavailable; no provider write attempted.",
        user_message=(
            "The local durable import guard is unavailable. "
            "No import was attempted; restore safe storage before retrying."
        ),
        category="guard_unavailable",
        retryable=False,
        debug_code="import_guard_unavailable",
    )
