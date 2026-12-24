# qaEngineer

A **QA Engineer** agent, packaged as a protoAgent plugin bundle
([ADR 0078](https://github.com/protoLabsAI/protoAgent/blob/main/docs/adr/0078-fleet-pr-review-qa-tier.md),
Phase D) — an adversarial review panel that posts formal PASS / WARN / FAIL verdicts on
pull requests, with the deterministic machinery around it in code rather than in prompts.

```
python -m server plugin install https://github.com/protoLabsAI/qaEngineer
```

## What it assembles

| Member | Pin | Role |
|---|---|---|
| `workflows` (builtin) | core | the recipe engine the review panels run on |
| [github-plugin](https://github.com/protoLabsAI/github-plugin) | v0.12.0 | the verdict surface — formal Review API tools with CI-terminal + self-review guards inside the tools |
| [pr-reviewer-plugin](https://github.com/protoLabsAI/pr-reviewer-plugin) | v0.83.1 | the machinery — webhook chokepoint, structural trigger, panel dispatch, evidence grounding, convergence, approve-on-green sweep, the `QA panel` check run, on-demand summon, telemetry + eval |

Persona: [`SOUL.md`](./SOUL.md) (Vera — verdict system, three-layer verification, 80% bar,
self-restriction), also inlined in the manifest's `archetype.soul` so the new-agent picker
seeds it.

---

## Requirements

You need protoAgent 0.186.0 or newer (the floor of pr-reviewer-plugin). Four things must be true before a single review runs. Two of them fail **silently** if you
get them wrong, which is why they're first.

### 1. A GitHub App (the reviewer identity)

Reviews post as `<app>[bot]`, install per-repo, and are revocable. The plugin mints
installation tokens itself (`app_auth.py`) and refreshes them into the process env, so
every `gh`/`git` subprocess re-auths with no credential files on disk.

**Repository permissions:**

| Permission | Level | Used for |
|---|---|---|
| Pull requests | **Read & write** | post reviews, read diffs and files, dismiss our own stale blocks |
| Contents | **Read** | read files at the reviewed SHA (finders, evidence grounding), compare heads |
| Checks | **Read & write** | read CI state, publish the `QA panel` and `protoReview` check runs |
| Issues | **Read & write** | comment replies for the summon surface |
| Members / Metadata | **Read** | resolve the commenter's permission for an admin-gated summon |

**Webhook events — get these right or features vanish with no error:**

| Event | Needed for |
|---|---|
| **Pull request** | the review triggers: `opened`, `synchronize`, `reopened`, `ready_for_review` |
| **Issue comment** | `@vera review` / `pause` / `resume` / `help` |
| **Pull request review comment** | required by the summon health check; the webhook does not act on it yet, so put commands in the PR conversation |
| **Pull request review thread** | resolving a thread refreshes the check |
| **Check run** | **Re-run** on `protoReview`, and refreshing `QA panel` when CI completes |

> ⚠️ **This fails silently.** An App subscribed only to
> `pull_request` accepts the summon feature happily and then never delivers a single
> command — correct code, no event, no error anywhere. Verify with:
>
> ```
> GET /api/plugins/pr-reviewer/summon/health
> → {"missing": [], "summon_reachable": true}
> ```
>
> Subscribe only to what's above. Every other event still hits the public webhook route,
> gets HMAC-verified, and is dropped as noise.

**Webhook URL + secret:** point the App at `https://<host>/plugins/pr-reviewer/webhook`,
content type JSON, and set the same secret as `pr_reviewer.webhook_secret` (or
`PR_REVIEWER_WEBHOOK_SECRET`). **No secret configured ⇒ every delivery 403s** — fail
closed, never an open dispatch surface.

**Identity rule:** the App must not be an identity that *authors* PRs in the managed
repos. The dispatcher refuses to review its own PRs, but the cleanest guarantee is
separation.

### 2. Inference with enough context

The panel runs **five finders in parallel**, each receiving the PR diff plus file reads
plus prior-round context. In practice that's **~37k tokens per finder**.

- **Context window ≥ 64k** with real headroom. A 32k model does not fit and fails
  mid-review — we ran a backend at 32,768 *total* (prompt **plus** output) and every
  large-diff review exhausted the panel.
- **No aggressive TPM cap.** A free tier at 12,000 tokens/minute rejects a single finder
  outright.
- Routed through a gateway alias, so swapping models is a gateway edit rather than a code
  change. Model settings are host-scoped (ADR 0047) — **or** a native subscription lane
  (see below), which is not a gateway edit at all.

**Choosing a model.** A gateway model is the sustainable choice. A five-finder panel across many
repos can use up a subscription's 7-day quota in about two days, and then nothing is reviewed
until it resets. If you use a native sign-in (`anthropic-oauth`), keep `model.api_base` and a
gateway key set so the fallback still works. Set `model.name` and `model.provider` in the SAME
config POST: they are one decision (protoAgent#2623).

**Failover.** Set `routing.fallback_models` so a failing model does not stop reviews. It covers
errors only, not a slow model. protoAgent logs a warning and publishes a `model.fallback` event
when it switches (core 0.145.0; panel subagents since 0.148.0).

**Reviews are not cheap.** One structural review is nine LLM steps and 5–9 minutes of
wall clock. On a hosted frontier model that's roughly $0.12–0.15 each; on local inference
it's free but occupies the box.

### 3. Host tooling

`git`, `gh`, and `clawpatch` (`npm i -g @protolabsai/protopatch`) — the structural finder
shells out to protoPatch. A missing or slow `clawpatch` **degrades** the panel to four
finders with a Gap noted; it never fails the review.

### 4. Config

Set `github.write: true`. `pr_reviewer.repos` is optional: **empty means review any repo
the GitHub App installation covers** — installing the App on a repo is already an
explicit, revocable, audited grant, so an empty list isn't "review nothing," it's
"GitHub's installation picker is the only gate" (pr-reviewer-plugin#115). Set `repos`
only when you want to review a *subset* of the installed repos; when set, it's checked
*before* any GitHub call, so an unlisted repo never triggers a lookup on your
credentials.

Everything operator-tunable reads **config first, env as fallback**, and resolves **live**
— editing `repos` or flipping a kill switch takes effect without a restart. See the
[plugin README](https://github.com/protoLabsAI/pr-reviewer-plugin#config-env-fallbacks)
for the full table; the ones you'll reach for:

Set shadow mode and promotion owner in config (`pr_reviewer:`). Their env vars are never read,
because the bundle and plugin defaults always set the config keys.

| Knob | Default | Why you'd touch it |
|---|---|---|
| `pr_reviewer.shadow_mode` | `true` | every verdict posts as a COMMENT — the safe starting posture |
| `pr_reviewer.promotion_owner` | `false` | whether this seat owns approve-on-green |
| `PR_REVIEWER_REGATE` | `true` | stop *arming blocks* without demoting the whole seat — the lever when the panel emits false FAILs |
| `PR_REVIEWER_SUMMON` | `true` | the comment-command surface |
| `PR_REVIEWER_EVIDENCE_GROUNDING` | `true` | downgrade findings whose quoted code isn't in the file |

---

## Stages (operator-gated, data-earned)

1. **Shadow** *(shipped default)* — `shadow_mode: true`: every verdict posts as a COMMENT
   review alongside whatever already reviews those PRs. The plugin's eval
   (`GET /api/plugins/pr-reviewer/eval`, plus three-way comparison rows) accumulates the
   evidence.
2. **Second formal layer** — `shadow_mode: false` per repo: real PASS/WARN/FAIL verdicts,
   with approve-on-green promotion still owned by the incumbent (`promotion_owner: false`).
3. **Per-repo handover** — where the data shows this layer dominating on catch-rate and
   noise, grant `promotion_owner: true`. No program-level cutover date.

**Don't skip to hard branch protection.** Requiring the QA review to *approve* before
merge sounds like the natural end state and isn't: this panel has produced a
twice-confirmed hallucinated blocker, and the correct outcome was an adjudicated merge
past it. Gate rigidity must not outrun verdict reliability. If you want a merge-time
guard, require that a verdict **exists**, not that it approves.

## What the machinery does that the prompts can't

The model reviews; everything around the review is deterministic code. The parts worth
knowing because they change what lands on your PR:

- **In-diff confinement** — a finding on a file the PR didn't touch never reaches the verdict.
- **Evidence grounding** — a finding whose quoted code appears nowhere in the file at the
  reviewed SHA is downgraded to `uncertain` and cannot carry a FAIL. Fails open; nothing
  is ever dropped, only stripped of gating power.
- **Convergence** — from round 3, an all-minor WARN anchored entirely to lines that moved
  since the last review retires to PASS-with-notes, so a review loop has an exit.
- **Prior-finding dispositions** — a confirmed blocker/major must be accounted for
  (`fixed` / `open` / `refuted`) in the next round, or a standing block is held.
- **Fail-closed exhaustion** — a run with any failed panel step posts **nothing** and
  escalates. A partial panel never synthesizes a verdict.
- **Every guard reports its decision**, firing or declining, in telemetry.

## On-demand review

Repo admins can drive the panel from a PR comment (permission resolved server-side, never
from the payload):

| Command | Effect |
|---|---|
| `@vera review` | run the panel now — including on a head already reviewed, which is the point when you think a verdict was wrong |
| `@vera pause` / `resume` | stop/restore reviewing this PR on push; an explicit `review` still works while paused |
| `@vera help` | the verb list |

## Running it as a headless service

This repo's `Dockerfile` builds a headless image: stock protoAgent (base `protoagent:latest`,
last verified against `0.239.0`, the manifest's `verified_against`), Node.js and `clawpatch`,
the two bundle plugins at their pins, the seed config `deploy/vera.langgraph-config.yaml` and
`SOUL.md`. It runs with `PROTOAGENT_UI: none`. Expose the token-gated operator API and A2A only
on a private network. Only the webhook route needs to be reachable from GitHub.

Do not auto-update the container. Roll it on purpose, then run the smoke test.

Secrets, as environment variables: `OPENAI_API_KEY`, `A2A_AUTH_TOKEN`, `PROTOREVIEW_APP_ID`,
`PROTOREVIEW_APP_PRIVATE_KEY`, `PR_REVIEWER_WEBHOOK_SECRET`.

> **The config volume is seed-once.** The seed is copied on first boot only, so a seed edit
> reaches fresh instances and **not** a running one. Apply live changes with the operator API
> or in the config volume.

**Live config changes.** `POST /api/config` takes `{"config": {"pr_reviewer": {...}}}`. A
top-level section without the `config` wrapper is silently ignored. Keep the seed in step with
what you set live.

**Large diffs** may need more time. Raise `pr_reviewer.finder_timeout_s` and
`panel_attempt_timeout`; give the attempt at least the finder budget plus 900 seconds. The
ceiling is 4200 seconds. The seed file explains its own values.

**After a roll**, run `python3 scripts/smoke_replay.py --container <container>`. It picks a small
open PR in a managed repo, replays the full panel through the operator API (nothing is posted
to GitHub), and fails unless every lane ran for real.

### Switching model lanes

`scripts/vera_lane.py` switches a running instance between a local-model lane and a cloud lane.
Edit `LANES` in the script to name your own models.

```sh
python3 scripts/vera_lane.py status --container <container>
VERA_TOKEN=<A2A token> python3 scripts/vera_lane.py cloud --url http://your-host:7870 --json
```

The token comes from `VERA_TOKEN` (or `A2A_AUTH_TOKEN`), never from the command line. Exit 0
means the lane is live and the model answered, 1 means it is not, 2 means unreachable or bad
token. A lane is more than `model.name`: the structural engine and the base verifier use the
gateway, so the cloud lane also sets `pr_reviewer.model`. A panel already running finishes on
its old lane. The seed is not changed.

`check_card_drift.py` compares the live agent card with the seed. Always pass your own address:
`python3 scripts/check_card_drift.py --card-url http://your-host:7870/.well-known/agent-card.json`.

### The watchdogs

`scripts/vera-watchdog.sh` runs four checks from cron and posts failures to a Discord webhook
(`DISCORD_WEBHOOK_ALERTS`). Exit 1 (a verdict) and exit 2 (unreachable) are separate alarms.

| Mode | Check | Asks |
|---|---|---|
| `health` | `check_review_health.py` | is the gate still producing verdicts? (unreviewed or exhausted growth, completion rate, deep-lane fallbacks, structural lane unavailable or partial above 15% over 24 h) |
| `drift` | `check_card_drift.py` | does the live card still match the seed? |
| `fallback` | `check_model_fallback.py` | did it answer from its fallback model? |
| `oauth` | `check_oauth_health.py` | is the subscription sign-in still valid? (does nothing on a gateway lane) |

It alerts when a check starts failing, repeats every 24 h (`VERA_REALERT_HOURS`), and posts once
on recovery. `fallback` is the exception: each new failure is reported. The wrapper runs installed
copies in `~/.local/bin`, so a branch switch cannot disarm it. Install the scripts and
`vera_api.py` with the commands in the wrapper's header, and again after any change. The drift
mode calls the script without an address, so add `--card-url` to its cron line.

`python3 -m unittest discover tests` covers the attribution and verdict rules. CI runs it.

## Other orgs

The pins, seed, persona and scripts carry the reference setup's choices. Otherwise the bundle installs into
any protoAgent host, and the App/permissions/events above are the whole contract. A
multi-tenant hosted version — one App serving many orgs, each bringing their own inference
— is a different product with different problems (per-org secrets, budget isolation, noisy
neighbours on a shared panel). Self-hosting is the path of least resistance and is what
this repo documents.
