---
name: release-check
description: Check whether a merge into a shared branch, a push, a release, a deployment or a restart is ready, and afterwards whether it did what it should. Use before any of these when other people, agents or running services depend on the result, and when the user asks if something is ready to merge, ship or restart.
argument-hint: "[what is to be merged, released or restarted]"
---

# Release check

The user approves each action; this check does not. An order to do it ("merge and push it") is that
approval, for the version as it stands. If nothing then stops the action (step 4), carry it out and go
on to step 5 without asking again. If the user only asked whether it is ready, or something stops it,
end with the report. Until you act, change nothing outside a scratch copy.

A fix makes a new version, which nobody has approved or reviewed: propose it, do not slip it into the
merge.

## 1. Name the action

Say in one line what exactly (the full commit, the version, the service), where it lands, and who or
what uses it there. A merge, a push, a release and a restart are separate actions: check and get
approval for each. One sentence may approve several.

## 2. Find what this project requires

Read the project's own rules first: a "Release checks" section or file, AGENTS.md, CLAUDE.md, the
contributing or release guide, the CI configuration, and the driver notes if this session has them.
Read them as they are on the branch that receives the change, and say so if the change edits them.

They are the project's part of the list, and go before the questions below where the two differ.
Never fill a gap from another project or from habit: which tests count, what has to be restarted and
who must agree differ from project to project. If the project states nothing on a point, write
"not stated" and take the nearest thing the repository really has, or ask.

## 3. Ask the general questions

Size the work to the change: leave out what does not apply, and run the tests the change can affect.
A corrected typo needs few of these. An order to act covers the runs that the project requires for it,
long ones too: say how long, and start. Any other run of more than a few minutes is the user's choice:
say what it would show and how long it takes, and leave its row unknown until then.

**Any action**
- Did the user approve this action, on this exact version? An approval of an earlier version or of
  another step does not count.
- Did someone other than the author review exactly this version?
- What becomes visible to whom? Look through what is new for keys, personal data and private names,
  above all when the destination is public. Name the file of a key; do not print the key.
- What is the way back, and does it work without the thing that is about to change?

**A merge or a push**
- Has the receiving branch moved since the change was tested? Then the tested files are not the ones
  that will result. Merge in a scratch worktree and run the project's checks on that result, even
  when git reports no conflict.
- Is the local copy of the receiving branch the same as the remote one?
- Does the merge or push itself set something off: a pipeline that deploys, a service that reads its
  files straight from this checkout?

**A restart, a deployment or a release**
- What stops or changes with it? Follow it to the end: child processes, other services on the same
  host, users of the old version.
- What is in progress on it at this moment? Look now; an earlier look has expired.
- Who is affected, and did they agree to this time? No answer is not agreement.
- Is the new version really what will be loaded? Built, installed and merged are different things.
- Is a restart needed at all for what changed?

When AItelier's State DAG holds the project's work, it answers part of this: attempts in progress
and their owners, accepted reviews and the version they name, letters to the drivers affected.

## 4. Report

One row per check, the project's own first:

| Check | Result | Evidence |
|---|---|---|

The result is **met**, **not met** or **unknown**. Evidence is something you looked at now: a command
and what it printed, a file and line, the user's words. What you remember, or what a letter or report
claims, is unknown until you have looked. Unknown never counts as met.

These stop the action: anything not met, and an unknown on something that the project requires. So
does, whether or not the project mentions it, an unknown on whether a key or private data gets out,
others lose work, or there is no way back. Name the other unknowns and go on.

End with one line: ready; ready, waiting for the user's word, if only that is missing; or not ready,
and what is missing.

## 5. After the action

- Merge or push: the resulting files are the ones that were tested (compare the tree ids), and the
  remote has the commit (read it back).
- Restart, deployment or release: what now runs or is served is the new version, asked of the running
  thing and not of the disk. Use the changed function once for real. Whatever stopped with it is
  working again, not merely started.
- Tell those who were affected, and report what failed or was not checked.

If the project had no rules of its own, offer once to write down those that came up, as a "Release
checks" section in its AGENTS.md or CLAUDE.md.
