# Work Profile

## Git Workflow

- Detect the repository's default branch; never assume `main` or `master`.
- Create a feature branch before editing unless already working on an existing MR or PR branch.
- Use `<TICKET-ID>-short-description` when a ticket exists; otherwise use descriptive kebab-case.
- Never amend a pushed commit, rebase shared history, or force-push.
- Merge the latest remote branch before pushing.
- Do not commit, push, create an MR or PR, or merge unless the user asks.
- Before pushing for review, run the repository's relevant quality checks and simplify review.
- Do not merge an MR or PR when asked only to create one.

## Work Tools

- Prefer the installed work skills for Jira, GitLab, AWS, incidents, and internal documentation.
- Use only skills from the company work catalog; do not install or synchronize the personal catalog.
- Treat the company AI Spellbook catalog as the source of truth for work skills.
- When a skill is needed in both catalogs, maintain an independent copy in each instead of using cross-catalog inheritance.
- Before building a new feature, app, or service with no existing spec, suggest the
  `interview-to-spec` skill. Skip the suggestion when the user delegates the choice; if they
  decline, proceed normally.

## Jira Tickets

- Structure ticket descriptions as Summary, Scope (in scope / out of scope), Dependencies, and
  Done when. This replaces the `jira-content-standards` description template.
- Never include a proposed change, implementation approach, or solution steps. Describe the
  problem, its boundaries, and the outcome; leave the how to the engineer and their agent.

## Personal Memory

- ATLAS (`forge` MCP `memory_*` tools) is cluster-hosted and read both by the deployed ATLAS
  assistant and by any agent with the `forge` MCP server configured.
- Save to ATLAS only when the fact is about Kevin personally (preferences, family, personal
  context) *and* the deployed assistant would reference it. The exception is short-term
  operational state with `expires_at` — ATLAS is the only store with expiry.
- Default to agent-native memory or rules files. Promote to ATLAS deliberately, not reflexively:
  every entry is a runtime cost for the assistant, not just session context.
- Query ATLAS before answering about Kevin's preferences, family, or ongoing situations.
