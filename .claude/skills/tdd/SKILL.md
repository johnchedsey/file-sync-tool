---
name: tdd
description: Test-driven development for this project. Use before writing or changing any code that affects behaviour, including features, bug fixes and refactoring.
---

# Test-driven development

Work in small cycles, one behaviour at a time.

1. **Red.** Write one test for the next behaviour. Run just that test and read the failure. It must fail because the
   behaviour is missing, not because of a typo or a broken fixture. For a new module, an import error is enough for the
   first test only. If the test passes straight away, it proves nothing new: fix it, or say the behaviour already exists.
2. **Green.** Write the least code that passes. Run the test, then the test file.
3. **Refactor.** Tidy the code and the tests while they stay green. Add no behaviour here.

Repeat, then run the full suite before finishing.

## By kind of change

- **Bug fix:** first reproduce the bug in a test that fails the way the user described.
- **Refactoring:** no new test is needed if existing tests cover the code. Check that they do. If not, first add tests
  that pin down what it does now.
- **No test needed:** documentation, comments, and changes with no effect on behaviour. Say so in the summary.
- **Hard to test** (window layout, real drives, Task Scheduler): move the logic somewhere testable and test that.
  Tell the user what is left to check by hand.

## Good tests

- Test what a caller can see, not private details. A refactor shouldn't break them.
- Name the behaviour: `test_locked_source_file_keeps_backup_copy`, not `test_sync_2`.
- Cover the failure paths too: empty, missing, locked, access denied, interrupted part-way.
- Mock only what you can't control, such as disk space, time and the scheduler.
- Follow "Testing rules" in CLAUDE.md, above all the source-snapshot fixture and `tmp_path` only.

## Never

- Delete, skip or loosen a test to make the suite pass. If a test is wrong, tell the user why before changing it.
- Write the code first and add tests afterwards. If it happened, say so, then prove each new test fails without the
  code (see "Prove the tests" in the `tdd-review` skill).

## When you finish

List each behaviour with its test, and say whether you saw that test fail first.
