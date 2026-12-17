# Home Profile

## Git Workflow

- Create a feature branch before editing; never commit directly to the default branch.
- Use `feat/short-description` or `fix/short-description` when the repository has no stricter convention.
- Never rewrite pushed history or force-push.
- Commit completed work on the branch automatically — do not ask for confirmation.
- Once the work is complete and committed, run the proof and review loop (see Criteria, Review, and
  Proof), push, open the PR, and hand over the evidence, without waiting for a manual test. This
  replaces the shared rule to stop for one, except in step-by-step mode. The user decides from the
  evidence, not by reading the diff. In a repository the user does not own, such as a client's, hand
  over the evidence first and ask before pushing or opening the PR.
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

- Before building, write down the criteria the result must meet: the spec's or plan's acceptance
  criteria, or the request restated as a few checkable statements (one is enough for a small change).
  Quote the request word for word above them, with any secret in it replaced by `REDACTED`, and show
  both to the user in the first update. When the user adds or changes a requirement later, add their
  words to the quote and update the criteria. Do not weaken or drop a criterion without asking.
- Before opening any PR, pick its review level from what happens if the change is wrong and how hard
  that is to undo, not from its line count. Undoing means reversing the effect, not only reverting
  the commit. If two levels fit, take the higher one when a mistake could do lasting harm to users,
  data, security, or the rules agents work under, or when you cannot tell; otherwise take the lower.
  Judge a change that records something already applied live by what it did live. Never open the PR
  before that level's review and proof are done. State the level and why right after the PR
  description's opening sentences.
  - **Quick**: only docs, comments, assets, generated reports, text a script prints only for people, a
    version number whose change triggers no release, and small declarative config. Infrastructure
    config needs a plan or dry run that shows no destroy or replace; other config needs a validator
    or dry run where one exists. Reread the diff, check statements about how something works against
    the code, check instruction files for conflicts with existing rules, and run the repository's
    checks. No review agents and no separate proof.
  - **Standard** (the default, and the lowest level for any other change to code or scripts):
    features, bug fixes, refactors, dependency upgrades, copy the public reads, and runbooks whose
    steps touch live systems or data. Proof, then one independent review at medium effort, or low
    effort for a fix of a few lines.
  - **Deep**: the change alters how one of these behaves, not merely code that runs near it:
    sign-in, permissions, secrets, cryptography, networking or firewalls, DNS or mail delivery,
    deletion or migration of data (runbook steps included), destroying or replacing live
    infrastructure, the triggers, permissions, credentials, third-party code, gates, or publishing
    steps of CI and deploy pipelines, a shipped app's launch path or the format of the data it
    stores on devices, untrusted input that reaches a model, or agent instructions, hooks, or
    settings that govern review, approval, deploys, or safety. Proof run by a clean-context agent,
    then two independent reviews, by different models where possible. The PR says how to undo the
    change.
- An independent review is done by an agent that did not write the change and has not seen the
  conversation. At least one reviewer also judges whether the criteria cover the quoted request,
  whether the evidence proves each criterion, and whether the level is high enough.
- Proof means running the change, not only reading it or passing its tests. Exercise the case it was
  made for, the failure it guards against, and the ordinary use around it that should still work.
  - For a filter, hook, gate, or parser, also replay real past inputs through the old and new
    versions when they exist, without printing any secrets they hold.
  - For a change that only takes effect live, proof before the merge is the plan, dry run,
    validator, or a non-production environment. Never change the live system to get it; read-only
    checks are fine, and are the proof for a change that is already live. The PR names the check to
    run after the deploy.
  - For public copy, check every claim against the product. For a runbook, run the read-only steps
    and dry-run the rest.
  - Cover every starting criterion, and report any deviation from the plan or spec.
  - Proof is done when everything that can safely run before the merge has run. The PR's evidence
    section lists what was run and what was not.
- Raise the level when a review or proof confirms a serious problem (data loss, a security hole, a
  broken main path), when the fixes rewrite much of the change, or when later commits call for it,
  even after the PR opens. Then run the new level's review and proof on the whole diff.
- Reviews loop until no correctness, security, or criteria problem is open. The first review is round
  one. After each round, fix the confirmed findings and commit, rerun the proof those fixes could
  affect (at Deep, the clean-context agent reruns it), update the criteria table, and check again,
  which is the next round: reread the fixes yourself at Quick, and at Standard when they change only
  a few lines; otherwise give them to one independent reviewer. Style suggestions never need another
  round. When rounds keep finding problems, simplify the design instead of adding patches.
- Stop the loop early, and ask, when the same problem has survived three fixes or when five rounds
  have not cleared everything; raising the level does not restart the count. Hand over what is open,
  marked not met, with a recommended next step, and do not push or open the PR until the user
  answers. Never present work as finished while a problem is open.
- The loop never overrides a rule that requires asking first: one-way doors, deleting files, public
  interfaces, and the rest of Ask for direction still apply to review fixes. Also ask when a fix
  would change a criterion.
- Commits that add new work after the review are not fixes: review and prove them at the PR's level
  before the merge.
- Put a `## Criteria` table in every PR, after `## Needs your call`. For each criterion, give how it
  was checked and what was observed (command and result, before and after, or a screenshot). Mark it
  met, not met, or needs the user. Never mark one met from reading the code alone if it could have
  been run. For one that needs the user's eyes, account, or device, give the exact steps.
- Repeat the table in the hand-over message, under the quoted request, with the number of rounds and
  one line on any findings declined. Keep the quote out of the PR, and leave private details (names,
  customer data, incidents, hosts, secrets) out of its criteria and evidence; say in the hand-over
  what was left out.

## Planned Work

When a spec in `docs/specs/` and a reviewed plan exist and the user has approved the plan, carry
the plan out without stopping between milestones. Implement, test, and iterate until the checks
pass; run the review loop and proof that the whole diff's level calls for; push the branch and open
the PR; then hand over the evidence. In a repository the user does not own, approving the plan does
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
