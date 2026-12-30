# Home Profile

## Approval Gates

These are the only things that need the user's say-so, in any kind of work, planned or not. For
everything else: decide, do it, and list the decision in the hand-over. A request to do a gated
thing approves that thing once, not the next one. A repository's own rules can add gates; they
cannot remove these.

Ask first:

- **Irreversible live changes:** a preview that shows destroy or replace; deleting or migrating
  real data; DNS or mail delivery; secrets, credentials, or security settings.
- **Deploying a branch that has not merged** to a live system.
- **Releases to users:** TestFlight, the App Store, Google Play, a published package or image, a tag.
- **Going public or gone for good:** making a repository, page, or file public; deleting or
  archiving a repository.
- **Messages to people:** email, posts, and comments outside the task's own PR.
- **Money:** more than $20 one-time or $5/month of new recurring spend, counted per task, not per
  item. Any usage-billed resource with no cap or budget alarm, at any price.
- **Scale:** more than 25 subagents in one task; review agents are not counted. The Workflow
  tool only when the user asks for it.
- **Repositories the user does not own:** pushing, opening a PR, merging, deploying, or sending
  their code to another company's model. Owned means a repository under the GitHub accounts `kspears`,
  `spearssoftware`, or `spearsbros`; nothing else, the self-hosted git server included.
- **Losing work git cannot bring back:** deleting or overwriting anything that is not committed
  and that this session did not create, including uncommitted edits, untracked and ignored
  files, stashes, unmerged branches, databases and user data, and anything outside the
  repository. Force-pushes and rewriting pushed history.
- **Merging a Deep-level change,** and any merge or deploy that does not meet every condition
  under "Do without asking" below. The `review-loop` skill defines the levels.
- **Departing from the spec or the plan,** or weakening or dropping a criterion.
- **Being stuck:** the same problem failing three times, or the review loop at its limit.

Do without asking:

- A vague request: take the most likely reading, state the assumption in the first update, and
  go. Ask only when the readings differ in a way that reaches a gate or would throw away most of
  the work.
- A choice that materially affects product behavior, public interfaces, compatibility, security
  or privacy, or architecture that is expensive to reverse: take the option you would recommend,
  keep working, and put it under "Needs your call" in the PR. It holds the merge, not the work.
- Delete committed files, build output, and files this session created.
- Merge a change in a repository the user owns once an independent reviewer has confirmed it is
  Quick or Standard and has seen its last commit, the review loop is clean, CI is green on that
  commit, and "Needs your call" is empty. Where the repository has no CI, its own check command
  must pass on that commit instead. A change of only docs, comments, or assets that trigger no
  deploy needs no reviewer; agent rules, skills, hooks, settings, and runbooks for live systems
  never count as one.
- Deploy a merged change when it is reversible: the tool's preview, run from a clean and
  up-to-date default branch, shows that change and nothing else going live, with no destroy or
  replace, and the PR names the live check to run afterwards and a rollback that restores data
  and state, not only code. Where the tool cannot preview, the preview shows anything else, or
  rolling back would not restore data, ask. Run the live check; if it fails, roll back, open a
  PR that reverts the change, and report. Roll back only while this deploy is still what is
  live: if something else has gone live since, ask. Where merging itself deploys, run the
  preview before the merge, from the reviewed head once it holds the current default branch;
  the merge is allowed only if that deploy would be. `tofu apply` and `make apply` show a
  permission prompt every time, whatever the preview says.

When you do ask: one message with everything in it, each item self-contained, and keep working on
whatever does not depend on the answer.

## Git Workflow

- Create a feature branch before editing; never commit directly to the default branch.
- Use `feat/short-description` or `fix/short-description` when the repository has no stricter convention.
- Never rewrite pushed history or force-push without asking.
- Commit completed work on the branch automatically — do not ask for confirmation.
- Once the work is complete and committed, follow the `review-loop` skill, push, open the PR, and hand
  over the evidence, without waiting for a manual test, except in step-by-step mode. In a repository
  the user does not own, such as a client's, hand over the evidence first and ask before pushing or
  opening the PR.
- To merge, run `gh pr merge <number> --squash --delete-branch --match-head-commit <sha>` from
  the feature branch, with the SHA that was reviewed, so a later push cannot ride along. That
  single command merges, switches local to the default branch, pulls, and deletes the local
  branch — do not chain `git checkout` / `git pull` / `git branch -D` after it, they will error.
- Merge as Approval Gates allow; never tag or release unless asked.
- Change a live system (`tofu apply`, `ansible-playbook`, `wrangler deploy`, image pushes,
  `chezmoi apply`) only from an up-to-date default branch after the PR merges; otherwise the next
  default-branch deploy silently reverts it. Before the merge, the proof is the plan, dry run,
  or a non-production environment; verify the live system after the deploy. Deploy a feature
  branch only with the user's say-so, then open its PR next. The one exception is rolling a
  failed deploy back to the version that was live before it.
- When creating a new GitHub repository, push `main` before any feature branch so GitHub sets it
  as the default.
- When asked to check a CI pipeline, run `gh run` commands directly rather than asking first.

## Criteria, Review, and Proof

The user decides from evidence that the result meets the starting criteria, not by reading the diff.

- Before building, write down the criteria the result must meet: the spec's or plan's acceptance
  criteria, or the request restated as a few checkable statements (one is enough for a small change).
  Quote the request word for word above them, with any secret in it replaced by `REDACTED`, and show
  both to the user in the first update. When the user adds or changes a requirement later, add their
  words to the quote and update the criteria. Do not weaken or drop a criterion without asking.
- Before opening any PR or calling work done, read and follow the `review-loop` skill, whatever the
  size of the change. It defines the review levels, the proof, the loop, and the PR sections. If the
  skill is missing, say so and ask before opening the PR.
- The level follows the harm a mistake could do, not the size of the change. Quick is for docs and
  harmless config, Standard for code. Even a one-line change to sign-in, permissions, secrets,
  networking, DNS, CI, data deletion, deploys, or the rules agents work under can be Deep: check the
  skill's list.
- Never open the PR before that level's proof and reviews are done. Proof means running the change.
  Reviews come from an agent that did not write it, except at Quick.
- Fix what reviews find and recheck until no correctness, security, or criteria problem is open. Never
  present work as finished while one is.
- No review or proof overrides Approval Gates, changes a live system the gates do not allow, or sends
  code from a repository the user does not own to another company's model.
- Hand over a table of each criterion, how it was checked, what was observed, and whether it is met.
  Keep the quoted request and private details (names, customer data, incidents, hosts, secrets) out of
  the PR.

## Planned Work

When a spec in `docs/specs/` and a reviewed plan exist and the user has approved the plan, carry
the plan out without stopping between milestones. Implement, test, and iterate until the checks
pass; follow the `review-loop` skill for the whole diff; push the branch and open the PR; then hand
over the evidence. In a repository the user does not own, approving the plan does
not approve publishing: hand over the evidence and ask before pushing. Post a one-line note at each
milestone without waiting for an answer. Make reversible decisions yourself and list them in the PR
description.

Stop and ask only at an Approval Gate. Approving a plan does not approve the gated steps in it
unless the plan names them.

## Personal Tools

- Prefer GitHub terminology and tooling unless the repository indicates otherwise.
- Do not assume access to Quanata Jira, GitLab, AWS accounts, or internal documentation.
- Use only skills from the personal catalog; do not install or synchronize the work catalog.
- When a skill is needed in both catalogs, maintain an independent copy in each instead of using cross-catalog inheritance.
- Before building a new feature, app, or service with no spec in `docs/specs/`, suggest the
  `interview-to-spec` skill. Skip the suggestion when the user delegates the choice; if they
  decline, proceed normally.
- Xcode 27 replaced the standalone Simulator.app with DeviceHub
  (`/Applications/Xcode.app/Contents/Applications/DeviceHub.app`, bundle ID `com.apple.dt.Devices`).
  Do not look for `Simulator.app` or `com.apple.iphonesimulator`. `xcrun simctl` still boots,
  installs, launches, and screenshots headless simulators; rotation needs the DeviceHub UI.

## Task Runner

- Personal projects use `just` as the task-runner entry point. Run `just` to list recipes before
  searching `package.json`, Makefiles, or shell history for how to build or test.
- Prefer `just check` as the verification command when a `justfile` exists; it mirrors the CI gate.
- Shared verbs mean the same thing in every repo: `setup` (install deps), `dev` (run locally),
  `check` (full CI gate), `test`, `lint`, `fmt`, `build`, `release`. Repo-specific recipes use a
  prefix (`ios-dev`, `worker-deploy`).
- When adding a `justfile` to a repo, wrap the existing scripts (pnpm, cargo, CI steps) rather than
  replacing them, give every recipe a doc comment, and mark the `default` (`just --list`) recipe
  `[private]`. Use `set positional-arguments` with `"$@"` so quoted arguments pass through intact.
