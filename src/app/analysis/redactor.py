"""Multi-pass secret redactor.

Implements ``Component 4: Secret Redactor`` from ``design.md`` and Acceptance
Criterion 2.1 from ``requirements.md``: every byte sent to an LLM provider must
be free of secret material.

The redactor runs three passes against the *original* input and accumulates
``(start, end, kind)`` triples on a coverage map. Earlier passes win on
overlap, so a known-format match keeps its specific label even when a later
pass would also flag the same span. The output text is rebuilt in a single
sweep at the end, which guarantees no pass ever observes a redaction marker
emitted by an earlier pass.

Passes
------

1. **Known-format regexes** for high-confidence credential shapes:
   AWS access keys, GitHub / GitLab tokens, JWTs, Slack tokens, RSA private
   key blocks, and the ``user:pass`` portion of basic-auth-in-URL.

2. **Variable-name heuristic** for assignments whose key contains
   ``token``, ``secret``, ``password``, ``api_key`` / ``api-key`` / ``apikey``,
   ``auth``, or ``credential`` (case-insensitive). Only the value is redacted;
   the key is preserved so the LLM still sees structure.

3. **Shannon entropy ≥ 4.5 bits/char** over token-like substrings (runs of
   ``[A-Za-z0-9+/=_-]`` of length ≥ 20). The entropy of the entire run is
   computed; the run is redacted when it meets the threshold called out by
   the design's property-based test (Property 3 / Requirement 2.1).
   The maximum Shannon entropy of an *n*-character string is ``log2(n)``,
   so the 4.5-bit threshold is only meaningfully crossable on runs of
   length ≥ 23 — a 20-char window can never reach 4.5 bits/char in
   isolation, which is why the run length, not a fixed window, is the
   unit of measurement.

Each redacted span is replaced with ``<REDACTED:kind:N>`` where ``N`` is a
1-based per-kind counter accumulated across the whole input. The returned
``RedactionResult.kinds`` mapping mirrors that counter.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from typing import Final


@dataclass(frozen=True)
class RedactionResult:
    """Outcome of :func:`redact`.

    Attributes:
        text: The redacted text, with ``<REDACTED:kind:N>`` markers in place
            of every detected secret.
        redaction_count: Total number of redactions performed (sum of
            ``kinds`` values).
        kinds: Per-kind counter, e.g. ``{"aws_access_key": 2, "high_entropy": 1}``.
            Kinds with zero matches are omitted.
    """

    text: str
    redaction_count: int
    kinds: dict[str, int]


# ---------------------------------------------------------------------------
# Pass 1: known-format regexes
# ---------------------------------------------------------------------------

# Each entry is (compiled_pattern, kind_label). Order is informational only;
# overlap resolution is positional, not list-order based.
_PASS1_PATTERNS: Final[tuple[tuple[re.Pattern[str], str], ...]] = (
    # AWS access key id. Format spec: 20 chars, "AKIA" prefix, uppercase
    # alphanumeric. https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_identifiers.html
    (re.compile(r"AKIA[0-9A-Z]{16}"), "aws_access_key"),
    # GitHub personal access tokens, OAuth tokens, server-to-server tokens,
    # user-to-server tokens, and refresh tokens. All share the
    # ``gh{p,o,s,u,r}_<36 base62>`` shape introduced in 2021.
    (re.compile(r"gh[posur]_[A-Za-z0-9]{36,}"), "github_token"),
    # GitLab personal access tokens. Format: ``glpat-`` + 20 base64url chars.
    (re.compile(r"glpat-[A-Za-z0-9_\-]{20,}"), "gitlab_pat"),
    # JSON Web Tokens. Three base64url segments separated by ``.``. The first
    # segment always starts with ``eyJ`` because every JWT header begins with
    # ``{"`` which encodes to ``eyJ`` in base64url.
    (
        re.compile(r"eyJ[A-Za-z0-9_\-]+\.eyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+"),
        "jwt",
    ),
    # Slack tokens: bot, app, user, refresh, legacy.
    # https://api.slack.com/authentication/token-types
    (re.compile(r"xox[abprsu]-[A-Za-z0-9\-]{10,}"), "slack_token"),
    # RSA / OpenSSH / EC / DSA / PGP private key blocks. Match the entire
    # armoured block so the BEGIN/END headers and body are removed together.
    (
        re.compile(
            r"-----BEGIN (?:RSA |OPENSSH |EC |DSA |PGP |ENCRYPTED |)PRIVATE KEY-----"
            r"[\s\S]*?"
            r"-----END (?:RSA |OPENSSH |EC |DSA |PGP |ENCRYPTED |)PRIVATE KEY-----",
            re.MULTILINE,
        ),
        "rsa_private_key",
    ),
)

# Basic-auth-in-URL is handled separately because we want to redact only the
# ``user:pass`` segment, not the surrounding scheme/host.
_BASIC_AUTH_URL: Final[re.Pattern[str]] = re.compile(
    r"(?P<scheme>https?://)"
    r"(?P<creds>[^\s/:@]+:[^\s/@]+)"
    r"@"
    r"(?P<host>[^\s])"
)


# ---------------------------------------------------------------------------
# Pass 2: variable-name heuristic
# ---------------------------------------------------------------------------

# Match ``<key><sep><value>`` where the key contains one of the secret words
# (case-insensitive) and is bordered by a non-identifier character. Only the
# value group is redacted.
#
# - ``(?<![A-Za-z0-9_])`` ensures we are at a word boundary so ``contour`` does
#   not match because of ``auth`` substring? It does still match: the regex
#   requires the secret word to appear *somewhere* inside an identifier-shaped
#   key, so e.g. ``DB_PASSWORD`` matches via ``password``. We accept slightly
#   over-eager matching here because Pass 2 is a defence-in-depth filter.
# - The negative lookbehind ``(?<!REDACTED:)`` skips key positions that are
#   inside a hypothetical existing ``<REDACTED:kind:N>`` marker. Pass 2 only
#   ever runs on the original input in this implementation, but the guard is
#   retained so the regex remains safe if reused on already-redacted text.
_SECRET_VAR_KEYWORDS: Final[str] = r"(?:token|secret|password|api[_-]?key|auth|credential)"
_SECRET_VAR: Final[re.Pattern[str]] = re.compile(
    r"(?<![A-Za-z0-9_])"
    r"(?<!REDACTED:)"
    rf"(?P<key>[A-Za-z0-9_]*{_SECRET_VAR_KEYWORDS}[A-Za-z0-9_]*)"
    r"\s*[:=]\s*"
    r"(?P<quote>[\"'])?"
    # Value: one or more "value-like" characters. When quoted, allow anything
    # up to the matching quote; when unquoted, stop at whitespace and common
    # delimiters.
    r"(?P<value>(?(quote)[^\"'\n]+|[^\s\"',;#]+))"
    r"(?(quote)(?P=quote))",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Pass 3: Shannon entropy
# ---------------------------------------------------------------------------

# Token-like character class: base64 / hex / base64url / printable ID alphabet.
# Spaces and most punctuation deliberately excluded so natural prose never
# enters the entropy pass.
_TOKEN_LIKE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9+/=_\-]{20,}")
_ENTROPY_MIN_LENGTH: Final[int] = 20
_ENTROPY_THRESHOLD: Final[float] = 4.5


def _shannon_entropy(s: str) -> float:
    """Return the Shannon entropy of *s* in bits per character.

    Empty strings have entropy 0 by convention.
    """
    if not s:
        return 0.0
    counts = Counter(s)
    n = len(s)
    return -sum((c / n) * math.log2(c / n) for c in counts.values())


def _is_high_entropy_token(s: str) -> bool:
    """Return True if *s* is a length-≥20 token-like run with entropy ≥ threshold."""
    if len(s) < _ENTROPY_MIN_LENGTH:
        return False
    return _shannon_entropy(s) >= _ENTROPY_THRESHOLD


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def redact(text: str) -> RedactionResult:
    """Redact secret material from *text*.

    Runs the three passes described in the module docstring against the
    original input, resolves overlaps in favour of the earliest registered
    match (Pass 1 > Pass 2 > Pass 3), and returns a :class:`RedactionResult`.

    Args:
        text: Arbitrary text. May contain YAML, shell commands, log lines,
            JSON, URLs, or any mixture thereof.

    Returns:
        A :class:`RedactionResult` whose ``text`` contains a
        ``<REDACTED:kind:N>`` marker for every detected secret and whose
        ``kinds`` counter records how many matches were observed per kind.
    """
    if not text:
        return RedactionResult(text="", redaction_count=0, kinds={})

    n = len(text)
    covered = bytearray(n)  # 0 = unredacted, 1 = covered by an earlier pass
    spans: list[tuple[int, int, str]] = []

    def claim(start: int, end: int, kind: str) -> bool:
        """Reserve ``[start, end)`` for *kind* unless any byte is already taken."""
        if start >= end or start < 0 or end > n:
            return False
        # Reject if any byte in the span is already covered. This is the
        # priority rule: earlier passes (registered first) keep the span.
        for i in range(start, end):
            if covered[i]:
                return False
        for i in range(start, end):
            covered[i] = 1
        spans.append((start, end, kind))
        return True

    # Pass 1a: known-format regexes.
    for pattern, kind in _PASS1_PATTERNS:
        for match in pattern.finditer(text):
            claim(match.start(), match.end(), kind)

    # Pass 1b: basic-auth-in-URL — redact only the user:pass span, not the URL.
    for match in _BASIC_AUTH_URL.finditer(text):
        claim(match.start("creds"), match.end("creds"), "basic_auth_url")

    # Pass 2: variable-name heuristic — redact only the value of the assignment.
    for match in _SECRET_VAR.finditer(text):
        claim(match.start("value"), match.end("value"), "secret_var")

    # Pass 3: Shannon entropy on token-like runs.
    for match in _TOKEN_LIKE.finditer(text):
        run = match.group(0)
        if _is_high_entropy_token(run):
            claim(match.start(), match.end(), "high_entropy")

    if not spans:
        return RedactionResult(text=text, redaction_count=0, kinds={})

    spans.sort(key=lambda s: s[0])

    kinds: dict[str, int] = {}
    parts: list[str] = []
    cursor = 0
    for start, end, kind in spans:
        if start > cursor:
            parts.append(text[cursor:start])
        kinds[kind] = kinds.get(kind, 0) + 1
        parts.append(f"<REDACTED:{kind}:{kinds[kind]}>")
        cursor = end
    if cursor < n:
        parts.append(text[cursor:])

    return RedactionResult(
        text="".join(parts),
        redaction_count=sum(kinds.values()),
        kinds=kinds,
    )


__all__ = ["RedactionResult", "redact"]
