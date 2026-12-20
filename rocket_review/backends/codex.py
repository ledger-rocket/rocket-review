import json
import os
import shutil
import stat
import sys
import tempfile
from pathlib import Path

from rocket_review.backends import base
from rocket_review.backends.base import BackendError, ReviewJob
from rocket_review.models import REVIEW_SCHEMA
from rocket_review.prompts import build_agent_prompt

NAME = "codex"
BINARY = "codex"
INSTALL_HINT = "npm install -g @openai/codex (https://github.com/openai/codex)"
DEFAULT_MODEL = None  # honor the user's codex default (~/.codex/config.toml)

# What each `codex exec -s <mode>` policy means for the reviewer, stated in its prompt
# The keys cover config.CODEX_SANDBOX_MODES; a test pins that.
SANDBOX_ENVIRONMENTS = {
    "read-only": (
        "This review runs under Codex's read-only sandbox policy: the sandbox permits reading "
        "files only, and network access is restricted. A test, build or package manager that "
        "writes a cache or fetches a dependency fails here."
    ),
    "workspace-write": (
        "This review runs under Codex's workspace-write sandbox policy: the sandbox permits "
        "reading files, and editing files in the working directory and in the temporary "
        "directory that TMPDIR names; editing anywhere else "
        "needs approval, and network access is restricted. Do not modify the project's files."
    ),
    "danger-full-access": (
        "This review runs with no Codex sandbox (danger-full-access): there is no filesystem "
        "sandboxing and network access is enabled. Do not modify any files, and run only "
        "commands that inspect."
    ),
}


def _environment(job: ReviewJob) -> str:
    try:
        return SANDBOX_ENVIRONMENTS[job.codex_sandbox]
    except KeyError:
        raise BackendError(
            f"no sandbox description for codex sandbox {job.codex_sandbox!r}"
        ) from None


def prompt(job: ReviewJob) -> str:
    """The instructions this backend sends, and the text `rr --fingerprint` hashes."""
    if job.verbatim:
        if job.instructions is None:
            raise BackendError("a verbatim review has no instructions to send")
        if job.extra or job.docs_content:
            raise BackendError("a verbatim review sends the instructions alone, "
                               "with no extra instructions or standards docs")
        return job.instructions
    return build_agent_prompt(job, _environment(job), enforces_schema=True)


def _toml_string(value: str) -> str:
    # A TOML basic string. json.dumps writes the same escapes, except that it writes a
    # character outside the BMP as a surrogate pair, which TOML refuses, so it keeps
    # non-ASCII as it is, and DEL, which TOML refuses raw, is escaped. codex reads a -c
    # value that is not TOML as the raw text.
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def _owner_bits_at(name: str, dir_fd: int) -> None:
    try:
        os.chmod(name, stat.S_IRWXU, dir_fd=dir_fd, follow_symlinks=False)
    except NotImplementedError:
        # A no-follow chmod needs glibc 2.32 and /proc on Linux. Without it rr checks the
        # entry first; it can only change between the check and the chmod if a command
        # codex started is still running.
        try:
            if stat.S_ISDIR(os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode):
                os.chmod(name, stat.S_IRWXU, dir_fd=dir_fd)
        except OSError:
            pass
    except (OSError, ValueError):
        pass


def _remove_private_tmp(path: str, fd: int) -> None:
    # The commands codex runs can leave directories without write or search bits (Go's
    # module cache is 0555), and can swap a directory, the top one too, for a symlink to
    # one outside. rr restores the owner's bits only through the descriptor it opened when
    # it made the directory and names under it that it never follows, and removes the path
    # only if it is still a directory (rmtree does not follow a symlink).
    try:
        os.fchmod(fd, stat.S_IRWXU)
        for _, dirs, _, dir_fd in os.fwalk(".", dir_fd=fd):
            for name in dirs:
                _owner_bits_at(name, dir_fd)
    except OSError:
        pass
    try:
        shutil.rmtree(path, ignore_errors=True)
        # A removed directory has no links left; one codex moved away still has.
        left = os.fstat(fd).st_nlink > 0
    finally:
        os.close(fd)
    if left:
        print(f"rr: could not remove codex's temporary directory {path}", file=sys.stderr)


def review(job: ReviewJob) -> str:
    # A verbatim review reads the change from the checkout. prompt() takes these fields,
    # because the fingerprint fills them in, so the review refuses them.
    if job.verbatim and (job.content or job.commit or job.git_cmd or job.pr):
        raise BackendError("a verbatim review reads the change from the checkout; "
                           "it takes no content, commit, git command or pull request")
    text = prompt(job)
    # A verbatim prompt goes on stdin with no positional prompt, as CI's codex-action sends
    # it; any other goes through a file, because codex reads a positional prompt from argv.
    prompt_file = None if job.verbatim else base.write_prompt_file(text)
    with tempfile.NamedTemporaryFile(suffix=".md", delete=False) as f:
        outfile = Path(f.name)
    schema_file = None
    private_tmp = None
    private_fd = None
    env = None
    try:
        cmd = ["codex", "exec", "-s", job.codex_sandbox, "-o", str(outfile)]
        model = job.model or DEFAULT_MODEL
        if model:
            cmd += ["-m", model]
        if job.effort:
            cmd += ["-c", f"model_reasoning_effort={job.effort}"]
        if job.codex_sandbox == "workspace-write":
            # By default workspace-write lets codex write /tmp and $TMPDIR too, and a user's
            # config can add writable roots. On a developer's host /tmp and $TMPDIR hold the
            # scripts of the process that started rr, which run again after the review, so a
            # prompt could have codex rewrite them. The writable roots are pinned to the working
            # directory and a directory of codex's own: its TMPDIR, which the sandbox grants,
            # and, for the commands it runs, XDG_RUNTIME_DIR, where `just` writes its recipe
            # scripts. codex ignores a -c key it does not know, so these were checked against
            # codex-cli 0.173.0, where a command can write neither /tmp nor the caller's TMPDIR.
            private_tmp = tempfile.mkdtemp(prefix="rr-codex-tmp.")
            private_fd = os.open(private_tmp, os.O_RDONLY | os.O_DIRECTORY)
            cmd += [
                "-c", "sandbox_workspace_write.writable_roots=[]",
                "-c", "sandbox_workspace_write.exclude_slash_tmp=true",
                "-c", "sandbox_workspace_write.exclude_tmpdir_env_var=false",
                "-c", f"shell_environment_policy.set.TMPDIR={_toml_string(private_tmp)}",
                "-c", f"shell_environment_policy.set.XDG_RUNTIME_DIR={_toml_string(private_tmp)}",
            ]
            env = {**os.environ, "TMPDIR": private_tmp}
        if job.json_output:
            with tempfile.NamedTemporaryFile(
                mode="w", suffix=".json", delete=False, encoding="utf-8", newline="",
            ) as sf:
                # Recorded before the write, so a failed write still leaves nothing behind.
                schema_file = Path(sf.name)
                # A caller's --schema-file goes over as its bytes, the bytes the fingerprint
                # hashes.
                if job.output_schema:
                    sf.write(job.output_schema)
                else:
                    json.dump(REVIEW_SCHEMA, sf)
            cmd += ["--output-schema", str(schema_file)]
        if prompt_file is not None:
            cmd.append(f"Read the file {prompt_file} for your full instructions, then follow them.")
        timeout = base.TIMEOUT if job.timeout is None else job.timeout
        base.run_command(cmd, stdin=text if job.verbatim else None, timeout=timeout, env=env)
        output = outfile.read_text(encoding="utf-8", errors="replace").strip()
        if not output:
            raise BackendError("codex produced no output")
        return output
    finally:
        outfile.unlink(missing_ok=True)
        if private_tmp is not None:
            if private_fd is None:
                os.rmdir(private_tmp)
            else:
                _remove_private_tmp(private_tmp, private_fd)
        if prompt_file is not None:
            prompt_file.unlink(missing_ok=True)
        if schema_file:
            schema_file.unlink(missing_ok=True)
