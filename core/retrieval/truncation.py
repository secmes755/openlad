"""One truncation marker, so the confidence signal can actually see it.

The answer-confidence heuristic downgrades when the context it synthesized from
was cut short. That signal used to depend on sniffing prose out of the context
string, and it was blind twice over:

* the retrieval side emitted lowercase markers (``...[truncated]``,
  ``...[content truncated]``, ``... (context truncated)``) while the check looked
  for uppercase ``[TRUNCATED`` — so retrieval truncation never registered and a
  cut-short answer could still be reported as ``high`` confidence;
* three call sites (executor standard + decomposed, engine deep-research) cut the
  context with no marker at all, so no string check could see them even in
  principle.

Both the producers and the detector now go through this module, so the marker is
written on every truncation and read in exactly one place.
"""
import re

MARKER = "[TRUNCATED]"

# ── When may a caller keep the tail instead of the head? ────────────────────
#
# keep_tail=True is correct only when the *last* block of the text is a request
# about the reply itself: its output format, JSON schema, required field list,
# language of the answer, or a prompt pack's answer/format constraints. Those
# blocks are conventionally appended last, so cutting them silently changes the
# request; the model then answers in the wrong shape and the caller reads that
# as "no result".
#
# It is wrong to keep the tail as a blanket policy. The head usually carries the
# task, the system instruction and the evidence being reasoned over. Cutting
# that instead is the mirror-image bug: a well-formatted answer to a request the
# model can no longer see. Plain document/context truncation stays head-first.
# Callers that know their prompt ends with a contract pass keep_tail=True; the
# model client uses ``tail_carries_output_contract`` only to recognise the
# conventional shapes it cannot be told about explicitly.
_TAIL_CONTRACT_PATTERNS = (
    # "Output JSON:", "Return only a JSON object", "Respond with a Markdown
    # table", "Answer format:" — verb and the kind of reply on one line.
    re.compile(
        r"\b(?:output|return|respond|reply|answer|response)\b[^\n]{0,80}"
        r"\b(?:json|schema|format|contract|fields?|keys?|table|markdown)\b",
        re.IGNORECASE,
    ),
    # A format/schema noun phrase such as "JSON schema", "response format",
    # "format constraints", "output contract".
    re.compile(
        r"\b(?:json|response|output|format|answer)\s*"
        r"(?:format|schema|contract|constraints?|rules?)\b",
        re.IGNORECASE,
    ),
    # "Format: JSON", "Response: table", "JSON only" — the shorthand forms.
    re.compile(
        r"\b(?:format|schema|output|response)\s*[:：]\s*"
        r"(?:json|array|object|table|markdown)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bjson\s+only\b", re.IGNORECASE),
    # Prompt-pack section headers: 【Industry Format Constraints】,
    # 【Industry Answer Rules】, ... Constraints on how to answer belong to the
    # request, not to the evidence.
    re.compile(r"【[^】]*(?:格式|约束|规则|要求)[^】]*】"),
    # Chinese contract phrasings: 只输出 JSON / 返回格式 / 字段清单 ...
    re.compile(r"(?:只|仅)[^\n]{0,8}(?:输出|返回|回复)"),
    re.compile(
        r"(?:输出|返回)[^\n]{0,8}(?:格式|要求|契约|约束|字段|JSON|json)"),
    re.compile(r"(?:格式|字段|输出)[^\n]{0,8}(?:要求|清单|约束|契约)"),
    # A bare "Output:" / "Response:" followed by a JSON-shaped literal.
    re.compile(
        r"(?im)^\s*(?:output|response|reply|answer)\s*[:：]\s*[\[{]"),
)
_TAIL_CONTRACT_WINDOW = 4000


def tail_carries_output_contract(text: str, window: int = _TAIL_CONTRACT_WINDOW) -> bool:
    """Whether the end of ``text`` asks for a particular reply shape.

    This is a conservative detector for the conventional contract shapes listed
    in ``_TAIL_CONTRACT_PATTERNS``. It is not permission to keep every tail: a
    caller that knows its own prompt layout should say ``keep_tail=True``
    explicitly instead of relying on keyword sniffing.
    """
    if not text:
        return False
    tail = text[-window:] if window > 0 else text
    return any(pattern.search(tail) for pattern in _TAIL_CONTRACT_PATTERNS)


# Markers written by other layers (or by earlier versions) that also mean "this
# text was cut short". Kept so existing content stays detectable.
_LEGACY_MARKERS = (
    "[CONTENT TRUNCATED",    # models/client.py prompt safety guard
    "[TRUNCATED",            # models/client.py context-size guard, and MARKER
    "[truncated]",           # retriever.py, pre-canonical
    "[content truncated]",   # retriever.py, pre-canonical
    "(context truncated)",   # synthesizer.py, pre-canonical
)


def mark_truncated(text: str) -> str:
    """Append the canonical marker to text that was cut short."""
    return f"{text}\n{MARKER}"


def truncate_to_fit(text: str, max_chars: int, keep_tail: bool = False) -> str:
    """Fit text and its truncation marker inside one hard character budget.

    ``keep_tail`` keeps the end of the text instead of the start. Use it for
    prompts whose trailing section carries instructions rather than data: an
    output-format contract is conventionally the last block, and dropping it
    changes the request silently, which reads the same as a model failure.
    """
    if len(text) <= max_chars:
        return text
    if max_chars <= 0:
        return ""
    if max_chars <= len(MARKER) + 1:
        return MARKER[:max_chars]
    budget = max_chars - len(MARKER) - 1
    if keep_tail:
        return f"{MARKER}\n{text[-budget:].lstrip()}"
    return f"{text[:budget].rstrip()}\n{MARKER}"


def is_truncated(text: str) -> bool:
    """True when the text carries any known truncation marker."""
    if not text:
        return False
    return any(marker in text for marker in _LEGACY_MARKERS)
