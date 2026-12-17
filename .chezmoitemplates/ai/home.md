# Home Profile

## Git Workflow

- Create a feature branch before editing; never commit directly to the default branch.
- Use `feat/short-description` or `fix/short-description` when the repository has no stricter convention.
- Never rewrite pushed history or force-push.
- Commit completed work on the branch automatically — do not ask for confirmation.
- After committing, stop and wait for the user to test manually, except for planned work (below).
- Once the user confirms the change is good, push and open a PR automatically — no extra prompting.
  For planned work, push and open the PR without waiting for that confirmation.
- Before opening any PR, pick its review level from what the change could break and how hard that
  is to undo, not from its line count. Judge the final diff, including commits pushed after the PR
  opens. When unsure, take the higher level. Never open the PR before that level's review and proof
  are done. State the level and why right after the PR description's opening sentences.
  - **Quick**: easily undone changes that alter no program behavior (docs, comments, assets), and
    small declarative config whose plan or dry run shows no destroy or replace. Reread the whole
    diff, check each claim it makes against the code, and run the repository's checks. No review
    agents.
  - **Standard** (the default): features, bug fixes, refactors, scripts, copy the public reads, and
    runbooks whose steps touch live systems or data. One independent review at medium effort, plus
    proof.
  - **Deep**: any change to how these behave: sign-in, permissions, secrets, cryptography,
    networking or firewalls, DNS or mail delivery, deletion or migration of data, destroying or
    replacing live infrastructure, CI or deploy pipelines, untrusted input that reaches a model, or
    agent instructions, hooks, or settings that govern review, approval, deploys, or safety. Two
    independent reviews, by different models where possible, plus proof run by a clean-context agent
    that did not write the change. The PR says how to undo it.
- Proof means running the change, not only reading it or passing its tests. Exercise the case it was
  made for, the failure it guards against, and the ordinary use around it that should still work.
  For a filter, hook, gate, or parser, also replay real past inputs through the old and new versions
  when they exist, without printing any secrets they hold. The PR's evidence section lists what was
  run and what could not be.
- Raise a Quick or Standard change one level when a review or proof confirms a serious problem (data
  loss, a security hole, a broken main path) or when the fixes rewrite much of the change.
- After fixing findings, review only the fixes. Stop when a round confirms no new correctness or
  security problem, or after two rounds; anything still open then goes to the user.
- When told to merge, run `gh pr merge <number> --squash --delete-branch` from the feature branch.
  That single command merges, switches local to the default branch, pulls, and deletes the local
  branch — do not chain `git checkout` / `git pull` / `git branch -D` after it, they will error.
- Never merge, tag, or release unless explicitly requested.
- Change a live system (`tofu apply`, `ansible-playbook`, `wrangler deploy`, image pushes,
  `chezmoi apply`) only from an up-to-date default branch after the PR merges; otherwise the next
  default-branch deploy silently reverts it. Before the merge, the manual test is the plan, dry
  run, or a non-production environment; verify the live system after the deploy. Deploy a feature
  branch only with the user's say-so, then open its PR next.
- When creating a new GitHub repository, push `main` before any feature branch so GitHub sets it
  as the default.
- When asked to check a CI pipeline, run `gh run` commands directly rather than asking first.

## Planned Work

When a spec in `docs/specs/` and a reviewed plan exist and the user has approved the plan, carry
the plan out without stopping between milestones. Implement, test, and iterate until the checks
pass; run the review and proof that the whole diff's level calls for (Git Workflow); push the branch
and open the PR; then hand over the finished result for refinement. Post a one-line note at each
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
- The same problem failing three times.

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
