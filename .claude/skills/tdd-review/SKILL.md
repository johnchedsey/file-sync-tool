---
name: tdd-review
description: Review this project's changes before they are committed or merged. Checks that tests prove the change, looks for bugs, and checks the project's safety rules. Use when asked to review a change, a branch or a pull request here.
argument-hint: "[base branch, default main]"
---

# Review a change

Report only. Don't fix anything unless the user asks.

## 1. Scope

The base is the argument if given, else `main`. Review `git diff $(git merge-base <base> HEAD)`, which includes
uncommitted edits, plus the untracked files in `git status --short`. Work out what the change is meant to do from the
request, the commits and `CHANGELOG.md`. If it mixes unrelated changes, say how to split it.

## 2. Prove the tests

Match each changed behaviour to a test. Then check that the new and changed tests **fail without the change**. Run them
against the old code in a throwaway worktree, never by reverting the user's files. In Bash, from the project root:

```bash
base=$(git merge-base <base> HEAD)
old="$(mktemp -d)/old"
git worktree add --detach "$old" "$base"
rm -rf "$old/tests" && cp -r tests "$old/tests"
py="$(cd "$(git rev-parse --git-common-dir)/.." && pwd)/.venv/Scripts/python.exe"  # also right in a worktree
(cd "$old" && PYTHONPATH="$(cygpath -w "$old/src")" "$py" -m pytest -q <new and changed test files>)
git worktree remove --force "$old"
```

- A new test that passes on the old code doesn't prove the change. Report it, unless it only pins down existing
  behaviour.
- Read why each test fails. A missing import fails every test in the file, which says little about each one, so read
  their assertions instead.
- Then run the full suite on the current code.

## 3. Look for bugs

Run the built-in `code-review` skill at `medium` on the same change. Check each finding against the code before you
repeat it. Then read the diff yourself against [checklist.md](checklist.md).

## 4. Report

Start with the verdict: **Approve** or **Changes needed**. Changes are needed if anything is blocking. List findings
with the worst first. Give each one a `file:line`, what goes wrong and when, and a suggested fix.

| Level | Meaning |
|---|---|
| **Blocking** | A bug, a broken rule from CLAUDE.md, a failing suite, changed behaviour with no test, or a test that was deleted, skipped or loosened without a good reason |
| **Should fix** | A real weakness that can't cause wrong results yet, such as an untested failure path |
| **Optional** | Clarity or simplification. Three at most |

End with the test evidence: which tests failed on the old code, the full suite result, and anything you couldn't check.
If there is nothing to report, say so. Don't pad the review.
