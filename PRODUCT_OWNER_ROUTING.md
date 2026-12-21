# Product-owner engine routing

All interactive, timer, mail, standup and goal-session entrypoints call
`scripts/claude_product_owner.py`.

Every product owner uses Codex GPT-6.3 Astra (`gpt-6.3-astra`) with effort
`high`, as agreed in task 1850. This routing takes precedence
over legacy `--force-claude` and `--force-codex` compatibility flags: both
`claude-pm` and `codex-pm` run the same Codex owner.

Routing does not call the Anthropic usage endpoint or Claude authorization
recovery. `--status` reports the Claude observation as `not_requested` and
retains the latest observed Codex budget without inventing a remainder.
`--select` prints the model; `--show-command` prints the selected argv.

An interactive entry starts with no first message and waits for a request: no
model call and no tool call happen before the user speaks. Words after the
command name become that first message, which is how an automatic caller hands
over one concrete instruction. The portfolio overview that every session used to
begin with is now the `portfolio-overview` skill, run on request. The previous
start is kept for the transition: `scripts/codex-pm-v1` sets
`PRODUCT_OWNER_STARTUP_OVERVIEW=1`, and the same variable in the installation's
environment restores the overview for every interactive entry at once.

The existing Codex interactive and print execution paths are reused. Print
callers receive only model output on stdout and routing diagnostics on stderr.
Print and mail calls start a fresh `codex exec`. Until 21.12.2026 they ran
`--ephemeral`, without persisting session rollout files; the flag is off until
the comparison of background letters of stage 6 (product v2) has its inputs,
and goes back after it. Interactive calls and explicit resumes retain persistence;
goal-session turns keep their separate session/resume command path.
If a thread tick receives a nonzero engine exit, it writes that exit code and
the full captured stderr and stdout to the existing service journal. It sends
no wake-failure email. An engine failure and a goal post-check refusal are
separate observations; a quiet mailbox alone does not prove an engine recovered.
Legacy Claude-shaped print arguments continue through that same translation.
The Claude quota helpers remain available for their direct callers but are not
part of the product-owner launch path.

Companion defaults Codex authors to GPT-6.2 Sol (`gpt-6.2-sol`) at effort
`high`. Independent review temporarily uses Codex Astra (`gpt-6-astra`) at
effort `high` in a fresh read-only session under `isolated_same_provider`,
following the user's October 1 instruction. Old author
bindings require ordinary author re-admission; previous records are preserved.
