"""`--instructions-file` and `--schema-file`: a caller's own review prompt and output schema.

The caller is LedgerRocket's pre-push review, which sends rr the prompt and the schema the CI
review builds, so a local verdict comes from the same instructions as the bot's. The CI schema
asks for `summary`, `findings` and `notes` and no verdict; rr derives the verdict from the
ranks, as the CI parser does.
"""

import io
import json
import os
import signal
import subprocess
import sys
import types
from pathlib import Path

import pytest

from rocket_review.backends import api, base, claude, codex, opencode
from rocket_review.backends.base import ReviewJob
from rocket_review.cli import main
from rocket_review.models import REVIEW_SCHEMA, parse_backend_output
from rocket_review.prompts import _REVIEW_EVIDENCE_RULE, JSON_OUTPUT_ADDENDUM, get_prompt

INSTRUCTIONS = "CI-PROMPT-4f2a: review this pull request.\nAnswer with one JSON object.\n"

CI_SCHEMA = json.dumps({
    "type": "object",
    "additionalProperties": False,
    "required": ["summary", "findings", "notes"],
    "properties": {
        "summary": {"type": "string"},
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["severity", "title", "file", "line", "pr_hook", "body"],
                "properties": {
                    "severity": {"type": "string",
                                 "enum": ["critical", "high", "medium", "low"]},
                    "title": {"type": "string"},
                    "file": {"type": "string"},
                    "line": {"type": "integer"},
                    "pr_hook": {"type": "string"},
                    "body": {"type": "string"},
                },
            },
        },
        "notes": {"type": "string"},
    },
}, indent=2) + "\n"


# What the CLI hands the parser for a --schema-file run: the schema, parsed.
DERIVE = json.loads(CI_SCHEMA)


def job(**kw):
    defaults = dict(mode="diff", content="diff --git a b", docs_content=None,
                    extra=None, commit=None, pr=False, git_cmd=None,
                    model=None, json_output=True)
    defaults.update(kw)
    return ReviewJob(**defaults)


def ci_reply(*severities):
    return json.dumps({
        "summary": "the change",
        "findings": [
            {"severity": s, "title": f"t{i}", "file": "" if i else "a.sh", "line": 0 if i else 7,
             "pr_hook": "", "body": f"body {i}"}
            for i, s in enumerate(severities)
        ],
        "notes": "ran nothing",
    })


# --- prompt ---------------------------------------------------------------------------

def _rubric_lines():
    lines = set()
    for json_output in (False, True):
        for docs in (None, "standards"):
            lines.update(
                line.strip() for line in get_prompt("diff", docs, json_output).splitlines()
                if len(line.strip()) > 20
            )
    return lines


@pytest.mark.parametrize("backend", [codex, claude, opencode])
def test_an_agentic_prompt_starts_with_the_file_bytes_and_holds_no_rubric_line(backend):
    prompt = backend.prompt(job(instructions=INSTRUCTIONS, output_schema=CI_SCHEMA,
                                extra="EXTRA-9d1c"))
    assert prompt.startswith(INSTRUCTIONS.strip())
    leaked = [line for line in _rubric_lines() if line in prompt]
    assert not leaked, f"rubric lines in the prompt: {leaked[:3]}"
    # --prompt still appends after the file.
    assert prompt.index("EXTRA-9d1c") > prompt.index("CI-PROMPT-4f2a")


def test_the_api_system_prompt_is_the_file():
    assert api.prompt(job(instructions=INSTRUCTIONS, output_schema=CI_SCHEMA)) == INSTRUCTIONS


def test_codex_enforces_the_schema_so_its_prompt_does_not_carry_it():
    prompt = codex.prompt(job(instructions=INSTRUCTIONS, output_schema=CI_SCHEMA))
    assert '"pr_hook"' not in prompt


@pytest.mark.parametrize("backend", [claude, opencode])
def test_a_backend_that_cannot_enforce_the_schema_reads_it_last_before_the_change(backend):
    # Last before the change, so the evidence rule's request for a statement of the checks
    # run is not the last word on the answer's shape.
    prompt = backend.prompt(job(instructions=INSTRUCTIONS, output_schema=CI_SCHEMA,
                                extra="EXTRA-9d1c"))
    assert CI_SCHEMA.strip() in prompt
    prompt = backend.prompt(job(instructions=INSTRUCTIONS, output_schema=CI_SCHEMA,
                                extra="EXTRA-9d1c", docs_content="STANDARDS-77ab"))
    assert (prompt.index("CI-PROMPT-4f2a") < prompt.index("EXTRA-9d1c")
            < prompt.index(_REVIEW_EVIDENCE_RULE) < prompt.index("STANDARDS-77ab")
            < prompt.index('"pr_hook"') < prompt.index("diff --git a b"))


@pytest.mark.parametrize("backend", [codex, claude, opencode, api])
def test_instructions_answered_in_rrs_own_json_carry_rrs_format_section(backend):
    prompt = backend.prompt(job(instructions=INSTRUCTIONS))
    assert prompt.startswith(INSTRUCTIONS.strip())
    assert JSON_OUTPUT_ADDENDUM.strip() in prompt


@pytest.mark.parametrize("backend", [codex, claude, opencode, api])
def test_instructions_in_prose_mode_carry_no_format_section(backend):
    prompt = backend.prompt(job(instructions=INSTRUCTIONS, json_output=False))
    assert prompt.startswith(INSTRUCTIONS.strip())
    assert "JSON RESPONSE FORMAT" not in prompt


def test_a_positional_job_keeps_its_fields():
    # ReviewJob's fields before the new ones, in their order, as a positional caller wrote
    # them.
    earlier = ["mode", "content", "docs_content", "extra", "commit", "pr", "git_cmd", "model",
               "json_output", "effort", "timeout", "codex_sandbox", "claude_setting_sources",
               "exec_commands", "foreign_repo", "changed_paths"]
    values = [object() for _ in earlier]
    built = ReviewJob(*values)
    assert [getattr(built, n) for n in earlier] == values
    assert (built.instructions, built.output_schema) == (None, None)


def test_the_api_keeps_the_instructions_bytes_before_rrs_format_section():
    text = "CI-PROMPT-4f2a: review.  \r\n"
    assert api.prompt(job(instructions=text)).startswith(text)


# --- schema -----------------------------------------------------------------------------

def test_codex_hands_codex_the_schema_file_bytes(monkeypatch):
    captured = {}

    def fake_run(cmd, *, stdin=None, timeout=900, env=None):
        captured["schema"] = Path(cmd[cmd.index("--output-schema") + 1]).read_text()
        Path(cmd[cmd.index("-o") + 1]).write_text(ci_reply())
        return ""

    monkeypatch.setattr(base, "run_command", fake_run)
    codex.review(job(instructions=INSTRUCTIONS, output_schema=CI_SCHEMA))
    assert captured["schema"] == CI_SCHEMA


def test_api_requests_structured_output_against_the_schema_file(monkeypatch):
    captured = {}

    def fake_call(content, system_prompt, model, extra, effort=None, timeout=None,
                  json_output=False, extract=True, schema=None):
        captured["schema"] = schema
        return ci_reply()

    monkeypatch.setattr(api, "_call_openai", fake_call)
    api.review(job(instructions=INSTRUCTIONS, output_schema=CI_SCHEMA))
    assert captured["schema"] == json.loads(CI_SCHEMA)


def test_the_openai_request_carries_the_schema_file(monkeypatch):
    created = {}

    class FakeOpenAI:
        def __init__(self, **kwargs):
            pass

        class responses:
            @staticmethod
            def create(**kwargs):
                created.update(kwargs)
                return types.SimpleNamespace(status="completed", output=[],
                                             output_text=ci_reply())

    monkeypatch.setitem(sys.modules, "openai", types.SimpleNamespace(OpenAI=FakeOpenAI))
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setattr(api, "_load_env_file", lambda: None)
    monkeypatch.setattr(api, "extract_referenced_files", lambda content: "")
    api._call_openai("content", INSTRUCTIONS, "gpt-5.6-terra", None, None,
                     json_output=True, schema=json.loads(CI_SCHEMA))
    assert created["text"]["format"]["schema"] == json.loads(CI_SCHEMA)


# --- parse ------------------------------------------------------------------------------

@pytest.mark.parametrize("severities, verdict", [
    ((), "approve"),
    (("medium", "low"), "approve"),
    (("low", "high"), "needs_fixes"),
    (("critical",), "needs_fixes"),
    # An unknown rank counts as critical, as the gate counts it.
    (("severe",), "needs_fixes"),
])
def test_a_ci_reply_parses_with_the_derived_verdict(severities, verdict):
    result = parse_backend_output(ci_reply(*severities), "codex", "m", derive_schema=DERIVE)
    if "severe" in severities:
        assert result.parse_error  # The CI enum excludes this rank.
        result = parse_backend_output(ci_reply(*severities), "codex", "m", derive_schema={})
    assert not result.parse_error
    assert result.verdict == verdict
    assert result.summary == "the change"
    assert [f.severity for f in result.findings] == list(severities)


def test_a_ci_finding_maps_body_to_why_and_drops_the_unknown_location():
    first, second = parse_backend_output(
        ci_reply("high", "low"), "codex", "m", derive_schema=DERIVE,
    ).findings
    assert (first.file, first.line, first.why) == ("a.sh", 7, "body 0")
    assert (second.file, second.line, second.why) == (None, None, "body 1")


def test_a_stated_verdict_is_ignored_when_the_verdict_is_derived():
    reply = json.loads(ci_reply("low"))
    reply["verdict"] = "blocker"
    result = parse_backend_output(json.dumps(reply), "codex", "m", derive_schema=DERIVE)
    assert result.parse_error  # The closed schema excludes a verdict.
    result = parse_backend_output(json.dumps(reply), "codex", "m", derive_schema={})
    assert result.verdict == "approve"


def test_a_derived_finding_keeps_why_and_fix_when_it_carries_them():
    reply = {"findings": [{"severity": "low", "title": "t", "why": "w", "fix": "f"}]}
    (finding,) = parse_backend_output(json.dumps(reply), "codex", "m",
                                      derive_schema={}).findings
    assert (finding.why, finding.fix) == ("w", "f")


@pytest.mark.parametrize("field, value", [
    ("file", ["a.sh"]), ("body", {"text": "b"}), ("fix", 3), ("line", True), ("line", "7"),
])
def test_a_derived_finding_of_the_wrong_type_is_a_parse_error(field, value):
    finding = {"severity": "low", "title": "t", field: value}
    result = parse_backend_output(json.dumps({"findings": [finding]}), "codex", "m",
                                  derive_schema={})
    assert result.parse_error


def test_a_reply_with_no_findings_list_is_still_a_parse_error():
    result = parse_backend_output('{"summary": "s", "notes": "n"}', "codex", "m",
                                  derive_schema={})
    assert result.parse_error


def test_a_null_body_falls_back_to_why():
    reply = {"findings": [{"severity": "low", "title": "t", "body": None, "why": "w"}]}
    (finding,) = parse_backend_output(json.dumps(reply), "claude", "m",
                                      derive_schema={}).findings
    assert finding.why == "w"


@pytest.mark.parametrize("reply", [
    # An example object before the real one: neither may stand for the answer.
    'Shape:\n```json\n{"summary": "s", "findings": [], "notes": "n"}\n```\nReview:\n```json\n'
    + ci_reply("high") + "\n```",
    # An array around the answer.
    "[" + ci_reply() + "]",
    # A real answer with a high finding, then a fenced empty example.
    ci_reply("high") + '\nThe empty shape:\n```json\n{"summary": "", "findings": [], "notes": ""}\n```',
    # A repeated findings key, whose last value Python would keep.
    '{"summary": "s", "notes": "n", "findings": [{"severity": "high", "title": "t", "file": "",'
    ' "line": 0, "pr_hook": "", "body": "b"}], "findings": []}',
    '{"summary": "s", "notes": NaN, "findings": []}',
    json.dumps({"summary": None, "findings": [], "notes": "n"}),
    # An empty example, then a review cut off after a high finding.
    '{"summary": "", "findings": [], "notes": ""}\n' + ci_reply("high")[:-30],
    "```json\n[" + ci_reply() + "]\n```",
    # Two copies: rr does not judge whether they agree.
    ci_reply("low") + "\n" + ci_reply("low"),
    '["completed", ' + ci_reply() + "]",
    # A fenced empty example, then an answer cut off after its first brace.
    '```json\n{"summary": "", "findings": [], "notes": ""}\n```\n```json\n{',
    # A brace outside the one fence: rr does not judge which object is the answer.
    "The handler now returns {} on error.\n```json\n" + ci_reply("low") + "\n```",
    '```json\n{"summary": "", "findings": [], "notes": ""}\n```\n}',
    '```json\n{"summary": "", "findings": [], "notes": ""}\n```\n```json\n',
    json.dumps({"summary": "s", "notes": "n", "findings": [
        {"severity": "low", "title": "t", "file": "", "line": 7.5, "pr_hook": "", "body": "b"}]}),
    # Nesting past the decoder's depth limit raises RecursionError, not ValueError.
    '{"findings": ' + "[" * 100000 + "]" * 100000 + "}",
    # An answer without a key the schema requires.
    json.dumps({k: v for k, v in json.loads(ci_reply()).items() if k != "notes"}),
    json.dumps({"summary": {"text": "s"}, "findings": [], "notes": "n"}),
    json.dumps({"summary": "s", "notes": "n", "findings": [
        {"severity": "low", "title": ["t"], "file": "", "line": 0, "pr_hook": "", "body": "b"}]}),
    json.dumps({"summary": "s", "notes": "n", "findings": [
        {"severity": 3, "title": "t", "file": "", "line": 0, "pr_hook": "", "body": "b"}]}),
])
def test_an_answer_that_is_not_one_review_of_the_schema_is_a_parse_error(reply):
    assert parse_backend_output(reply, "claude", "m", derive_schema=DERIVE).parse_error


def test_an_answer_with_an_integer_past_pythons_limit_is_a_parse_error():
    reply = '{"summary": "s", "notes": "n", "findings": [], "n": ' + "9" * 5000 + "}"
    assert parse_backend_output(reply, "claude", "m", derive_schema=DERIVE).parse_error


def test_a_fence_quoted_in_a_finding_does_not_end_the_answers_block():
    answer = json.loads(ci_reply("high"))
    answer["findings"][0]["body"] = "Use this:\n```py\nx = 1\n```\n"
    reply = "Review:\n```json\n" + json.dumps(answer) + "\n```\n"
    result = parse_backend_output(reply, "claude", "m", derive_schema=DERIVE)
    assert result.verdict == "needs_fixes"


@pytest.mark.parametrize("fence", ["```", "````", "  ```"])
@pytest.mark.parametrize("eol", ["\n", "\r\n"])
def test_a_markdown_fence_of_any_valid_form_holds_the_answer(fence, eol):
    reply = eol.join(["Review:", fence + "json", ci_reply("high"), fence, ""])
    result = parse_backend_output(reply, "claude", "m", derive_schema=DERIVE)
    assert result.verdict == "needs_fixes"


def test_an_integral_float_line_is_the_integer():
    answer = json.loads(ci_reply("low"))
    answer["findings"][0]["line"] = 7.0
    (finding,) = parse_backend_output(json.dumps(answer), "claude", "m",
                                      derive_schema=DERIVE).findings
    assert finding.line == 7 and type(finding.line) is int


def test_one_fenced_answer_with_prose_around_it_parses():
    reply = "Here is the review.\n```json\n" + ci_reply("high") + "\n```\n"
    result = parse_backend_output(reply, "claude", "m", derive_schema=DERIVE)
    assert result.verdict == "needs_fixes"


# --- command line -----------------------------------------------------------------------

@pytest.fixture
def files(tmp_path):
    instructions = tmp_path / "prompt.txt"
    instructions.write_text(INSTRUCTIONS)
    schema = tmp_path / "schema.json"
    schema.write_text(CI_SCHEMA)
    return instructions, schema


def _run(monkeypatch, capsys, argv):
    monkeypatch.setattr("sys.argv", ["rr", *argv])
    code = 0
    try:
        main()
    except SystemExit as e:
        code = e.code if e.code is not None else 0
    return code, *capsys.readouterr()


def _fake_backends(monkeypatch, reply, seen):
    def review(j):
        seen.append(j)
        return reply

    monkeypatch.setattr("rocket_review.cli.missing_binary", lambda name: None)
    monkeypatch.setattr("rocket_review.cli.stdin_has_input", lambda: True)
    for mod in (codex, claude):
        monkeypatch.setattr(mod, "review", review)


def _review_args(instructions, schema):
    return ["--json", "--fail-on", "high", "--backend", "codex,claude",
            "--instructions-file", str(instructions), "--schema-file", str(schema)]


def test_a_review_with_both_files_gates_on_the_derived_verdict(monkeypatch, capsys, files):
    seen = []
    _fake_backends(monkeypatch, ci_reply("medium"), seen)
    monkeypatch.setattr("sys.stdin", io.StringIO("diff --git a/x b/x\n"))
    code, out, err = _run(monkeypatch, capsys, _review_args(*files))
    assert code == 0, err
    envelope = json.loads(out)
    assert [v["verdict"] for v in envelope["summary"]["verdicts"]] == ["approve", "approve"]
    assert {(j.instructions, j.output_schema) for j in seen} == {(INSTRUCTIONS, CI_SCHEMA)}

    _fake_backends(monkeypatch, ci_reply("high"), [])
    monkeypatch.setattr("sys.stdin", io.StringIO("diff --git a/x b/x\n"))
    code, out, err = _run(monkeypatch, capsys, _review_args(*files))
    assert code == 2, err
    assert json.loads(out)["summary"]["verdicts"][0]["verdict"] == "needs_fixes"


@pytest.mark.parametrize("drop, message", [
    ("--json", "--schema-file requires --json"),
    ("--instructions-file", "--schema-file requires --instructions-file"),
])
def test_the_schema_file_needs_json_and_an_instructions_file(monkeypatch, capsys, files, drop,
                                                              message):
    args = _review_args(*files)
    i = args.index(drop)
    del args[i:i + (1 if drop == "--json" else 2)]
    if drop == "--json":
        args.remove("--fail-on")
        args.remove("high")
    code, _, err = _run(monkeypatch, capsys, ["--fingerprint", "--mode", "diff", *args])
    assert code == 1
    assert message in err


@pytest.mark.parametrize("instructions, schema, message", [
    ("", CI_SCHEMA, "is empty"),
    (INSTRUCTIONS, "{not json", "is not JSON"),
    (INSTRUCTIONS, "[]", "is not a JSON object"),
    # Python reads NaN and an integer past its digit limit; neither is a schema codex reads.
    (INSTRUCTIONS, '{"minimum": NaN}', "is not JSON"),
    (INSTRUCTIONS, '{"minimum": ' + "9" * 5000 + "}", "is not JSON"),
    (INSTRUCTIONS, '{"required": "summary"}', "`required` is not a list of key names"),
    (INSTRUCTIONS, '{"required": [["summary"]]}', "`required` is not a list of key names"),
    (INSTRUCTIONS, '{"properties": {"issues": {}}}', "must define them"),
    (INSTRUCTIONS, '{"properties": {"findings": {"items": {"properties": {"title": {}}}}}}',
     "must define them"),
    (INSTRUCTIONS, '{"properties": {"findings": {"items": {"$ref": "#/$defs/missing"}}}}',
     "must define them"),
    (INSTRUCTIONS, '{"$ref": "#/$defs/missing"}', "must define them"),
])
def test_an_unusable_file_is_refused(monkeypatch, capsys, tmp_path, instructions, schema,
                                     message):
    (tmp_path / "p").write_text(instructions)
    (tmp_path / "s").write_text(schema)
    monkeypatch.setattr("rocket_review.cli.missing_binary", lambda name: None)
    code, _, err = _run(monkeypatch, capsys, [
        "--fingerprint", "--mode", "diff", *_review_args(tmp_path / "p", tmp_path / "s"),
    ])
    assert code == 1
    assert message in err


def test_a_missing_file_is_refused(monkeypatch, capsys, tmp_path, files):
    monkeypatch.setattr("rocket_review.cli.missing_binary", lambda name: None)
    code, _, err = _run(monkeypatch, capsys, [
        "--fingerprint", "--mode", "diff", *_review_args(tmp_path / "absent", files[1]),
    ])
    assert code == 1
    assert "absent" in err


GIT_IDENTITY = ["-c", "user.email=t@example.invalid", "-c", "user.name=t",
                "-c", "commit.gpgsign=false"]


@pytest.mark.parametrize("layout", ["beside", "inside-bare"])
@pytest.mark.parametrize("target", ["config", "own-tree"])
def test_an_instructions_file_in_a_worktree_is_judged_against_its_git_dirs(
        monkeypatch, capsys, tmp_path, files, target, layout):
    # "inside-bare" is `git clone --bare` with the worktree inside the clone, under the
    # common directory, so the worktree's own files sit below a git directory.
    main_repo = tmp_path / "main"
    commands = [["git", "init", "-q", str(main_repo)],
                ["git", "-C", str(main_repo), *GIT_IDENTITY, "commit", "-q", "--allow-empty",
                 "-m", "i"]]
    if layout == "beside":
        common, wt = main_repo / ".git", tmp_path / "wt"
        commands.append(["git", "-C", str(main_repo), "worktree", "add", "-q", str(wt)])
    else:
        common = tmp_path / "bare"
        wt = common / "main"
        commands += [["git", "clone", "-q", "--bare", str(main_repo), str(common)],
                     ["git", "-C", str(common), "worktree", "add", "-q", str(wt)]]
    for cmd in commands:
        subprocess.run(cmd, check=True, capture_output=True)
    instructions = wt / "prompt.md"
    if target == "config":
        instructions.symlink_to(common / "config")
    else:
        instructions.write_text(INSTRUCTIONS)
    monkeypatch.chdir(wt)
    monkeypatch.setattr("rocket_review.cli.missing_binary", lambda name: None)
    code, _, err = _run(monkeypatch, capsys, [
        "--fingerprint", "--mode", "diff", *_review_args(instructions, files[1]),
    ])
    assert (code, "refusing --instructions-file" in err) == (
        (1, True) if target == "config" else (0, False)), err


@pytest.mark.parametrize("flag", ["--instructions-file", "--schema-file"])
def test_a_file_that_resolves_into_git_is_refused(monkeypatch, capsys, tmp_path, files, flag):
    (tmp_path / ".git").mkdir()
    # Valid JSON, so the guard and not the schema check is what refuses it.
    (tmp_path / ".git" / "config").write_text('{"url": "https://token@example.com/r.git"}\n')
    link = tmp_path / "prompt-link.txt"
    link.symlink_to(tmp_path / ".git" / "config")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("rocket_review.cli.missing_binary", lambda name: None)
    args = _review_args(link, files[1]) if flag == "--instructions-file" else _review_args(
        files[0], link)
    code, out, err = _run(monkeypatch, capsys, ["--fingerprint", "--mode", "diff", *args])
    assert code == 1
    assert f"refusing {flag}" in err and ".git" in err


def test_the_schema_file_reaches_codex_with_its_line_endings(monkeypatch, capsys, tmp_path):
    crlf = CI_SCHEMA.replace("\n", "\r\n").encode()
    (tmp_path / "p").write_bytes(INSTRUCTIONS.replace("\n", "\r\n").encode())
    (tmp_path / "s").write_bytes(crlf)
    sent = {}

    def fake_run(cmd, *, stdin=None, timeout=900, env=None):
        sent["schema"] = Path(cmd[cmd.index("--output-schema") + 1]).read_bytes()
        prompt_file = cmd[-1].removeprefix("Read the file ").split(" for your full")[0]
        sent["prompt"] = Path(prompt_file).read_bytes()
        Path(cmd[cmd.index("-o") + 1]).write_text(ci_reply())
        return ""

    monkeypatch.setattr(base, "run_command", fake_run)
    monkeypatch.setattr("rocket_review.cli.missing_binary", lambda name: None)
    monkeypatch.setattr("rocket_review.cli.stdin_has_input", lambda: True)
    monkeypatch.setattr("sys.stdin", io.StringIO("diff --git a/x b/x\n"))
    code, _, err = _run(monkeypatch, capsys, [
        "--json", "--fail-on", "high", "--backend", "codex",
        "--instructions-file", str(tmp_path / "p"), "--schema-file", str(tmp_path / "s"),
    ])
    assert code == 0, err
    assert sent["schema"] == crlf
    assert b"review this pull request.\r\nAnswer" in sent["prompt"]


def test_a_special_file_is_refused_before_it_is_read(monkeypatch, capsys, tmp_path, files):
    fifo = tmp_path / "prompt.fifo"
    os.mkfifo(fifo)
    monkeypatch.setattr("rocket_review.cli.missing_binary", lambda name: None)

    def blocked(signum, frame):
        raise AssertionError("rr blocked on the FIFO")

    # A blocking open of a FIFO with no writer never returns, so the test bounds it.
    previous = signal.signal(signal.SIGALRM, blocked)
    signal.alarm(10)
    try:
        code, _, err = _run(monkeypatch, capsys, [
            "--fingerprint", "--mode", "diff", *_review_args(fifo, files[1]),
        ])
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
    assert code == 1
    assert "is not a regular file" in err


def test_a_file_swapped_after_the_guard_judged_it_is_refused(monkeypatch, capsys, tmp_path,
                                                            files):
    other = tmp_path / "other.md"
    other.write_text("not the file rr opened\n")
    monkeypatch.setattr("rocket_review.cli.missing_binary", lambda name: None)
    monkeypatch.setattr("rocket_review.cli.resolve_doc_path", lambda *a, **k: other)
    code, _, err = _run(monkeypatch, capsys, [
        "--fingerprint", "--mode", "diff", *_review_args(*files),
    ])
    assert code == 1
    assert "changed while rr read it" in err


def test_a_schema_that_defines_findings_by_reference_is_accepted(monkeypatch, capsys, tmp_path,
                                                                 files):
    schema = json.loads(CI_SCHEMA)
    schema["$defs"] = {"finding": schema["properties"]["findings"]["items"]}
    schema["properties"]["findings"]["items"] = {"$ref": "#/$defs/finding"}
    path = tmp_path / "ref.json"
    path.write_text(json.dumps(schema))
    monkeypatch.setattr("rocket_review.cli.missing_binary", lambda name: None)
    code, _, err = _run(monkeypatch, capsys, [
        "--fingerprint", "--mode", "diff", *_review_args(files[0], path),
    ])
    assert code == 0, err


def test_a_schema_nested_past_the_decoders_depth_is_refused(monkeypatch, capsys, tmp_path,
                                                            files):
    # The depth that raises RecursionError depends on the stack, so the decoder is made to
    # raise it rather than handed a depth that may decode on another machine.
    def too_deep(text):
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr("rocket_review.cli.loads_strict", too_deep)
    code, _, err = _run(monkeypatch, capsys, [
        "--fingerprint", "--mode", "diff", *_review_args(*files),
    ])
    assert code == 1
    assert "is not JSON" in err


def test_a_schema_whose_root_is_a_reference_is_accepted(monkeypatch, capsys, tmp_path, files):
    path = tmp_path / "root-ref.json"
    path.write_text(json.dumps({"$ref": "#/$defs/review",
                                "$defs": {"review": json.loads(CI_SCHEMA)}}))
    monkeypatch.setattr("rocket_review.cli.missing_binary", lambda name: None)
    code, _, err = _run(monkeypatch, capsys, [
        "--fingerprint", "--mode", "diff", *_review_args(files[0], path),
    ])
    assert code == 0, err


def test_a_schema_with_a_repeated_key_is_refused(monkeypatch, capsys, tmp_path, files):
    schema = tmp_path / "dup.json"
    schema.write_text('{"required": ["summary", "notes"], "required": ["summary"]}')
    code, _, err = _run(monkeypatch, capsys, [
        "--fingerprint", "--mode", "diff", *_review_args(files[0], schema),
    ])
    assert code == 1
    assert "is not JSON" in err


@pytest.mark.parametrize("backend", [codex, claude, opencode])
def test_trailing_whitespace_in_instructions_for_rrs_own_json_is_dropped(backend):
    assert (backend.prompt(job(instructions=INSTRUCTIONS.rstrip() + "  \n\n"))
            == backend.prompt(job(instructions=INSTRUCTIONS.rstrip())))


def test_instructions_in_rrs_own_json_gate_on_the_stated_verdict(monkeypatch, capsys, files):
    # No --schema-file: rr's own parser, so a blocker with no findings still fails the gate.
    _fake_backends(monkeypatch, json.dumps({"verdict": "blocker", "summary": "s",
                                            "findings": []}), [])
    monkeypatch.setattr("sys.stdin", io.StringIO("diff --git a/x b/x\n"))
    code, out, err = _run(monkeypatch, capsys, [
        "--json", "--fail-on", "high", "--backend", "codex,claude",
        "--instructions-file", str(files[0]),
    ])
    assert code == 2, err
    assert json.loads(out)["summary"]["verdicts"][0]["verdict"] == "blocker"


# --- fingerprint ------------------------------------------------------------------------

def _fingerprint(monkeypatch, capsys, instructions, schema=None, backend="codex,claude"):
    monkeypatch.setattr("rocket_review.cli.missing_binary", lambda name: None)
    monkeypatch.setattr("rocket_review.fingerprint.cli_version", lambda binary: f"{binary} 1")
    args = _review_args(instructions, schema or "unused")
    args[args.index("--backend") + 1] = backend
    if schema is None:
        i = args.index("--schema-file")
        del args[i:i + 2]
    code, out, err = _run(monkeypatch, capsys, [
        "--fingerprint", "--mode", "diff", "--effort", "high", *args,
    ])
    assert code == 0, err
    return json.loads(out)["fingerprint"]


@pytest.mark.parametrize("which", ["instructions", "schema"])
def test_one_changed_byte_in_either_file_moves_the_fingerprint(monkeypatch, capsys, files,
                                                                which):
    # codex alone: its prompt does not carry the schema, so only the hashed bytes can move it.
    before = _fingerprint(monkeypatch, capsys, *files, backend="codex")
    path = files[0] if which == "instructions" else files[1]
    text = path.read_text()
    # A whitespace byte in the schema reaches codex too: it gets the file's bytes.
    path.write_text(text.replace("review", "reviev") if which == "instructions"
                    else text.replace("  ", "   ", 1))
    assert _fingerprint(monkeypatch, capsys, *files, backend="codex") != before


def test_a_schema_file_that_holds_rrs_own_schema_still_moves_the_fingerprint(
        monkeypatch, capsys, tmp_path):
    # The file switches the verdict from stated to derived, so it is not the same review.
    # codex gets the same prompt in both runs, and the same schema, so only the marker for a
    # --schema-file can tell them apart.
    plain = tmp_path / "plain.txt"
    plain.write_text(INSTRUCTIONS)
    with_format = tmp_path / "with-format.txt"
    with_format.write_text(INSTRUCTIONS.strip() + "\n" + JSON_OUTPUT_ADDENDUM)
    schema = tmp_path / "rr-schema.json"
    schema.write_text(json.dumps(REVIEW_SCHEMA, sort_keys=True))
    assert codex.prompt(job(instructions=INSTRUCTIONS)) == codex.prompt(
        job(instructions=with_format.read_text(), output_schema=schema.read_text()))
    with_file = _fingerprint(monkeypatch, capsys, with_format, schema, backend="codex")
    assert _fingerprint(monkeypatch, capsys, plain, backend="codex") != with_file


@pytest.mark.parametrize("backend", ["claude", "codex", "api", "opencode"])
def test_incomplete_finding_cannot_approve(backend):
    answer = json.loads(ci_reply())
    answer["findings"] = [{"severity": "low", "title": "t"}]
    raw = json.dumps(answer)
    result = parse_backend_output(raw, backend, "m", derive_schema=DERIVE)
    assert result.parse_error and result.raw == raw


def test_caller_predicate_checks_schema_valid_answers():
    blank = '{"summary":"","notes":"","findings":[]}'
    assert not parse_backend_output(blank, "claude", "m", derive_schema=DERIVE).parse_error
    predicate = r'(.summary | test("\\S")) and (.notes | test("\\S"))'
    for raw, verdict in [(blank, None), (ci_reply(), "approve"), (ci_reply("high"), "needs_fixes")]:
        result = parse_backend_output(raw, "claude", "m", derive_schema=DERIVE,
                                      validate_jq=predicate)
        assert result.parse_error == (verdict is None)
        assert result.verdict == verdict


def test_validation_file_gates_each_backend_and_changes_fingerprint(monkeypatch, capsys, files):
    path = files[0].with_name("check.jq")
    args = [*_review_args(*files), "--validate-file", str(path)]
    _fake_backends(monkeypatch, ci_reply(), [])
    hashes = []
    for predicate in ["true", "false"]:
        path.write_text(predicate)
        code, out, err = _run(monkeypatch, capsys, ["--fingerprint", "--mode", "diff", *args])
        assert code == 0, err
        hashes.append(json.loads(out)["fingerprint"])
    assert hashes[0] != hashes[1]
    monkeypatch.setattr("sys.stdin", io.StringIO("diff --git a/x b/x\n"))
    code, out, err = _run(monkeypatch, capsys, args)
    assert code != 0, err
    assert [r["parse_error"] for r in json.loads(out)["results"]] == [True, True]


@pytest.mark.parametrize("complete", [None, False, "true", True])
def test_required_completion_precedes_severity(monkeypatch, capsys, files, complete):
    seen = []
    answer = {"summary": "Review result", "findings": [], "notes": "Review incomplete"}
    if complete is not None:
        answer["review_complete"] = complete
    if complete is True:
        answer["notes"] = "Verified the rules, full diff and required inputs."
    _fake_backends(monkeypatch, json.dumps(answer), seen)
    monkeypatch.setattr("sys.stdin", io.StringIO("diff --git a/x b/x\n+fixture\n"))
    code, out, err = _run(monkeypatch, capsys, [*_review_args(*files), "--require-complete"])
    assert seen, err
    for job in seen:
        assert "+fixture" in job.content
        assert "review_complete" in json.loads(job.output_schema)["required"]
    doc = json.loads(out)
    assert doc["summary"]["gate"]["tripped"] is (complete is not True)
    for result in doc["results"]:
        assert json.loads(result["raw"]) == answer
        if complete is True:
            assert code == 0 and result["verdict"] == "approve"
        else:
            assert code != 0 and result["verdict"] is None
            assert result["incomplete"] is True
            assert "incomplete" in result["error"]
