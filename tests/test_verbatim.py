"""`--verbatim`: the --instructions-file text is the whole prompt, and rr adds nothing to it.

The caller is LedgerRocket's pre-push review, which must send codex the prompt CI's scripts
build, byte for byte, as CI's codex-action sends it: the prompt on stdin, the schema as
--output-schema, and no text of rr's own around it (PRO-20606).
"""

import json
import os
import stat
import sys
from pathlib import Path

import pytest

from rocket_review.backends import BACKENDS, base, codex
from rocket_review.backends.base import ReviewJob
from rocket_review.cli import main
from rocket_review.prompts import _REVIEW_EVIDENCE_RULE

# Trailing whitespace and a CR: rr sends the file's bytes, not a stripped copy.
INSTRUCTIONS = "CI-PROMPT-4f2a: review this pull request.\r\nAnswer with one JSON object.\n\n"

SCHEMA = json.dumps({
    "type": "object",
    "required": ["summary", "findings", "notes"],
    "properties": {
        "summary": {"type": "string"},
        "findings": {"type": "array", "items": {"type": "object", "properties": {
            "severity": {"type": "string"}, "title": {"type": "string"},
            "body": {"type": "string"},
        }}},
        "notes": {"type": "string"},
    },
}, indent=2) + "\n"

REPLY = json.dumps({"summary": "s", "findings": [], "notes": "n"})


def job(**kw):
    defaults = dict(mode="diff", content=None, docs_content=None, extra=None, commit=None,
                    pr=False, git_cmd=None, model="gpt-6-astra", json_output=True,
                    effort="medium", codex_sandbox="workspace-write",
                    instructions=INSTRUCTIONS, output_schema=SCHEMA, verbatim=True)
    defaults.update(kw)
    return ReviewJob(**defaults)


@pytest.fixture
def files(tmp_path):
    instructions = tmp_path / "prompt.txt"
    instructions.write_bytes(INSTRUCTIONS.encode())
    schema = tmp_path / "schema.json"
    schema.write_text(SCHEMA)
    return instructions, schema


def _run(monkeypatch, capsys, argv):
    monkeypatch.setattr("sys.argv", ["rr", *argv])
    code = 0
    try:
        main()
    except SystemExit as e:
        code = e.code if e.code is not None else 0
    return code, *capsys.readouterr()


def _args(files, *extra):
    instructions, schema = files
    return ["--verbatim", "--mode", "diff", "--json", "--no-docs", "--fail-on", "high",
            "--backend", "codex:gpt-6-astra", "--effort", "medium",
            "--codex-sandbox", "workspace-write",
            "--instructions-file", str(instructions), "--schema-file", str(schema), *extra]


# --- the codex backend ------------------------------------------------------------------

def test_the_prompt_is_the_file_bytes_and_nothing_else():
    assert codex.prompt(job()) == INSTRUCTIONS
    assert _REVIEW_EVIDENCE_RULE not in codex.prompt(job())


def test_codex_reads_the_prompt_on_stdin_with_no_positional_prompt(monkeypatch):
    captured = {}

    def fake_run(cmd, *, stdin=None, timeout=900, env=None):
        captured.update(cmd=cmd, stdin=stdin,
                        schema=Path(cmd[cmd.index("--output-schema") + 1]).read_text())
        Path(cmd[cmd.index("-o") + 1]).write_text(REPLY)
        return ""

    monkeypatch.setattr(base, "run_command", fake_run)
    assert codex.review(job()) == REPLY
    cmd = captured["cmd"]
    assert captured["stdin"] == INSTRUCTIONS
    assert captured["schema"] == SCHEMA
    # Every argument is a flag or a flag's value: no positional prompt follows them.
    config = [a for i, a in enumerate(cmd) if i > 0 and cmd[i - 1] == "-c"]
    assert cmd == ["codex", "exec", "-s", "workspace-write", "-o", cmd[5],
                   "-m", "gpt-6-astra",
                   *[x for c in config for x in ("-c", c)],
                   "--output-schema", cmd[-1]]
    private = json.loads(config[4].split("=", 1)[1])
    assert config == [
        "model_reasoning_effort=medium",
        "sandbox_workspace_write.writable_roots=[]",
        "sandbox_workspace_write.exclude_slash_tmp=true",
        "sandbox_workspace_write.exclude_tmpdir_env_var=false",
        f"shell_environment_policy.set.TMPDIR={json.dumps(private)}",
        f"shell_environment_policy.set.XDG_RUNTIME_DIR={json.dumps(private)}",
    ]


def test_a_verbatim_job_with_no_instructions_is_refused(monkeypatch):
    monkeypatch.setattr(base, "run_command", lambda *a, **k: pytest.fail("codex must not run"))
    with pytest.raises(base.BackendError, match="verbatim"):
        codex.review(job(instructions=None))


# --- the command line -------------------------------------------------------------------

FAKE_CODEX = """#!{python}
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
data = sys.stdin.buffer.read()
Path({record!r}).write_text(json.dumps({{"argv": args, "stdin": data.decode("utf-8"),
                                         "tmpdir": os.environ.get("TMPDIR")}}))
Path(args[args.index("-o") + 1]).write_text({reply!r})
"""


def test_a_review_sends_the_file_bytes_to_codex_on_stdin(monkeypatch, capsys, tmp_path, files):
    # A real subprocess, so the bytes are what crossed the pipe.
    bindir = tmp_path / "bin"
    bindir.mkdir()
    record = tmp_path / "record.json"
    fake = bindir / "codex"
    fake.write_text(FAKE_CODEX.format(python=sys.executable, record=str(record), reply=REPLY))
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    code, out, err = _run(monkeypatch, capsys, _args(files))
    assert code == 0, err
    assert json.loads(out)["summary"]["verdicts"][0]["verdict"] == "approve"
    seen = json.loads(record.read_text())
    assert seen["stdin"] == INSTRUCTIONS
    argv = seen["argv"]
    assert argv[:3] == ["exec", "-s", "workspace-write"]
    assert argv[argv.index("-m") + 1] == "gpt-6-astra"
    assert argv[argv.index("-c") + 1] == "model_reasoning_effort=medium"
    assert "--output-schema" in argv
    assert not any("Read the file" in a for a in argv)
    # workspace-write: the codex process runs with a temporary directory of rr's making.
    assert os.path.basename(seen["tmpdir"]).startswith("rr-codex-tmp.")


@pytest.mark.parametrize("change, message", [
    (lambda a: a + ["--prompt", "more"], "--verbatim sends the --instructions-file text alone"),
    (lambda a: a + ["--diff"], "--verbatim reads no review source"),
    (lambda a: a + ["--commit", "HEAD"], "--verbatim reads no review source"),
    (lambda a: a + ["x.py"], "--verbatim reads no review source"),
    (lambda a: a + ["--pr", "1"], "--verbatim reads no review source"),
    (lambda a: a + ["--staged"], "--verbatim reads no review source"),
    (lambda a: a[:a.index("--backend") + 1] + ["codex,claude"] + a[a.index("--backend") + 2:],
     "--verbatim runs only the codex backend; pass --backend codex."),
    # Before the effort check, which opencode, with no effort flag, would fail first.
    (lambda a: a[:a.index("--backend") + 1] + ["opencode"] + a[a.index("--backend") + 2:],
     "--verbatim runs only the codex backend; pass --backend codex."),
    (lambda a: [x for x in a if x != "--no-docs"] + ["--docs", "STANDARDS.md"],
     "--verbatim sends no standards docs"),
    (lambda a: [x for x in a if x != "--no-docs"] + ["--llms", "STANDARDS.md"],
     "--verbatim sends no standards docs"),
    (lambda a: a[:a.index("--backend")] + a[a.index("--backend") + 2:] + ["--api"],
     "--verbatim runs only the codex backend"),
    (lambda a: [x for i, x in enumerate(a) if x != "--mode" and a[i - 1] != "--mode"],
     "--verbatim needs --mode"),
])
def test_what_would_add_to_the_prompt_is_refused(monkeypatch, capsys, files, change, message):
    Path("STANDARDS.md").write_text("standards\n")
    Path("x.py").write_text("x = 1\n")
    monkeypatch.setattr("rocket_review.cli.missing_binary", lambda name: None)
    monkeypatch.setattr(codex, "review", lambda j: pytest.fail("codex must not run"))
    for fingerprint in ([], ["--fingerprint"]):
        code, _, err = _run(monkeypatch, capsys, change(_args(files)) + fingerprint)
        assert code == 1, err
        assert message in err


def _user_config(text):
    path = Path(os.environ["XDG_CONFIG_HOME"]) / "rocket-review" / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def test_docs_from_a_config_file_are_refused_and_no_docs_clears_them(monkeypatch, capsys, files):
    Path("STANDARDS.md").write_text("standards\n")
    config = _user_config(f'docs = ["{Path("STANDARDS.md").resolve()}"]\n')
    monkeypatch.setattr("rocket_review.cli.missing_binary", lambda name: None)
    monkeypatch.setattr(codex, "review", lambda j: pytest.fail("codex must not run"))
    args = [x for x in _args(files) if x != "--no-docs"]
    for fingerprint in ([], ["--fingerprint"]):
        code, _, err = _run(monkeypatch, capsys, args + fingerprint)
        assert code == 1, err
        assert "--verbatim sends no standards docs" in err
        assert str(config) in err
    code, out, err = _run(monkeypatch, capsys, _args(files, "--fingerprint"))
    assert code == 0, err
    assert json.loads(out)["verbatim"] is True


def _without_backend(files):
    args = _args(files)
    i = args.index("--backend")
    del args[i:i + 2]
    return args


@pytest.mark.parametrize("installed", [set(), {"codex"}, {"codex", "claude", "opencode"}])
def test_a_backend_from_a_config_file_other_than_codex_is_refused(monkeypatch, capsys, files,
                                                                   installed):
    config = _user_config('[backends]\ndiff = "claude"\n')
    monkeypatch.setattr("rocket_review.cli.missing_binary",
                        lambda name: None if name in installed else "not installed")
    monkeypatch.setattr("rocket_review.cli.available", lambda name: name in installed)
    for fingerprint in ([], ["--fingerprint"]):
        code, _, err = _run(monkeypatch, capsys, _without_backend(files) + fingerprint)
        assert code == 1, err
        # Before the binary check, and with no stand-in, so the user is not sent to install a
        # backend --verbatim refuses, and what runs does not depend on what is installed.
        assert "--verbatim runs only the codex backend" in err
        assert "not installed" not in err
        assert str(config) in err


@pytest.mark.parametrize("installed", [set(), {"codex"}, {"codex", "claude"}])
def test_the_default_backend_is_refused_unless_it_is_codex(monkeypatch, capsys, files, installed):
    monkeypatch.setattr("rocket_review.cli.missing_binary",
                        lambda name: None if name in installed else "not installed")
    monkeypatch.setattr("rocket_review.cli.available", lambda name: name in installed)
    code, _, err = _run(monkeypatch, capsys, _without_backend(files) + ["--fingerprint"])
    assert code == 1, err
    assert "--verbatim runs only the codex backend" in err


def test_a_configured_codex_that_is_missing_is_named(monkeypatch, capsys, files):
    _user_config('[backends]\ndiff = "codex"\n')
    monkeypatch.setattr("rocket_review.cli.missing_binary",
                        lambda name: None if name == "claude" else "not installed")
    monkeypatch.setattr("rocket_review.cli.available", lambda name: name == "claude")
    code, _, err = _run(monkeypatch, capsys, _without_backend(files) + ["--fingerprint"])
    assert code == 1, err
    assert "backend 'codex' unavailable" in err


@pytest.mark.parametrize("backend", sorted(set(BACKENDS) - {"codex"}))
def test_a_backend_that_wraps_the_instructions_refuses_a_verbatim_job(backend):
    module = BACKENDS[backend]
    with pytest.raises(base.BackendError, match="--verbatim runs only the codex backend"):
        module.prompt(job())
    assert module.prompt(job(verbatim=False))


@pytest.mark.parametrize("drop", ["--instructions-file", "--schema-file"])
def test_verbatim_needs_both_files(monkeypatch, capsys, files, drop):
    args = _args(files)
    i = args.index(drop)
    del args[i:i + 2]
    monkeypatch.setattr("rocket_review.cli.missing_binary", lambda name: None)
    code, _, err = _run(monkeypatch, capsys, args)
    assert code == 1
    assert "--verbatim needs --instructions-file and --schema-file" in err


def test_a_piped_stdin_is_refused(monkeypatch, capsys, files):
    monkeypatch.setattr("rocket_review.cli.missing_binary", lambda name: None)
    monkeypatch.setattr("rocket_review.cli.stdin_has_input", lambda: True)
    monkeypatch.setattr(codex, "review", lambda j: pytest.fail("codex must not run"))
    code, _, err = _run(monkeypatch, capsys, _args(files))
    assert code == 1
    assert "--verbatim reads no review source" in err


# --- fingerprint ------------------------------------------------------------------------

def _fingerprint(monkeypatch, capsys, argv):
    monkeypatch.setattr("rocket_review.cli.missing_binary", lambda name: None)
    monkeypatch.setattr("rocket_review.fingerprint.cli_version", lambda binary: f"{binary} 1")
    code, out, err = _run(monkeypatch, capsys, ["--fingerprint", *argv])
    assert code == 0, err
    return json.loads(out)


def test_the_fingerprint_records_verbatim_and_moves_with_it(monkeypatch, capsys, files):
    verbatim = _fingerprint(monkeypatch, capsys, _args(files))
    assert verbatim["verbatim"] is True
    assert verbatim["pinned"] is True
    wrapped = _fingerprint(monkeypatch, capsys, [a for a in _args(files) if a != "--verbatim"])
    assert wrapped["verbatim"] is False
    assert wrapped["prompt_sha256"] != verbatim["prompt_sha256"]
    assert wrapped["fingerprint"] != verbatim["fingerprint"]


def test_the_fingerprint_moves_with_one_byte_of_the_file(monkeypatch, capsys, files):
    before = _fingerprint(monkeypatch, capsys, _args(files))["fingerprint"]
    files[0].write_bytes(INSTRUCTIONS.replace("review", "reviev").encode())
    assert _fingerprint(monkeypatch, capsys, _args(files))["fingerprint"] != before


@pytest.mark.parametrize("field", ["extra", "docs_content"])
def test_codex_refuses_a_verbatim_job_that_carries_more_than_the_instructions(field):
    with pytest.raises(base.BackendError, match="sends the instructions alone"):
        codex.prompt(job(**{field: "more text"}))


def test_the_plan_default_backend_runs_codex(monkeypatch, capsys, files):
    monkeypatch.setattr("rocket_review.cli.missing_binary", lambda name: None)
    monkeypatch.setattr("rocket_review.cli.available", lambda name: True)
    args = _without_backend(files)
    args[args.index("--mode") + 1] = "plan"
    code, out, err = _run(monkeypatch, capsys, args + ["--fingerprint"])
    assert code == 0, err
    assert json.loads(out)["backends"][0]["name"] == "codex"


@pytest.mark.parametrize("field,value", [("content", "diff --git a b"), ("commit", "HEAD"),
                                         ("git_cmd", "git diff"), ("pr", True)])
def test_codex_refuses_a_verbatim_review_of_a_change_it_was_handed(monkeypatch, field, value):
    monkeypatch.setattr(base, "run_command", lambda *a, **k: pytest.fail("codex must not run"))
    with pytest.raises(base.BackendError, match="reads the change from the checkout"):
        codex.review(job(**{field: value}))
