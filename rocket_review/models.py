import json
import re
import subprocess
from dataclasses import asdict, dataclass, field

SEVERITIES = ["critical", "high", "medium", "low"]
VERDICTS = ("approve", "needs_fixes", "blocker")

REVIEW_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": list(VERDICTS)},
        "summary": {"type": "string"},
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "severity": {"type": "string", "enum": SEVERITIES},
                    "title": {"type": "string"},
                    "file": {"type": ["string", "null"]},
                    "line": {"type": ["integer", "null"]},
                    "why": {"type": "string"},
                    "fix": {"type": "string"},
                },
                "required": ["severity", "title", "file", "line", "why", "fix"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["verdict", "summary", "findings"],
    "additionalProperties": False,
}


@dataclass
class Finding:
    severity: str
    title: str
    file: str | None = None
    line: int | None = None
    why: str | None = None
    fix: str | None = None
    backend: str | None = None
    model: str | None = None


@dataclass
class BackendResult:
    backend: str
    model: str | None
    verdict: str | None = None
    summary: str | None = None
    findings: list[Finding] = field(default_factory=list)
    raw: str = ""
    error: str | None = None
    parse_error: bool = False
    raw_file: str | None = None


def extract_json(text: str) -> dict | None:
    stated = _verdict_objects(text)
    if stated and any(obj != stated[0] for obj in stated):
        # One of them may be a quoted example that approves, and nothing says which.
        return None
    candidates = []
    fence = re.search(r"```(?:json)?\s*\n(.*?)```", text, re.DOTALL)
    if fence:
        candidates.append(fence.group(1))
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        candidates.append(text[start:end + 1])
    for candidate in candidates:
        try:
            obj = json.loads(candidate)
        except (json.JSONDecodeError, RecursionError):
            continue
        if isinstance(obj, dict):
            return obj
    return stated[0] if stated and "findings" in stated[0] else None


# An object that can hold a key. `${x:+y}` and `"${a[@]}"` open none, so they cost no decode.
_OBJECT_START = re.compile(r'\{(?=\s*")')
_REVIEW_START = re.compile(r'\{\s*"(?:verdict|summary|findings)"\s*:')
# Characters the failed decodes of one reply may read. Thousands of nested unclosed objects
# are otherwise read again from each brace.
_SCAN_LIMIT = 2_000_000


def _verdict_objects(text: str) -> list[dict] | None:
    """Every object in the text that holds a `verdict`, whatever is around it.

    None when one of them cannot be read: a review that is cut off or malformed, a `verdict`
    inside another object, or a reply that nests too deep or costs more than _SCAN_LIMIT.
    """
    decoder = json.JSONDecoder()
    stated = []
    pos = work = 0
    while (start := _OBJECT_START.search(text, pos)) is not None:
        try:
            obj, pos = decoder.raw_decode(text, start.start())
        except RecursionError:
            return None
        except json.JSONDecodeError as e:
            # The decode itself, and the line count the exception makes from the text's start.
            work += e.pos - start.start() + e.pos // 64
            if work > _SCAN_LIMIT or _REVIEW_START.match(text, start.start()):
                return None
            pos = start.end()
            continue
        if "verdict" in obj:
            stated.append(obj)
        elif '"verdict"' in text[start.start():pos]:
            return None
    return stated


def parse_backend_output(
    text: str, backend: str, model: str | None, *, derive_schema: dict | None = None,
    validate_jq: str | None = None,
) -> BackendResult:
    """Read one backend's JSON answer.

    `derive_schema` is a caller's --schema-file, whose answer states no verdict: any finding
    ranked critical or high, or with a rank this module does not know, gives needs_fixes,
    anything else approve. Its findings carry `body` for `why` (or `why` itself), and "" and
    0 for an unknown file and line.
    """
    if derive_schema is not None:
        return _parse_derived(text, derive_schema, backend, model, validate_jq)
    obj = extract_json(text)
    if obj is None or not isinstance(obj.get("findings"), list):
        return BackendResult(backend=backend, model=model, raw=text, parse_error=True)
    verdict = str(obj.get("verdict", "")).lower()
    if verdict not in VERDICTS:
        # A review that never reached a verdict didn't actually conclude anything;
        # treat it the same as unparsable output so the gate fails closed.
        return BackendResult(backend=backend, model=model, raw=text, parse_error=True)
    findings = []
    for f in obj["findings"]:
        if not isinstance(f, dict) or "severity" not in f or "title" not in f:
            return BackendResult(backend=backend, model=model, raw=text, parse_error=True)
        findings.append(Finding(
            severity=str(f["severity"]).lower(),
            title=str(f["title"]),
            file=f.get("file"),
            line=f["line"] if isinstance(f.get("line"), int) else None,
            why=f.get("why"),
            fix=f.get("fix"),
            backend=backend,
            model=model,
        ))
    # A needs_fixes verdict asserts changes are required but gives the --fail-on
    # threshold no findings to measure, so it can't confirm the issues are below
    # the caller's bar. Fail closed. (blocker+empty already fails closed via
    # should_fail's blocker-verdict path, which keeps the structured verdict.)
    if verdict == "needs_fixes" and not findings:
        return BackendResult(backend=backend, model=model, raw=text, parse_error=True)
    return BackendResult(
        backend=backend, model=model,
        verdict=verdict, summary=obj.get("summary"),
        findings=findings, raw=text,
    )


class _NotJson(ValueError):
    """A value Python's decoder takes and JSON does not: a repeated key, NaN or Infinity."""


def _strict_pairs(pairs: list) -> dict:
    keys = [k for k, _ in pairs]
    if len(set(keys)) != len(keys):
        # Python keeps the last of two `findings`, which could be an empty one.
        raise _NotJson("a key repeats")
    return dict(pairs)


def _refuse_constant(name: str) -> None:
    raise _NotJson(f"{name} is not JSON")


_STRICT = json.JSONDecoder(object_pairs_hook=_strict_pairs, parse_constant=_refuse_constant)


def loads_strict(text: str) -> object:
    """JSON as JSON defines it: a repeated key, NaN or Infinity raises ValueError."""
    return _STRICT.decode(text)


# Fences on lines of their own: a JSON string holds no raw newline, so a fence quoted in a
# finding's text cannot end the block.
# Markdown's own fence: up to three spaces of indent, three or more backticks, closed by as
# many on a line of their own.
_FENCE = re.compile(r"^ {0,3}(`{3,})[^\n]*\r?\n(.*?)\r?\n {0,3}\1[ \t]*\r?$",
                    re.DOTALL | re.MULTILINE)


def _single_answer(text: str) -> dict | None:
    """The one answer object a reply holds, or None when it holds none or several.

    No stated verdict backs a derived one, so nothing in the reply may stand for the answer
    but the answer: the whole reply is one JSON object, or it holds one fenced block that is
    one, and no brace or fence outside it. An example beside the answer, a second copy, an array
    around it or a cut-off answer makes the reply unreadable.
    """
    try:
        obj = _STRICT.decode(text)
    except (ValueError, RecursionError):
        blocks = [body for _, body in _FENCE.findall(text)]
        outside = _FENCE.sub("", text)
        if len(blocks) != 1 or any(mark in outside for mark in ("{", "}", "```")):
            return None
        try:
            obj = _STRICT.decode(blocks[0])
        except (ValueError, RecursionError):
            return None
    return obj if isinstance(obj, dict) else None


def _valid_answer(obj: dict, schema: dict, validate_jq: str | None) -> bool:
    # Load the validator only for schema reviews. An empty registry permits local
    # references without fetching anything from a URL in a caller's schema.
    from jsonschema import SchemaError, ValidationError, validate
    from referencing import Registry
    from referencing.exceptions import Unresolvable

    try:
        validate(obj, schema, registry=Registry())
    except (SchemaError, ValidationError, Unresolvable, RecursionError):
        return False
    if validate_jq is None:
        return True
    try:
        check = subprocess.run(
            ["jq", "-c", validate_jq], input=json.dumps(obj).encode(),
            stdout=subprocess.PIPE, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return False
    return check.returncode == 0 and check.stdout.strip() == b"true"


def _parse_derived(
    text: str, schema: dict, backend: str, model: str | None, validate_jq: str | None,
) -> BackendResult:
    def unparsable() -> BackendResult:
        return BackendResult(backend=backend, model=model, raw=text, parse_error=True)

    obj = _single_answer(text)
    # claude and opencode enforce no schema, so an answer missing what the caller's schema
    # requires, or with a summary that is not text, is no review.
    if (
        obj is None
        or not isinstance(obj.get("findings"), list)
        or not _valid_answer(obj, schema, validate_jq)
        or ("summary" in obj and not isinstance(obj["summary"], str))
    ):
        return unparsable()
    findings = []
    for f in obj["findings"]:
        if not isinstance(f, dict) or not isinstance(f.get("severity"), str) \
                or not isinstance(f.get("title"), str):
            return unparsable()
        why = f.get("body")
        if why is None:
            why = f.get("why")
        file, line, fix = f.get("file"), f.get("line"), f.get("fix")
        if type(line) is float and line.is_integer():
            # JSON Schema's integer admits 7.0.
            line = int(line)
        # A caller's schema can allow any type here, and the envelope promises text and an
        # integer line, so an answer that breaks that is unparsable rather than passed on.
        if any(v is not None and not isinstance(v, str) for v in (file, why, fix)) or (
            line is not None and type(line) is not int
        ):
            return unparsable()
        findings.append(Finding(
            severity=f["severity"].lower(),
            title=f["title"],
            file=file or None,
            line=line if line is not None and line > 0 else None,
            why=why,
            fix=fix,
            backend=backend,
            model=model,
        ))
    blocking = any(_severity_rank(f.severity) <= SEVERITIES.index("high") for f in findings)
    return BackendResult(
        backend=backend, model=model,
        verdict="needs_fixes" if blocking else "approve", summary=obj.get("summary"),
        findings=findings, raw=text,
    )


def _severity_rank(severity: str) -> int:
    # Unknown severities rank as critical: an LLM inventing a label must not slip the gate.
    s = severity.lower()
    return SEVERITIES.index(s) if s in SEVERITIES else 0


def should_fail(results: list[BackendResult], threshold: str) -> bool:
    # Fail closed: a backend that errored or produced unparsable output blocks the gate.
    if any(r.error is not None or r.parse_error for r in results):
        return True
    # A `blocker` verdict is the model's top-level "do not merge"; honor it even when
    # no individual finding reaches the threshold, or the gate could pass a review that
    # explicitly concluded the change must be blocked.
    if any(r.verdict == "blocker" for r in results):
        return True
    limit = SEVERITIES.index(threshold)
    return any(
        _severity_rank(f.severity) <= limit
        for r in results for f in r.findings
    )


def to_envelope(results: list[BackendResult], fail_on: str | None = None) -> dict:
    findings = [f for r in results for f in r.findings]
    by_severity = {s: 0 for s in SEVERITIES}
    for f in findings:
        by_severity[f.severity] = by_severity.get(f.severity, 0) + 1
    worst = min(findings, key=lambda f: _severity_rank(f.severity)).severity if findings else None
    summary = {
        "findings_total": len(findings),
        "by_severity": by_severity,
        "worst_severity": worst,
        "backends_total": len(results),
        "backends_errored": sum(1 for r in results if r.error),
        "backends_parse_failed": sum(1 for r in results if r.parse_error),
        "verdicts": [{"backend": r.backend, "verdict": r.verdict} for r in results],
        "gate": ({"threshold": fail_on, "tripped": should_fail(results, fail_on)} if fail_on else None),
    }
    return {
        # summary must stay first — consumers read the counts and gate state off the head
        # of the payload without parsing the findings array.
        "summary": summary,
        # Envelope contract: schema_version is a string, "1" is the first version; it is
        # bumped only on a breaking change (a field removed, a type changed, semantics
        # changed). Additive optional fields do not bump it, so consumers must tolerate
        # unknown keys. Consumers should match the value exactly against known versions —
        # no numeric ordering is implied — and treat any unrecognized value as unsupported.
        "schema_version": "1",
        "results": [asdict(r) for r in results],
        "findings": [asdict(f) for f in findings],
    }
