---
name: review-loop
description: Review, prove, and hand over finished work - pick the review level, run the change, get independent reviews, fix and recheck until clean, then write the PR and the criteria-and-evidence table. Use whenever work is complete and committed, before opening or updating any PR or telling the user work is done, however small the change. Not for reviewing someone else's PR on request.
---

# Review Loop

The user decides from evidence that the result meets the criteria set at the start, not by reading the
diff. The global rules' Approval Gates say what needs the user's approval. Nothing here overrides them: a
gated action still means asking first, including for a review fix.

Work in this order: level, proof, reviews, fixes and rechecks, the PR, the merge and deploy where the
gates allow them, then the hand-over. Never open the PR before the level's proof and reviews are done.

## 1. Pick the level

Judge what happens if the change is wrong and how hard that is to undo, not its line count. Undoing
means reversing the effect, not only reverting the commit. If two levels fit, take the higher one when
a mistake could do lasting harm to users, data, security, or the rules agents work under, or when you
cannot tell; otherwise take the lower. Judge a change that records something already applied live by
what it did live.

- **Quick**: only docs, comments, assets, generated reports, text a script prints only for people, a
  version number whose change triggers no release, and small declarative config. Infrastructure config
  needs a plan or dry run that shows no destroy or replace; other config needs a validator or dry run
  where one exists. Reread the diff, check statements about how something works against the code, check
  instruction files for conflicts with existing rules, and run the repository's checks. No review
  agents and no separate proof, with one exception: to merge a Quick change without asking, unless it
  is only docs, comments, or assets that trigger no deploy (agent rules, skills, hooks, settings, and
  runbooks for live systems never count as that), first have one independent reviewer at low effort
  confirm that Quick is the right level.
- **Standard** (the default, and the lowest level for any other change to code or scripts): features,
  bug fixes, refactors, dependency upgrades, copy the public reads, and runbooks whose steps touch live
  systems or data. Proof, then two independent reviews in parallel, one focused on correctness at
  medium effort and one on security and the criteria. A fix of a few lines needs only the correctness
  one, at low effort.
- **Deep**: the change alters how one of these behaves, not merely code that runs near it: sign-in,
  permissions, secrets, cryptography, networking or firewalls, DNS or mail delivery, deletion or
  migration of data (runbook steps included), destroying or replacing live infrastructure, the
  triggers, permissions, credentials, third-party code, gates, or publishing steps of CI and deploy
  pipelines, a shipped app's launch path or the format of the data it stores on devices, untrusted
  input that reaches a model, or agent instructions, hooks, or settings that govern review, approval,
  deploys, or safety. Proof run by a clean-context agent, then two independent reviews, by different
  models where possible. The PR says how to undo the change.

Raise the level when a review or proof confirms a serious problem (data loss, a security hole, a broken
main path), when the fixes rewrite much of the change, or when later commits call for it, even after the
PR opens. Then run the new level's proof and reviews on the whole diff. Commits that add new work after
the review are not fixes: prove and review them at the PR's level before the merge.

## 2. Prove it works

Proof means running the change, not only reading it or passing its tests. Exercise the case it was made
for, the failure it guards against, and the ordinary use around it that should still work. At Deep, a
clean-context agent runs the proof instead of you (section 3 says how).

- For a filter, hook, gate, or parser, also replay real past inputs through the old and new versions
  when they exist, without printing any secrets they hold.
- For a change that only takes effect live, proof before the merge is the plan, dry run, validator, or a
  non-production environment. Never change the live system to get it. Read-only checks are fine, and are
  the proof for a change that is already live. The PR names the check to run after the deploy.
- For public copy, check every claim against the product. For a runbook, run the read-only steps and
  dry-run the rest.
- Cover every criterion, and report any deviation from the plan or spec.
- Proof is done when everything that can safely run before the merge has run.

### Keep scratch small

Proof and review runs leave clones, build output, and dependency folders in the session's scratch or
temp directory, and a day of them can fill the disk.

- To compare versions, reuse one checkout: switch it, or add one `git worktree add --detach` and
  take it away with `git worktree remove` when the proof is done (`--force` if build output is
  left in it). A worktree left on a named branch keeps that branch locked after its folder is
  swept, until `git worktree prune`. Do not clone again for each run or each round.
- Once the criteria table holds the evidence from a round, delete the clones, build output, and
  dependency folders this work created in scratch. Keep the small files the hand-over cites, such as
  logs and screenshots.
- In Claude Code, delete them with `~/.claude/hooks/sweep-scratch.py --clear <path>...`. It deletes
  only inside a Claude Code scratchpad and refuses any other path, so it needs no confirmation.
- Anywhere else, files you created yourself in the session's own scratch or temp directory need no
  confirmation, but `rm -rf` still needs approval.
- Delete only what this work created. Never clear another session's scratch.
- Tell every agent you start to do the same before it reports.

## 3. Get independent reviews

An independent review is done by an agent that did not write the change and has not seen the
conversation. Give it the quoted request (secrets redacted), the criteria, the chosen level, the diff
range, the plan or spec path if there is one, and the evidence, and nothing else from the conversation.
It reports bugs, design issues, and deviations from the plan, and makes no edits. Every reviewer except
Codex, which sees only the code, also judges whether the criteria cover the quoted request, whether the evidence proves each criterion,
and whether the level is high enough.

Commit the work first. Fetch, and compare against the remote copy of the branch the PR will target
(`<PR base>`, such as `origin/main`, or the local branch if there is no remote), so that every reviewer sees
the same diff.

### In Claude Code

- Reviewers are fresh subagents on Opus, with `model: "opus"` set, even when the session runs on a
  stronger model. Running `/code-review` in the session that wrote the change is not an independent
  review. `/code-review` works on the session's own directory, so the reviewer checks that it covered
  the right repository and diff. If it did not, the reviewer discards its results and reads the diff by
  hand at the same depth.
- Run `/simplify` only when the diff adds a lot of new code or a new abstraction. Run it, and commit its
  edits, before the proof and the reviews. When the session runs above Opus, have an Opus subagent run
  it, since its own agents may run on the session's model.
- **Quick**: no subagents, `/code-review`, or `/simplify`, apart from the reviewer that confirms the
  level before a merge without asking (section 1). It reads the diff by hand.
- **Standard**: run the proof yourself, then send the evidence to two reviewers in parallel and triage
  their findings together. One focuses on correctness and is told to run
  `/code-review medium <PR base>...HEAD` as part of its review. The other reads the diff by hand for
  security and privacy problems and for whether the criteria and evidence cover the request. For a fix
  of a few lines, send only the first, told to run `/code-review low <PR base>...HEAD`.
- **Deep**: run the `verifier` agent first, for the proof. Give it the same inputs, the ordinary uses to
  exercise, and the limits on live systems, and tell it the diff range replaces its own search for a base
  branch. The criteria table uses its results, not yours, except for checks that need a browser or
  simulator, which it does not have: run those yourself and label them as yours. Then run these in
  parallel and triage the results together:
  - One reviewer, told to run `/code-review high <PR base>...HEAD` as part of its review.
  - Codex, in the first round at Deep only, in the background, with the output sent to a scratch file:
    `codex -s read-only -m gpt-6.3-astra -c model_reasoning_effort='"high"' review --base <PR base>`.
    Always name the model, because Codex's configured default is a faster, weaker one. The findings follow the last `codex` line
    of the output. Never send Codex code from a repository the user does not own. There, or if Codex fails
    or is out of quota, use a second reviewer without `/code-review` and say so in the PR.
    Run Codex once per change, however many rounds follow: each run takes a large share of its 5-hour
    limit. A change raised to Deep later gets its one run then. Rechecks of fixes go to one Opus
    reviewer (section 5). Where the full Deep reviews run again, such as for new work added later, a
    second Opus reviewer without `/code-review` takes Codex's place.

### In any other agent

Give each review, and the proof at Deep, to a fresh agent or session with the same inputs. If you cannot
start one, do the review yourself, do not call it independent, and mark the independent review as not done
in the hand-over. Without an independent review, do not merge without asking, apart from the docs-only
change section 7 exempts.

## 4. Triage the findings

Try to reproduce a serious finding before acting on it. If that cannot be done safely, check it against the
code, plan output, or documentation, and escalate it if it is still in doubt. Sort every finding, whoever
raised it, into one of three outcomes:

- **Fix**: mechanical and reversible. Apply it without mention.
- **Note**: applied, but a reviewer would want to know. One line in the PR description.
- **Escalate**: a choice that materially affects product behavior, public interfaces, compatibility,
  security or privacy, data-loss risk, cost above the global rules' limit, or architecture that would be
  expensive to reverse; a security or privacy tradeoff accepted rather than fixed; anything that could not
  be verified; and every correctness, security, privacy, data-loss, criteria, or plan-deviation finding you
  would reject or only partly apply. The same holds for such a choice made while building, before any
  review. An escalation holds the merge, not the work: take the option you would recommend and carry on.

Never drop a finding silently. The author does not get the last word on a finding of those kinds against its
own work: rejecting one is an escalation. List every other declined finding, with the reason, under the PR's
detailed changes.

## 5. Fix and recheck until clean

Loop until no correctness, security, or criteria problem is open. The first review is round one. After each
round:

1. Fix the confirmed findings and commit.
2. Rerun the proof those fixes could affect. At Deep, the clean-context agent reruns it.
3. Update the criteria table.
4. Check the fixes; this is the next round. Reread them yourself at Quick, and at Standard when they change
   only a few lines. Otherwise give them to one independent reviewer; at Standard, give it the focus of
   the findings the fixes address (both focuses, if they span both).

Style suggestions never need another round. When rounds keep finding problems, simplify the design instead of
adding patches. Ask when a fix would change a criterion.

Stop early, and ask, when the same problem has survived three fixes or when five rounds have not cleared
everything. Raising the level does not restart the count. Hand over what is open, marked not met, with a
recommended next step, and do not push or open the PR until the user answers. Never present work as finished
while a problem is open.

## 6. Write the PR

Follow the global rules for PR descriptions, with these parts in this order after the opening sentences:

1. The review level and why.
2. `## Needs your call`: at most three escalations, most important first. Each stands alone with what it is,
   why it matters, the options, and a recommendation, checked against the code before it is written. More than
   three means the PR is too big or the plan missed something; say that instead of padding the list. With
   nothing to escalate, write `Nothing. Safe to review at skim depth.` Every PR has this section. A diff that
   touches sign-in, permissions, secrets, cryptography, deletion of user data, or untrusted input that reaches a
   model gets at least one item naming that area and what to look at, even when every reviewer passed it. A
   level that a reviewer later judges too low is an escalation.
3. `## Criteria`: a table with, for each criterion, how it was checked and what was observed (command and
   result, before and after, or a screenshot), marked met, not met, or needs the user. Never mark one met from
   reading the code alone if it could have been run. For one that needs the user's eyes, account, or device,
   give the exact steps.
4. `## Decisions made`: one line for each reversible choice taken without asking that a reviewer would
   want to know about. Leave the section out when there are none.

The evidence section lists what was run and what was not. Keep the quoted request out of the PR, and leave
private details (names, customer data, incidents, hosts, secrets) out of its criteria and evidence.

## 7. Merge and deploy

Merge without asking only when every one of these holds. Otherwise stop at the PR and name the condition
that held it.

- The global rules allow merging without asking, and the repository is one the user owns.
- An independent reviewer has confirmed the level is Quick or Standard and has seen the PR's last commit. A
  fix you only reread yourself needs a reviewer's recheck before this merge. Your own choice of level does
  not count, and a Deep change always waits for the user.
- No reviewer is needed for a Quick change of only docs, comments, or assets that trigger no deploy. Agent
  rules, skills, hooks, settings, and runbooks for live systems never count as that.
- No correctness, security, or criteria problem is open, the commits on the PR are the ones that were
  proved and reviewed, and the PR still targets the base branch it was reviewed against.
- CI is green on the PR's last commit. Where the repository has no CI, its own check command passes on
  that commit.
- `## Needs your call` holds no escalation: it reads `Nothing. Safe to review at skim depth.`

Then run `gh pr merge <number> --squash --delete-branch --match-head-commit <sha>` with the SHA that was
proved and reviewed. If the head has moved, the merge fails: review what was added before trying again. If
the merge itself deploys, the deploy must be allowed too: run its preview before the merge, from the
reviewed head once it holds the current default branch.

Before deploying, confirm that the PR shows as merged and that the local default branch holds its commit: a
merge queue only queues the PR. Deploy after the merge only when the global rules allow it: the checkout
is clean and up to date, the tool's preview shows this change and nothing else going live, with no destroy
or replace, and the PR names the check to run after the deploy and a rollback that restores data and state.
Without a named check, ask. Run it after the deploy. If it fails, roll back, open a PR that reverts the
change, and report; roll back only while this deploy is still what is live, and ask if something else has
gone live since. Add what was merged, what was deployed, and the result of that check to the criteria
table.

## 8. Hand over

First clear scratch as section 2 says, so nothing but the cited evidence is left behind.

Tell the user, in this order: what is open or needs their decision, what was merged and deployed, the
decisions made without asking, the criteria table under the quoted request, the number of rounds, one line on
each finding declined, and anything left out of the PR for privacy.
