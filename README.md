# Checks

NextCLI Checks is a community continuation of [Continue's checks](https://github.com/continuedev/checks). This repository is [nextcli-dev/nextcli-checks](https://github.com/nextcli-dev/nextcli-checks).

A check is a markdown file describing a single code quality standard. Each check runs as a full AI agent on pull requests: reading files, running commands, and exercising judgment to catch issues that linters and tests can't express.

```markdown
---
name: Migration Safety
description: Flag destructive database migrations
---

If no migration files were added or changed, no action is needed.

When migrations are present, look for these issues:

- `DROP TABLE` or `DROP COLUMN` without a preceding data migration — add a backup step
- `NOT NULL` constraint added without a `DEFAULT` value — add a default or backfill
- A destructive and constructive change in the same migration — split for safe rollback
```

## Checks vs. tests vs. linting

**Linting** catches formatting and static patterns. If it can be a regex, it's a lint rule.

**Tests** verify behavior. If you can assert an input/output, write a test.

**Checks** handle judgment calls that require context, reading multiple files, understanding intent, applying conventions that aren't codified in a linter rule.

## Quick start

Install the skill:

```
npx skills add nextcli-dev/nextcli-checks
```

Then run the following skill in your preferred coding agent:

```
/setup-checks
```

The agent will analyze your project, create tailored check files in `.checks/`, and optionally set up CI.

## Example checks

Ready-to-use check files you can copy into your project:

| Check                                                           | Description                                                              |
| --------------------------------------------------------------- | ------------------------------------------------------------------------ |
| [Security Review](./.checks/security-review.md)                 | Catch hardcoded secrets, injection vectors, and missing input validation |
| [Test Coverage](./.checks/test-coverage.md)                     | Ensure new code has corresponding tests                                  |
| [Documentation Freshness](./.checks/documentation-freshness.md) | Keep docs in sync when public APIs or configuration changes              |
| [Dependency Audit](./.checks/dependency-audit.md)               | Review new or updated dependencies for risk                              |
| [Migration Safety](./.checks/migration-safety.md)               | Catch destructive database migrations                                    |

These are generic starting points. For best results, use the quickstart above to have your coding agent generate checks tailored to your project's specific frameworks, conventions, and pain points.

## Run locally

Just ask your coding agent to run the checks against your current diff.

Add this to your `AGENTS.md` (or `CLAUDE.md`, `COPILOT.md`) so your checks run automatically:

```markdown
Before opening a pull request, run all checks in `.checks/` against the current diff and fix any failures.
```

## Run in CI

Call the reusable workflow. It lists the checks, then runs each one as its own job, in parallel. Each check reports as a check run named `check/<name>`. One pull request comment, updated in place, holds every check: the verdict, a summary, and findings that link to the file and line. A run that stops at its limit is marked as a partial review. The agent is read-only and cannot edit the checkout. The default `nextcli` agent reads, searches and lists files, with no shell; `opencode` also runs a short list of read-only commands, and `claude-code` runs in plan mode.

```yaml
name: AI Checks
on:
  pull_request:
    types: [opened, synchronize, reopened]
jobs:
  ai-checks:
    uses: nextcli-dev/nextcli-checks/.github/workflows/checks.yml@v3
    permissions:
      contents: read
      pull-requests: write
      checks: write
    with:
      agent: ${{ vars.CHECKS_AGENT || 'nextcli' }}
      provider: ${{ vars.CHECKS_PROVIDER }}
      model: ${{ vars.CHECKS_MODEL }}
      base-url: ${{ vars.CHECKS_BASE_URL }}
    secrets:
      api-key: ${{ secrets.PROVIDER_API_KEY }}
```

To run checks on demand instead, trigger on a label and pass the pull request number for manual runs:

```yaml
on:
  pull_request:
    types: [labeled]
  workflow_dispatch:
    inputs:
      pr:
        description: Pull request number
        required: true
jobs:
  ai-checks:
    if: github.event_name == 'workflow_dispatch' || github.event.label.name == 'ai-review'
    uses: nextcli-dev/nextcli-checks/.github/workflows/checks.yml@v3
    # permissions, with and secrets as above, plus:
    #   pr-number: ${{ inputs.pr }}
```

How it runs:

- Check definitions are read from the pull request's **base** commit. A pull request cannot change or delete the checks that review it, and a pull request that adds `.checks/` gets checked only after it merges.
- Pull requests from forks get no repository secrets, so the checks are skipped. `workflow_dispatch` with `pr-number` runs them on a fork's code with your secrets, so only do that for code you have read.
- The agent's environment has the provider key and no GitHub or Actions tokens. The key and the GitHub token are removed from everything posted to the pull request or uploaded as an artifact.
- Agent configuration in the pull request isn't used: before any check runs, `.env` and `.env.*`, `.claude/`, `.mcp.json`, `opencode.json`, `.opencode/`, `.continue/.env`, `.continue/settings*.json` and `.continue/environment.json` are moved out of the checkout and listed in the job summary. The diff still shows them. The project's instructions, rules and skills (`AGENTS.md`, `AGENT.md`, `CLAUDE.md`, `CODEX.md`, `.continue/rules`, `.continue/skills`, `.claude/rules` and `.claude/skills`) are read from the base commit instead: the pull request's copies are moved out and the base commit's are put in their place, so a pull request can't rewrite its reviewer's instructions. A symlink in the base commit's copies that leads out of them is removed. Instruction files in subfolders (`src/CLAUDE.md`) are not replaced. A `cn` that has `--confine-reads` gets it, so `Read`, `List`, `Diff` and `Search` open only files in the checkout: a pull request can't have the model quote a file from elsewhere on the runner into the comment. Claude Code runs with `--setting-sources user`, and OpenCode with `OPENCODE_DISABLE_PROJECT_CONFIG` and `OPENCODE_DISABLE_CLAUDE_CODE`, so OpenCode doesn't read the repository's `AGENTS.md` either.
- With `agent: nextcli`, each check's results also hold `check-<name>.calls.jsonl`, NextCLI's `NEXTCLI_TRACE=basic` trace (one line per model call: tokens, cost, seconds, finish reason, answer and reasoning length, tools asked for, and the provider's error message for a failed call; no prompt or answer text), and `check-<name>.session.json` (the conversation of the last run, with what each tool returned). When a check ran more than once, the answer, stderr and session of each earlier run are kept as `check-<name>.run<N>.json`, `.err` and `.session.json`. A version of `cn` without tracing writes no trace, and the call table is skipped. The job log prints a per-call table for each run of the check (the first run, a rerun after a provider refusal, a repair, a retry), with a line on how a run ended when its last call gave no answer; run it yourself with `python3 scripts/checks.py session-report --calls check-review.calls.jsonl --session check-review.session.json`. The session files can contain the reviewed code and the agent's reasoning.
- A check run left unfinished by a cancelled or timed-out job is completed as `neutral`. A later run edits the same pull request comment. An earlier v2 "changes requested" review is dismissed.

The workflow is not tied to one vendor. You pass a provider, a model, an API key, and an optional base URL. `agent` defaults to `nextcli`, the NextCLI `cn` CLI, because it is the only one that enforces the per-check cost, turn and time limits (`max-cost`, `max-turns`, `--max-time`); the other agents print a notice and run without them. [opencode](https://opencode.ai) and `claude-code` remain available; `claude-code` only supports Anthropic-compatible endpoints (`anthropic`, `openrouter`, and `deepseek`).

| Provider | `provider` | `base-url` |
| --- | --- | --- |
| Anthropic | `anthropic` | optional |
| OpenAI | `openai` | optional |
| DeepSeek | `deepseek` | optional |
| OpenRouter | `openrouter` | optional |
| oneprovider.dev, LiteLLM, vLLM, or any other OpenAI-compatible gateway | `openai-compatible` | required, for example `https://api.oneprovider.dev/v1` |

Set the non-secret values as repository variables and the key as a secret. `gh secret set` prompts for the key, so it is not stored in shell history:

```bash
gh variable set CHECKS_PROVIDER --repo owner/repo --body "openai-compatible"
gh variable set CHECKS_MODEL --repo owner/repo --body "deepseek-v4-pro"
gh variable set CHECKS_BASE_URL --repo owner/repo --body "https://api.oneprovider.dev/v1"
gh secret set PROVIDER_API_KEY --repo owner/repo
```

Leave `base-url` empty for a named provider unless you need a gateway. The example passes `agent: ${{ vars.CHECKS_AGENT || 'nextcli' }}`, so an unset `CHECKS_AGENT` selects `nextcli` on the current `v3` tag as well. Set `CHECKS_AGENT` only when you want another agent (for example `opencode`).

### Inputs

The reusable workflow takes `provider`, `model`, `agent`, `agent-version`, `max-cost`, `max-output-tokens`, `max-turns`, `install`, `check`, `checks`, `base-url`, `checks-dir`, `pr-number`, `timeout-per-check` and `on-error`, and the `api-key` secret. `check` limits the matrix to one check and fails if that check does not exist. `checks` limits it to a comma-separated list of checks and skips, with a warning, any that does not exist; use it with a repository variable to control what a run costs. `max-cost` is a dollar cap per check (default `1`); it is enforced by `nextcli` and other agents print a notice that they ignore it. `max-turns` caps the model calls per check (`nextcli` only); empty, the default, allows one call per 20 seconds of the time left, at most 60, so the turn cap comes before the timeout. `nextcli` 0.13.0 or later also gets `--max-time` set to the time left in `timeout-per-check` minus a minute, so a slow model wraps up and answers before the timeout instead of losing the run. A run that stops at a cap and still gives a verdict keeps it, marked partial, and is not retried. A partial pass does not count as a successful check run. A `nextcli` run that finishes with 0 prompt tokens never reached the model: its provider answered in the model's place (a gateway that blocked the runner's network sent "access is temporarily restricted" with HTTP 200). It runs again after 30, 60 and 120 seconds, while a third of `timeout-per-check` and 10% of the cost cap are left, and if every run is refused the check is an ERROR that quotes the provider's answer. A `nextcli` run that finishes with an answer that holds no verdict (JSON with keys of its own, or text a provider cut off) is first asked for it in its own session (`cn --fork`): one model call that writes the review already done as the verdict, when two minutes are left. A `nextcli` run that still has no verdict, or has one that reviewed nothing, is retried once with what the earlier runs left of the cost cap, so a review costs at most one cap, and only when a third of `timeout-per-check` is left. `nextcli` also gets the verdict schema as a `--rule`, so it stays in the system message next to the JSON-output instructions of `--format json`. With `mode: comment` the action renders the combined comment from downloaded verdict files. `mode: list` only outputs the check names as a JSON array.

| Input | Default | Description |
| --- | --- | --- |
| `agent` | `nextcli` | Agent CLI that runs each check: `nextcli`, `opencode`, or `claude-code`. Only `nextcli` enforces `max-cost`, `max-turns` and the time limit; the others ignore them. |
| `agent-version` | empty | Version of the agent CLI to install. Defaults to `opencode-ai` 1.19.5, `@anthropic-ai/claude-code` 2.1.312, or `@nextcli/cli` 0.22.0. An installed `cn` at another version is replaced. |
| `max-cost` | `1` | Dollar cap per check. `nextcli` stops at the cap and still returns a result; the comment marks that review partial. Other agents ignore it. The comment shows each cost with where its prices came from: no note for the host's exact price, `catalog price` for the host's list price in NextCLI's models.dev snapshot, `estimated` otherwise, and the snapshot's date when one was used. |
| `max-output-tokens` | empty | Output tokens one model call may produce, thinking included (`nextcli` only). Empty uses the provider's default, which is 4,096 on DeepSeek and can be used up by thinking before the answer. |
| `max-turns` | empty | Model calls one check may make (`nextcli` only). At the limit the agent reports what it found so far; the comment marks that review partial. Empty allows one call per 20 seconds of the time left, at most 60. `0` for no limit. |
| `install` | `none` | `auto` installs the dependencies of the projects that hold the changed files, so the agent reads libraries inside the repository. A check's `install:` frontmatter overrides it. See [Dependencies](#dependencies). |
| `nextcli-ref` | empty | Branch, tag, or commit SHA of NextCLI to build from source when `agent` is `nextcli`. When set, `agent-version` is ignored for `nextcli`. |
| `nextcli-repository` | `https://github.com/nextcli-dev/nextcli.git` | Repository cloned when `nextcli-ref` is set. |
| `timeout-per-check` | `10` | Minutes allowed for each check, its retry included, before it is reported as an error. `nextcli` 0.13.0 or later gets `--max-time` of the time left minus a minute, so it reports what it found so far before the timeout; the comment marks that review partial. |
| `max-diff-bytes` | `100000` | Bytes of the pull request's diff in each check's prompt. A larger diff is cut at file boundaries: the files matching the check's `paths` come first, then the rest in diff order while they fit. The prompt names each file left out, and its diff is written to `.checks-diff/` in the checkout (git-ignored, split into parts NextCLI's Read tool accepts), where the agent can read it. A single file larger than the limit is cut after a whole line. |
| `on-error` | `neutral` | Check-run conclusion when the agent output cannot be parsed: `neutral` or `failure`. |
| `check` | empty | Run only this check (the file name without `.md`). |
| `checks` | empty | Run only these checks, comma-separated (file names without `.md`). Empty runs all. Ignored when `check` is set. |
| `checks-dir` | `.checks` | Directory of check markdown files, relative to the repository root, read from the base commit. |
| `pr-number` | event's PR | Pull request to check. Required when the workflow is not triggered by a pull request. |
| `mode` | `run` | `run` runs and reports checks. `comment` posts or updates the combined pull request comment. `list` only sets the `checks` output. |

### Dependencies

With `install: auto`, each check job installs the dependencies of the projects that hold the changed files before the agent starts. Without them the agent can't read a library the change uses, and spends its turns searching the runner for it. The default is `none`. A check can set `install: auto` or `install: none` in its frontmatter, which overrides the input for that check. Nothing is installed for a check that its `paths` skip.

- **What is installed.** A changed file selects the ecosystems of its own kind (a `.ts` file JavaScript, a `.py` file pip, a README selects none) and the nearest project above it: npm, pnpm, or Yarn 1 by lockfile (workspace packages included), pip (the nearest `requirements*.txt`), Go (`go mod download`), and Cargo (`cargo fetch --locked` when `Cargo.lock` is present). At most six projects per ecosystem, in the order the changed files name them; the rest are listed in the prompt as not installed.
- **What is not installed.**
  - NuGet, Maven, and Gradle: restoring them runs project code.
  - Yarn 2+: it writes `.yarn/` and `.pnp.cjs` into the read-only checkout.
  - A JavaScript lockfile with git dependencies: packing one runs its `prepare` script.
  - A requirements file with options (`--no-binary`, `--index-url`, and the like): they change what pip builds or where packages come from.
- **Nothing from the pull request runs.** No file or setting in the repository can make the install run code or choose the program that does:
  - pnpm and Yarn 1 run at versions the action pins (`pnpm@9.15.9`, `8.15.9`, or `7.33.7` by lockfile version; `yarn@1.22.22`), installed from the public registry outside the project. Corepack and the `packageManager` field are not used.
  - npm, pnpm, and Yarn run with scripts off. npm also runs with `--script-shell=/bin/true`, because `npm ci --ignore-scripts` still runs a linked `file:` package's `prepare`, and with `--install-links=false`. pnpm runs with `--ignore-pnpmfile`. Yarn runs with `--no-default-rc` and `YARN_IGNORE_PATH=1`, so a `.yarnrc` can neither add arguments nor hand off to a `yarn-path`.
  - pip never reads the pull request's requirements file. The action rebuilds the list (package names, versions, markers, hashes, and `-r` and `-c` includes inside the repository), drops editable, path, and URL requirements, and installs wheels only.
  - Cargo runs from outside the project with `--manifest-path`, so no `.cargo/config.toml` or `rust-toolchain.toml` is read. Go uses the toolchain in the image (`GOTOOLCHAIN=local`).
  - `scripts/test_containers.py` checks each of these against real package managers.
- **Where.** JavaScript packages go to the `node_modules` of the project and its workspace packages. pip, Go, and Cargo go to `.checks-deps/` in the repository. Each of these gets a `.gitignore` of `*` after the install, so Search skips them. The prompt lists the locations; read a library by that path. The prompt also tells the agent that this code is untrusted, like the diff. The agent can't run it: unattended, `cn` denies interpreters, `npx`, and programs named by a path.
- **How.** Each install runs in a throwaway container from the official image (`node`, `python`, `golang`, `rust`):
  - The image tag comes from `.nvmrc` or `engines` for Node, `go.mod` for Go, and `.python-version`, `runtime.txt`, `.tool-versions`, or `requires-python` for Python (default 3.13).
  - The checkout is mounted read-only. The only writable paths are `.checks-deps` and the `node_modules` directories. Each must be a plain directory of the checkout, or not exist yet: an install is skipped when one is a symlink, a file, or has files from the pull request in it.
  - The container gets no secrets, no runner files, and no Docker socket.
  - The checks are read from a copy outside the workspace, made before anything is installed.
- **Cache.** Downloads for every ecosystem (npm, pnpm, Yarn, pip, Go modules, Cargo crates and index) are cached by lockfile hash. Each package manager checks what it takes from the cache against the lockfile or the index. The cache is saved only from `pull_request` runs, so it is read only by later runs of the same pull request.
- **Limits.** Six minutes for all installs in a job, including image pulls. A failed or skipped install is a warning, never a failed check, and the prompt says which libraries are missing. The job summary lists each install and its time.

The `nextcli` agent installs `@nextcli/cli` from npm, pinned to `agent-version`. To run unreleased NextCLI code instead, set `nextcli-ref` and the action builds `cn` from source. The build adds several minutes to each job:

```yaml
      - uses: nextcli-dev/nextcli-checks@v3
        with:
          agent: nextcli
          nextcli-ref: main   # optional: a branch, tag, or commit SHA
          provider: ${{ vars.CHECKS_PROVIDER }}
          model: ${{ vars.CHECKS_MODEL }}
          api-key: ${{ secrets.PROVIDER_API_KEY }}
```

A check can set `model: provider/model` to override the model, and `paths` so it is reported as success without calling the model when no changed file matches.

Add `PROVIDER_API_KEY` under GitHub Settings > Secrets and variables > Actions. The provider, model, and base URL belong under Variables, not Secrets.

## Learn more

[spec.md](./spec.md) — Full spec: check file format, best practices, CI workflow, design principles, and problems you'll run into.

## License

[Apache 2.0](./LICENSE)