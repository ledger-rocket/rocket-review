# rocket-review

[![CI](https://github.com/ledger-rocket/rocket-review/actions/workflows/ci.yml/badge.svg)](https://github.com/ledger-rocket/rocket-review/actions/workflows/ci.yml)
[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)
[![Python 3.13+](https://img.shields.io/badge/python-3.13%2B-blue.svg)](https://www.python.org/downloads/)
[![PyPI](https://img.shields.io/pypi/v/rocket-review)](https://pypi.org/project/rocket-review/)

**`rr` — a second opinion on your code, from a model that didn't write it.**

> **Pre-1.0.** Interfaces and flags may change between minor versions. Read
> [Security & data flow](#security--data-flow) before pointing it at anything sensitive.

One small CLI that sends your plan, diff, commit, or PR to an agentic reviewer
(Codex CLI, Claude Code, or opencode) that explores your project before judging —
then gives you prose or structured JSON you can gate CI on.

Single-model local review is built into the vendor CLIs now (`codex review`,
Claude Code's `/code-review`) — `rr` exists for what a single vendor can't give
you: a second opinion from a *different* vendor's model, in one command, from any
shell, editor, agent, or CI.

`rr` is deliberately **not a PR bot**. It reviews before you push — the point is
that the issues get fixed before a PR exists. It posts nothing anywhere; if you
want PR comments, pipe the `--json` envelope into whatever posts them.

## What a review looks like

Reviewing an uncommitted diff that quietly breaks a billing invariant
(`rr --diff`, abridged):

```
[HIGH] billing.py — `split_evenly` no longer preserves the input total
> The documented contract says the returned list "always sums to exactly
> `total_cents`," but the new implementation rounds one share and repeats it.
> For inputs like `split_evenly(100, 3)` it returns `[33, 33, 33]`, summing to 99.
> Suggested fix:
    base = total_cents // n
    parts = [base] * n
    for i in range(total_cents - base * n):
        parts[i] += 1
    return parts

- Change Assessment: Do not merge
- Top Issues: The changed implementation loses cents and breaks the documented
  remainder allocation contract.
```

The reviewer read the function's docstring and reasoned about its contract before
flagging the regression — not a pattern match on the diff.

## Why

- **Cross-vendor review** — the model that wrote the code shouldn't be the only one
  grading it: a model reviewing its own output inherits its own blind spots, and a
  vendor's built-in reviewer is always the same family that wrote the code. Implement
  with Claude, review with GPT; implement with Codex, review with Claude; or
  `--backend codex,claude` fans out to both and shows you where they disagree.
- **Plans are reviewable too** — `rr plan.md` stress-tests a design doc *before*
  you build it. Most review tools only understand diffs.
- **Standards-aware** — `--docs` auto-discovers `llms.txt`, `AGENTS.md`, or
  `CLAUDE.md` (or takes explicit paths) and the reviewer flags deviations from
  *your* documented rules, not generic style opinions.
- **CI-gateable** — `--json --fail-on high` exits 2 when a high-severity finding
  lands. Pipe the envelope to `jq` or your bot of choice.

## Install

```bash
pipx install rocket-review
rr init && rr doctor
```

`rr init` writes the default config to `~/.config/rocket-review/config.toml`, and
`rr doctor` tells you what is still missing — a backend CLI, a login, a model pin.

Or with Homebrew, which brings its own Python:

```bash
brew install ledger-rocket/tap/rocket-review
```

Or the latest from source:

```bash
pipx install git+https://github.com/ledger-rocket/rocket-review.git
```

Requires Python 3.13+ — the Homebrew formula vendors it, so that floor only
applies to the pipx and from-source routes. Whichever route you take, you also
need at least one backend — no install method brings one:

- [Codex CLI](https://github.com/openai/codex) (default for plan reviews)
- [Claude Code](https://claude.com/claude-code) (default for code and diff reviews)
- [opencode](https://opencode.ai) (`--backend opencode` — any provider, including local models; **experimental**, see below)
- or none of the above — `--backend api` (shorthand `--api`) calls the OpenAI API
  directly, with no agent CLI. It needs three things:
  - `OPENAI_API_KEY` in your environment
  - the SDK extra: `pipx install 'rocket-review[api]'`, or `pipx inject rocket-review
    openai` into an existing install
  - a pipx install — the Homebrew formula ships the base package only

`--pr` also needs the [gh CLI](https://cli.github.com).

## Usage

```bash
rr plan.md                        # stress-test a plan before building
rr --diff                         # review uncommitted changes
rr --staged                       # review staged changes only
rr --commit abc1234               # review a commit
rr --pr 123                       # review a GitHub PR (number, URL, or branch)
rr --pr 123 --repo acme/api-server  # ...from outside that repo's checkout
git diff HEAD~3 | rr              # pipe anything
rr src/auth.py --docs             # review files against your documented standards
rr --diff --no-config             # ignore the config files (hermetic run)
rr init                           # write the default user config file
rr doctor                         # check this host: config, backends, logins
rr --fingerprint --mode diff --json  # hash the reviewer config; reviews nothing
rr --version                      # print the installed version
```

### `rr init` and `rr doctor`

`rr init` writes the default user config — `effort`, the per-mode `[backends]` table,
and a `[models]` pin per backend — to `~/.config/rocket-review/config.toml` (or
`$XDG_CONFIG_HOME/rocket-review/config.toml`), creating the directory if it is not
there. It never overwrites: run it again and it prints the path and leaves the file
alone, `--force` replaces it. Edit the file afterwards — every key is documented inline
and mirrors a flag, exactly as [Config file](#config-file) describes.

`rr doctor` reports what `rr` would do on this host, one line per fact, each opening with
`ok`, `missing`, `unknown`, or `failed`:

```
ok       rr 0.4.0 (pipx)
ok       user config: /Users/you/.config/rocket-review/config.toml
missing  project config: no .rocket-review.toml found from /Users/you/src/api (optional)
ok       setting effort = medium (/Users/you/.config/rocket-review/config.toml)
ok       setting backends.diff = claude (built-in default)
ok       backend codex · cli /usr/local/bin/codex · auth ok · model gpt-6-astra (pinned)
missing  backend claude · cli not on PATH — npm install -g @anthropic-ai/claude-code · ...

fixes:
  - install claude: npm install -g @anthropic-ai/claude-code (https://claude.com/claude-code)
```

It never prompts and never reviews anything: each backend is asked only its own status
command (`codex login status`, `claude auth status`), with a few seconds' timeout. A CLI
that cannot answer — no status command, too old to have one, a timeout — reads `unknown`,
which is never counted as broken.

Each status command runs in a session of its own, with no terminal, no stdin and messages
in the C locale. A CLI that tries to ask for a login on the terminal therefore fails at
once instead of waiting on the prompt, and that failure reads `failed`, with the login to
run under `fixes:`. On a timeout or a Ctrl-C, `rr doctor` kills the process group of the
status command.

- **Exit code** — 0 when every backend this host depends on is installed and not refusing
  a login; 1 when one of them is missing or refusing, when the config file is invalid, or
  when it holds a combination `rr` refuses to review with (`fail_on` or `full` without
  `json`, `effort` with `opencode`); 2 on a usage error or an internal one. Only the
  backends your modes actually use are checked; `--backend codex,claude` checks that list
  instead — and a mode whose backend is missing still runs, on the
  [substitute](#default-backends-by-mode) `rr` announces, so a 1 here means the reviewer
  you configured is not the one you would get.
- **`--quiet`** prints nothing and only sets the exit code, for a pre-push hook that
  soft-passes on non-zero:

  ```bash
  rr doctor --quiet || echo "rr is not set up here; skipping the review" >&2
  ```

### Default backends by mode

With no `--backend`, the reviewer follows the review mode:

| Mode | Default | Why |
| --- | --- | --- |
| `plan` | `codex` | focused plan reviews, the fastest runs, schema-enforced JSON |
| `code` | `claude` | deeper findings on source files, with fewer false alarms |
| `diff` | `claude` | deeper findings on changes, with fewer false alarms |

These come from measuring the backends against each other on rocket-review's own
eval corpus, not from a preference between vendors — and they are only defaults.

- **Overriding** — an explicit `--backend` always wins, in any mode, single
  (`--backend codex`) or as a list (`--backend codex,claude`). `--mode` is applied
  before the backend is chosen, so `rr plan.md --mode code` reviews as code *and*
  uses the code default. To change the table itself for a project or for yourself,
  set `[backends]` in a [config file](#config-file).
- **Missing backend** — if the mode's default isn't available, `rr` uses the next
  available one and says so in a single line on stderr; pass `--backend` to choose
  explicitly and silence it. The order is the other agentic CLI first, then
  `opencode` (skipped when `--effort` is set, which it doesn't support), then `api`
  — and only when both `OPENAI_API_KEY` and the SDK extra are present, since a
  substitute that can't run would defeat the point. The fallback is never silent. If
  nothing is available, `rr` errors with the install hint for the backend the mode
  wanted.
- **Two opinions at once** — `--backend codex,claude` runs both and prints each
  review under its own heading. Some teams do this on pre-merge changes and read the
  disagreements; others keep the single per-mode default and spend the time
  elsewhere. Both are reasonable — it is a choice about your pipeline, not a
  recommendation.

### Pick your reviewer

```bash
rr --diff --backend claude                     # Claude reviews (read-only sandbox)
rr --diff --backend opencode:ollama/qwen3      # fully local (opencode → Ollama)
rr --diff --backend codex,claude               # both, side by side
rr --diff --backend codex:gpt-5.6-sol,claude:claude-opus-4-8
rr --diff --effort high                        # more reasoning effort (per-backend flag)
```

**Model names.**

- **codex** passes no `-m`, so it honors your own codex default (`model` in
  `~/.codex/config.toml`). On ChatGPT plans use `gpt-5.6-sol`, the
  ChatGPT-account-accessible 5.6 variant — codex signed into a ChatGPT account rejects
  both the bare `gpt-5.6` alias and `gpt-5.6-codex`.
- **api** (API-key auth) defaults to `gpt-5.6-terra`, balanced on cost and quality.
  `--model gpt-5.6-sol` buys max quality at flagship pricing; `gpt-5.6-luna` is the
  cheapest tier.
- rr always names models explicitly, with the suffix, and never relies on the bare
  `gpt-5.6` alias — it points at the flagship today but OpenAI can remap it.

**Reasoning effort and timeouts.**

- `--effort` sets reasoning effort, and the accepted values differ by backend: codex and
  api take `minimal|low|medium|high`, claude takes `low|medium|high|xhigh|max`. An
  unsupported value fails loudly at the backend rather than being silently ignored.
- An empty or whitespace-only `--effort` (`--effort ""`, `--effort=`) exits 1 before any
  backend runs, also when another `--effort` names a level. Leave out `--effort` to use the
  configured effort or the backend's own.
- opencode has no effort flag at all, so `--effort` errors if opencode is among the
  selected backends.
- Heavy `--effort high` reviews — especially on reasoning models — can outrun the default
  900s (15 min) subprocess timeout. Raise it with `--timeout 1800`.

The Codex and Claude backends run agentically in read-only mode: they navigate your
project — imports, tests, related files — before judging. That context is what makes the
review worth reading. The `api` backend is the exception — it calls the OpenAI API
directly on the supplied content plus any files it references, without navigating your
project.

### Running the tests (`--allow-exec`)

By default the Claude reviewer cannot run anything, so a defect that only a test run would
show stays a suspicion. For a review of your own code, `--allow-exec` lets the claude
backend run the project's test commands in the working directory, to confirm or refute a
suspected defect. The review names each command it ran and the result. The commands are
bounded by `--timeout`, like the rest of the review.

```bash
rr --diff --allow-exec
```

The default commands are `just test*`, `go test`, `pytest`, `uv run pytest`, `cargo test`,
`node --test` and `npm test`, each with any arguments. They are Claude Code permission
patterns: a trailing `*` matches any suffix. Change them in your user config:

```toml
allow_exec = true                          # --allow-exec on every own-code review;
                                           # --no-allow-exec turns it off for one run
exec_commands = ["make test", "go test"]   # replaces the default list
exec_commands_extra = ["bash tests/*.sh"]  # adds to whichever list is in force
```

`--exec-command PATTERN`, repeated for each pattern, sets the list for one run and
replaces both keys. It suits a script that knows its project's test commands:

```bash
rr --diff --allow-exec --exec-command "make test" --exec-command "bash tests/*.sh"
```

A pattern must start with a command and may not contain parentheses, commas or control
characters. All three keys are user file only, so a repository cannot turn execution on or choose
what runs. `--allow-exec` with `--pr` is an error: the pull request's diff comes from
GitHub, and the commands would run in this checkout, which may not hold that branch. An
`allow_exec = true` in the config is ignored for `--pr`, with a note on stderr, and
`--exec-command` with `--pr` is an error. The codex
backend is unchanged: its `--codex-sandbox` policy already decides what it may run, and
it has no per-command allowlist. A test run executes the repository's code with your
privileges; see [SECURITY.md](SECURITY.md).

### Claude Code settings

The claude backend never loads the Claude Code settings of the checkout under review
(`.claude/settings.json`, `.claude/settings.local.json`), because those could change what
the reviewer may run. It also starts no MCP server. `--claude-setting-sources` (config key
`claude_setting_sources`, user file only) decides what it takes from your own settings:

- `auth` (the default) loads no settings file. rr passes Claude Code a private temporary
  file that holds only the keys of your user settings that decide how Claude Code reaches
  and authenticates to a model, and which model: `apiKeyHelper`, the cloud-provider auth
  refresh and export commands, the forced-login keys, `allowedProviders`, `modelOverrides`,
  `model`, and the `env` entries for the API endpoint, the cloud provider, proxies and
  certificates. Your `permissions.allow` rules, hooks, plugins and other `env` entries do
  not reach the reviewer. `--model` outranks a `model` from the file.
- `user` loads your user settings file whole, as rr did before: its permission rules,
  hooks and plugins apply to the reviewer too.
- `none` loads no user, project or local settings file. Use it when Claude Code reaches
  its model without settings, for example through a subscription login or environment
  variables that rr's process already has.

Organisation managed (policy) settings apply in every mode. Under `auth`, a settings file
that is not valid JSON fails the review with an error naming the file.

Ignoring settings files has one more effect: Claude Code does not load the project's
`CLAUDE.md` as memory for the reviewer. The reviewer can still read the file, and `--docs`
sends it as project standards.

> **opencode is experimental.** The integration works, but end-to-end review
> reliability depends on the provider you have configured, and non-interactive
> `opencode run` can restrict the read-only `plan` agent's tools. `rr` materializes the
> diff and feeds the prompt to opencode on stdin so it always reviews the real change,
> but for a gated CI check prefer `codex` or `claude`. The local-model value prop stands
> — point opencode at Ollama to keep everything on your machine — just verify its output
> before trusting it as a gate.

### Structured output

```bash
rr --diff --json | jq '.findings[] | {severity, title, backend}'
rr --staged --json --fail-on high && git commit   # block the commit on high+ findings
```

- **Findings** each carry `severity, title, file, line, why, fix, backend, model`.
- **A `summary` block leads the envelope** — `findings_total`, per-severity counts (with
  explicit zeros for absent severities), `worst_severity`, per-backend verdicts, and the
  `gate` result when `--fail-on` is set. An agent gets the counts and the gate answer
  without parsing the findings array.
- **`schema_version`** (currently the string `"1"`) tags the envelope shape. It bumps
  only on a breaking change — a field removed, or a type or meaning changed — so new
  fields can appear without one. Match it exactly against versions you know, treat
  anything else as unsupported, and ignore keys you don't recognize. No numeric ordering
  is implied, which is why it is a string.
- **Long output is truncated** at 4000 chars: `raw` keeps the head plus a marker naming
  the full length. This bounds the envelope and keeps review text — which may quote
  proprietary code — off disk. `--full` inlines the untruncated output instead.
- **Failures fail the gate closed**, both parse failures and backend errors.

### Reviewer fingerprint (`--fingerprint`)

```bash
rr --fingerprint --mode diff --docs --json --fail-on high --backend codex,claude
```

Prints one JSON document and exits 0 without reviewing anything. Its `fingerprint`
(`sha256:<hex>`) hashes everything besides the content that decides a review's verdict, so
a tool that caches verdicts — a pre-push hook keeping review receipts — can key a verdict on
the reviewed content plus this value and reuse it only when neither moved.

- **Pass the review's own flags.** The fingerprint is computed from the same parser, config
  files and backend resolution a review with those flags would use. With no review source
  flag, `--mode` is required; stdin is never read and never counts as a source.
- **What is hashed:** the rr version and a hash of rr's own code (`code_sha256`); the
  mode and which source flag was given (`source`: `pr`, `commit`, `staged`, `diff`,
  `files`, or `unspecified` when only `--mode` was); each backend with the model it runs
  and its CLI's `--version` (for `api`, the OpenAI SDK's version and a hash of
  `OPENAI_BASE_URL` without its userinfo, never the URL itself); `effort`, `codex_sandbox`,
  `claude_setting_sources`, the commands `--allow-exec` allows (`exec_commands`, empty
  when it is off), `fail_on`, `json` and `timeout` (`api` drops its file attachments when too little of the
  timeout is left); whether `--repo` names another repository, which also turns
  attachments off; the standards docs as read (`docs_sha256`); the extra instructions
  (`extra_sha256`); and the prompt each backend assembles for every source shape, with the
  output schema in JSON mode (`prompt_sha256`). With `--instructions-file` and
  `--schema-file`, that prompt holds the file's text and the schema is the file's bytes, so
  a changed byte in what a backend receives moves the fingerprint (the agentic backends drop
  the leading and trailing whitespace of the instructions). The code hash is there because the
  version string does not move in a source checkout or an editable install.
- **What is not:** `full`, which only decides how much of an answer is printed. Config
  files enter through the settings they resolve to, never as bytes or paths, so a comment
  edit or the same project at another path is the same fingerprint. Nor can rr see the
  instruction, settings and environment each backend CLI reads for itself
  (`~/.claude/CLAUDE.md`, `~/.codex/AGENTS.md`, `ANTHROPIC_BASE_URL`,
  `CLAUDE_CODE_USE_BEDROCK` and the like); a cache that must track those keys on them
  itself.
- **`pinned`** is `false` when a choice is left to a default the fingerprint cannot see: a
  backend with no model pin (codex, claude or opencode run their CLI's own default); no
  `effort` (each CLI applies its own — so an `opencode` backend, which
  takes no `--effort`, is never pinned); a model name ending in `-latest`; a CLI that does
  not answer `--version`; a claude model given as one of Claude Code's aliases (`default`,
  `opus`, `sonnet`, ...) rather than a `claude-*` id; a bare OpenAI family name (`gpt-5.6`,
  `gpt-6`) for codex; or an `api` model that is neither a dated snapshot nor
  `gpt-5.6-sol`/`-terra`/`-luna` (the bare `gpt-5.6` can be remapped, and other names are
  resolved to the newest dated snapshot at run time). Those defaults can change under an
  unchanged fingerprint, so a cache should decline to reuse a verdict then. A name that
  passes can still be one the vendor moves on its side, which rr cannot see.
- **Refuses what a review refuses before it starts.** Settings `rr` will not review with,
  or a backend CLI that is not on `PATH`, exit 1 with the same message and print no
  document. What a review only finds out when a backend runs — no `OPENAI_API_KEY`, no
  OpenAI SDK — is not checked; without the SDK, `api` is reported unpinned.
- **`fingerprint_version`** (currently `"1"`) bumps when the hashed material changes
  meaning. Compare fingerprints only between documents of the same version.

## Review modes

- `plan` — auto-detected for `.md`/`.txt`/`.plan` files: completeness, ordering, risks, over-engineering.
- `code` — source files: correctness, security, performance, maintainability.
- `diff` — for `--diff`/`--staged`/`--commit`/`--pr`/stdin: bugs introduced, missing changes, contract breaks.

Override with `--mode`, add focus with `--prompt "check the locking"`. The mode also
picks the reviewer — see [Default backends by mode](#default-backends-by-mode).

### Your own instructions and schema (`--instructions-file`, `--schema-file`)

```bash
rr --diff --json --fail-on high --backend codex --instructions-file ci-prompt.txt --schema-file schema.json
```

`--instructions-file` replaces the mode's built-in rubric, for every backend. `--prompt`
still appends after it, and the agentic backends still get their sandbox statement and
the source of the change after it.

`--schema-file` replaces rr's output schema in `--json` mode. codex gets the file's bytes as
`--output-schema`, and `api` sends it as the structured-output schema. claude and opencode
cannot enforce a schema, so their prompt carries it last, before the change. It needs `--json`
and `--instructions-file`, because rr's own rubric asks for rr's own schema. The answer
names no verdict, and rr derives one: `needs_fixes` when a finding is ranked `critical` or
`high` or carries a rank rr does not know, else `approve`, never `blocker`. A verdict the
answer states anyway is ignored. A finding's `body` becomes `why`, and an empty `file` or a
`line` of 0 is read as unknown. The answer fails the gate as unparsable unless it is one
JSON object that satisfies the caller's full JSON Schema, with a text `summary`
if any, and a `findings` array. The object is the whole answer, or the one fenced block in
it with no brace or fence outside that block, so an example or a second copy beside it fails
too. Each finding needs a text `severity` (rr ranks
`critical`, `high`, `medium` and `low`) and a text `title`, and its `file`, `body` and
`fix` must be text and its `line` an integer. rr reads only those fields; the rest of the
answer is kept in the raw output. rr refuses a schema at the start, before any backend
runs, when its `required` is not a list of key names or it does not define
`findings[].severity` and `findings[].title`, following `#/` references within the file.
codex and `api` enforce the schema in OpenAI's strict
mode, which needs `additionalProperties: false` and every property in `required` on each
object.

For checks beyond the schema, pass `--validate-file check.jq` with `--schema-file`.
Supply the same trusted jq predicate that CI uses, without shell assignments or quotes around the program.
rr runs jq on each parsed answer before it derives a verdict.
Only a successful exit with a single boolean `true` passes.
A missing jq executable, a timeout after 10 seconds, or a rejected answer gives a parse error.
The fingerprint includes the predicate text.
Without this option, rr only applies the schema and its own field checks.

The instructions file replaces the rubric's request to check `--docs` standards too: rr
still attaches the docs, and the file must ask for them itself.

With `--instructions-file` and `--json` but no `--schema-file`, the answer is rr's own JSON
shape, and rr adds its description of that shape after the instructions.

Both files are read as written, line endings included, and must not resolve into `.git`.

### Require a completed review

With `--require-complete`, rr adds a required boolean `review_complete` to the top-level
properties of `--schema-file` before fingerprinting. Reserve that name for rr. The caller's
instructions must identify the required inputs. Only an explicit JSON `true` allows rr to
derive a verdict from findings. A missing or negative confirmation returns no verdict,
sets `incomplete: true` and an error on the result, and blocks the gate. The raw answer is
retained. This is the reviewer's attestation. The caller must supply the required inputs.

### The instructions file as the whole prompt (`--verbatim`)

```bash
rr --verbatim --mode diff --json --no-docs --fail-on high --backend codex:gpt-6-astra \
  --codex-sandbox workspace-write --instructions-file ci-prompt.txt --schema-file schema.json </dev/null
```

`--verbatim` sends the instructions file as the whole prompt, as its bytes, on codex's
stdin, with no positional prompt. rr adds nothing to it: no `--prompt`, no sandbox
statement, no evidence rule, no standards docs and no change to review. The file must tell
the model how to read the change itself, for example with `git diff` in the checkout codex
runs in. The schema goes to codex as `--output-schema`, and the verdict is derived as above.

It runs only the codex backend, and needs `--instructions-file`, `--schema-file` (so
`--json`) and `--mode`. rr refuses, before any backend runs, `--prompt`, a review source
(files, `--diff`, `--staged`, `--commit`, `--pr` or a piped stdin) and standards docs (pass
`--no-docs` when a config names them). `rr --fingerprint` records `verbatim` and hashes the
prompt codex gets.

## Project standards (`--docs`)

Point the reviewer at your project's standards docs — it flags deviations from
*your* documented rules:

```bash
rr src/auth.py --docs                     # auto-discovers llms.txt / AGENTS.md / CLAUDE.md
rr src/auth.py --docs docs/standards.md docs/smells.md
rr --diff --no-docs                       # no docs from a config file on this run
```

Relative markdown links inside the docs are followed one level, so an index file
(like `llms.txt`) pulls in everything it references.

**Asking for docs when the project has none is an error — unless the ask is a
standing preference rather than a request.** The three ways to ask differ only
on that point:

- `--docs` (bare) — errors if none of `llms.txt` / `AGENTS.md` / `CLAUDE.md` is in the
  current directory. Pass explicit paths when your standards live elsewhere.
- `--llms [PATH]` — a compatibility alias for `--docs [PATH]`, identical in both forms:
  bare it takes the repository's `llms.txt` and errors if there isn't one; with a path it
  reads what you name.
- `docs = true` in a [config file](#config-file) — a standing preference rather than a
  request, so it stays **silent** when a project has no standards doc.

On one run, `--docs` replaces a config file's `docs` and `--llms` adds to them.
`--no-docs` drops a config file's `docs` (project or user) for that run and keeps every
other config setting, where `--no-config` drops them all. The docs you name with `--docs`
or `--llms` still apply. Use it when the caller sends its own docs and instructions, and a
config's docs must not join them.

Inside a git repository, an auto-discovered doc and every link followed out of any doc
must be a file the repository tracks — the repo, not you, chose those, and a standards
doc is copied into the prompt verbatim. Name a path directly (`--docs CLAUDE.md`) to
read one the repository does not carry. The full rule is under
[What rr will read as a standards doc](#what-rr-will-read-as-a-standards-doc).

## Config file

Two optional TOML files hold the defaults you would otherwise retype:

- **Project** — `.rocket-review.toml`, found by walking up from the current directory
  to the git root (and no further; outside a repo only the current directory is read).
- **User** — `~/.config/rocket-review/config.toml`, or `$XDG_CONFIG_HOME/rocket-review/config.toml`.

**Precedence: CLI flag > project file > user file > built-in default**, settled per
key. A project file that sets only `[backends]` leaves your user file's `timeout` in
force, and the same holds inside `[backends]` and `[models]`.

```toml
timeout = 1800          # --timeout
effort = "high"         # --effort
fail_on = "high"        # --fail-on (needs json = true, exactly as the flag needs --json)
json = false            # --json
full = false            # --full
docs = true             # --docs with no path (auto-discovery); or a list of paths
codex_sandbox = "read-only"  # --codex-sandbox; user file only, see below
allow_exec = false      # --allow-exec; user file only, see "Running the tests"
claude_setting_sources = "auth"  # --claude-setting-sources; user file only, see below

[backends]              # per-mode default backend, overriding the built-in table
plan = "codex"
code = "claude"
diff = "claude"
default = "claude"      # optional: covers any mode you leave out above

[models]                # per backend, i.e. what `--backend name:model` pins
codex = "gpt-5.6-sol"
claude = "claude-opus-5-6"
```

Every key mirrors a flag — a config file changes what `rr` does by default, never what
it can do. The exceptions are `exec_commands` and `exec_commands_extra`, which set the
commands `--allow-exec` allows (see [Running the tests](#running-the-tests---allow-exec)).
A project file may not set `allow_exec`, `exec_commands`, `exec_commands_extra` or
`claude_setting_sources`, nor `codex_sandbox`, which is
`codex exec -s <mode>`, `read-only` by default, and the code under review must not choose
how much of the reviewer's machine the reviewer may touch. Set `workspace-write` or
`danger-full-access` in your user file, or pass `--codex-sandbox`, only on a host where
codex's own sandbox cannot start (a container that may not create user namespaces fails
with `bwrap: No permissions to create a new namespace`) and the surrounding environment
is the boundary. Under `workspace-write`, codex writes the working directory and a
temporary directory of its own that rr makes for the run (the `TMPDIR` and
`XDG_RUNTIME_DIR` of the commands it runs, unless your codex config's
`shell_environment_policy.include_only` leaves them out), never `/tmp`, your `TMPDIR` or a
`writable_roots` entry of your codex config (checked with codex-cli 0.173.0). What to review (`--diff`, `--pr`, files, `--mode`, `--prompt`) stays on the
command line, where it is visible in the invocation.

Anything else is an error, named rather than ignored: an unknown key or mode, a backend
`rr` doesn't have, a non-integer `timeout`, a `fail_on` that isn't a severity, malformed
TOML (reported with the file and the parse position). Config is validated before any git,
`gh`, or backend work starts.

`--no-config` ignores both files. It is also the way out of a `json = true` or
`full = true` you don't want on this run: `rr` has no `--no-json`-style
inverse flags, so a lower layer can only be turned off by a higher config file
(`json = false` in the project file) or by `--no-config`. A `docs` you don't want has
one: `--no-docs` drops it and keeps the rest of the config. Flags always win where they
can say anything at all.

**In a gated CI job, pass `--no-config` (or at least an explicit `--backend`).** The
config a job picks up comes from the branch under test, which on a fork's PR is the
contributor's: `[backends]`/`[models]` decide *which model reviews the code*, so a
config change alone can downgrade the reviewer your gate depends on. `--fail-on` is the
one direction that is safe either way — a file can only tighten a gate the job did not
set, never loosen the one it did, since your flag outranks it.

### `docs` in a config file

`docs = true` means "use this project's standards doc if it has one" — `llms.txt` /
`AGENTS.md` / `CLAUDE.md`, and a project without one is not an error the way a typed
`--docs` is. Which project depends on which file asked:

- **Project file** — looks in the directory holding the `.rocket-review.toml`, so
  everyone gets the same standards wherever in the repo they run from.
- **User file** — looks in the checkout you are in (its git root, or the current
  directory outside a repo), never beside `~/.config/rocket-review/config.toml`, which
  is nobody's project.

Explicit `docs` paths are relative to the config file that names them.

### What rr will read as a standards doc

One rule decides every docs path, whether a config named it, discovery found it, or a
markdown link inside another doc points at it:

> **A doc the repository chose is read only if the repository tracks it (at `HEAD`), it
> resolves inside the directory it came from, and it is not inside `.git`. A doc *you*
> name is read as-is.**

"The repository chose it" covers three cases:

- **a path in a project's `.rocket-review.toml`** — that file is repository content, and
  on a fork's PR it is a contributor's;
- **anything auto-discovered** (`docs = true`, or `--docs` / `--llms` with no path) — the
  repo decides which file answers the pattern, whoever asked for the pattern;
- **every markdown link followed out of a doc that resolves inside a repository** — the
  link was written by whoever wrote that doc. This holds even for a doc you named
  yourself: naming `--docs STANDARDS.md` vouches for that file, not for what it points at.

Everything is decided on the *resolved* path, so a tracked symlink is judged by the file
it actually opens — the repository carries the link, not its target. Untracked and ignored
files are yours, not the project's: a `.env`, a key, a private note. A named path that is
refused stops the run and says so; a discovered or linked one is skipped with a warning,
since discovery is a standing "if there is one".

**Outside a git repository** nothing is tracked, so what remains is the directory
confinement and the `.git` guard: a config's docs must stay inside the config's own
directory, and a link inside the doc's.

**What you name is yours** — `--docs PATH`, `--llms PATH`, or a path in your own
`~/.config/rocket-review/config.toml` — and is read wherever it points, including files
no repository tracks. The single exception is `.git`, which `rr` never reads into a
review, as a footgun check.

`--docs` and `--llms` sit on the same boundary in both forms, which is what makes them
the alias this README calls them: bare, each takes what the repository offers; with a
path, each reads what you named.

## How it works

`rr` assembles a review prompt — a mode-specific rubric, your standards docs, and
the plan or diff under review — and hands it to an agentic CLI (Codex, Claude Code,
or opencode) running read-only inside your project. Because the reviewer runs
*in* your checkout, it can open imports, tests, and related files to understand
context before it judges, rather than reasoning from the diff alone. It then
returns either prose or a parsed findings envelope (`--json`). There is no
rocket-review server in the loop: the only thing that leaves your machine is the
review request — the diff or plan, your standards docs, and any files the reviewer
opens — sent to whichever backend and provider you chose. Point `rr` at a local
opencode/Ollama model to keep everything on your machine.

## Security & data flow

`rr` runs the reviewer in a **read-only sandbox** (no writes to your files), but
read-only is not the same as safe:

- Your code leaves your machine. Each review sends the diff/plan, your standards
  docs, and any files the reviewer opens to **that backend's provider** — codex/api →
  OpenAI, claude → Anthropic, opencode → whichever provider you configured (point it
  at a local Ollama model to keep everything on your machine).
- Read-only stops *writes*, not *reads*. An agent can still read any secret your shell
  can (`.env`, `~/.aws`, tokens) and send it upstream.
- Untrusted input can prompt-inject the reviewer — a hostile PR body, diff, comment,
  or `AGENTS.md` can try to steer an agentic backend. Be especially careful with `--pr`
  on a dev machine.
- A repo's `.rocket-review.toml` configures the runs you make inside it — including which
  backend, and therefore which provider, gets your code, and which model at what cost. The
  docs it can name are bounded (see [`docs` in a config file](#docs-in-a-config-file)) and
  it can only select backends you have installed, but it is repo-supplied input: read it
  like any other tooling config a clone brings with it, or use `--no-config`.

**Don't run agentic backends against untrusted repos or PRs on a machine where readable
secrets exist.** See [SECURITY.md](SECURITY.md) for the full threat model and how to
report a vulnerability.

## Requirements

- **Python** ≥ 3.13
- **OS** — macOS or Linux
- **A backend CLI**, installed and authenticated — you only need the one(s) you use:
  - `codex` — [Codex CLI](https://github.com/openai/codex), signed in with your ChatGPT/OpenAI account
  - `claude` — [Claude Code](https://claude.com/claude-code), on a Claude subscription or API key. Needs a version supporting `--permission-mode manual` (Claude Code 2.1.x+); older CLIs fail the review closed with a usage error. Check with `claude --help | grep -A3 permission-mode`.
  - `opencode` — [opencode](https://opencode.ai), configured for any provider (including a local Ollama model)
  - `api` — no CLI, but needs the OpenAI SDK (`pipx install 'rocket-review[api]'`, or `pipx inject rocket-review openai`); set `OPENAI_API_KEY` and `rr` calls the OpenAI API directly
- `gh` CLI, authenticated, for `--pr`

No install method brings a backend: each one above is a separate install and its own
login. `rr doctor` says which of them this host has and which it does not.

## Agent integration

The one-liner for any agent's `CLAUDE.md` / `AGENTS.md`:

```markdown
Before pushing non-trivial changes, run `rr --diff --docs` and address the findings.
For plans, run `rr plan.md --docs` before implementing. Use a 900000ms timeout.
```

For Claude Code specifically,
[`integrations/claude-code/`](integrations/claude-code/) ships a ready-made
skill (target auto-detection, flags, timeouts, findings triage) and a fuller
`CLAUDE.md` rule stating when to reach for a second opinion at all.

## Notes

- Every backend runs in a read-only sandbox on your project — **no writes**, except
  that [`--allow-exec`](#running-the-tests---allow-exec) lets the claude backend run test
  commands, and a test run can write files. Codex runs with `-s read-only`, Claude Code
  with a read-only tool allowlist under `--permission-mode manual` and with the checkout's
  own Claude Code settings ignored (see [Claude Code settings](#claude-code-settings)), and
  opencode with its built-in read-only `plan` agent (edit/write denied at the tool level). Read-only stops writes; it does not stop the
  agent *reading* readable secrets and sending them to the backend's provider — see
  [Security & data flow](#security--data-flow).
- Every agentic prompt carries the backend's own description of what its sandbox allows, and
  asks the reviewer to say which checks it ran and which it could not run. A verdict from a
  Claude review, whose sandbox denies tests and linters unless `--allow-exec` allows the
  tests, says so instead of implying they passed.
- `--fail-on` requires `--json` — including when a [config file](#config-file) is what
  set it; the error names the file.
- Exit codes: 0 no gate tripped · 1 operational error (or every backend failed) · 2 findings at/above `--fail-on`. A partial backend failure warns on stderr but still exits 0 — gate CI with `--json --fail-on` to fail closed.

## Contributing

Issues and PRs are welcome. To set up a dev environment:

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/pytest -q                  # run the tests
.venv/bin/ruff check .               # lint
.venv/bin/mypy rocket_review/        # type-check
.venv/bin/yamllint .                 # yaml lint
```

CI gates all four plus a package build, and runs the tests and the build on every Python
version the package classifiers name. Run them before opening a PR.

## License

Apache-2.0 licensed. See [LICENSE](LICENSE).
