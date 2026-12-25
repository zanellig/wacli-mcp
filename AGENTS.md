# Agent notes

## Working here

- The checks CI runs are in the README's Development section. Run all of them before you push.
- Work without the `transcribe` extra: it installs faster-whisper and CTranslate2, and the tests that need it skip. CI runs them in its own job.
- A new wacli command gets its own method in `src/wacli_mcp/wacli.py`, the only module that knows wacli's flags and JSON field names. The fields of a message are in `src/wacli_mcp/wacli_messages.py`.
- When wacli's text for a failure doesn't tell an agent what to do, add a line to the table in `src/wacli_mcp/wacli_errors.py`, the only module that knows wacli's error texts.
- Tests run the server against `tests/fake_wacli.py`. A tool that calls a new wacli command needs that command in the fake too.
- A release changes the version in every file `tests/test_distribution.py` reads, and adds its `CHANGELOG.md` section.

## Merging a stack

In a stack of pull requests, CI runs the `macos` job only on the top one and shows it as skipped on the others.

- Merging the whole stack: the top pull request's `macos` run covers every pull request below it, as long as it ran after the last push to any of them.
- Merging only the lower part: first run `gh workflow run ci.yml --ref <branch>` on the highest branch you are about to merge, and wait for its `macos` job to pass. Do the same for a pull request whose `macos` job was skipped and that is no longer in a stack. Re-running the old run skips the job again.

## Design

Code here follows Ousterhout's _A Philosophy of Software Design_: complexity is
whatever makes code hard to understand or change, and it grows one reasonable
change at a time. Agents copy the code beside their edit, so leave that code
worth copying.

### Design note

Before the first edit of a change that adds a module, file, export, parameter
or error, or that touches more than one module, write a design note, and
repeat it in the PR body:

- **Home**: the module that owns the knowledge you are changing (the module
  that owns the concept), and the decision it hides. Extend it before you
  create another.
- **Reuse**: what already does part of the job, by file and symbol, or what
  you searched for.
- **Interface**: what callers must learn after the change. Prefer the version
  that keeps it the same or smaller.
- **Debt**: red flags in the code you touch (information leakage, temporal
  decomposition, pass-through, complexity pushed up, errors that need not
  exist, special-general mixture, overexposure, conjoined code, repetition),
  or "none seen".

### Debt

Much of this code was written by agents making locally reasonable changes.
When the code you touch shows a red flag:

- If your task would copy or extend it, stop before implementing and write a
  refactor proposal in the form the `design-review` skill gives. The developer
  chooses between the refactor and a tactical patch.
- Otherwise finish without copying the pattern, then end your reply with the
  refactor proposal and record it in an issue on `zanellig/wacli-mcp`
  labelled `design-debt`.

A refactor lands as its own commit or PR before the feature that needs it.
Run the `design-review` skill on your diff before you open a PR. For a new
interface, use `codebase-design` and design it twice; for a pattern the whole
project will follow, use `grill-architecture`.

### Structure checks

`lint-imports`, Ruff's `TID251` and `scripts/check_file_size.py` fail CI on
import cycles and layer breaks, on `os.environ` and `os.getenv` (read
configuration through `Settings`), and on files longer than the script's `MAX_LINES`. Fix what the checks report.
When a line truly needs an exception, suppress it inline at that line with its
reason; config only selects rules and names generated, vendored and build files.
