"""YAML parser for GitLab CI/CD pipelines (task 4.1).

Converts raw ``.gitlab-ci.yml`` text into a structured, normalized
:class:`ParsedPipeline` value that the static rule engine and prompt
builder consume.

Responsibilities owned here:

* Load YAML using ``ruamel.yaml``'s round-trip loader so that source line
  numbers are preserved for diagnostics.
* Resolve ``extends:`` chains into materialized job definitions, with
  cycle detection along ancestor chains.
* Merge top-level ``default:`` keys into jobs that do not define them.
* Normalize scalar/sequence forms of common job keys (``script``,
  ``before_script``, ``after_script``, ``needs`` of dict form, ``image``
  block form, etc.) into the shapes declared by :class:`ParsedJob`.
* Track per-job ``source_lines`` from ruamel's ``lc`` data.

Schema validation (task 4.2) lives in :mod:`app.analysis.yaml_schema` and is
wired into :func:`parse_pipeline` from there.
"""

from __future__ import annotations

import io
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap
from ruamel.yaml.error import YAMLError

# ---------------------------------------------------------------------------
# Public types
# ---------------------------------------------------------------------------


class YAMLParseError(Exception):
    """Raised when :func:`parse_pipeline` cannot produce a ``ParsedPipeline``.

    Carries a 1-indexed source ``line`` number when one can be determined.
    """

    def __init__(self, message: str, line: int | None = None) -> None:
        self.line = line
        super().__init__(
            f"{message} (line {line})" if line is not None else message
        )


@dataclass(frozen=True)
class ParsedJob:
    """A normalized, materialized GitLab CI job."""

    name: str
    stage: str
    image: str | None
    script: list[str]
    before_script: list[str]
    after_script: list[str]
    rules: list[dict[str, Any]]
    needs: list[str]
    artifacts: dict[str, Any] | None
    cache: dict[str, Any] | None
    variables: dict[str, str]
    timeout_seconds: int | None
    raw: dict[str, Any]


@dataclass(frozen=True)
class ParsedPipeline:
    """A normalized, materialized GitLab CI pipeline."""

    stages: list[str]
    default: dict[str, Any]
    variables: dict[str, str]
    includes: list[Any]
    jobs: list[ParsedJob]
    raw: dict[str, Any]
    # job-name -> (start_line, end_line), both 1-indexed and inclusive.
    source_lines: dict[str, tuple[int, int]]


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# GitLab CI top-level reserved keywords. Anything else at the top level is a
# job (or, when prefixed with ``.``, a hidden template job that exists only
# as an ``extends:`` target).
_RESERVED_TOP_LEVEL: frozenset[str] = frozenset(
    {
        "stages",
        "default",
        "variables",
        "include",
        "workflow",
    }
)

# Keys that GitLab merges from ``default:`` into a job when the job does not
# define them itself. See: https://docs.gitlab.com/ci/yaml/#default
_DEFAULT_INHERITED_KEYS: frozenset[str] = frozenset(
    {
        "after_script",
        "artifacts",
        "before_script",
        "cache",
        "hooks",
        "image",
        "interruptible",
        "retry",
        "services",
        "tags",
        "timeout",
    }
)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def parse_pipeline(yaml_text: str) -> ParsedPipeline:
    """Parse a ``.gitlab-ci.yml`` string into a :class:`ParsedPipeline`.

    Args:
        yaml_text: Raw YAML text.

    Returns:
        A fully materialized :class:`ParsedPipeline` with ``extends:`` and
        ``default:`` resolved into each job.

    Raises:
        YAMLParseError: When the YAML is malformed, when its top-level
            value is not a mapping, when an ``extends:`` chain contains a
            cycle, or when an ``extends:`` reference points at a missing
            job.
    """
    raw = _load_yaml(yaml_text)

    if raw is None:
        # Empty document — treat as an empty pipeline rather than failing.
        return ParsedPipeline(
            stages=[],
            default={},
            variables={},
            includes=[],
            jobs=[],
            raw={},
            source_lines={},
        )

    if not isinstance(raw, Mapping):
        raise YAMLParseError(
            "top-level YAML value must be a mapping, got "
            f"{type(raw).__name__}"
        )

    stages = _coerce_list_of_str(raw.get("stages", []))
    default_block = _coerce_mapping(raw.get("default", {}))
    variables = _coerce_str_mapping(raw.get("variables", {}))
    includes = _coerce_list(raw.get("include", []))

    job_entries: dict[str, Mapping[str, Any]] = {}
    for key, value in raw.items():
        if not isinstance(key, str):
            continue
        if key in _RESERVED_TOP_LEVEL:
            continue
        if not isinstance(value, Mapping):
            # Top-level scalar that isn't a reserved keyword. Skip it for
            # parser totality; schema validation (task 4.2) will flag it.
            continue
        job_entries[key] = value

    materialized: dict[str, dict[str, Any]] = {}
    for name in job_entries:
        materialized[name] = _resolve_job(name, job_entries, ())

    parsed_jobs: list[ParsedJob] = []
    for name, merged in materialized.items():
        if name.startswith("."):
            # Hidden template job — not a runnable job, only an
            # ``extends:`` target.
            continue
        parsed_jobs.append(_build_parsed_job(name, merged, default_block))

    source_lines = _collect_source_lines(raw, parsed_jobs)

    return ParsedPipeline(
        stages=stages,
        default=_to_plain(default_block),
        variables=variables,
        includes=_to_plain(includes),
        jobs=parsed_jobs,
        raw=_to_plain(raw),
        source_lines=source_lines,
    )


# ---------------------------------------------------------------------------
# YAML loading
# ---------------------------------------------------------------------------


def _load_yaml(text: str) -> Any:
    yaml = YAML(typ="rt")
    yaml.preserve_quotes = True
    try:
        return yaml.load(io.StringIO(text))
    except YAMLError as exc:
        raise YAMLParseError(
            f"YAML parse error: {exc}",
            line=_extract_line_from_yaml_error(exc),
        ) from exc


def _extract_line_from_yaml_error(err: YAMLError) -> int | None:
    # ``MarkedYAMLError`` exposes ``problem_mark.line`` (0-indexed).
    mark = getattr(err, "problem_mark", None)
    if mark is None:
        return None
    line = getattr(mark, "line", None)
    if line is None:
        return None
    return int(line) + 1


# ---------------------------------------------------------------------------
# extends / default resolution
# ---------------------------------------------------------------------------


def _resolve_job(
    name: str,
    job_entries: Mapping[str, Mapping[str, Any]],
    chain: tuple[str, ...],
) -> dict[str, Any]:
    """Recursively materialize ``name`` by resolving its ``extends`` chain.

    ``chain`` is the ordered tuple of ancestor job names currently being
    resolved; if ``name`` reappears in it we have a cycle.
    """
    if name in chain:
        cycle_start = chain.index(name)
        cycle_path = [*chain[cycle_start:], name]
        raise YAMLParseError(
            f"extends cycle detected: {' -> '.join(cycle_path)}"
        )
    if name not in job_entries:
        raise YAMLParseError(f"extends references unknown job: {name!r}")

    body = job_entries[name]
    parents = _normalize_extends(body.get("extends"))

    merged: dict[str, Any] = {}
    next_chain = (*chain, name)
    for parent in parents:
        parent_merged = _resolve_job(parent, job_entries, next_chain)
        merged = _deep_merge(merged, parent_merged)

    # Apply this job's own keys last; they override parents. Drop ``extends``
    # itself since it has already been resolved away.
    own: dict[str, Any] = {}
    for key, value in body.items():
        if not isinstance(key, str) or key == "extends":
            continue
        own[key] = _to_plain(value)
    merged = _deep_merge(merged, own)

    return merged


def _normalize_extends(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, Iterable) and not isinstance(value, (bytes, Mapping)):
        return [item for item in value if isinstance(item, str)]
    return []


def _deep_merge(base: dict[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    """Hash-merge ``override`` into ``base``.

    Mappings are merged recursively; all other types replace.
    """
    out: dict[str, Any] = dict(base)
    for k, v in override.items():
        key = str(k)
        existing = out.get(key)
        if isinstance(existing, Mapping) and isinstance(v, Mapping):
            out[key] = _deep_merge(dict(existing), v)
        else:
            out[key] = _to_plain(v)
    return out


# ---------------------------------------------------------------------------
# ParsedJob construction
# ---------------------------------------------------------------------------


def _build_parsed_job(
    name: str,
    merged: Mapping[str, Any],
    default_block: Mapping[str, Any],
) -> ParsedJob:
    # default: only fills in keys the job hasn't already set (by itself or
    # via extends). Job-level always wins.
    materialized: dict[str, Any] = dict(merged)
    for key in _DEFAULT_INHERITED_KEYS:
        if key not in materialized and key in default_block:
            materialized[key] = _to_plain(default_block[key])

    return ParsedJob(
        name=name,
        stage=str(materialized.get("stage", "test")),
        image=_coerce_image(materialized.get("image")),
        script=_coerce_script(materialized.get("script")),
        before_script=_coerce_script(materialized.get("before_script")),
        after_script=_coerce_script(materialized.get("after_script")),
        rules=_coerce_list_of_dict(materialized.get("rules")),
        needs=_coerce_needs(materialized.get("needs")),
        artifacts=_coerce_optional_mapping(materialized.get("artifacts")),
        cache=_coerce_optional_mapping(materialized.get("cache")),
        variables=_coerce_str_mapping(materialized.get("variables", {})),
        timeout_seconds=_coerce_timeout(materialized.get("timeout")),
        raw=_to_plain(materialized),
    )


# ---------------------------------------------------------------------------
# Coercion helpers
# ---------------------------------------------------------------------------


def _coerce_list_of_str(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, Iterable) and not isinstance(value, (bytes, Mapping)):
        return [str(v) for v in value]
    return []


def _coerce_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, Iterable) and not isinstance(value, (bytes, Mapping)):
        return [_to_plain(v) for v in value]
    return [value]


def _coerce_mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return {str(k): _to_plain(v) for k, v in value.items()}
    return {}


def _coerce_str_mapping(value: Any) -> dict[str, str]:
    if not isinstance(value, Mapping):
        return {}
    return {str(k): str(v) for k, v in value.items() if v is not None}


def _coerce_optional_mapping(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if isinstance(value, Mapping):
        return {str(k): _to_plain(v) for k, v in value.items()}
    return None


def _coerce_image(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        name = value.get("name")
        if isinstance(name, str):
            return name
    return None


def _coerce_script(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, Iterable) and not isinstance(value, (bytes, Mapping)):
        return [str(v) for v in value]
    return []


def _coerce_list_of_dict(value: Any) -> list[dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, Iterable) or isinstance(value, (str, bytes, Mapping)):
        return []
    out: list[dict[str, Any]] = []
    for item in value:
        if isinstance(item, Mapping):
            out.append({str(k): _to_plain(v) for k, v in item.items()})
    return out


def _coerce_needs(value: Any) -> list[str]:
    """Normalize ``needs:`` (string list or list of ``{job: ...}``) to names."""
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if not isinstance(value, Iterable) or isinstance(value, (bytes, Mapping)):
        return []
    out: list[str] = []
    for item in value:
        if isinstance(item, str):
            out.append(item)
        elif isinstance(item, Mapping):
            job = item.get("job")
            if isinstance(job, str):
                out.append(job)
    return out


def _coerce_timeout(value: Any) -> int | None:
    """Best-effort parse of GitLab's ``timeout:`` into integer seconds.

    GitLab accepts forms like ``"30 minutes"``, ``"1 hour"``, ``"45m"``,
    ``"2h"``, or an integer. Anything we can't recognize returns ``None``;
    schema validation (task 4.2) will surface bad values.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if not isinstance(value, str):
        return None

    text = value.strip().lower()
    if not text:
        return None

    if text.isdigit():
        return int(text)

    # Compact forms: ``"30m"``, ``"2h"``, ``"90s"``. Order matters — try
    # longer suffixes first so ``"min"`` is preferred over ``"m"``.
    compact_units: tuple[tuple[str, int], ...] = (
        ("min", 60),
        ("hr", 3600),
        ("s", 1),
        ("m", 60),
        ("h", 3600),
    )
    for unit, mult in compact_units:
        if text.endswith(unit):
            num = text[: -len(unit)].strip()
            if num.isdigit():
                return int(num) * mult

    # Long form: ``"30 minutes"``, ``"1 hour"``, ``"5 seconds"``.
    parts = text.split()
    if len(parts) == 2 and parts[0].isdigit():
        n = int(parts[0])
        word = parts[1].rstrip("s")
        if word == "second":
            return n
        if word == "minute":
            return n * 60
        if word == "hour":
            return n * 3600

    return None


# ---------------------------------------------------------------------------
# Source-line tracking
# ---------------------------------------------------------------------------


def _collect_source_lines(
    raw: Mapping[str, Any],
    jobs: list[ParsedJob],
) -> dict[str, tuple[int, int]]:
    """Extract ``(start, end)`` 1-indexed inclusive source lines per job.

    Uses ruamel.yaml's ``lc.data`` mapping on the top-level ``CommentedMap``
    to locate each job key, then walks the job's value subtree to find the
    last line used by any nested element.
    """
    if not isinstance(raw, CommentedMap):
        return {}

    lc_data = getattr(raw.lc, "data", None) or {}
    if not isinstance(lc_data, dict):
        return {}

    job_names = {job.name for job in jobs}
    out: dict[str, tuple[int, int]] = {}

    for key, info in lc_data.items():
        if not isinstance(key, str) or key not in job_names or info is None:
            continue
        start_line0 = int(info[0])
        value = raw.get(key)
        max_line0 = max(_max_line(value, default=start_line0), start_line0)
        out[key] = (start_line0 + 1, max_line0 + 1)

    return out


def _max_line(node: Any, default: int) -> int:
    """Return the largest 0-indexed line number observed within ``node``.

    Walks ruamel.yaml's ``lc.data`` recursively across nested mappings and
    sequences. Returns ``default`` if no line data is present.
    """
    best = default
    stack: list[Any] = [node]
    while stack:
        current = stack.pop()
        lc = getattr(current, "lc", None)
        if lc is not None:
            data = getattr(lc, "data", None)
            if isinstance(data, dict):
                for info in data.values():
                    if info is None:
                        continue
                    if len(info) >= 1 and info[0] is not None:
                        best = max(best, int(info[0]))
                    if len(info) >= 3 and info[2] is not None:
                        best = max(best, int(info[2]))
        if isinstance(current, Mapping):
            stack.extend(current.values())
        elif isinstance(current, list):
            stack.extend(current)
    return best


# ---------------------------------------------------------------------------
# Plain-Python conversion
# ---------------------------------------------------------------------------


def _to_plain(value: Any) -> Any:
    """Strip ruamel.yaml comment/lc wrappers, returning vanilla Python."""
    if isinstance(value, Mapping):
        return {str(k): _to_plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_to_plain(v) for v in value]
    return value


__all__ = [
    "ParsedJob",
    "ParsedPipeline",
    "YAMLParseError",
    "parse_pipeline",
]
