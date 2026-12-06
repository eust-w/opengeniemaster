# Changelog

This file records every notable change to OpenGenieMaster. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses [Semantic Versioning](https://semver.org/). While the version is 0.x, a minor release may contain breaking changes.

## [Unreleased]

## [0.2.0] - 2026-12-06

The first release published to PyPI (0.1.0 was tagged on GitHub, but its upload to PyPI failed). This release makes the real-robot path safe to run unattended: robots act concurrently, an action never runs twice, an interruption never leaves a robot moving, and long-running deployments no longer slow down as history accumulates.

### Upgrading from 0.1.0

- Do not let 0.1.0 and 0.2.0 processes share one state directory: 0.1.0 does not understand the compacted `records.jsonl` (it has a header line) and would read it wrongly. Upgrade every process that uses the directory together.
- `execute` events in `events.jsonl` carry the task summary as `data.continuity`; `data.feedback` no longer contains `continuity`. Scripts that read `feedback.continuity` from the log must read the top-level field.
- `TemporaryMemory.records` and `query()` cover the live records only; use `iter_all()` or `query(include_archived=True)` to include archived ones.
- Robot services built on `RobotService` serialize actions and deduplicate by `request_id` without code changes. A service that implements the HTTP contract itself should do both before it advertises `idempotent_execute` in `/health`.
- `ExecutionAdapter.stop()` and `resume()` should return whether the robot confirmed; adapters that return `None` are treated as confirmed.

### Added

- `ogm doctor`: pre-flight checks of the installation and state directory and, with `--fleet`, of every robot service (reachable, token accepted, protocol version, robot id, calibration). Exits non-zero when a check fails; `--json` for machine-readable output.
- `ExecutionAdapter.health()` and a `retries` field per robot in fleet files.
- `ogm robot-service --token-env` (default `OGM_ROBOT_TOKEN`) so that the token does not appear in the process list.
- Ruff lint configuration and a CI lint job.
- Python 3.14 is tested in CI and listed in the package classifiers.
- `ogm agent --fleet fleet.json "goal"`: the built-in Claude agent can drive real robots, not only simulated scenarios (with `--state-dir` for persistence).
- Business records accept the shapes people write by hand: `catalog` and `places` as lists or as objects keyed by id (the key fills in a missing `sku` / `loc_id`), and numeric or boolean attribute values. Mistakes name the entry, and a fleet file's records errors name the file.
- Concurrent multi-robot execution. The harness is thread-safe and never holds its lock while a robot moves, so robots act at the same time; a robot still acting answers a second action with `robot_busy`, and `observe` and `stop_robot` never wait for a running action. `Harness.busy_robots()` lists who is acting.
- The MCP server answers tool calls concurrently, in one ordering lane per robot (calls for one robot keep their order; stop and resume have their own lane and never queue behind an action). It sends `notifications/progress` while a call with a `progressToken` waits and runs, and handles `notifications/cancelled`: a call that has not started is dropped, and a running `eep_execute` stops its robot (`ogm mcp --on-cancel stop|ignore`, default `stop`). Calls still running when the client closes stdin are answered before the server exits.
- The built-in Claude agent runs one turn's tool calls for different robots concurrently, with the same lanes (`ClaudeAgent(parallel_tools=False)` turns it off), and the operator prompt asks agents to issue calls for different robots together.
- Record compaction: after reflection, `records.jsonl` keeps the unreflected records and the 2,000 most recent reflected ones (`keep_reflected`) and moves older ones to the append-only `records.archive.jsonl`. With 100,000 records, start-up drops from 3.2 s to 0.12 s and memory from about 810 MB to 38 MB. Archived records are still found by id (so they keep counting as evidence and can be marked contradicted), `TemporaryMemory.iter_all()` and `query(include_archived=True)` read them, and `ogm dataset` includes them. Several processes can keep sharing the directory: the live file carries a generation header and a process that sees a new generation reloads it. `ogm memory compact` compacts on demand; existing directories are compacted on the next reflection.
- Task archive: a persistent task store keeps unfinished tasks and the 20 most recently finished ones in `tasks.json` and moves older finished tasks to the append-only `tasks.archive.jsonl` (`HarnessConfig.keep_terminal_tasks`). Saving no longer slows down with history (about 5 ms instead of 620 ms with 3,000 finished tasks). Archived tasks stay reachable: `eep_task_get` restores one by id, and `eep_task_list` reports their count and lists them with `include_archived`. Existing state directories are migrated on the first save.
- Event log rotation: a persistent `events.jsonl` rotates at 64 MiB and keeps 5 backups; sequence numbers continue across rotations. `EventLog.load(..., include_rotated=True)` and `ogm replay` / `ogm dataset --include-rotated` read the rotated files too. The in-memory copy keeps at most 50,000 recent rows.

### Changed

- `HttpAdapter` retries idempotent calls (observe, check, state, health, stop, resume) with exponential backoff on transport errors and 5xx answers; `execute` is retried only against services that deduplicate it (see Fixed). `state` is cached for 0.5 s, so the harness clock no longer costs one HTTP request per robot per event.
- `Harness.execute` is about 1.6x faster: serialization caches dataclass fields per type, and the task snapshot attached to feedback is made by a tree copy instead of `copy.deepcopy`. Results are unchanged.
- `execute` events log a task summary under `continuity` instead of the full task snapshot inside `feedback`, which roughly halves the event log and stops it growing with the number of steps. Feedback returned to agents still carries the full snapshot; replay and dataset export are unaffected.
- `ogm doctor` probes all robots concurrently, so unreachable robots no longer add up their timeouts.
- The README PyPI badge no longer points at a package that has not been published.
- `ExecutionAdapter.stop()` / `resume()` return whether the robot confirmed. `eep_robot_stop` reports `confirmed` and a warning when the stop was not confirmed (the robot stays blocked in the harness); an unconfirmed resume leaves the robot stopped.

### Fixed

- An interruption could leave a robot moving unattended. Ctrl-C while an action is running stops that robot (the harness does this for any `KeyboardInterrupt` during `execute` or `wait`), `ogm agent` also stops robots acting on other threads, and `ogm mcp` stops every acting robot when it is interrupted or ended with SIGTERM.
- Built-in Claude agent (`ogm agent`): turns are now streamed with a 64,000-token output cap (was 16,000, non-streaming). At high effort, thinking counts toward the cap, so a hard turn could be cut off and end the run; a long turn could also run into an HTTP timeout. New `--max-tokens` option.
- Built-in Claude agent: a turn cut off by the token cap while calling tools no longer ends silently; the truncated tool call is never run, and the run reports `max_tokens`.
- Missing Claude API credentials and failed API requests ended `ogm agent` and `ogm reflect --llm` in a traceback; they now print one line, such as `error: no Claude API credentials found: set ANTHROPIC_API_KEY or run \`ant auth login\``.
- The robot service ran `execute` requests concurrently, so two requests arriving together (two harness processes, or a recovery retry after a timeout while the robot was still moving) made one robot perform two actions at once. It now runs one action at a time and answers 409 `robot_busy` to the others (new failure code, recovered by waiting or handing off); `stop`, `observe`, `state` and `check` are never held up by a running action.
- Executions are deduplicated by `request_id` on the robot side: a request that already finished returns its stored response (`"replayed": true`) instead of moving the robot again, failures included, and one still running is waited for. The service advertises this as `features: ["idempotent_execute"]` in `/health`, and only then does `HttpAdapter` ask again for an `execute` whose connection was lost (`execute_retries`, default 3), with the same request id. Against older services `execute` is still never retried.
- The MCP server exited with a traceback when the client closed the pipe first.
- A line fragment left at the end of `records.jsonl`, `events.jsonl` or an archive by a writer that died mid-line swallowed the next appended line, and in `records.jsonl` made every later read fail. Appends now close off the fragment first, and unreadable lines are skipped with a warning.
- `ogm replay` reported success for a missing or empty event log, so a regression test could pass without testing anything. A missing log is now an error, and a log that records no task fails the replay. `ogm dataset` also rejects a missing log.
- Wrong arguments and bad input (unknown scenario or domain, a missing or malformed fleet file, an unreadable event log, the Anthropic SDK not installed) ended in a Python traceback. The CLI now prints one `error:` line and exits with 1; set `OGM_DEBUG=1` for the traceback. Ctrl-C and a closed output pipe exit quietly.
- Fleet files are validated up front: a robot without `robot_id`, `model` or `endpoint`, and duplicate robot ids, are reported with the file and position.
- `--trials`, `--rounds`, `--hours`, `--max-turns`, `--min-support` and `--limit` reject zero and negative values (`ogm demo --trials 0` used to crash).
- A safety stop that failed to reach the robot was silently ignored.
- Malformed JSON from a robot service crashed `state()`; it is now reported as an adapter error.
- Robot service: bearer tokens are compared in constant time, bodies over 8 MiB get 413, an invalid `Content-Length` gets 400 instead of an exception, and bodies from unauthenticated clients are not parsed. It warns when listening beyond localhost without a token.

## [0.1.0] - 2026-10-30

First public release.

### Added

- `open-eep/0.1`: an open Embodied Execution Protocol data model with the four published contracts (capability, guidance, feedback, continuity), JSON schemas, and error codes.
- Harness core:
  - task continuity and multi-robot dispatch;
  - shared admission with a person-in-workspace safety interlock;
  - completion criteria that override the policy's own success report;
  - a guidance builder that adds reference images, target boxes, placement points, and detailed language;
  - a recovery playbook, a scripted orchestrator, and idle-time practice.
- Memory: execution records, versioned long-term memory with diff and rollback, and rule-based and LLM reflectors. Several processes can share one state directory.
- Agents: EEP served as an MCP stdio server for Claude Code and Codex, and an optional built-in Claude agent.
- Embodiment: robot profiles and skill bindings; simulator, HTTP, and replay execution adapters; a robot-side HTTP execution service; a human-in-the-loop example backend.
- Simulation and evaluation:
  - a semantic multi-robot simulator with six benchmark scenarios and a 24-hour store deployment;
  - five experiments;
  - replay-based offline regression tests;
  - policy-training data export.
- The `ogm` command line, docs (architecture mapping, EEP specification, benchmarks, research notes), an English README, community files, CI, and a release workflow that publishes to PyPI through Trusted Publishing.

[Unreleased]: https://github.com/eust-w/opengeniemaster/compare/v0.2.0...HEAD
[0.2.0]: https://github.com/eust-w/opengeniemaster/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/eust-w/opengeniemaster/releases/tag/v0.1.0
