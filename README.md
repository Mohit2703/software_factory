# software_factory

Personal agent factory: a driver schedules tasks onto sandboxed executors, and every
finished ticket comes with a completion report you read instead of the code.

## Driver

```sh
bin/factory submit ENG-123 --repo ~/code/app --title "Record stop actuals" --brief brief.md
bin/factory submit ENG-124 --repo ~/code/app --title "..." --spec spec.md   # skips the spec stage
bin/factory run            # schedule until idle (--watch keeps the driver up)
bin/factory status         # slots, queue, what needs a human
bin/factory approve ENG-123   # only for a ticket stranded at an old gate; there are no gates now (approval pushes + opens the PR)
bin/factory report ENG-123    # the completion report; no id = digest of all tickets
bin/factory logs ENG-123.build-2
bin/factory prune --dry-run   # after PRs merge: see what would be cleaned up
bin/factory prune             # then do it
```

## Web page

```sh
bin/factory web            # http://127.0.0.1:8765
```

Memory by driver and by executor (live `docker stats` against each task's limit, plus the budget the
scheduler reserves against), which task runs on which executor, every task's status, and a form that hands
a ticket to the driver (starting one if none is up). There are no approval gates: a ticket runs spec → build → check → verify and is marked `approved` on its
own when verification passes. You can still reject, or **send a stuck ticket back with feedback**
(`factory revise TICKET --feedback "..."`), which rebuilds with your words. A person's feedback is not counted against `max_build_attempts`.
Localhost only; POSTs need a per-run token and a matching Host header, because the page can start work.

**After approval, the PR.** With `open_pr` and `enqueue_pr` set in `config/executors.json` (both on), approval
pushes the ticket branch to `origin`, opens a non-draft PR into the ticket's base branch with `report.md` as
the body (title gets the ticket id appended if it is missing), and runs `gh pr merge --auto --squash`, which
adds it to the merge queue (or turns on auto-merge); GitHub still waits for required checks. It uses your own
git and `gh` login on the host. If a step fails (no `origin`, no `gh`, not logged in) the ticket stays
`approved`, the reason is in the log and the `approve` output, and the manual commands are printed. The PR link
is saved on the ticket. Tickets run with `--agent fake` never publish.

**Linear.** A ticket id shaped like `ENG-1234` is looked up in Linear (key from `LINEAR_API_KEY` or an owner-only
`~/.config/software-factory/linear-token`; off with `"linear": false`). `bin/factory submit ENG-1234 --repo ...`
then needs no `--title`, `--brief` or `--branch`: the title, the description (as the brief) and the issue's own
branch name come from Linear, and anything you type wins. The PR body starts with `Closes ENG-1234`, and when the
PR is opened the factory comments its link on the issue. Plain ids like `T-1` never touch Linear, and a Linear
failure after the PR exists is logged and never undoes it.

**Linear stays in step.** For real (`claude`) tickets with a Linear id the factory updates the issue itself: status
**In Progress** when the spec or build starts, **In Review** plus a comment (PR link, verification result, files
changed, build attempts) when the PR opens, a comment with the reason when the ticket needs a person, and a comment
when you reject it. Status names are `linear_states` in `config/executors.json`; a name the team lacks is logged and
skipped, and the comment is still posted. Merge is left to Linear's GitHub integration (`Closes ENG-1234`). If the
ticket has no Linear issue (a plain id like `T-3`, or none given) and `linear_create` is on, the factory creates one
in `linear_team` (ENG), assigned to you, from the brief; the ticket then takes that issue's id, title and branch name.
If the task cannot be queued after the issue was made, the issue is cancelled with a comment. Fake-agent tickets never
touch Linear.

**Telling reviewers.** With `notify_slack` on, when a PR is newly opened the factory posts one Slack message to the
review channel that is just the PR link (no title, no text; a reused PR is not announced again). It uses a Slack
incoming webhook bound to that channel: put the URL in `~/.config/software-factory/slack-pr-review-webhook`
(`chmod 600`) or in `SLACK_PR_REVIEW_WEBHOOK`. Without one it logs "no Slack webhook configured" and carries on; a
Slack failure never undoes the PR. Set either flag to `false` to stop.

**Tools for workers (MCP).** `mcp_servers` in `config/executors.json` lists HTTP MCP servers a worker may use.
Each entry has a `url`, `env` (the host variable holding its bearer token) and the `stages` that get it. Linear
(`LINEAR_API_KEY`) and Slack (`SLACK_MCP_TOKEN`, a Slack user OAuth token) are listed for `spec` and `build`,
read from the shell that starts the driver. For those stages the
driver writes `/task/mcp.json` (a reference to the variable, never the token), passes the variable into the
container by name, adds the server's host to the firewall allowlist, and tells the agent to use it only when the
brief asks (e.g. "create Linear tickets"). `verify` and `check` never get tools. A server whose variable is unset is
skipped. The worker's token can do whatever that key can in that service, so list only what a brief needs; Gmail
and Drive are deliberately not listed. Slack messages are sent as the token's owner. Changing `run-task.sh` needs `make build` (image 0.3.3).

Pipeline per ticket: `spec → build → check → verify → approved` (no human gates; read `report.md` after the fact).

| stage  | who | what it proves |
|--------|-----|----------------|
| spec   | agent (opus) | writes `spec.md`: criteria + runnable Done-when commands |
| build  | agent (sonnet), own clone | commits code + `report.json` (its own account) |
| check  | **driver**, no model | re-runs Done-when in a fresh container; the agent's word isn't taken |
| verify | fresh agent (sonnet), spec only | `verdict.json`: pass / fail / blocked per criterion, with evidence |

| outcome | counted? | what happens |
|---------|----------|--------------|
| checks fail, or verify fails a criterion | yes | new build from the base commit, with the failure as feedback |
| out of memory on standard | no | re-queued on heavy |
| out of memory on heavy | no | needs a human straight away (a retry under the same limit is pointless) |
| a process OOMs but the task still finishes | no | result kept and flagged; that stage starts on heavy next time |
| container/launch error | no | one retry, then needs a human |
| `max_build_attempts` used up | — | needs a human; report written anyway |

### Claude credential for workers

Workers need exactly one, passed into the container by name only. First found wins:

| source | billing |
|--------|---------|
| `CLAUDE_CODE_OAUTH_TOKEN` (from `claude setup-token`) | your Claude plan: counts against its usage limits, not billed per call; reports mark costs `(plan)` |
| `ANTHROPIC_API_KEY` | per call: name the credit that pays for it first |
| `~/.config/software-factory/claude-oauth-token` (or `FACTORY_CLAUDE_TOKEN_FILE`) | a plan token in a file, so any shell can run the factory; refused unless mode 600 |

The normal `claude /login` session cannot be used: on a Mac it lives in the Keychain, which a
Linux container cannot read, and it refreshes itself, so parallel workers sharing it would race.

### Per-repo config: `config/repos/<name>.json`

A repo is matched to its config by its `origin` URL (or `submit --repo-config NAME`; `none`
for the generic image). The config gives it:

| key | what it does |
|-----|--------------|
| `dockerfile`, `lockfiles` | a repo image built **on your machine** from the lockfiles at the base commit; tag = hash of lockfiles + Dockerfile + base image, so a dependency change on base asks for a rebuild instead of running stale |
| `build_secrets` | credentials for private dependencies at build time only (`{"env": NAME}` or `{"command": [...]}`), passed to BuildKit by env var name; never in a layer, never in a worker |
| `base` | default `--base` (e.g. `origin/staging`) |
| `setup` | shell lines run in `/workspace` before every task (e.g. link the baked `node_modules`) |
| `env`, `extra_domains` | environment for the workers; extra HTTPS hosts for the firewall |
| `services`, `service_stages` | containers (Postgres, Redis, ...) on a private network per task, reachable by name; the firewall admits exactly those name:port pairs; their memory counts in the budget; removed with the task |
| `prompt_notes` | appended to the spec, build and verify prompts |
| `checks` | run by the check stage after the spec's Done-when |
| `notes` | for people: why the config is the way it is |

```sh
bin/factory image tag   myrepo --repo ~/code/myrepo     # which image a ticket would need
bin/factory image build myrepo --repo ~/code/myrepo     # build it (its build_secrets must be available)
bin/factory submit ENG-123 --repo ~/code/myrepo --title "..." --spec spec.md   # base from the config
```

`submit` refuses a ticket whose image is not built and prints the build command.

Configs live in `config/repos/`, which is git-ignored apart from its README: they name private
repositories and registries. `tests/fixtures/repos/fixture.json` is a committed example.

Measured 2026-12-08 on a private Python + Next.js monorepo with two private dependencies and
Postgres, Redis and DynamoDB: repo image 4.58 GB (8.79 GB before the `chown -R` layer was
removed); a fake-agent ticket ran build → check → verify with all three services attached; the
check ran 33 integration tests against them with 0 skipped, a Jest test and the lint check, peak
319 MiB; nothing left behind; a scan of the image found neither build token in any file or
layer. Not measured yet: a real model's memory, or a full test suite. A task with those services
reserves its profile plus 1.4 GiB, so on a 6.7 GiB budget only one runs at a time.

### After the PR merges: `factory prune`

The driver never hears about a merge, so approval can't clean up the branch. While tickets run,
each clone is deleted as soon as its task finishes (a failed build's clone is kept until it is rejected). `prune` handles what is left:

| ticket | what prune does |
|--------|-----------------|
| approved, and its branch is now in the base | marks it `merged`, deletes the **local** branch |
| merged or rejected, older than `--keep-days` (7) | deletes its run folder except `brief.md`, `spec.md`, `report.md`; notes this in the report |
| rejected | branch kept unless `--rejected-branches` (the log prints the commit to recover it) |
| anything else (needs a human, running) | untouched |

It also removes stopped or orphaned containers launched from this state root (other state
roots' containers are left alone).

- **Which base:** `origin/HEAD`, else `origin/main` / `origin/master`, else the ticket's base
  ref, else local `main` / `master`; `--into REF` overrides. It fetches origin first
  (`--no-fetch` to skip).
- **How "merged" is decided:** merge commit (ancestry), squash (a probe commit of the branch's
  tree compared with `git cherry`; leaves one unreferenced object for `git gc`), or rebase
  (every commit has an equivalent). Commits pushed after approval count if the local branch is
  an ancestor of `origin/<branch>` and that was merged.
- **Never deleted:** a branch checked out in any worktree, a branch that moved since it was
  checked (compare-and-delete), and the remote branch (GitHub or you delete that).
- **Known miss:** review fixes pushed from elsewhere *and* the remote branch auto-deleted on
  merge: the local tip no longer matches the squash, so the ticket stays `approved`. Delete
  the branch by hand.

### Memory

Docker limits are ceilings, not reservations, so the driver reserves memory itself. A task
launches only when **both** hold: fewer than `max_concurrent` containers are running, and its
profile's limit fits in the budget left by running tasks. The budget is Docker's memory minus
`memory_headroom` (6.7 GiB on this Mac, measured 2026-12-08), or `memory_budget` if set.

| running | can start | why |
|---------|-----------|-----|
| heavy (4 GiB) | standard (2.5 GiB) | 6.5 ≤ 6.7 |
| heavy (4 GiB) | heavy (4 GiB) | **waits**: 8 > 6.7 |
| — | anything over 6.7 GiB | never fits: needs a human |

The queue is strict first-in-first-out: a waiting heavy task is not overtaken by smaller ones,
so it can't be starved. Every task records its peak memory (cgroup `memory.peak`); the run
log shows it against the limit, which is the data for resizing the profiles.

Disk: a task's clone is deleted as soon as the task is reaped, except a build the agent
failed (kept for debugging). Auto-approval or rejecting removes the rest. Logs,
prompts and outputs are always kept. Builds that passed are safe to delete because their
commits are already on the ticket branch.

State lives in `state/factory.db`; each task's clone, prompt, outputs and logs in
`runs/<ticket>/<task>/`. Workers never touch your repo: the driver fetches their commits
onto the ticket branch (`factory/<ticket>` or `--branch`). Ctrl-C is safe: containers keep
running and the next `factory run` picks them up.

Real runs need `ANTHROPIC_API_KEY` exported; the driver refuses to launch without it.

### Tests

CI (`.github/workflows/ci.yml`) runs on every pull request and on `main`: pre-commit
(ruff, ruff-format, shellcheck, file checks), unit tests on Python 3.10 and 3.14, and the
worker image build + selftest + end-to-end run on Linux. The e2e job keeps reports and
logs as a build artifact for 7 days.

```sh
python3 -m unittest discover -s tests -t .          # parser, loaders, cross-checks
tests/e2e.sh /tmp/factory-e2e                        # 7 tickets, 2 slots, fake agent, no model calls
tests/e2e_prune.sh /tmp/factory-e2e                  # then: squash-merge one on an origin, prune, 12 checks
tests/e2e_services.sh /tmp/factory-svc               # repo config with a Redis service, 9 checks
```

The e2e runs 7 tickets on 2 slots and ends with 14 pass/fail assertions. It covers: spec stage
(no gates), verification catching a bug the agent's own tests missed, a ticket that never
passes, OOM re-queued on heavy, OOM on heavy stopping at a human, a task surviving an OOM kill,
an overclaiming agent report, the memory budget never being exceeded, and clone cleanup.

## Executor image (`factory-worker`)

One container per task. Claude Code runs headless as a non-root user behind a
default-deny egress firewall.

```sh
make build      # build factory-worker:0.3.0
make selftest   # prove the isolation properties (no model calls)
make shell      # interactive shell as the worker, firewall on
PROFILE=heavy make selftest
```

### Profiles (`config/executors.json`)

| profile  | cpus | memory | pids | for |
|----------|------|--------|------|-----|
| standard | 2    | 2.5 GB | 512  | build: edit, unit tests, lint, typecheck |
| heavy    | 2    | 4 GB   | 1024 | verify: Playwright/Chromium, big TS builds |

`max_concurrent` is 2 for the current 7.65 GB Docker VM (measured 2026-12-08).
Raise to 5 after giving Docker ~14 GB. Memory and swap are set equal so a task
that exceeds its limit is killed (exit 137), never left thrashing.

### Run contract

| mount / env           | meaning |
|-----------------------|---------|
| `/workspace` (rw)     | the task's own clone |
| `/task/prompt.md` (ro)| the task prompt |
| `/out` (rw)           | `result.json`, `stderr.log`, `exit_code`, stage outputs |
| `ANTHROPIC_API_KEY`   | the **only** secret a run receives |
| `TASK_MODEL`, `TASK_MAX_TURNS` | optional |
| `FACTORY_EXTRA_DOMAINS` | extra HTTPS hosts for this task, comma separated |

### Security model

- Starts as root only to install the firewall, then `setpriv` drops to `worker`
  with zero capabilities and `no-new-privs`. The worker cannot change the rules.
- Egress: HTTPS to `allowlist.txt` hosts only; DNS only to the configured
  resolver; IPv6 denied. Everything else is rejected.
- **Fails closed**: without `NET_ADMIN` the firewall cannot install and the
  container exits 1 before any task runs (verified 2026-12-08).
- No git push token, cloud keys or DB URLs. The driver pushes and opens PRs.

### Known gaps (not fixed yet)

| gap | risk | planned fix |
|-----|------|-------------|
| DNS goes to Docker's resolver, which forwards any name upstream | data could leave via DNS queries | local DNS proxy answering allowlisted names only |
| Allowlist is resolved to IPs once, at start | shared CDN IPs admit other sites; IP rotation can break a long task | SNI-filtering proxy |
| No cross-model (Codex) review stage yet | reports say so | add a review stage on the Azure credits |
| Generic base: no repo dependencies | tests can't run for a real repo yet | per-repo image `FROM factory-worker` |
| Harness (skills, hooks, CLAUDE.md) not inside | workers don't follow house rules | mount a curated, network-free `~/.claude` read-only |
