# Changelog

## 0.9.1

- `--docs` includes each resolved standards file once per review. Repeated links
  point to the first copy. A linked file also named on the command line still
  contributes its own direct links. The new document format changes review
  fingerprints when standards are included.

## 0.9.0

- New `--verbatim`: the `--instructions-file` text is the whole prompt, sent as its bytes
  on codex's stdin with no positional prompt, as a caller that builds its own prompt sends
  it. rr adds no rubric, `--prompt`, sandbox statement, evidence rule, docs or content. It
  runs the codex backend only, needs `--instructions-file`, `--schema-file` and `--mode`,
  and refuses a review source and standards docs. `rr --fingerprint` records `verbatim`.

- codex under `--codex-sandbox workspace-write` writes its working directory and a
  temporary directory rr makes for the run, and no longer `/tmp`, the caller's `TMPDIR`
  or a writable root from the user's codex config. Those hold the scripts of the process
  that started rr, which run again after the review, so a prompt could have had codex
  rewrite them. rr passes `sandbox_workspace_write.writable_roots=[]`,
  `exclude_slash_tmp=true` and `exclude_tmpdir_env_var=false`, gives codex the directory
  as `TMPDIR`, and gives the commands codex runs the same directory as `TMPDIR` and
  `XDG_RUNTIME_DIR`, where `just` writes its recipe scripts, unless the user's codex
  config's `shell_environment_policy.include_only` leaves them out. rr restores the
  owner's bits of what the commands locked there before it removes the directory.
  codex ignores a config key it does not know; this was checked against codex-cli
  0.173.0.

## 0.8.0

- rr refuses an empty or whitespace-only model and exits 1 before any backend runs, for
  `--model` and for a `--backend` item with nothing after its `:` (such as `codex:`).
  An empty `--model` is refused also when another `--model` names a model.
  `--model ""` and `codex:` used to read as "no model", so the `[models]` pin, or the CLI's
  own default, ran in place of the model the caller meant, with no message. Leaving out
  `--model`, or writing a backend with no `:`, still takes the default.

- New `--no-docs`: a run uses no docs from the `docs` key of the project or user config,
  and keeps every other config setting. The docs named on the command line still apply:
  `--docs`, which already replaces a config's `docs`, and `--llms`, which adds to them.
  `--no-config` was the only way to drop a config's docs before, and it drops every other
  setting with them. `rr --fingerprint` follows the flag through `docs_sha256`, so a run
  with `--no-docs` has the fingerprint of a config with no `docs`.

- rr refuses an empty or whitespace-only `--effort` (`--effort ""`, `--effort=`) and exits 1
  before any backend runs, also when another `--effort` names a level. An empty `--effort` used to outrank the configured `effort`, and
  every backend then dropped it, so the review ran at the backend's own level with no
  message. A whitespace-only one went to the backend as is. Leaving out `--effort` still
  takes the configured effort. A config file's empty `effort` was already refused.

## 0.7.0

- New `--instructions-file PATH` and `--schema-file PATH`. The first replaces the built-in
  rubric for every backend, and `--prompt` still appends after it. The second replaces
  rr's output schema in `--json` mode: codex gets the file's bytes as `--output-schema`,
  `api` sends it as its structured-output schema, and claude and opencode read it in their
  prompt. With `--schema-file`, rr derives the verdict from the ranks and ignores any stated
  one: `needs_fixes` for a `critical` or `high` finding, or a rank rr does not know, else
  `approve`. A finding's `body` becomes `why`. `--schema-file` needs `--json` and
  `--instructions-file`. `rr --fingerprint` hashes what each backend receives from both
  files, so a changed byte in what rr sends moves the fingerprint. The agentic backends drop
  the leading and trailing whitespace of the instructions.

- The repository-metadata guard on `--docs`, `--llms`, discovered docs and the two new files
  reads a `.git` file's `gitdir:` pointer and each git directory's `commondir`, and compares
  by file identity. A symlink into a linked worktree's git directory or its common
  directory, which holds `config`, is refused. A checkout whose metadata rr cannot locate
  refuses the path. The walk stops at the checkout's own tree, so a worktree inside a bare
  clone still reads its own files.

- rr stops its backends on SIGTERM, as it does on Ctrl-C. The backends run in sessions of
  their own, so before this a `kill`, `timeout` or process supervisor ended rr and left
  codex, claude or opencode running, and billing, until their own timeout. The first
  SIGINT or SIGTERM starts the teardown. A further one is recorded but cannot cut the
  teardown short before its SIGKILL. rr then ends by the first signal. On SIGTERM it ends
  at once (status 143) and does not wait on a worker the teardown cannot stop, such as an
  in-flight `api` request. A lone Ctrl-C still waits for the workers, and a second signal
  ends rr at once. An inherited ignored SIGINT or SIGTERM stays ignored.

- Python 3.14 is a supported version. CI runs the test suite, the package build and an
  import smoke test on Python 3.13 and 3.14, the release workflow runs the suite on both
  before it publishes, and the package classifiers name 3.14. The floor stays at 3.13.

## 0.6.0

- Diff reviews rank findings by consequence, not by kind. This changes every review of a
  diff, commit, staged change or pull request, in CI and in manual runs. MEDIUM is a
  defect with bounded consequence, and the finding must state a concrete failure scenario:
  the input or state, and the wrong result. A maintainability or test-validity finding is
  MEDIUM only with such a scenario; otherwise it is LOW. Missing tests are LOW, and rr
  still reports them. REVIEW FOCUS has a new TESTS item: which inputs no test exercises,
  which flag could switch the guarantee off silently, and how the suite could pass while
  it exercises nothing. DO NOT FLAG now covers what a linter or CI gate configured in the
  repository already enforces (complexity, function length, nesting depth, argument
  count, unused or dead code, test coverage, vulnerable dependencies). Code and plan
  reviews keep their rubrics.

- Security: the claude backend no longer loads Claude Code settings from the checkout
  under review, in any mode, and starts no MCP server. New `--claude-setting-sources`
  option and `claude_setting_sources` user-config key: `auth` (the default) loads no
  settings file and passes only the user settings that decide how Claude Code reaches and
  authenticates to a model, and which model; `user` loads the user settings file whole,
  as before; `none` loads no settings file. Under `auth`, the user's own permission rules,
  hooks and plugins no longer reach the reviewer. Organisation managed (policy) settings
  apply in every mode. One consequence of ignoring settings files: Claude Code no longer
  loads the project's `CLAUDE.md` as memory for the reviewer. The reviewer can still read
  it as a file, and `--docs` sends it as project standards.
- New `--allow-exec` flag and `allow_exec` user-config key, off by default. For a review
  of your own code, the claude backend may run the project's test commands to confirm a
  suspected defect, and the review names each command it ran. The default commands are
  `just test*`, `go test`, `pytest`, `uv run pytest`, `cargo test`, `node --test` and
  `npm test`; `exec_commands` replaces the list and `exec_commands_extra` adds to it. All
  three keys are user file only. `--exec-command PATTERN`, repeatable, sets the list for
  one run. `--allow-exec` or `--exec-command` with `--pr` is an error, and the config key
  is ignored for `--pr`. `--no-allow-exec` turns the config key off for one run.
  `rr --fingerprint` records the allowed commands.
- Diff reviews treat an unexplained removed, skipped or loosened test or assertion as a
  finding, HIGH when it removes coverage of a behaviour the change touches.
