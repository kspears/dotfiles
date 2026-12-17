# Home Profile

## Git Workflow

- Create a feature branch before editing; never commit directly to the default branch.
- Use `feat/short-description` or `fix/short-description` when the repository has no stricter convention.
- Never rewrite pushed history or force-push.
- Commit completed work on the branch automatically — do not ask for confirmation.
- Once the work is complete and committed, follow the `review-loop` skill, push, open the PR, and hand
  over the evidence, without waiting for a manual test. This replaces the shared rule to stop for one,
  except in step-by-step mode. In a repository the user does not own, such as a client's, hand over the
  evidence first and ask before pushing or opening the PR.
- When told to merge, run `gh pr merge <number> --squash --delete-branch` from the feature branch.
  That single command merges, switches local to the default branch, pulls, and deletes the local
  branch — do not chain `git checkout` / `git pull` / `git branch -D` after it, they will error.
- Never merge, tag, or release unless explicitly requested.
- Change a live system (`tofu apply`, `ansible-playbook`, `wrangler deploy`, image pushes,
  `chezmoi apply`) only from an up-to-date default branch after the PR merges; otherwise the next
  default-branch deploy silently reverts it. Before the merge, the proof is the plan, dry run,
  or a non-production environment; verify the live system after the deploy. Deploy a feature
  branch only with the user's say-so, then open its PR next.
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
- No review or proof overrides a rule that requires asking first, changes a live system, or sends code
  from a repository the user does not own to another company's model.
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

Stop and ask only at a one-way door:

- Changing a live system or shared state: deploys, `tofu apply`, `ansible-playbook`,
  `wrangler deploy`, `chezmoi apply`, DNS, anything other people use.
- Merging to the default branch, tagging a release, or publishing an image or package. Merged
  `main` is what every deploy is made from.
- Deleting data that has no backup, or migrating real data.
- Secrets, credentials, security settings, money, or messages sent to anyone.
- Departing from a decision in the spec or from the plan's scope.
- The same problem failing three times, or the review loop reaching its limit.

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
