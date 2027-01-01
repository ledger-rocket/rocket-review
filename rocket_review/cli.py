import argparse
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import threading
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, replace
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from urllib.parse import unquote, urldefrag

from rocket_review import config
from rocket_review.backends import BACKENDS, available, base, missing_binary
from rocket_review.backends.base import BackendError, ReviewJob
from rocket_review.models import (
    BackendResult,
    loads_strict,
    parse_backend_output,
    should_fail,
    to_envelope,
)
from rocket_review.repo import (
    SUBPROCESS_TIMEOUT,
    case_folds as case_folds,
    resolve_doc_path,
    resolve_doc_paths,
    run_capture,
    tracked_files as tracked_files,
)

RAW_TRUNCATE_LIMIT = 4000

# What an agentic backend is told to run for --diff and --staged. Named once, because
# `rr --fingerprint` assembles the prompt for both and must probe the text a review sends.
DIFF_GIT_CMD = "git diff HEAD"
STAGED_GIT_CMD = "git diff --staged"

# Stand-ins when a mode's default is not available, closest substitute first: the other
# agentic CLI reviews the same way, opencode is agentic but provider-dependent, and api
# cannot navigate the project at all (and needs a key).
FALLBACK_ORDER = ["codex", "claude", "opencode", "api"]


def rr_version() -> str:
    """The installed distribution's version, or a marker when running from a checkout."""
    try:
        return version("rocket-review")
    except PackageNotFoundError:
        return "unknown (source checkout)"


def truncate_raw(results: list[BackendResult]) -> None:
    """Truncate oversized raw output inline; never spill it to disk.

    A truncated review can quote proprietary code or secrets, so it must not be written
    to a world-readable temp file that nothing ever cleans up. The envelope stays bounded
    by dropping the tail; the truncation marker names the full length and points at
    --full, which inlines the complete text on demand.
    """
    for r in results:
        if len(r.raw) <= RAW_TRUNCATE_LIMIT:
            continue
        total = len(r.raw)
        r.raw = (
            r.raw[:RAW_TRUNCATE_LIMIT]
            + f"\n(truncated, {total} chars total; use --full to inline)"
        )
        r.raw_file = None


def read_files(paths: list[str]) -> str:
    parts = []
    for p in paths:
        path = Path(p)
        if not path.is_file():
            print(f"Error: not a file: {p}", file=sys.stderr)
            sys.exit(1)
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as e:
            print(f"Error: could not read {p}: {e}", file=sys.stderr)
            sys.exit(1)
        parts.append(f"=== {path} ===\n{text}")
    return "\n\n".join(parts)


def read_instructions(path: str | None) -> str | None:
    """`--instructions-file`: the text that replaces the built-in rubric. Exits 1 when unusable."""
    if path is None:
        return None
    text = _read_named("--instructions-file", path)
    if not text.strip():
        print(f"Error: --instructions-file {path} is empty.", file=sys.stderr)
        sys.exit(1)
    return text


def read_schema(path: str | None) -> str | None:
    """`--schema-file`: the bytes of a JSON object, kept as read. Exits 1 when unusable."""
    if path is None:
        return None
    text = _read_named("--schema-file", path)
    try:
        # Strict: a repeated `required` would reach the prompt-only backends twice and rr's
        # parser once, and NaN or Infinity is refused by codex's reader.
        schema = loads_strict(text)
    except (ValueError, RecursionError) as e:
        print(f"Error: --schema-file {path} is not JSON: {e}", file=sys.stderr)
        sys.exit(1)
    if not isinstance(schema, dict):
        print(f"Error: --schema-file {path} is not a JSON object.", file=sys.stderr)
        sys.exit(1)
    # rr checks an answer for these keys, so a malformed list fails here, before any backend
    # is paid for, rather than in the parse after every one has run.
    required = schema.get("required", [])
    if not isinstance(required, list) or not all(isinstance(k, str) for k in required):
        print(f"Error: --schema-file {path}: `required` is not a list of key names.",
              file=sys.stderr)
        sys.exit(1)
    def local(node: object) -> object:
        # A `#/...` reference within the file, as a generated schema writes `$defs`.
        seen = 0
        while isinstance(node, dict) and isinstance(node.get("$ref"), str) and seen < 32:
            ref, node, seen = node["$ref"], schema, seen + 1
            if not ref.startswith("#/"):
                return None
            for key in ref[2:].split("/"):
                key = key.replace("~1", "/").replace("~0", "~")
                node = node.get(key) if isinstance(node, dict) else None
        return node

    root = local(schema)
    props = local(root.get("properties")) if isinstance(root, dict) else None
    findings = local(props.get("findings")) if isinstance(props, dict) else None
    items = local(findings.get("items")) if isinstance(findings, dict) else None
    item_props = local(items.get("properties")) if isinstance(items, dict) else None
    if not isinstance(item_props, dict) or not {"severity", "title"} <= item_props.keys():
        print(f"Error: --schema-file {path}: rr reads `findings[].severity` and "
              "`findings[].title`, and the schema must define them.", file=sys.stderr)
        sys.exit(1)
    return text


def _read_named(flag: str, path: str) -> str:
    """The file's text with its line endings as written, so what rr sends and hashes is its bytes.

    The same .git guard as a --docs path the user names: a symlink into repository metadata
    would put a credentialed remote URL into the prompt. The guard judges a path and the read
    is of a descriptor, so the two are one file only when their identities match; a checkout
    that swaps a symlink in between breaks that.
    """
    try:
        # Non-blocking, and checked on the open descriptor: a FIFO or a device would
        # otherwise block before any backend timeout starts.
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        with open(fd, encoding="utf-8", newline="") as f:
            resolved = resolve_doc_path(Path(path), user_named=True, base=Path.cwd())
            if resolved is None:
                print(f"Error: refusing {flag} {path!r} — {NAMED_DOC_RULE}.", file=sys.stderr)
                sys.exit(1)
            opened = os.fstat(fd)
            if not stat.S_ISREG(opened.st_mode):
                print(f"Error: {flag} {path} is not a regular file.", file=sys.stderr)
                sys.exit(1)
            judged = resolved.stat()
            if (opened.st_dev, opened.st_ino) != (judged.st_dev, judged.st_ino):
                print(f"Error: {flag} {path} changed while rr read it.", file=sys.stderr)
                sys.exit(1)
            return f.read()
    except (OSError, UnicodeDecodeError) as e:
        print(f"Error: could not read {flag} {path}: {e}", file=sys.stderr)
        sys.exit(1)


@dataclass(frozen=True)
class DocsSource:
    """A config file's `docs` value: where discovery looks, and whose word its paths are."""

    #: The config file itself, so a refusal can name what asked for the path.
    config_file: Path
    #: The project the file speaks for: the directory holding a project config, or the
    #: checkout a user config is being used in — never ~/.config, which is no project.
    discovery_root: Path
    #: Whether this file is repository content rather than the user's own.
    repo_supplied: bool


def docs_source(settings: config.Settings, layers: list[config.Layer]) -> DocsSource | None:
    """The config file that supplied `docs`, or None when the flag did — or nothing did."""
    origin = settings.from_file("docs")
    if origin is None:
        return None
    layer = next(item for item in layers if str(item.path) == origin)
    if layer.repo_supplied:
        return DocsSource(layer.path, layer.path.parent, repo_supplied=True)
    # A user config speaks for whatever project it is used in, so discovery follows the
    # checkout rather than ~/.config, where no project's standards live.
    cwd = Path.cwd()
    return DocsSource(layer.path, config.find_git_root(cwd) or cwd, repo_supplied=False)


# What a refused doc path is told, and what the README states: one rule, one wording.
DOC_RULE = (
    "rr reads a doc the repository chose only when the repository tracks it, it resolves "
    "inside the directory it came from, and it is not repository metadata (.git). Name a "
    "path yourself with --docs/--llms to read anything else"
)

#: Why a path the *user* named was refused. Neither the tracked rule nor the confinement
#: applies to their own word, so the only ways left to fail are the .git footgun check and
#: a path that will not resolve at all — and a message reciting the rest would misdirect.
NAMED_DOC_RULE = (
    "rr never reads repository metadata (.git) into a review, and a path it cannot resolve "
    "it cannot read"
)

#: `--llms` with no path. A distinct object, not the string "llms.txt", so the bare flag
#: (the repository's llms.txt if it has one) stays distinguishable from `--llms llms.txt`
#: (the user naming a file) — argparse cannot tell a const from a value otherwise, and the
#: two sit on opposite sides of the trust boundary.
LLMS_DISCOVER = object()


def read_doc_with_links(
    doc_path: Path, *, bodies: dict[Path, tuple[int, str]] | None = None,
) -> str:
    """Read a doc and follow its relative markdown links to build full project context.

    A link is written by whoever wrote the doc, so every one of them goes through
    resolve_doc_path as repository-chosen — including out of a doc the user named, since
    what a doc points at is not what the user vouched for.
    """
    if bodies is None:
        bodies = {}

    def section(path: Path, label: str) -> str:
        # Both named paths and links have passed the path gate. Keep the original
        # label, but number bodies so even equal basenames have distinct targets.
        header = f"--- {label} ---"
        if path in bodies:
            number, _ = bodies[path]
            return f"{header}\nSee document {number} above."
        text = path.read_text(encoding="utf-8")
        number = len(bodies) + 1
        bodies[path] = number, text
        return f"Document {number} {header}\n{text}"

    doc_path = doc_path.resolve()
    if not doc_path.is_file():
        print(f"Error: {doc_path} not found.", file=sys.stderr)
        sys.exit(1)

    base_dir = doc_path.parent.resolve()
    try:
        parts = [section(doc_path, doc_path.name)]
    except (OSError, UnicodeDecodeError) as e:
        print(f"Error: could not read {doc_path}: {e}", file=sys.stderr)
        sys.exit(1)
    _, doc_text = bodies[doc_path]

    links = []
    for raw_link in re.findall(r"\[[^\]]*\]\(([^)]+)\)", doc_text):
        if raw_link.startswith(("http://", "https://", "#")):
            continue
        link, _ = urldefrag(unquote(raw_link))
        if link:
            links.append(link)

    # Every link judged in one pass, so an index with hundreds of them asks git once.
    allowed = resolve_doc_paths(
        (base_dir / link for link in links), user_named=False, base=base_dir,
    )
    for link, linked_path in zip(links, allowed, strict=True):
        if linked_path is None:
            print(f"Warning: skipping link {link}: {DOC_RULE}.", file=sys.stderr)
            continue
        if not linked_path.is_file():
            continue
        try:
            parts.append(section(linked_path, link))
        except (OSError, UnicodeDecodeError) as e:
            print(f"Warning: could not read {link}: {e}", file=sys.stderr)

    return "\n\n".join(parts)


DISCOVERY_CANDIDATES = ["llms.txt", "AGENTS.md", "CLAUDE.md"]


def collect_docs(
    docs_args: list[str] | None,
    llms_arg: str | object | None,
    *,
    source: DocsSource | None = None,
) -> str | None:
    """Assemble standards context from --docs (explicit or auto-discovered) and --llms.

    `source` is set when a config file supplied `docs` rather than the flag. Being a standing
    preference rather than this run's instruction changes two things: discovery looks at the
    project the file speaks for instead of wherever the user is standing, and a project with
    no standards doc is simply a project without one, where the typed flag asked for
    something specific and errors.

    `--llms` is the compatibility alias for `--docs` and sits on the same boundary: a bare
    flag is the repository's llms.txt if it carries one, a path is the user naming a file.

    Which paths are the user's own word and which the repository chose is decided here and
    settled by resolve_doc_path; nothing downstream re-decides it.
    """
    cwd = Path.cwd()

    def require(path: Path, *, user_named: bool, base: Path, named_by: Path | None) -> Path:
        """A path someone named outright: refusing it stops the run.

        named_by is the config file that named this path, or None when the command line
        did. Carried explicitly rather than inferred: a config may be supplying `docs`
        while the refused path came from a flag, and blaming the file for it would send
        the user to edit something they did not write.
        """
        allowed = resolve_doc_path(path, user_named=user_named, base=base)
        if allowed is None:
            origin = f"{named_by}: " if named_by else ""
            rule = NAMED_DOC_RULE if user_named else DOC_RULE
            print(f"Error: {origin}refusing docs path {str(path)!r} — {rule}.",
                  file=sys.stderr)
            sys.exit(1)
        return allowed

    def offer(path: Path, *, base: Path) -> Path | None:
        """A path discovery turned up: refusing it skips it, since discovery meant "if any".

        Never the user's own word — whoever asked for the pattern, the repository decides
        which file answers it.
        """
        allowed = resolve_doc_path(path, user_named=False, base=base)
        if allowed is None:
            print(f"Warning: skipping {path.name}: {DOC_RULE}.", file=sys.stderr)
        return allowed

    paths: list[Path] = []
    if llms_arg is LLMS_DISCOVER:
        # Bare --llms is bare --docs narrowed to llms.txt: the repository decides whether it
        # has one, so the file it offers is not the user's own word.
        candidate = cwd / "llms.txt"
        kept = offer(candidate, base=cwd) if candidate.is_file() else None
        if kept is None:
            print("Error: --llms given without a path and llms.txt cannot be read here.",
                  file=sys.stderr)
            sys.exit(1)
        paths.append(kept)
    elif isinstance(llms_arg, str) and llms_arg:
        paths.append(require(Path(llms_arg), user_named=True, base=cwd, named_by=None))

    if docs_args is not None and len(docs_args) == 0:
        search_root = source.discovery_root if source else cwd
        found = [search_root / c for c in DISCOVERY_CANDIDATES if (search_root / c).is_file()]
        kept_docs = [
            allowed for allowed in (offer(p, base=search_root) for p in found)
            if allowed is not None
        ]
        if not kept_docs and source is None:
            refused = " (" + ", ".join(c.name for c in found) + " refused)" if found else ""
            print(
                "Error: --docs given without paths and none of "
                f"{', '.join(DISCOVERY_CANDIDATES)} can be read here{refused}.",
                file=sys.stderr,
            )
            sys.exit(1)
        paths.extend(kept_docs)
    elif docs_args:
        # A project config is repository content; the user's own config is not.
        user_named = source is None or not source.repo_supplied
        base = source.config_file.parent if source else cwd
        named_by = source.config_file if source else None
        paths.extend(
            require(Path(raw), user_named=user_named, base=base, named_by=named_by)
            for raw in docs_args
        )

    # A root already included as a link still needs its own direct links expanded.
    bodies: dict[Path, tuple[int, str]] = {}
    seen: set[Path] = set()
    parts: list[str] = []
    for path in paths:
        resolved = path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        parts.append(read_doc_with_links(resolved, bodies=bodies))
    return "\n\n".join(parts) if parts else None


def get_diff(staged: bool) -> str:
    cmd = ["git", "diff"]
    if staged:
        cmd.append("--staged")
    else:
        cmd.append("HEAD")
    result = run_capture(cmd)
    if result.returncode != 0:
        print(f"Error: {' '.join(cmd)} failed: {result.stderr.strip()}", file=sys.stderr)
        sys.exit(1)
    # Return the diff verbatim (strip only decides emptiness): trailing whitespace on the
    # last changed line is part of the patch, and this snapshot must be byte-identical to
    # what every backend reviews.
    if not result.stdout.strip():
        _exit_no_changes(staged)
    return result.stdout


def _exit_no_changes(staged: bool) -> None:
    """An empty diff usually means the work moved somewhere `rr` was not asked
    to look — most often committed, frequently in the same compound command
    that called `rr`. Naming where to look next saves the round trip of
    finding the flag in `--help`. The two paths need different advice: an
    empty `--staged` can mean unstaged *or* committed, while an empty `--diff`
    rules out the working tree already."""
    if staged:
        hint = (
            "Stage them with `git add`, review the working tree with "
            "`rr --diff`, or if the work is already committed, "
            "`rr --commit HEAD`."
        )
    else:
        hint = "If the work is already committed, review it with `rr --commit HEAD`."
    label = "staged changes" if staged else "uncommitted changes"
    print(f"Error: no {label} found. {hint}", file=sys.stderr)
    sys.exit(1)


def ensure_diff_exists(staged: bool) -> None:
    """Preflight for agentic backends: fail fast on an empty diff instead of
    launching a multi-minute backend run that reviews nothing."""
    cmd = ["git", "diff", "--quiet"]
    cmd.append("--staged" if staged else "HEAD")
    result = run_capture(cmd)
    if result.returncode == 0:
        _exit_no_changes(staged)
    if result.returncode != 1:
        print(f"Error: {' '.join(cmd)} failed: {result.stderr.strip()}", file=sys.stderr)
        sys.exit(1)


def _discover(cmd: list[str], input_text: str | None = None) -> subprocess.CompletedProcess | None:
    """Run one path-discovery call so it can never end a review.

    run_capture exits on a machine that cannot answer — a missing binary, a timeout, an
    OSError. Discovery is decoration on a review that is otherwise fine, so it returns what
    run_capture must not: None on any of those, with one note on stderr. A command that ran
    and failed (non-zero, i.e. text that is not a patch) is not a broken machine; it comes
    back whole and the caller turns it into a silent empty list.
    """
    try:
        return subprocess.run(
            cmd, input=input_text, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=SUBPROCESS_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"Note: could not determine changed paths ({type(exc).__name__}).",
              file=sys.stderr)
        return None


def git_diff_changed_paths(staged: bool) -> list[str]:
    """The paths `git diff` (with this source's own ref) touches, or [] when it cannot say.

    `--name-only -z` is NUL-separated and never C-quotes, so a path carrying a space, a
    quote or a control character arrives whole rather than as git's rendering of it. A name
    that is not valid UTF-8 is still lossy: the decoder replaces what it cannot read, here
    as everywhere else rr reads a subprocess. A non-zero exit — no repository, no HEAD —
    yields no paths and no error; the review's own git calls are the ones that must fail
    loudly.
    """
    # Two diff settings silently change what this call reports, so both are pinned here and
    # discovery answers the same way in every checkout: diff.relative would root the paths
    # at wherever the user stands and drop everything outside it, and diff.renames decides
    # whether a rename is one path or two. diff-tree ignores both, so only this call pins.
    cmd = ["git", "-c", "diff.relative=false", "-c", "diff.renames=false",
           "diff", "--name-only", "-z"]
    cmd.append("--staged" if staged else "HEAD")
    result = _discover(cmd)
    if result is None or result.returncode != 0:
        return []
    return [p for p in result.stdout.split("\0") if p]


def commit_changed_paths(oid: str) -> list[str]:
    """The paths a commit touches, or [] on failure.

    `--root` is what makes a root commit yield its files instead of nothing; `--cc` names
    the same combined diff `git show` puts in front of the review. `-z` keeps the names
    unquoted, exactly as with git_diff_changed_paths.
    """
    result = _discover(
        ["git", "diff-tree", "--no-commit-id", "--name-only", "-r", "--root", "--cc", "-z", oid]
    )
    if result is None or result.returncode != 0:
        return []
    return [p for p in result.stdout.split("\0") if p]


def patch_prefix(patch: str) -> int:
    """How many leading components `git apply --numstat` must strip: -p1 for a patch that
    carries the standard `a/`/`b/` prefixes, -p0 for one written with --no-prefix.

    Which form a patch uses is decided from a header that carries a real name — never
    /dev/null, which names no file and cannot say. Prefer a `diff --git ` line; fall back to
    the first `--- ` line that is not /dev/null (`a/` means -p1), then the first `+++ ` line
    that is not /dev/null (`b/` means -p1). On the diff --git line, `a/` at the front is only
    a prefix when `b/` answers it on the other side of the same line — a project with a
    top-level `a/` directory writes the same first component under --no-prefix. Getting this
    wrong renames a file to the one a directory up, silently.
    """
    for line in patch.splitlines():
        if line.startswith("diff --git "):
            rest = line[len("diff --git "):]
            first = rest.split(" ", 1)[0]
            if (first.startswith("a/") or first.startswith('"a/')) and (
                " b/" in rest or ' "b/' in rest
            ):
                return 1
            return 0
    for line in patch.splitlines():
        if line.startswith("--- ") and not line.startswith("--- /dev/null"):
            return 1 if line[len("--- "):].startswith("a/") else 0
    for line in patch.splitlines():
        if line.startswith("+++ ") and not line.startswith("+++ /dev/null"):
            return 1 if line[len("+++ "):].startswith("b/") else 0
    return 1


def changed_paths_from_combined(patch: str) -> list[str]:
    """The files a combined diff (a merge's) lists, or [] when it carries none.

    A combined diff is not a patch anything can apply, so numstat refuses it and falls back
    here. Only a `diff --cc `/`diff --combined ` line at column 0 names a file, because every
    line of a combined diff's body carries one prefix column per parent — a header spelling
    can never reach column 0 from inside a hunk. A name git C-quoted in that header (the
    value opens with `\"`) is skipped: decoding it means re-implementing git's quoting, and
    a missing path is better than an invented one.
    """
    paths: list[str] = []
    seen: set[str] = set()
    for line in patch.splitlines():
        if line.startswith("diff --cc "):
            name = line[len("diff --cc "):].strip()
        elif line.startswith("diff --combined "):
            name = line[len("diff --combined "):].strip()
        else:
            continue
        if not name or name.startswith('"'):
            continue
        if name not in seen:
            seen.add(name)
            paths.append(name)
    return paths


def changed_paths_from_patch(patch: str) -> list[str]:
    """The paths a patch text touches, deduplicated, in the order it reports them.

    The patch is parsed by git itself: `git apply --numstat` understands every header a
    patch can carry — binary changes (counts `-`/`-`), renames (reported as their
    destination, once), quoted paths, header-shaped lines inside a hunk. The `-z` output is
    one NUL-terminated record per file, `added\\tdeleted\\tpath`, the path verbatim and never
    quoted — which is why it is split on two tabs and not on every one: the path may carry
    tabs of its own.

    The parse is all or nothing, because git's is: anything it refuses — text that is no
    patch at all, or one header it cannot read inside an otherwise good patch — costs every
    path in that text, not only the entry that failed. A combined diff is the one refusal
    with a second chance, below.

    `--numstat` only parses. The patch is untrusted text — a fork's pull request, a pipe
    from anywhere — so nothing here may reach a form of `git apply` that writes.
    """
    # git refuses a patch that does not end in a newline ("corrupt patch"); the two sources
    # strip trailing whitespace when they read, so restore the terminator before parsing.
    if not patch.endswith("\n"):
        patch += "\n"
    # --whitespace=nowarn is pinned here: a user's apply.whitespace=error would make git
    # report the records and *then* exit non-zero, so a patch that adds trailing whitespace
    # would silently name nothing. Reading a patch is not the place to hold an opinion about
    # its hygiene.
    result = _discover(
        ["git", "apply", "--numstat", "-z", "--whitespace=nowarn",
         f"-p{patch_prefix(patch)}", "-"],
        input_text=patch,
    )
    if result is None or result.returncode != 0:
        # numstat is the parser for every ordinary patch; only when it refuses does the
        # patch get a second chance from its own combined headers. A combined diff cannot be
        # applied, so this is the one input numstat cannot represent.
        return changed_paths_from_combined(patch)
    paths: list[str] = []
    seen: set[str] = set()
    for record in result.stdout.split("\0"):
        if not record:
            continue
        fields = record.split("\t", 2)
        if len(fields) < 3:
            continue
        path = fields[2]
        if path and path not in seen:
            seen.add(path)
            paths.append(path)
    return paths


def resolve_commit(rev: str) -> str:
    """Resolve a commit revision to its full object ID, failing closed on unknown input.

    Rejecting a leading dash and pinning with --end-of-options stops a value like
    --no-patch from being read as a git option. The canonical OID — not the raw
    argument — is what flows into `git show` and the agent's `git show <oid>`
    instruction, so a crafted --commit can neither inject options nor a shell command.
    """
    if rev.startswith("-"):
        print(f"Error: invalid commit revision {rev!r}.", file=sys.stderr)
        sys.exit(1)
    result = run_capture(
        ["git", "rev-parse", "--verify", "--quiet", "--end-of-options", f"{rev}^{{commit}}"]
    )
    oid = result.stdout.strip()
    if result.returncode != 0 or not oid:
        print(f"Error: unknown commit {rev}.", file=sys.stderr)
        sys.exit(1)
    return oid


def get_commit_diff(oid: str) -> str:
    result = run_capture(["git", "show", oid])
    if result.returncode != 0:
        print(f"Error: git show {oid} failed: {result.stderr.strip()}", file=sys.stderr)
        sys.exit(1)
    # Verbatim (strip only decides emptiness); see get_diff — the snapshot must be
    # byte-identical to what every backend reviews.
    if not result.stdout.strip():
        print(f"Error: no output for commit {oid}.", file=sys.stderr)
        sys.exit(1)
    return result.stdout


def get_pr_content(pr_ref: str, repo: str | None = None) -> tuple[str, str]:
    """Fetch PR metadata and diff using gh CLI. Returns (description, diff)."""
    if pr_ref.startswith("-"):
        print(f"Error: invalid PR reference {pr_ref!r}.", file=sys.stderr)
        sys.exit(1)
    if not shutil.which("gh"):
        print("Error: gh CLI not found. Install it from https://cli.github.com", file=sys.stderr)
        sys.exit(1)

    repo_args = ["--repo", repo] if repo else []

    view_result = run_capture(
        ["gh", "pr", "view", pr_ref, "--json", "title,body,number,url"] + repo_args,
    )
    if view_result.returncode != 0:
        print(f"Error: gh pr view failed: {view_result.stderr.strip()}", file=sys.stderr)
        sys.exit(1)

    try:
        pr_info = json.loads(view_result.stdout)
    except json.JSONDecodeError:
        print("Error: could not parse gh pr view output as JSON.", file=sys.stderr)
        sys.exit(1)
    description = f"PR #{pr_info['number']}: {pr_info['title']}\n{pr_info.get('url', '')}"
    if pr_info.get("body"):
        description += f"\n\n{pr_info['body']}"

    diff_result = run_capture(["gh", "pr", "diff", pr_ref] + repo_args)
    if diff_result.returncode != 0:
        print(f"Error: gh pr diff failed: {diff_result.stderr.strip()}", file=sys.stderr)
        sys.exit(1)

    diff = diff_result.stdout.strip()
    if not diff:
        print("Error: PR has no diff (empty changes).", file=sys.stderr)
        sys.exit(1)

    return description, diff


def detect_mode(paths: list[str]) -> str:
    plan_indicators = {".md", ".txt", ".plan"}
    exts = {Path(p).suffix.lower() for p in paths}
    if exts <= plan_indicators:
        return "plan"
    return "code"


def resolve_default_backend(
    default: str, mode: str, model: str | None, effort: str | None, *, origin: str = "",
) -> str:
    """The mode's default backend, or an available stand-in — announced, never silent.

    Returns the unavailable default when nothing else is available either, so the caller's
    missing-backend error names the backend the mode actually asked for.

    A --model rides along to whichever backend is substituted, where a model name from the
    absent vendor fails at the backend, so the notice names it as part of what will run.
    """
    if available(default):
        return default
    for candidate in FALLBACK_ORDER:
        if candidate == default or not available(candidate):
            continue
        if effort and candidate == "opencode":
            # opencode has no reasoning-effort flag, so substituting it here would
            # manufacture a usage error out of a request the user made of another backend.
            continue
        with_model = f" with --model {model}" if model else ""
        print(
            f"Note: default backend '{default}' for {mode} review is unavailable; "
            f"using '{candidate}'{with_model}. "
            f"Pass --backend to choose explicitly and silence this.{origin}",
            file=sys.stderr,
        )
        return candidate
    return default


def where_set(settings: config.Settings, key: str, label: str | None = None) -> str:
    """Name the config file a value came from, for a message the user typed no flag for.

    A label carries keys whose spelling in the file may differ from the setting they
    settled — `backends.default` names a mode's backend just as `backends.diff` does.
    """
    origin = settings.from_file(key)
    return f" ({label or key} is set in {origin})" if origin else ""


def stdin_has_input() -> bool:
    """True only for a real pipe or redirected file, not just any non-tty fd.

    A bare non-interactive fd (e.g. stdin redirected from /dev/null, common under
    CI/test harnesses) is non-tty too but carries no content, so it must not count
    as a review source or it collides with an explicit --diff/--pr/etc.
    """
    if sys.stdin.isatty():
        return False
    try:
        mode = os.fstat(sys.stdin.fileno()).st_mode
    except (OSError, ValueError):
        return False
    return stat.S_ISFIFO(mode) or stat.S_ISREG(mode)


def refuse_verbatim_docs(verbatim: bool, docs: str | None, settings: config.Settings) -> None:
    """Exit 1 when a --verbatim run would carry standards docs, which no prompt of it holds."""
    if verbatim and docs:
        print("Error: --verbatim sends no standards docs; pass --no-docs, or leave out --docs "
              "and --llms." + where_set(settings, "docs"), file=sys.stderr)
        sys.exit(1)


def positive_int(value: str) -> int:
    parsed = int(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError(f"must be a positive integer, got {value!r}")
    return parsed


def refuse_empty_model(model: str) -> None:
    # An empty model is refused, not read as "no model": [models] would fill it in, and a
    # caller that built `--model "$M"` from an unset variable would get a review from a
    # model it never named, with no message.
    if not model.strip():
        print("Error: --model is empty; name a model, or leave out --model to use the "
              "default.", file=sys.stderr)
        sys.exit(1)


def parse_backend_arg(value: str, single_model: str | None) -> list[tuple[str, str | None]]:
    if single_model is not None:
        refuse_empty_model(single_model)
    specs: list[tuple[str, str | None]] = []
    for item in value.split(","):
        name, colon, model = item.strip().partition(":")
        if name not in BACKENDS:
            print(f"Error: unknown backend '{name}'. Available: {', '.join(BACKENDS)}.",
                  file=sys.stderr)
            sys.exit(1)
        if any(existing == name for existing, _ in specs):
            print(f"Error: backend '{name}' listed twice.", file=sys.stderr)
            sys.exit(1)
        if colon and not model.strip():
            print(f"Error: backend '{name}' has ':' but no model after it; name a model, or "
                  "drop the ':' to use the default.", file=sys.stderr)
            sys.exit(1)
        specs.append((name, model or None))
    if single_model:
        if len(specs) > 1 or specs[0][1]:
            print("Error: with multiple backends use --backend name:model instead of --model.",
                  file=sys.stderr)
            sys.exit(1)
        specs[0] = (specs[0][0], single_model)
    return specs


def run_one(
    name: str, model: str | None, job_template: ReviewJob, commit_content: str | None
) -> tuple[str, str | None, str | None, str | None]:
    job = replace(job_template, model=model)
    # A commit OID is immutable, so codex/claude keep it and `git show` the exact commit
    # (no snapshot-drift risk, and they don't front-load a large diff into the prompt).
    # api/opencode can't run git, so they get the commit materialized instead. A mutable
    # working-tree diff is already captured once into job.content and shared by everyone.
    if commit_content is not None and name in {"api", "opencode"}:
        job = replace(job, content=commit_content, commit=None)
    try:
        raw = BACKENDS[name].review(job)
        # Central fail-closed check, defence in depth: all four shipped backends already
        # reject blank output before returning, so this only catches a future or
        # misbehaving one. Blank raw would read as success under the downstream truthiness
        # checks, so it must never get past here.
        if not isinstance(raw, str) or not raw.strip():
            raise BackendError(f"{name} produced no review output")
        return name, model, raw, None
    except BackendError as e:
        return name, model, None, str(e) or f"{name} backend failed"
    except Exception as e:
        return name, model, None, f"{type(e).__name__}: {e}"


#: Subcommands, dispatched on argv[0] before the review parser ever sees the arguments.
SUBCOMMANDS = ("doctor", "init")

#: Every stop signal (SIGINT or SIGTERM) the current main() call has received, in order.
#: The first one raises KeyboardInterrupt and decides how rr ends. A later one is only
#: recorded: raising again would abort the teardown during the backends' SIGTERM grace,
#: before the SIGKILL that stops a backend which traps SIGTERM. The teardown polls the
#: record instead. SIGKILL stays the hard stop.
_stop_signals: list[int] = []


def _stop_now() -> bool:
    """Whether the stop signals so far ask rr to end without waiting on its workers.

    SIGTERM asks a process to end now, and a second signal repeats a request to stop;
    neither waits on a worker the teardown cannot stop (an in-flight `api` request, or a
    backend descendant that left its process group). A lone Ctrl-C keeps waiting on the
    workers, so a run that can still finish cleanly does.
    """
    return _stop_signals[:1] == [signal.SIGTERM] or len(_stop_signals) > 1


def _wait_for_workers(futures: list[Future]) -> None:
    """Wait for the fan-out's workers after its teardown, or end rr if a signal asks to.

    A further signal only lands in _stop_signals, so this polls it while the workers
    finish: the executor's join would wait on a stuck one unchecked.
    """
    # shutdown(cancel_futures=True) cancelled the work items no thread had picked up, and
    # wait() never counts such a future as done: only a worker's dequeue notifies it.
    running = [f for f in futures if not f.cancelled()]
    while not _stop_now() and wait(running, timeout=0.1).not_done:
        pass
    if _stop_now():
        # The workers whose backends were killed get the grace to reap them and clean up;
        # a worker that is still blocked after it is abandoned.
        wait(running, timeout=base._TERM_GRACE_SECONDS)
        _end_by_signal(_stop_signals[0])


def _end_by_signal(signum: int) -> None:
    """End the process by `signum` itself, the way Python ends on an unhandled Ctrl-C.

    Dying by the signal, not exit(128 + n), lets a parent's wait() see which signal stopped
    rr; a shell reports it as 128 + n all the same. Buffered output is dropped, as a default
    SIGTERM drops it: a flush could block on a stalled reader, and from here on the handler
    only records further signals.
    """
    signal.signal(signum, signal.SIG_DFL)
    os.kill(os.getpid(), signum)
    # Reached only if the kill did not end the process: rr as a PID namespace's init, where
    # the kernel drops a default-disposition signal sent from inside. SystemExit would join
    # the workers this abandons.
    os._exit(128 + signum)


def main():
    # Backends run in sessions of their own, so a signal sent to rr's process group never
    # reaches them: only rr's own teardown, on KeyboardInterrupt, stops them. SIGTERM, what
    # `kill` and process supervisors send, raises KeyboardInterrupt too, so it starts the
    # same teardown as Ctrl-C.
    restoring = False

    def on_stop_signal(signum: int, frame: object) -> None:
        # Handlers nest, so this takes no lock and reads the record before it writes it.
        first = not _stop_signals
        _stop_signals.append(signum)
        if first and not restoring:
            raise KeyboardInterrupt

    # Only a default disposition is replaced. An inherited ignore is kept, as Python keeps
    # it for SIGINT: a non-interactive shell starts a background job with SIGINT ignored,
    # and nohup-style callers rely on an ignored signal staying ignored. Handlers can only
    # be set from the main thread.
    on_main_thread = threading.current_thread() is threading.main_thread()
    previous = {
        signum: signal.getsignal(signum)
        for signum, default in (
            (signal.SIGINT, signal.default_int_handler),
            (signal.SIGTERM, signal.SIG_DFL),
        )
        if on_main_thread and signal.getsignal(signum) == default
    }
    _stop_signals.clear()
    try:
        for signum in previous:
            signal.signal(signum, on_stop_signal)
        # Dispatched by hand rather than through argparse subparsers, because the review
        # parser's positional is greedy (`files`, nargs="*"): adding subparsers would change
        # how `rr plan.md` and every other existing invocation parses. Everything that is not
        # one of these two words reaches the parser exactly as before. The cost is that a file
        # literally named `doctor` or `init` has to be spelled `./doctor` to be reviewed.
        argv = sys.argv[1:]
        if argv and argv[0] in SUBCOMMANDS:
            # Imported here, not at module scope: doctor imports this module for the version
            # string, and a review run should not pay for a diagnostic it never uses.
            from rocket_review import doctor

            runner = doctor.run_doctor if argv[0] == "doctor" else doctor.run_init
            sys.exit(runner(argv[1:]))
        _run()
    except BrokenPipeError:
        # A downstream reader (e.g. `rr ... | head`) closed the pipe. Redirect stdout
        # to devnull so the interpreter's final flush can't raise a second BrokenPipeError,
        # and exit quietly instead of dumping a traceback into a normal Unix pipeline.
        try:
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.stdout.fileno())
        except OSError:
            pass
        sys.exit(0)
    except KeyboardInterrupt:
        # The fan-out has torn down its backends already. A further signal that arrived since
        # was only recorded, so it is acted on here.
        if _stop_now():
            _end_by_signal(_stop_signals[0])
        raise  # Python reports a Ctrl-C and ends by SIGINT, as it always has
    finally:
        # main() also runs in-process under the test suite; leave its handlers as they were.
        # A signal that lands mid-restore is only recorded, so it cannot abort the restore.
        restoring = True
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def _run():
    parser = argparse.ArgumentParser(
        prog="rr",
        description="rocket-review: get GPT review of plans, code, or diffs",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "examples:\n"
            "  rr plan.md                             # review a plan or design doc\n"
            "  rr --diff                              # review uncommitted changes (git diff HEAD)\n"
            "  rr --staged --json --fail-on high      # gate a commit on high+ findings (exit 2)\n"
            "  rr --diff --backend codex,claude       # cross-model review, one pass per backend\n"
            "  rr src/auth.py --docs                  # review a file against project standards\n"
            "  git diff | rr                          # review a diff piped on stdin\n"
            "  rr init                                # write the default user config\n"
            "  rr doctor                              # check this host's setup, exit 1 on a gap\n"
            "  rr --fingerprint --mode diff --json    # hash the reviewer config, review nothing\n"
            "  rr --version                           # print the installed version\n"
        ),
    )
    parser.add_argument("files", nargs="*", help="Files to review")
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {rr_version()}",
        help="Show the installed rocket-review version and exit",
    )
    parser.add_argument("--diff", action="store_true", help="Review git diff (HEAD)")
    parser.add_argument("--staged", action="store_true", help="Review staged changes only")
    parser.add_argument("--commit", metavar="SHA", help="Review a specific commit")
    parser.add_argument(
        "--pr", metavar="REF", help="Review a GitHub PR (number, URL, or branch)"
    )
    parser.add_argument(
        "--repo", metavar="OWNER/REPO",
        help="GitHub repo for --pr when not in the repo's checkout (e.g. acme/api-server)",
    )
    parser.add_argument(
        "--backend", default=None,
        help="Comma-separated backends: codex, claude, opencode, api. "
             "Per-backend model via name:model (e.g. codex:gpt-5.6-sol,claude). "
             "Defaults per mode: plan -> codex, code -> claude, diff -> claude.",
    )
    parser.add_argument(
        "--model", action="append", default=None,
        help="Model for the single selected backend (codex uses your codex default "
             "from ~/.codex/config.toml, e.g. gpt-5.6-sol on ChatGPT plans; api defaults "
             "to gpt-5.6-terra; claude/opencode use the tool's own default). "
             "With multiple backends use --backend name:model instead.",
    )
    parser.add_argument(
        "--mode",
        # The same set the per-mode default backend table is keyed by; a mode outside it
        # would have no default to resolve.
        choices=list(config.MODES),
        help="Review mode (auto-detected if omitted)",
    )
    parser.add_argument("--prompt", help="Additional review instructions")
    parser.add_argument(
        "--instructions-file", metavar="PATH",
        help="Review instructions that replace rr's built-in rubric for every backend. "
             "--prompt still appends after them.",
    )
    parser.add_argument(
        "--schema-file", metavar="PATH",
        help="A JSON output schema that replaces rr's own in --json mode. The answer then "
             "states no verdict: rr derives it, needs_fixes for any critical, high or "
             "unknown-rank finding, else approve. Needs --json and --instructions-file.",
    )
    parser.add_argument(
        "--validate-file", metavar="PATH",
        help="With --schema-file, require this trusted jq predicate to return true for "
             "each answer before deriving its verdict.",
    )
    parser.add_argument(
        "--require-complete", action="store_true",
        help="Require explicit completion before deriving a verdict from --schema-file.",
    )
    parser.add_argument(
        "--verbatim", action="store_true",
        help="Send the --instructions-file text as the whole prompt, on codex's stdin, with "
             "nothing of rr's around it: no rubric, no --prompt, no sandbox statement, no "
             "docs and no content to review. Codex only. Needs --instructions-file, "
             "--schema-file and --mode, and reads no review source.",
    )
    parser.add_argument(
        "--effort", action="append", default=None, metavar="LEVEL",
        help="Reasoning effort, passed through to the backend (values differ per backend: "
             "codex/api e.g. minimal|low|medium|high; claude low|medium|high|xhigh|max). "
             "Not supported by opencode; invalid values fail loudly downstream.",
    )
    parser.add_argument(
        "--codex-sandbox", default=None, choices=config.CODEX_SANDBOX_MODES, metavar="MODE",
        help="Sandbox codex runs the review in: read-only (default), workspace-write, or "
             "danger-full-access for a host where codex's own sandbox cannot start and the "
             "surrounding environment is the boundary. Config key: codex_sandbox (user "
             "file only).",
    )
    parser.add_argument(
        "--allow-exec", action=argparse.BooleanOptionalAction, default=None,
        help="Let the claude backend run the project's test commands to confirm a suspected "
             f"defect (by default: {', '.join(config.DEFAULT_EXEC_COMMANDS)}). For reviews of "
             "your own code; refused with --pr. --no-allow-exec turns a configured "
             "allow_exec off for one run. Config keys: allow_exec, exec_commands, "
             "exec_commands_extra (user file only).",
    )
    parser.add_argument(
        "--exec-command", action="append", default=None, metavar="PATTERN",
        help="A command pattern --allow-exec allows, e.g. 'make test' or 'bash tests/*.sh'. "
             "Repeat for more. Replaces the configured list for this run.",
    )
    parser.add_argument(
        "--claude-setting-sources", default=None, choices=config.CLAUDE_SETTING_SOURCES,
        help="Claude Code settings the claude backend gets. auth (default): only the user "
             "settings that decide how Claude Code reaches a model and which model. user: "
             "the user's settings file whole, with its permissions, hooks and plugins. "
             "none: no settings file. The checkout's own settings never load. Config key: "
             "claude_setting_sources (user file only).",
    )
    parser.add_argument(
        "--timeout", type=positive_int, default=None, metavar="SECONDS",
        help="Per-backend subprocess timeout in seconds (default: 900 = 15 min). "
             "Raise for slow high-effort reviews, e.g. --timeout 1800.",
    )
    parser.add_argument(
        "--docs", nargs="*", metavar="PATH",
        help="Project standards docs to review against; relative markdown links inside them are "
             "followed one level. With no PATH, auto-discovers llms.txt / AGENTS.md / CLAUDE.md.",
    )
    parser.add_argument(
        "--llms", nargs="?", const=LLMS_DISCOVER, metavar="PATH",
        help="Alias for --docs llms.txt (kept for compatibility). Bare, it takes the "
             "project's llms.txt if the repository carries one; with a PATH it reads what "
             "you name, exactly as --docs does.",
    )
    parser.add_argument(
        "--no-docs", action="store_true",
        help="Use no docs from a config file's docs key for this run; every other config "
             "setting still applies, and so do --docs and --llms.",
    )
    parser.add_argument(
        "--api",
        action="store_true",
        help="Alias for --backend api: OpenAI API directly, no project navigation "
             "(auto-extracts referenced files)",
    )
    # store_true with default=None so an absent flag is distinguishable from an explicit
    # false, which is what lets a config file supply the value without overriding the flag.
    parser.add_argument(
        "--json", action="store_true", default=None,
        help="Emit findings as a JSON envelope instead of prose",
    )
    parser.add_argument(
        "--fail-on", choices=["critical", "high", "medium", "low"],
        help="Exit 2 if any finding is at or above this severity (requires --json)",
    )
    parser.add_argument(
        "--full", action="store_true", default=None,
        help="Inline full backend output in the --json envelope (skip truncation)",
    )
    parser.add_argument(
        "--no-config", action="store_true",
        help="Ignore .rocket-review.toml and ~/.config/rocket-review/config.toml",
    )
    parser.add_argument(
        "--fingerprint", action="store_true",
        help="Print a JSON document hashing everything besides the content that decides this "
             "review's verdict, then exit without reviewing. Takes the review's own flags; "
             "needs --mode when no source flag names one.",
    )

    args = parser.parse_args()

    # Every --model is kept and checked, so a later one cannot hide an empty one; the check
    # runs after parsing, so --help and --version still answer.
    if args.model is not None:
        for model in args.model:
            refuse_empty_model(model)
        args.model = args.model[-1]

    # An empty effort is refused, not read as "no effort": it outranks a configured effort
    # and every backend then drops it, so a caller that built `--effort "$E"` from an unset
    # variable would get a review at a level it never named, with no message. Every
    # --effort is kept and checked, so a later one cannot hide an empty one; the check runs
    # after parsing, so --help and --version still answer.
    if args.effort is not None:
        if any(not effort.strip() for effort in args.effort):
            print("Error: --effort is empty; name a level, or leave out --effort to use the "
                  "default.", file=sys.stderr)
            sys.exit(1)
        args.effort = args.effort[-1]

    # Settled before anything else runs: a bad config must fail before any git, gh, or
    # backend work, and every check below judges the effective value, not just the flag.
    try:
        layers = config.load(no_config=args.no_config, cwd=Path.cwd())
        cli_values = {key: getattr(args, key) for key in config.FLAG_KEYS}
        if args.no_docs and args.docs is None:
            # The flag form of `docs = false`, so it outranks every file. --docs is this
            # run's own list and outranks the files already; --llms is not a config key.
            cli_values["docs"] = False
        if args.exec_command is not None:
            cli_values["exec_commands"] = config.exec_patterns("--exec-command", args.exec_command)
        settings = config.resolve(cli_values, layers)
    except config.ConfigError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    if settings.fail_on and not settings.json:
        print(
            "Error: --fail-on requires --json (findings must be parsed to be gated)."
            + where_set(settings, "fail_on") + where_set(settings, "json"),
            file=sys.stderr,
        )
        sys.exit(1)

    if settings.full and not settings.json:
        print(
            "Error: --full requires --json (text mode never truncates)."
            + where_set(settings, "full") + where_set(settings, "json"),
            file=sys.stderr,
        )
        sys.exit(1)

    if args.verbatim and not (args.instructions_file and args.schema_file):
        print("Error: --verbatim needs --instructions-file and --schema-file: the file is the "
              "whole prompt, and the schema is the answer's shape it asks for.",
              file=sys.stderr)
        sys.exit(1)
    if args.schema_file and not settings.json:
        print("Error: --schema-file requires --json (the answer must be parsed to derive its "
              "verdict)." + where_set(settings, "json"), file=sys.stderr)
        sys.exit(1)
    if args.schema_file and not args.instructions_file:
        print("Error: --schema-file requires --instructions-file: rr's own rubric asks for "
              "rr's own schema.", file=sys.stderr)
        sys.exit(1)
    if args.verbatim and args.prompt is not None:
        print("Error: --verbatim sends the --instructions-file text alone; --prompt would add "
              "to it.", file=sys.stderr)
        sys.exit(1)
    instructions = read_instructions(args.instructions_file)
    if args.validate_file is not None and not args.schema_file:
        parser.error("--validate-file requires --schema-file")
    output_schema = read_schema(args.schema_file)
    if args.require_complete:
        schema = json.loads(output_schema) if output_schema else {}
        if not isinstance(schema.get("properties"), dict) or "review_complete" in schema["properties"]:
            sys.exit("Error: --require-complete needs a --schema-file with top-level properties "
                     "and reserves review_complete")
        # Extend before fingerprinting so receipts for a findings-only review cannot match.
        schema["properties"]["review_complete"] = {
            "type": "boolean",
            "description": "True only after verifying all required inputs and reviewing the "
                           "entire assigned change. If blocked, return false and explain why.",
        }
        schema.setdefault("required", []).append("review_complete")
        output_schema = json.dumps(schema)
    validate_jq = (_read_named("--validate-file", args.validate_file)
                   if args.validate_file is not None else None)

    if args.repo and not args.pr:
        print("Error: --repo only applies with --pr.", file=sys.stderr)
        sys.exit(1)

    # A pull request's diff comes from GitHub, and the working directory the commands would
    # run in is whatever this checkout holds: often not that branch, and often someone else's
    # code. The flag typed with --pr is a mistake worth stopping on; the config key is a
    # standing default for the user's own reviews, so --pr runs read-only and says so.
    if args.exec_command and args.pr:
        print("Error: --exec-command does not apply to --pr reviews; the commands would run "
              "in this checkout, not in the pull request.", file=sys.stderr)
        sys.exit(1)
    if args.exec_command and not settings.allow_exec:
        print("Error: --exec-command needs --allow-exec."
              + where_set(settings, "allow_exec"), file=sys.stderr)
        sys.exit(1)
    allow_exec = settings.allow_exec
    if allow_exec and args.pr:
        if settings.from_file("allow_exec") is None:
            print("Error: --allow-exec does not apply to --pr reviews; the commands would run "
                  "in this checkout, not in the pull request.", file=sys.stderr)
            sys.exit(1)
        print("Note: --pr reviews run read-only; ignoring allow_exec"
              + where_set(settings, "allow_exec") + ".", file=sys.stderr)
        allow_exec = False
    exec_commands = settings.exec_commands if allow_exec else ()

    if args.diff and args.staged:
        # Not silently staged-only: the user likely expects both sets reviewed.
        print("Error: specify only one of --diff or --staged.", file=sys.stderr)
        sys.exit(1)

    if args.api:
        if args.backend is not None:
            print(
                "Error: --api conflicts with --backend; --api is shorthand for --backend api.",
                file=sys.stderr,
            )
            sys.exit(1)
        args.backend = "api"

    # An explicit --backend is parsed here so a typo or a duplicate fails before any git/gh
    # work; the per-mode default can only be resolved once the mode is known, below.
    specs = parse_backend_arg(args.backend, args.model) if args.backend is not None else None

    # Validate mutually exclusive sources
    explicit_sources = sum([
        bool(args.pr),
        bool(args.commit),
        args.diff or args.staged,
        bool(args.files),
    ])
    # --fingerprint reads no content, so a pipe on stdin is not a source it could collide
    # with: a hook runs it with the push's ref lines, or a diff, already waiting there.
    sources = explicit_sources + (0 if args.fingerprint else int(stdin_has_input()))
    if args.verbatim and sources:
        # The model reads the change itself, from the checkout the instructions describe.
        print("Error: --verbatim reads no review source (files, --diff, --staged, --commit, "
              "--pr or stdin): the instructions file is the whole prompt.", file=sys.stderr)
        sys.exit(1)
    if sources > 1:
        print("Error: specify only one review source (files, --diff, --staged, --commit, --pr, or stdin).", file=sys.stderr)
        sys.exit(1)

    # The mode is settled before the backend: the default backend follows the mode, and the
    # chosen backends in turn decide whether the review content has to be materialized.
    # Pure flag inspection — no git, gh, or stdin read happens here.
    if args.pr or args.commit or args.diff or args.staged:
        mode = "diff"
    elif args.files:
        mode = detect_mode(args.files)
    elif args.verbatim:
        if not args.mode:
            print("Error: --verbatim needs --mode (plan, code or diff): it reads no review "
                  "source that would name one.", file=sys.stderr)
            sys.exit(1)
        mode = args.mode
    elif args.fingerprint:
        # Guessing "diff" from a non-tty stdin, as a review does, would make the answer
        # depend on how the caller wired its streams rather than on what it asked for.
        if not args.mode:
            print("Error: --fingerprint needs --mode (plan, code or diff) when no review "
                  "source names one.", file=sys.stderr)
            sys.exit(1)
        mode = args.mode
    elif not sys.stdin.isatty():
        mode = "diff"
    else:
        parser.print_help()
        sys.exit(1)
    if args.mode:
        mode = args.mode

    # Empty when --backend was passed: the config's table did not decide this run's backend,
    # so naming the file that holds it would misdirect.
    backend_origin = ""
    if specs is None:
        backend_origin = where_set(settings, f"backends.{mode}", f"the {mode} backend")
        if args.verbatim:
            # No stand-in: --verbatim runs codex or nothing, so the configured backend stands,
            # and a missing codex is named with its install hint rather than swapped out.
            specs = parse_backend_arg(settings.backends[mode], args.model)
        else:
            default_backend = resolve_default_backend(
                settings.backends[mode], mode, args.model, settings.effort, origin=backend_origin,
            )
            specs = parse_backend_arg(default_backend, args.model)

    # A model pinned on the command line (--backend name:model, or --model) stays as pinned;
    # [models] fills in the rest, exactly as writing the suffix out would have.
    specs = [(name, model or settings.models.get(name)) for name, model in specs]

    if args.verbatim and any(name != "codex" for name, _ in specs):
        # codex alone takes the schema as a constraint and the prompt on stdin; every other
        # backend needs text of rr's around the instructions.
        print("Error: --verbatim runs only the codex backend; pass --backend codex." + backend_origin,
              file=sys.stderr)
        sys.exit(1)

    if settings.effort and any(name == "opencode" for name, _ in specs):
        # opencode has no reasoning-effort flag; drop nothing silently.
        print(
            "Error: --effort is not supported by the opencode backend."
            + where_set(settings, "effort"),
            file=sys.stderr,
        )
        sys.exit(1)
    for name, _ in specs:
        hint = missing_binary(name)
        if hint:
            print(f"Error: backend '{name}' unavailable — {hint}{backend_origin}",
                  file=sys.stderr)
            sys.exit(1)
    if args.fingerprint:
        # Here and no earlier: every check a review makes before it touches content has run,
        # so a review that could not start has no fingerprint either. Imported here for the
        # reason doctor is — a review should not pay for what it never uses.
        from rocket_review import fingerprint

        docs = collect_docs(settings.docs, args.llms, source=docs_source(settings, layers))
        refuse_verbatim_docs(args.verbatim, docs, settings)
        # Which source flag was given, never what it holds: stdin is not read here, so a
        # review fed on stdin is fingerprinted as "unspecified" every time.
        source = next(
            (name for name, given in (("pr", args.pr), ("commit", args.commit),
                                      ("staged", args.staged), ("diff", args.diff),
                                      ("files", args.files)) if given),
            "unspecified",
        )
        doc = fingerprint.describe(
            mode=mode, source=source, specs=specs, settings=settings, docs_content=docs,
            extra=args.prompt, foreign_repo=bool(args.repo), exec_commands=exec_commands,
            instructions=instructions, output_schema=output_schema, verbatim=args.verbatim,
            validate_jq=validate_jq,
        )
        print(json.dumps(doc, indent=2))
        sys.exit(0)

    # api has no repo to navigate, and opencode's read-only `plan` agent may be denied the
    # tools it would need to run git itself in non-interactive mode — so if either is
    # selected we materialize content for them. A mutable working-tree diff is captured
    # ONCE and shared by every backend (so a cross-model fan-out judges identical bytes,
    # not each re-running git at a slightly different instant). A commit is immutable, so
    # only api/opencode get it materialized (run_one) while codex/claude git-show the OID.
    needs_content = any(name in {"api", "opencode"} for name, _ in specs)

    # Gather content to review. For a mutable working-tree diff, needs_content captures one
    # `content` shared by every backend; otherwise it stays None and codex/claude run git.
    # For a commit, codex/claude always git-show the OID (commit_oid) and api/opencode get
    # the diff via commit_content (run_one). Files, stdin, and PR sources are materialized.
    # The branch conditions mirror the mode block above, which has already exited when none
    # of them holds.
    content: str | None = None
    commit_content: str | None = None
    git_cmd: str | None = None
    commit_oid: str | None = None
    changed_paths: list[str] = []
    if args.verbatim:
        pass  # the model reads the change from the checkout, as the instructions tell it
    elif args.pr:
        pr_description, diff = get_pr_content(args.pr, repo=args.repo)
        content = f"=== PULL REQUEST ===\n{pr_description}\n=== END PULL REQUEST ===\n\n{diff}"
        # The patch is what is under review; a PR body quoting a patch is prose, not it.
        changed_paths = changed_paths_from_patch(diff)
    elif args.commit:
        commit_oid = resolve_commit(args.commit)
        changed_paths = commit_changed_paths(commit_oid)
        if needs_content:
            commit_content = get_commit_diff(commit_oid)  # for api/opencode
    elif args.diff or args.staged:
        # One call on the same ref the review itself uses, shared by both branches, so the
        # agentic (preflight-only) and materialized (api/opencode) sources agree. The paths
        # are read after the diff they describe: a working tree moves under a review that is
        # only ever a snapshot of it, and adjacency is the whole of the fix.
        if needs_content:
            content = get_diff(args.staged)  # one snapshot for every backend
        else:
            ensure_diff_exists(args.staged)
            git_cmd = STAGED_GIT_CMD if args.staged else DIFF_GIT_CMD
        changed_paths = git_diff_changed_paths(args.staged)
    elif args.files:
        content = read_files(args.files)
        changed_paths = list(dict.fromkeys(args.files))
    else:
        # Piped diffs can carry non-UTF8 bytes (files in other encodings); decode
        # with replacement instead of crashing mid-pipe.
        try:
            sys.stdin.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass  # non-reconfigurable stdin (e.g. a test harness shim)
        content = sys.stdin.read().strip()
        if not content:
            print("Error: empty input from stdin.", file=sys.stderr)
            sys.exit(1)
        changed_paths = changed_paths_from_patch(content)

    # Read project standards docs
    docs_content = collect_docs(settings.docs, args.llms, source=docs_source(settings, layers))
    refuse_verbatim_docs(args.verbatim, docs_content, settings)

    # Per-backend model is injected by run_one; the template leaves it unset.
    job = ReviewJob(
        mode=mode,
        content=content,
        docs_content=docs_content,
        extra=args.prompt,
        commit=commit_oid,
        pr=bool(args.pr),
        git_cmd=git_cmd,
        model=None,
        json_output=settings.json,
        effort=settings.effort,
        timeout=settings.timeout,
        codex_sandbox=settings.codex_sandbox,
        claude_setting_sources=settings.claude_setting_sources,
        exec_commands=exec_commands,
        instructions=instructions,
        output_schema=output_schema,
        foreign_repo=bool(args.repo),
        changed_paths=changed_paths,
        verbatim=args.verbatim,
    )

    base.begin_fanout()
    with ThreadPoolExecutor(max_workers=len(specs)) as pool:
        futures: list[Future] = []
        try:
            for name, model in specs:
                futures.append(pool.submit(run_one, name, model, job, commit_content))
            outputs = [f.result() for f in futures]  # preserves --backend order
        except KeyboardInterrupt:
            # SIGINT lands on the main thread, not in the workers blocked on their
            # subprocesses, so it can arrive anywhere in this block — including mid-submit,
            # once an earlier worker has already launched a billed backend. Both phases are
            # therefore inside the same handler.
            #
            # Order matters. Closing the gate first means every backend is accounted for:
            # one already running is in terminate_active_commands()' snapshot, and one whose
            # worker has not reached its launch yet gives up instead of starting a backend
            # nothing is left to reap. Reversed, that second worker would launch after the
            # snapshot and the executor's non-daemon threads would hold the CLI open for its
            # full timeout. cancel_futures then drops any work item no thread has picked up
            # yet, so those never reach the gate at all. The teardown itself unblocks the
            # workers already in communicate(), before the executor's __exit__ waits on them.
            #
            # Best-effort by design: this kills registered subprocess groups
            # (codex/claude/opencode); an in-flight `api` HTTP request has no process to
            # signal and finishes or hits its own client timeout.
            base.request_interrupt()
            pool.shutdown(wait=False, cancel_futures=True)
            base.terminate_active_commands()
            _wait_for_workers(futures)
            raise

    results = []
    for name, model, raw, error in outputs:
        if error is not None:
            results.append(BackendResult(backend=name, model=model, error=error))
        elif settings.json:
            results.append(parse_backend_output(
                raw, name, model,
                require_complete=args.require_complete,
                validate_jq=validate_jq,
                derive_schema=None if output_schema is None else json.loads(output_schema),
            ))
        else:
            results.append(BackendResult(backend=name, model=model, raw=raw))

    if settings.json:
        if not settings.full:
            truncate_raw(results)
        print(json.dumps(to_envelope(results, fail_on=settings.fail_on), indent=2))
    else:
        for r in results:
            # A failed backend's block (header + error) goes to stderr so piping stdout
            # to a file captures only real reviews; successful prose stays on stdout.
            stream = sys.stderr if r.error else sys.stdout
            if len(results) > 1:
                print(f"\n## {r.backend}{f' ({r.model})' if r.model else ''}\n", file=stream)
            if r.error:
                print(f"[backend error] {r.error}", file=sys.stderr)
            else:
                print(r.raw)
        # Next-step hint on stderr, not stdout: keeps a
        # piped `rr --diff > review.txt` clean. Text-mode success only — never in --json
        # (envelope purity), never when every backend errored (handled by the exit below).
        if not all(r.error for r in results):
            print(
                "help: rr --diff --json --fail-on high (CI gate) | "
                "rr --diff --backend codex,claude (cross-model)",
                file=sys.stderr,
            )

    if all(r.error for r in results):
        sys.exit(1)
    if any(r.error for r in results):
        print("Warning: some backends failed; findings above are partial.", file=sys.stderr)
    if settings.fail_on and should_fail(results, settings.fail_on):
        sys.exit(2)
