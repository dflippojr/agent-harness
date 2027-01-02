# Context compaction and observation masking

Local-model agent sessions keep the model's context under the window with four
steps, in order: **mask** used tool results, **trim** older tool results with
fixed rules, **elide** old tool output, then **summarize** older turns. This
page is the operator description of masking and trimming. Elide and summarize
thresholds (`elide_at`, `summarize_at`, `keep_recent`) are live admin keys; see
[`config-registry.md`](config-registry.md).

## Masking

When a successful tool result is at least `mask_min_chars` characters, the
daemon stores the **full** string in the session's `artifacts` table (keyed by
SHA-256 of that string). After the model has used that result, the next
compaction pass replaces the message in the model's context with a short
receipt. The receipt names the tool, a truncated argument preview, the
character length, the digest, and tells the model to recover the text with
`read_artifact`. With [`compaction.mask_batch_at`](#batched-masking) on (the default,
`0.45`), that replacement waits for a batch instead of the next pass.

`read_artifact` reads a character range of that stored string: `start` is
inclusive, `end` is exclusive, and each call returns at most 20,000
characters. Ask for a later range if the first slice is truncated.

Identical full outputs share a digest, so one artifact row can back more than
one rewritten tool message.

A fork gets its own copy of each stored result that the context of its
checkpoint names, by its digest, so it can recover them also after the parent
was deleted. It gets no other result of the parent, and none of another session,
whatever its context quotes. The copies are deleted with the fork. A range of one
opens with the same untrusted-content banner as in the parent.

## Large tool results

Masking shortens a result after the model has used it; `tool_output` bounds
keep a large result from entering the context whole in the first place.
Local-model sessions only: hosted CLI backends get their results unchanged.

| Key (`config/harness.yaml`, `tool_output:`) | Default | Applies to |
| --- | --- | --- |
| `run_shell_chars` (max `run_shell_chars_max`) | 20000 (100000) | `run_shell` |
| `verify_summary_chars` | 4000 | `verify` |
| `result_chars` (max `result_chars_max`) | 20000 (100000) | every other successful result except `read_artifact` |

A project in `config/projects.yaml` can override any of them under its own
`tool_output:` block. Over the bound, the daemon stores the whole result as an
artifact and the model gets its head and tail, then a footer naming the
artifact: `... (output truncated; N characters total; recover with
read_artifact(artifact_id=…, start=0, end=20000))`. MCP results and
`session_read` transcripts still open with their untrusted-content banner; the
artifact holds the plain text. `session_search` marks each hit from a tainted
session with that banner in the result itself, so the artifact keeps it, and
cuts each passage, answer and title (marked `… [cut]`) so ten hits fit the
default bound. A result with a tainted hit also opens with the banner, as does
a `read_artifact` range of it, so a bounded head and tail or a range that starts
past a hit's own banner stays marked (#798). Where `read_artifact` is unavailable (see
below), the result is middle-truncated with no footer. `read_artifact` itself
is never bounded or stored again.

Tool text is made valid UTF-8 where a native tool's result enters the runner,
before it is hashed, stored or shown to the model (#777): each lone UTF-16
surrogate (an MCP JSON string can carry `"\ud800"`, for example) becomes
U+FFFD, and a surrogate pair becomes its character. The digest, the artifact,
the `tool_result` event and the model's context all hold that sanitised text,
so the session database and the artifact store stay valid UTF-8.

## What the transcript and UI show

The `artifacts` table is the source of truth for the full text. Tool-result
events and the web UI show a middle-truncated view capped at 20,000
characters, so "the transcript keeps the original" is true only up to that
cap. The model context after masking holds the receipt, not the truncated
event text.

## When masking is off

No artifacts are stored and no receipts are emitted when any of these hold:

- the session kind is `chat`
- the session backend is not `local` (hosted CLI backends)
- project or app policy denies `read_artifact`

Masking and the `read_artifact` tool use the same eligibility check: a receipt
is only written when the model can actually call the recovery tool.

## `mask_min_chars`

File configuration only, in `config/harness.yaml` under `compaction:` (not a
live admin setting, not in the typed registry). Values are clamped to 1
through 10,000,000; anything outside that range falls back to 2000. Do not
treat this page as a tuning guide.

## Batched masking

Masking rewrites a result in place, behind the newest turn. On the Qwen3.6
hybrid model llama-server can't cut back to the rewrite, so it falls back to an
older checkpoint and re-reads the rest
([`prefix-cache-study.md`](prefix-cache-study.md): 35 of 36 prefix breaks, and a
session at 38% reuse). `compaction.mask_batch_at` (#855) masks in batches
instead, so that between batches a prompt only grows and is reused whole.

It is on by default at `0.45` (#1027, on the measurement in
[*On the real server*](#batched-masking) below). Rollback is one line:
`compaction.mask_batch_at: 0` in `config/harness.yaml`, which masks each result on
the pass after the model used it, as it did before the default changed. It is
file configuration only, under `compaction:`, not a live admin key. The value is
a share of the context window, greater than 0 and below `elide_at`. Anything else,
including `null`, leaves batching off, because at `elide_at` or above trim and
elide would reach the results first.

With it on, a pass before a model call works like this:

1. **Under the threshold** (the context estimate below `mask_batch_at` of the
   window), nothing is rewritten.
2. **At the threshold**, every eligible result is masked at once and there is
   one `mask` event, but only if that frees at least 10% of the window. A smaller
   batch waits. Without this minimum, results masking can't touch (short ones,
   the tool calls' own arguments) can hold the context above the threshold, and
   every later turn would mask its one new result, as it does with the setting
   off.
3. **At `elide_at`**, every eligible result is masked whatever it frees, so that
   masking still goes ahead of trim, elide and a summary. A session that stays
   there masks on each turn, as it does with the setting off.
4. **The size after masking** decides whether to round-reset, elide or summarize.
   With the setting off these use the size before masking, which is close to it,
   since only one new result is ever unmasked. A batch can be most of the
   context, and freeing it is no reason to reset the conversation.
5. **A prompt the server rejects as too long** masks everything eligible before
   the forced summary, so the summary and the retry don't carry whole results a
   batch had not reached. What was masked is no reason to leave that summary out;
   a reset, or leaving out blocks of an App, can be one, as
   [overflow compaction](#overflow-compaction) says.

`python -m bakeoff.trim_bench --mask-compare` replays the transcripts from the
[benchmark](#benchmark) below, plus a `grep` loop modelled on the study's worst
session (a 16.5K-character command re-run 40 times), with trim on as it ships. It
prices each prompt as the server reads it, in estimated tokens at 3 characters a
token. **First change** is the cheapest a server could do: a prompt that only
grew reads what is new, and a rewritten one reads from the first change.
**Fallback** is what the study usually saw: a change within the last 516 tokens
of the previous prompt reads from there, and any earlier one reads from the end of
the system prompt and task. A session built up slowly can have checkpoints in
between, so the real cost is between the two. Both columns include summary
requests, which are read whole. **Breaks** counts agent prompts that changed
something already sent.

The production window (65,536 tokens):

| Transcript | Arm | Tokens read, first change | Tokens read, fallback | Breaks | Mask passes | Summary calls | Compaction passes | Chars sent |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| test-fix loop (202 turns) | per-turn | 416,409 | 1,577,026 | 121 | 121 | 0 | 0 | 8,390,926 |
| test-fix loop (202 turns) | batch 0.35 | 422,105 | 775,351 | 34 | 34 | 0 | 0 | 11,780,369 |
| test-fix loop (202 turns) | batch 0.45 | 422,157 | 726,437 | 27 | 27 | 0 | 0 | 13,373,449 |
| test-fix loop (202 turns) | batch 0.50 | 422,456 | 697,656 | 24 | 24 | 0 | 0 | 14,261,742 |
| exploration (170 turns) | per-turn | 122,741 | 1,377,831 | 80 | 80 | 0 | 1 | 9,596,093 |
| exploration (170 turns) | batch 0.35 | 123,757 | 350,507 | 11 | 11 | 0 | 0 | 11,538,580 |
| exploration (170 turns) | batch 0.45 | 124,567 | 344,283 | 10 | 10 | 0 | 0 | 12,182,543 |
| exploration (170 turns) | batch 0.50 | 125,084 | 355,739 | 10 | 10 | 0 | 0 | 12,574,107 |
| build failures (150 turns) | per-turn | 295,983 | 993,002 | 99 | 99 | 0 | 0 | 5,028,257 |
| build failures (150 turns) | batch 0.35 | 298,560 | 485,971 | 24 | 24 | 0 | 0 | 7,631,917 |
| build failures (150 turns) | batch 0.45 | 298,737 | 418,944 | 16 | 16 | 0 | 0 | 8,998,488 |
| build failures (150 turns) | batch 0.50 | 298,794 | 393,412 | 13 | 13 | 0 | 0 | 9,789,877 |
| grep loop (42 turns) | per-turn | 199,930 | 295,998 | 38 | 38 | 0 | 0 | 1,162,095 |
| grep loop (42 turns) | batch 0.35 | 200,413 | 230,358 | 12 | 12 | 0 | 0 | 1,773,531 |
| grep loop (42 turns) | batch 0.45 | 200,226 | 218,617 | 8 | 8 | 0 | 0 | 2,137,481 |
| grep loop (42 turns) | batch 0.50 | 200,245 | 215,518 | 7 | 7 | 0 | 0 | 2,297,619 |

A 32,768-token window (`--context 32768`):

| Transcript | Arm | Tokens read, first change | Tokens read, fallback | Breaks | Mask passes | Summary calls | Compaction passes | Chars sent |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| test-fix loop (202 turns) | per-turn | 431,806 | 1,199,781 | 122 | 121 | 1 | 26 | 6,467,314 |
| test-fix loop (202 turns) | batch 0.35 | 435,100 | 985,255 | 77 | 76 | 1 | 12 | 7,349,745 |
| test-fix loop (202 turns) | batch 0.45 | 435,988 | 977,849 | 74 | 73 | 1 | 12 | 7,883,201 |
| test-fix loop (202 turns) | batch 0.50 | 436,357 | 945,377 | 67 | 66 | 1 | 12 | 8,280,545 |
| exploration (170 turns) | per-turn | 170,995 | 1,081,224 | 87 | 80 | 0 | 36 | 7,007,982 |
| exploration (170 turns) | batch 0.35 | 178,559 | 799,853 | 50 | 41 | 0 | 31 | 7,544,369 |
| exploration (170 turns) | batch 0.45 | 178,577 | 793,862 | 49 | 40 | 0 | 31 | 7,661,357 |
| exploration (170 turns) | batch 0.50 | 179,886 | 799,381 | 49 | 40 | 0 | 31 | 7,816,303 |
| build failures (150 turns) | per-turn | 295,983 | 993,002 | 99 | 99 | 0 | 23 | 5,028,257 |
| build failures (150 turns) | batch 0.35 | 297,959 | 815,481 | 64 | 64 | 0 | 9 | 5,625,150 |
| build failures (150 turns) | batch 0.45 | 298,033 | 812,007 | 60 | 60 | 0 | 9 | 5,964,574 |
| build failures (150 turns) | batch 0.50 | 298,089 | 803,482 | 57 | 57 | 0 | 9 | 6,241,255 |
| grep loop (42 turns) | per-turn | 199,930 | 295,998 | 38 | 38 | 0 | 0 | 1,162,095 |
| grep loop (42 turns) | batch 0.35 | 199,930 | 295,998 | 38 | 38 | 0 | 0 | 1,162,095 |
| grep loop (42 turns) | batch 0.45 | 200,115 | 282,038 | 28 | 28 | 0 | 0 | 1,307,675 |
| grep loop (42 turns) | batch 0.50 | 200,227 | 261,086 | 22 | 22 | 0 | 0 | 1,395,023 |

What the numbers say (2026-11-02):

- **Batching brings back no summary calls.** At both windows every batched arm
  makes the same number as per-turn masking (none at the production window, one
  on the test-fix loop at 32,768), and no more compaction passes.
- **At the production window it breaks the prefix far less.** At 0.45: 121 to 27,
  80 to 10, 99 to 16 and 38 to 8 breaks. Fallback tokens read fall by 26-75%.
- **The whole gain is in the fallback.** First-change tokens rise by up to 1.5%,
  since the first batch re-reads from its earliest rewrite and results stay longer.
  On a server that could cut back to the first change, batching would gain nothing.
- **Prompts are larger, by design.** At 0.45 the characters sent rise by 27-84% at
  the production window, since unmasked results stay in the prompt. Those are
  mostly cached rather than read, but they take window space and cache memory.
- **A small window gains less.** At 32,768 tokens a single large result can cross
  the threshold and `elide_at` is close, so sessions mask on most turns. The `grep`
  loop at 0.35 is the same as per-turn: each 5,500-token result is over the 10%
  minimum on its own.

The transcripts are synthetic and these are estimates: this does not measure
prefill time or pass rate, and it doesn't model a saved state's round reset.

**On the real server (#898, 2026-11-19).** The six hard canary tasks, two
attempts each, with `python -m bakeoff.canary --mask-batch-at 0.45` against
today's per-turn masking (batching off), on the tower's production flags
([`prefix-cache-study.md`](prefix-cache-study.md#batched-masking-on-the-canary-898)):

- Prefill fell from 273 s to 140 s, reuse rose from 74% to 92%, and prefix
  breaks from 18 to 1.
- The pass rate didn't drop: every task passed or failed the same way in both
  arms (10 of 12 with batching, 9 of 11 without; `sqlite_report` failed every
  attempt, as it always has).
- Wall time barely changed (742 s to 718 s), because decode dominates sessions
  this small.
- A more aggressive arm, a 32K window with batching, did no better: at that
  window `log_correlation`'s large results cross the threshold on every turn.
- No arm summarized, trimmed or elided, and no agent called `read_artifact` to
  recover a masked result. That matches arXiv 2609.20804: cheap rules did all
  the compaction, and recoverability went unused.

**Decision (#1027, the owner's, 2026-11-19): `mask_batch_at: 0.45` is the
default**, with the 64K window. The per-task and total tables are in
[`prefix-cache-study.md`](prefix-cache-study.md#batched-masking-on-the-canary-898).
The nightly canary is the check on pass rate after the change; the rollback is
the `mask_batch_at: 0` line above. With batching on, a smaller llama-server
`--checkpoint-min-step` adds nothing measurable (#856, same doc).

## The `mask` event

When at least one result is rewritten, the daemon emits a `compaction` event:

| Field | Meaning |
| --- | --- |
| `tier` | `"mask"` |
| `tokens_saved` | estimated tokens removed (`characters_saved / chars_per_token`) |
| `characters_saved` | characters removed from the model context |

This payload does **not** include `tokens_before`, `tokens_after`, or
`summarized_messages`. Those fields belong to the `elide` and `summary` tiers.
The web UI, CLI, and Markdown transcript render a mask event as a one-line
note using `tokens_saved` only.

## Trimming

Once the context reaches `elide_at`, and before elide and any summary request,
a free rule tier rewrites older tool results (#637). Like elide, it costs no
model call; arXiv 2609.20804 found that cheap elision ahead of the summary call
is what reduces summary calls. The rules only replace a tool result's text and
never remove a message, so every result keeps its tool call. They skip the
system prompt, the task, receipts (masking owns those), and the tail a summary
would keep verbatim: the newest turn, plus older messages while they fit in
`keep_recent` of the window. Running trim again on its own output changes
nothing.

| Rule (`compaction.trim.*`) | What it does |
| --- | --- |
| `strip_noise` | In `run_shell`, `verify` and `git_clone` output only, removes ANSI escape sequences, keeps only what a terminal would show of a line overwritten with carriage returns, and keeps the last line of a run of progress-bar lines (a percentage plus a bar of `#`, `=` or block characters). |
| `head_tail` | `run_shell`, `verify` and `git_clone` output longer than `head_lines` + `tail_lines` + 1 lines keeps its first `head_lines` (40) and last `tail_lines` (60) lines around a marker line. File reads are left alone. |
| `superseded_reads` | Drops a `read_file` result when the same file is read again later with the same arguments, or written or edited later, by a call whose result event says it succeeded (a failed reread keeps the older contents, and so do a call with no recorded outcome, as in a fork, and a reread cut to fit the turn's budget). Paths compare as the file tools read them: only the `/workspace` prefix is dropped, and a path with a `..` segment never matches (a symlink could make it name another file). The older read is dropped, not archived (gap report Section 4.3: recoverable elided content was almost never recalled); a short note names the path. |
| `dedupe` | A result of 200 or more characters that repeats an earlier one exactly becomes a one-line "same output as a later ... result below" note. The newest copy stays, so a summary (which removes the oldest messages) never keeps a note without its copy. File reads are left to `superseded_reads`, since a later pass could drop the copy a note points to. |

All rules are on by default. They are file configuration only, under
`compaction.trim` in `config/harness.yaml` (not live admin keys). A switch that
is not a YAML boolean, or a line count outside 0-10,000, keeps its default.

When trim removes anything, the daemon emits a `compaction` event before the
elide or summary event, with the same shape as the mask event:

| Field | Meaning |
| --- | --- |
| `tier` | `"trim"` |
| `tokens_saved` | estimated tokens removed (`characters_saved / chars_per_token`) |
| `characters_saved` | characters removed from the model context |

The web UI, CLI and Markdown transcript show it as a one-line note. The
trimmed context is stored with the elide or summary result of the same pass.
The following `elide` event's `tokens_before` is still the size before trim, so
`summary_averted` counts passes that trim and elide together kept under
`summarize_at`.

### Benchmark

`python -m bakeoff.trim_bench` replays three fixed synthetic transcripts
through the real compaction functions, the way `_maybe_compact` runs them for a
local agent session without saved state. The transcripts are a test-fix loop
(a failing pytest run with ANSI colour, read, edit, re-read, `git status`,
repeated), exploration (re-reading the same files and listings, mostly under
the masking threshold) and build failures (long noisy `make` logs re-run after
each fix). A summary is a fixed 2,400-character stand-in. The arms are trim off
(baseline), trim on, a config-only arm that only widens the elide/summarize
gap to 25 points (0.55/0.80, as in 2609.20804; `reset_at` 0.60 stays between
them), and both. "Chars sent" adds up every agent prompt (context plus tool
schemas) and every summary request. "Elide-only" is the share of compaction
passes that ended under `summarize_at` without a summary call. "Needed again"
counts head-and-tail trimmed outputs whose identical call recurs within 10
turns (the proxy from [`jev-compaction-study.md`](jev-compaction-study.md)).

The production window (65,536 tokens) with masking on:

| Transcript | Arm | Chars sent | Summary calls | Passes | Elide-only | Trim saved | Head-tail / needed again |
|---|---|---:|---:|---:|---:|---:|---:|
| test-fix loop (202 turns) | baseline | 8,390,926 | 0 | 0 | 0/0 | 0 | 0 / 0 |
| test-fix loop (202 turns) | trim | 8,390,926 | 0 | 0 | 0/0 | 0 | 0 / 0 |
| test-fix loop (202 turns) | config-only (0.55/0.80) | 8,390,926 | 0 | 0 | 0/0 | 0 | 0 / 0 |
| test-fix loop (202 turns) | trim + 0.55/0.80 | 8,390,926 | 0 | 0 | 0/0 | 0 | 0 / 0 |
| exploration (170 turns) | baseline | 9,699,140 | 0 | 2 | 2/2 (100%) | 0 | 0 / 0 |
| exploration (170 turns) | trim | 9,596,093 | 0 | 1 | 1/1 (100%) | 34,349 | 0 / 0 |
| exploration (170 turns) | config-only (0.55/0.80) | 9,699,140 | 0 | 2 | 2/2 (100%) | 0 | 0 / 0 |
| exploration (170 turns) | trim + 0.55/0.80 | 9,596,093 | 0 | 1 | 1/1 (100%) | 34,349 | 0 / 0 |
| build failures (150 turns) | baseline | 5,028,257 | 0 | 0 | 0/0 | 0 | 0 / 0 |
| build failures (150 turns) | trim | 5,028,257 | 0 | 0 | 0/0 | 0 | 0 / 0 |
| build failures (150 turns) | config-only (0.55/0.80) | 5,028,257 | 0 | 0 | 0/0 | 0 | 0 / 0 |
| build failures (150 turns) | trim + 0.55/0.80 | 5,028,257 | 0 | 0 | 0/0 | 0 | 0 / 0 |

A 32,768-token window with masking on (`--context 32768`):

| Transcript | Arm | Chars sent | Summary calls | Passes | Elide-only | Trim saved | Head-tail / needed again |
|---|---|---:|---:|---:|---:|---:|---:|
| test-fix loop (202 turns) | baseline | 6,467,314 | 1 | 26 | 25/26 (96%) | 0 | 0 / 0 |
| test-fix loop (202 turns) | trim | 6,467,314 | 1 | 26 | 25/26 (96%) | 0 | 0 / 0 |
| test-fix loop (202 turns) | config-only (0.55/0.80) | 8,390,926 | 0 | 80 | 80/80 (100%) | 0 | 0 / 0 |
| test-fix loop (202 turns) | trim + 0.55/0.80 | 8,390,926 | 0 | 80 | 80/80 (100%) | 0 | 0 / 0 |
| exploration (170 turns) | baseline | 6,724,925 | 2 | 40 | 38/40 (95%) | 0 | 0 / 0 |
| exploration (170 turns) | trim | 7,007,982 | 0 | 36 | 36/36 (100%) | 45,575 | 0 / 0 |
| exploration (170 turns) | config-only (0.55/0.80) | 7,233,216 | 1 | 48 | 47/48 (97%) | 0 | 0 / 0 |
| exploration (170 turns) | trim + 0.55/0.80 | 7,007,982 | 0 | 36 | 36/36 (100%) | 45,575 | 0 / 0 |
| build failures (150 turns) | baseline | 5,028,257 | 0 | 23 | 23/23 (100%) | 0 | 0 / 0 |
| build failures (150 turns) | trim | 5,028,257 | 0 | 23 | 23/23 (100%) | 0 | 0 / 0 |
| build failures (150 turns) | config-only (0.55/0.80) | 5,028,257 | 0 | 23 | 23/23 (100%) | 0 | 0 / 0 |
| build failures (150 turns) | trim + 0.55/0.80 | 5,028,257 | 0 | 23 | 23/23 (100%) | 0 | 0 / 0 |

The same window without masking (`--context 32768 --no-mask`: chat sessions or
`read_artifact` denied by policy):

| Transcript | Arm | Chars sent | Summary calls | Passes | Elide-only | Trim saved | Head-tail / needed again |
|---|---|---:|---:|---:|---:|---:|---:|
| test-fix loop (202 turns) | baseline | 9,461,308 | 5 | 92 | 87/92 (94%) | 0 | 0 / 0 |
| test-fix loop (202 turns) | trim | 9,127,976 | 2 | 75 | 73/75 (97%) | 756,998 | 40 / 40 |
| test-fix loop (202 turns) | config-only (0.55/0.80) | 10,502,405 | 3 | 123 | 120/123 (97%) | 0 | 0 / 0 |
| test-fix loop (202 turns) | trim + 0.55/0.80 | 10,255,598 | 1 | 113 | 112/113 (99%) | 708,141 | 40 / 40 |
| exploration (170 turns) | baseline | 7,906,385 | 4 | 53 | 49/53 (92%) | 0 | 0 / 0 |
| exploration (170 turns) | trim | 7,346,742 | 0 | 18 | 18/18 (100%) | 144,917 | 0 / 0 |
| exploration (170 turns) | config-only (0.55/0.80) | 8,707,067 | 3 | 81 | 78/81 (96%) | 0 | 0 / 0 |
| exploration (170 turns) | trim + 0.55/0.80 | 7,346,742 | 0 | 18 | 18/18 (100%) | 144,917 | 0 / 0 |
| build failures (150 turns) | baseline | 7,166,762 | 3 | 67 | 64/67 (95%) | 0 | 0 / 0 |
| build failures (150 turns) | trim | 7,001,116 | 1 | 63 | 62/63 (98%) | 668,934 | 49 / 48 |
| build failures (150 turns) | config-only (0.55/0.80) | 7,894,933 | 2 | 89 | 87/89 (97%) | 0 | 0 / 0 |
| build failures (150 turns) | trim + 0.55/0.80 | 7,839,126 | 1 | 82 | 81/82 (98%) | 664,951 | 49 / 48 |

What the numbers say (2026-10-13):

- **With masking on, trim rarely has anything to do.** A failing `pytest` or
  `make` run is still a successful `run_shell` call (the exit code is in the
  text), so once used, each long log becomes a receipt before trim runs. Trim
  then only touches what masking leaves: results under `mask_min_chars`. On
  the test-fix and build transcripts it saves nothing at either window size.
  On exploration (re-read files and repeated listings, mostly under the masking
  threshold) it saves 1% of characters and halves the passes at 65,536 tokens.
  At 32,768 tokens it removes both summary calls but sends 4% *more*
  characters: a summary resets the context to a small size, so averting one
  leaves the later prompts larger.
- **Without masking, trim cuts summary calls on every transcript** (5 to 2, 4 to
  0, 3 to 1) and sends 2-7% fewer characters. That beats the config-only arm,
  which saves fewer summary calls (5 to 3, 4 to 3, 3 to 2) and sends 10-11% more
  characters because the context sits higher between passes. Trim plus the
  wider gap makes the fewest summary calls but sends more than trim alone.
- **The config-only arm** removes summary calls wherever there are any, always
  at a character cost (8-30% more with masking at 32,768 tokens).
- **"Needed again" says nothing on fixed scripts.** Nearly every trimmed
  `pytest` or `make` output recurs within 10 turns because the scripts re-run
  the command after each fix, not because the trimmed lines were needed. Only
  live sessions can show whether head-and-tail loses something; the #639
  counters (`elide_only_compactions`, `read_artifact_calls`) are where to look.

The synthetic transcripts model typical sessions; they are not a sample of
them. Fewer summary calls is what 2609.20804 measures as efficiency (fewer
lossy rewrites and model calls). The rules stay on by default: in every case
trim makes no more summary calls than the baseline and never sends more characters
than the config-only arm. Their reach is mostly sessions without masking (chat, or
`read_artifact` denied) and small repeated results.

## Summaries build on the previous one

A summary replaces the older turns with one `[Context summary]` message
right after the pinned system prompt and task. The next summary request does
not fold that message into the conversation excerpt, where it would be the
first thing cut when the excerpt is over its budget. It goes whole into a
separate **Prior notes** block ahead of the excerpt, and the prompt tells the
summarizer to update those notes rather than restate them (#640). The block
holds the summary text only: the saved `update_notes` text is appended again
by the new summary message itself. The runner keeps the last summary's text
in `run["summary"]` (and the notes it was framed with in
`run["summary_notes"]`), carried into follow-up runs like the notes, and uses
it when the message is exactly what that summary produced, so a summary that
quotes the saved-notes heading is not cut short and a rewind that restored a
different summary is not mistaken for it. Otherwise only the exact saved-notes text is cut
from the end of the message; when that doesn't match either, the whole body
goes into the block, since repeating stale notes is better than dropping
findings. The excerpt's budget (45% of the context
window) shrinks by the block's size, so the request stays within the same
total. The newer messages are removed once summarized, so the block never
takes more than half of that budget from them: a longer block keeps its start
and end and loses its middle, marked as shortened.

## Overflow compaction

Compaction normally runs before a model call, on an estimated size. When the
estimate is short and llama-server rejects the prompt (HTTP 400 with
`request (N tokens) exceeds the available context size (M tokens), try
increasing it`, the message of the pinned b10950 build; the match is
`llm.CONTEXT_OVERFLOW`), the runner makes room and retries the call. The ways to
make room stand in one list in the code (`Runner._compact_on_overflow`), and the
runner goes down it until the server takes the prompt or nothing is left (#1394).

At the first refusal, the estimate decides:

1. Old tool results that a [mask batch](#batched-masking) hasn't reached yet
   are masked.
2. With a valid saved state it [resets the round](#round-reset), and for that reset
   goes by the number of tokens in the server's message instead of the estimate.
   Without one, it leaves out [context blocks of an App](#a-full-window) if that
   alone makes enough room.
3. If that isn't enough, it runs one forced elide-and-summary pass, whatever
   `summarize_at` says.

When the server refuses a retry, the estimate was wrong, and it no longer decides
whether one of these two steps is tried:

4. At least one more message with blocks of an App goes before each further try,
   until none is left, whatever number of tokens the server names.
5. One last elide-and-summary pass runs, also if there was one in step 3. Which
   messages the summary covers, and how long its own prompt can be, goes by the size
   of the refused prompt where the estimate allows more. So older work goes into the
   summary that step 3 would keep for a larger window. Trimming and shortening old
   tool results still go by `context_tokens` and the last messages. If this pass
   changes nothing, the prompt isn't sent again.

A run can still end although there was a way left: the server can refuse the last
summary's own prompt too, also with a window as large as `context_tokens`, and the
runner doesn't try a shorter one.

The blocks go before that last pass because a summary puts the person's requests in
other words, also those that a reset has kept. The pass is there because a run that
goes on is worth more than that.

Masking emits a [`mask` event](#the-mask-event). Each other step emits a `compaction`
event like a threshold one plus `reason: "overflow"`. Its `tier` is `round_reset`,
`summary`, or `elide` when only blocks were left out, there was too little to
summarize or the summary call failed. Step 5 emits none if there was nothing to
shorten or to summarize. Other HTTP 400 errors are not retried.

### A full window

What an App sends as context blocks can fill the window, also after the model's
last reply, where a reset keeps everything. So when the server refuses a prompt,
blocks are left out, oldest first, until the context has room for a reply by the
estimate (#1394). The estimate spreads the server's count for the whole prompt evenly
over its characters. If masking, a reset or a summary already made that room by the
estimate, no more blocks go before the next try. All the blocks of one call to the App's context route are one
message, and go together. No more of these messages go than are needed: what each one
frees is counted together with the note that comes in its place.

So a block can go although there was room without that: when masking took a result
with many tokens a character, what is left counts as larger than it is. And when the
server's own output limit ended a reply, not the window, the window counts as smaller
than it is, and more blocks can go than needed.

With the list above, one turn asks the model server at most three times more than
there are messages with blocks, not counting a summary's own call and tries after
another error. A server whose window is smaller than `context_tokens` gets a shorter
prompt in the same way.

A reply that the window cut off costs blocks too, before the next call: in a reset
if the state is valid, otherwise only the blocks if they are enough. If they
aren't, the elide-and-summary pass runs as its thresholds say, and blocks go as far
as there is still no room.

- A reset never leaves out or shortens what the person sent because a block needs
  the room. The limits under [Later requests](#later-requests) still apply to it.
  A session without a saved state can reach `summarize_at` because of a block: the
  summary then covers requests, in some cases the newest one too, and the next reset
  puts back what fits those limits. The last step after a refusal can do the same,
  also with a saved state.
- The model reads a note with the number of messages that are left out, also after a
  later reset or summary. They don't come back: the App has to send the blocks again
  if they still matter.
- The `compaction` event has `app_context_left_out` with the number of messages with
  blocks that this pass left out, also when an ordinary reset had no room for them or
  a summary none to carry them to the next reset. The transcript and the command
  line say so on the compaction's line ("app context messages left out for the
  model"). The transcript still has the blocks themselves.
- Blocks sent with the start of a session are part of its system prompt and stay.
- Only a refusal in llama-server's words counts as one. With a server that refuses in
  other words the run fails with that server's message and no block is left out, also
  where a reset kept older requests beside blocks that fill the window.

When the server still refuses after the last step, or that step changes nothing, the
run fails with `model_error`. The error has the server's message, says that the
window is full, and tells the person to start a new session or to rewind this one to
an earlier checkpoint if it has one. A run whose replies the window keeps cutting off, with no
block left, isn't refused: it ends with `empty_replies` and without that error.

## Round reset

After masking, compaction may **reset** the conversation instead of eliding or
summarizing. That happens for an explicit `reset_round` tool call, or when
estimated tokens reach `compaction.reset_at` of the context window. Both paths
use the same check: a valid saved state must exist (`update_state` succeeded
and the run still holds that object). The check runs at the moment the reset
would apply, so a scheduled reset is skipped if state was cleared in between.

`reset_round` without a valid saved state returns a tool error telling the
model to call `update_state` first and does not schedule a reset. A threshold
trigger with no valid state falls through to ordinary elide/summary and does
not increment round-reset accounting. A successful reset keeps the pinned
head, injects the tagged state (including derived `files_modified`), a fixed
next-step message and what was sent to the session after the first message
([Later requests](#later-requests)), and keeps the latest exchange: the model's
last reply with everything after it.

After a first reset, the threshold resets the context again only when that frees
at least 10% of the window, or when the window has no room left for a reply of
`max_tokens` (at most half the window is held free for it). Until then the
context stays as it is, without elide or summary, and grows past `reset_at`. So a
newest request that alone holds the context over `reset_at` doesn't cause a reset
before every model call, unless it also takes the room for the reply. An explicit
`reset_round` always resets. So does the next turn after a reply that the window
cut off, and the next turn on which a reset is estimated to have room for a
shortened request that wasn't put back before ([Later requests](#later-requests)).
All of this needs a valid saved state.

### Later requests

The first message of a session is pinned. Later requests follow the next-step
message, oldest first, each as a user message of its own (#1364). A note of the
harness stands before them: the saved state may be older than they are, and
where the two differ the requests count, the newest first. An App's context
blocks stand before that note, under another one that says they are information
and no request.

| How the words reach a native session | After a reset |
| --- | --- |
| The first message | Kept, pinned |
| A later message that starts a new run | Kept as a request |
| The owner's review comments, and the request to take a secret out of the branch's history | Kept as a request. The harness writes the text, and review comments quote code, but it is sent because the owner asked for that work |
| A message during a run | Kept as a request |
| A fork's instruction | Kept as a request, after those the fork inherits. In a fork that starts from a transcript digest it is part of the pinned first message |
| An App's message | Kept as a request |
| An App's context blocks, sent after the start | Kept as information, in the room that requests leave. In the latest exchange they stay until [the window is full](#a-full-window) |
| An answer to something the agent asked | There is no question tool: the answer is a later message, so it is kept as a request |
| The note on a denied approval | Not kept once it is older than the latest exchange: it is part of a tool result |

The kept messages share a limit of 0.3 characters for each token of the window:
19,660 characters for 65,536 tokens, a tenth of the window at three characters a
token. The limit is lower where less than that is left of the window after the
first message, the saved state, the latest exchange and a reply of `max_tokens`.
Requests in the latest exchange stay in any case, and use up the limit too. An
App's context blocks there take no room from older requests. Above the limit:

- The newest request stays whole, also when it alone is over the limit: it is
  what the model is working on. One of up to 2,000 characters is never cut, even
  if the run then ends because the window is full. A longer one is shortened to
  its start and its end, at least 2,000 characters in all, when the server
  refused a prompt or the window cut off a reply, and the request doesn't fit the
  window beside the rest and the room for a reply. It stays whole if the cut would
  free less than its own mark takes. The text says that the missing part can hold
  a limit or a condition, and to ask or go carefully.
- Older requests get the room that is left, the newer ones first. Those that
  don't fit are left out, but the newest of them is shortened to its start and
  its end when at least 1,000 characters of room remain.
- Older context blocks come last, and are left out when they don't fit. A note says
  how many messages with blocks are left out.
- The note on requests says that others can be missing. Where no older request is
  kept, a note says that some earlier messages are left out.

A shortened request comes back whole at the next reset that has room for it, for
an older one within the limit above. When no other reset is due, the harness
resets for that alone, at most once for each request. It estimates the room
before each call from the server's count of the last prompt, so it can be a call
late. It can be too early when the request takes more tokens a character than the
rest, or when the whole prompt has fewer than 1.5 characters a token: the estimate
doesn't go lower. A request that was put back and then shortened again waits for a
reset that happens for another reason. Like every reset, the one that puts a
request back drops the exchanges before the latest one.

When the newest message is shortened, the `compaction` event has
`newest_message_shortened: true`, and the transcript and the command line say so
on the line "Round reset". A later reset without it means the model sees the
newest message whole.

What is stored tells a request from a text of the harness; what the text says
doesn't count (`harness/authorship.py`). The harness marks its own texts with a
private key: nudges, the saved state, the next-step message, these notes,
summaries. A reset and a fork mark the messages they keep. A message without a
mark counts only if the event log of the session, or of one it was forked from,
holds it as sent. The keys go with the context through checkpoints, rewinds and
forks, and are taken out of every request to the model server.

So a conversation from before these marks, or one that an older version went on
with, keeps its requests and none of the harness's texts. Two things are lost
there: what a reset or a summary of the older version dropped, and, in a fork
that the older version made, the later requests inherited from a parent that has
been deleted since.

A **summary** keeps the messages it stands for beside it, unseen by the model,
and the next reset puts them back under the same limit. Until then the model has
the summary's words for them. Only the newest request stays in sight beside the
summary, when a reset has kept it before. A shortened request that a summary takes
in counts as put back: if the next reset shortens it again, no reset comes for it
alone.

## Workspace guidance and repo map

Native (local-model) agent sessions on the tower carry the repository's own
guidance file in their system prompt (#642): `AGENTS.md` at the workspace
root, or `CLAUDE.md` when there is no non-empty `AGENTS.md`. Nested files,
`.claude/CLAUDE.md` and user-scope files are not read. The text is capped at
16,000 characters, the same cap hosted Claude uses for `CLAUDE.md`, and a file
reached through a symlink or junction is skipped. It goes after the project
`instructions` and any skills, inside a `<workspace-guidance>` section whose
first line names the file. With the experimental repo map on, the map follows
it.

Both are added once, at the session's first run after the clone, and refreshed
only by a successful round reset, so the prompt prefix stays cache-stable
within a round. An edit to `AGENTS.md` mid-round reaches the model at the next
reset. Hosted backends are unchanged: Claude gets `CLAUDE.md` through
`--append-system-prompt` and Codex reads `AGENTS.md` itself.

The file is trusted like the rest of the workspace, as the repo map is: reading
it does not taint the session. A project whose repo is untrusted should be
treated as untrusted as a whole. Because the harness's own repository has an
`AGENTS.md`, native sessions on an agent-harness project now see it.

## Plan re-injection (experiment)

`planning.reinject` (#641, off by default) tests arXiv 2609.20804 Finding 4:
the agent's saved plan, re-injected on every turn and never stored in the
history, kept the weakest model from ending runs with no edit. With the flag
on, a native agent session (backend `local`, kind `agent`) works like this:

- Every model call gets the `plan` and `next_step` from the session's saved
  `update_state` object, when that object passes `STATE_SCHEMA` and at least
  one of the two fields is non-empty. The text (`Plan:` and `Next step:`) is
  capped at 1,200 characters: a longer one keeps its start and its end, with
  `…` between them. It goes after a blank line and the line
  `[current plan, from update_state; not part of the conversation]` at the
  end of the last message's content (a `tool` result, or the user's own
  message), in a deep copy of the request (`harness/planning.py`,
  `Runner._outgoing`). It adds no message and changes no role, so Qwen3-family
  templates still render the reasoning of the assistant turns after the last
  user message. `s["context"]`, the transcript, checkpoints, compaction,
  masking and the events never contain it.
- Nothing is inserted above the newest turn, but the previous request's plan
  sits before that request's reply, so each call departs from the cache at the
  old plan and re-reads the previous reply too. On the Qwen3.6 hybrid model the
  server also falls back to a checkpoint up to 516 tokens before the end of the
  previous prompt. Measured in
  [`prefix-cache-study.md`](prefix-cache-study.md): a turn's median prefill goes
  from 0.18 s to 1.33 s.
- One sentence asking the model to keep its plan current with `update_state`
  is added to the system prompt when the session is created. It is fixed for
  the session and never breaks the prefix.

With the flag off, the request is the stored context object itself, byte for
byte the same as before the flag existed. Chat, App-tools-only and hosted
sessions never get the plan or the sentence; hosted CLIs keep their own plan
tools. The flag is file-only (`config/harness.yaml`) and validated at load:
`planning` must be a mapping whose only key, `reinject`, is `true` or `false`.
The fake model ignores the block when it picks a script, so fixtures behave
the same either way.

### Canary comparison (owner, on the tower)

Run this before turning the flag on by default. It needs the local model and
the GPU, so CI never runs it.

1. **Baseline, flag off: the nightly history.** With `planning.reinject`
   absent or `false`, take the latest 5 `complete` rows from the daemon's
   database (`data_dir/harness.sqlite3`, [canary-evals.md](canary-evals.md)):
   `SELECT sha, pass_rate, turns, prompt_tokens, attempts FROM canary_results
   WHERE status = 'complete' ORDER BY finished_at DESC LIMIT 5`. Their median
   pass rate is the regression rule's baseline. `turns` and `prompt_tokens`
   are run totals, so compare them per valid attempt.
2. **Same commit, both arms.** The nightly runs each commit once, so a
   flag-on night would also differ in code. Stop the daemon and, on the
   deployed commit, run `python -m bakeoff.canary` (flag off) and
   `python -m bakeoff.canary --plan-reinject` (flag on, whatever
   `harness.yaml` says), twice each, alternating. Each run takes up to
   `canary.total_cap_seconds`. Results land in `runs/canary-*.json` and
   `runs/canary-plan-*.json`: per attempt `ok`, `status`, `turns` and
   `prompt_tokens`. Count only `done`, `failed` and `wall_limit` attempts
   (`harness.canary.valid`).
3. **Compare** per arm: pass rate (passes over valid attempts), median turns
   per valid attempt and median prompt tokens per valid attempt. Check the
   same-commit flag-off arm against the nightly baseline as a sanity check.
   One task's two attempts are about 11 points of the 18-attempt set, so
   treat a smaller difference as noise unless more runs repeat it.
4. **Record** the numbers in the table below, then decide whether to turn the
   flag on by default (a separate change).

| Arm | Commit | Runs | Valid attempts | Pass rate | Median turns | Median prompt tokens | Source |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Nightly baseline (off) | | 5 | | | | | `canary_results` |
| Same commit, off | | 2 | | | | | `runs/canary-*.json` |
| Same commit, on | | 2 | | | | | `runs/canary-plan-*.json` |

Results: not yet run.

## Delegated edits

`delegate_edit(paths, instruction, task_id?)` keeps file contents out of the
worker's context for code edits. The daemon reads the listed workspace files
itself (strict UTF-8, no line numbers; a decode failure or NUL byte is a
"binary file" error; each file at most the read cap, all of them at most half
the context window), sends them with the instruction to the session's model in
a fresh context capped at 4096 completion tokens, and parses a JSON list of
`{path, old_text, new_text}` edits. Every edit must match exactly once and
edits must not overlap. The proposal and the sha256 of each file's text are
stored on the run; the worker gets back only
`{patch_id, summary, status, error}`.

`apply_delegated_edit(patch_id)` rechecks the hashes, then writes the whole
proposal or nothing. Its policy decision is that of an `edit_file` of each of
its files (the strictest wins), and an approval shows the proposal's diff. A
stale file is an error and does not use up a delegation.

An edit (keyed by `task_id`, else the sorted file list) may be delegated three
times per run, failed calls included; the count lives in
`run["delegate_edits"]`, survives round resets and restarts, and is cleared
when a proposal for it is applied. Delegate tokens are added to session totals
(not as turns) and tallied in `delegate_tokens` on the run and in totals; they
don't count against the run's completion budget. Only local-model agent
sessions on the tower with a workspace are offered these tools.

## Tool-schema overhead

Every model call sends the session's full tool list, and those schemas take
window space that is not in the context list. Each `turn_metrics` event
records `schema_count` and `schema_tokens` (the schemas' JSON characters
divided by the session's `chars_per_token`, the same estimate compaction uses
for its thresholds); session totals add `schema_tokens` per turn, and the
session metrics API sums it in `aggregate.schema_tokens`.

Measured with `python scripts/measure_schema_overhead.py` on 2026-10-12 against
the checked-in config (no model, chars per token 3.0, 64K window). Real token
counts are usually a little lower, since JSON tokenizes at more than three
characters per token.

| Toolkit | Schemas | Est. tokens |
| --- | ---: | ---: |
| Core (`list_files` to `finish`, including `verify` and `update_notes`) | 12 | 1850 |
| `read_artifact` | 1 | 172 |
| `delegate_edit` and `apply_delegated_edit` | 2 | 510 |
| Web | 2 | 360 |
| Memory library (writes on) | 5 | 792 |
| Session search | 2 | 379 |
| Homelab | 6 | 878 |
| Images | 1 | 442 |
| Skills | 1 | 438 |
| Remote control | 1 | 226 |

| Profile | Schemas | Est. tokens | Share of 64K |
| --- | ---: | ---: | ---: |
| Chat session (web) | 2 | 360 | 0.5% |
| Hosted split mode, harness MCP tools (+ web, session search) | 10 | 1731 | 2.6% |
| Default tower agent (core, `read_artifact`, delegate pair) | 15 | 2533 | 3.9% |
| + web, session search | 19 | 3272 | 5.0% |
| + web, session search, memory (writes on) | 24 | 4065 | 6.2% |
| Every built-in toolkit | 33 | 6050 | 9.2% |

Hosted CLIs (Claude Code, Codex) add their own built-in tools and defer them
themselves; the hosted row counts only what the harness serves over MCP, and
their windows are larger than 64K. MCP client catalogues (up to 128 tools per
session) depend on the configured servers and are not in the table; a
session's `turn_metrics` show their real cost.

Deferred loading (#645 phase 2) was not built. The schemas it would defer
(`update_notes` 92 tokens, `verify` without checks 155, memory writes 395,
homelab 878) save 0.4% of the window in the default profile and at most 2.3%
with every toolkit on, before the cost of a `tool_search` schema. Local
sessions also keep the tool list in llama.cpp's cached prompt prefix, so it
costs window space but is not recomputed each turn, while adding a deferred
schema mid-run would change that prefix. Revisit if a session's
`schema_tokens` show a large MCP catalogue.

## Counters

Each `turn_metrics` row carries these increments since the previous row, and
session `totals` adds them up (#639). They measure what masking, editing and
elision cost, and they change no behaviour. `summary_averted` is set on each
`elide` compaction event; it is `true` when elide alone brought the context under
`summarize_at`, so no summary call followed.

| Field | Counts |
| --- | --- |
| `read_artifact_calls` | `read_artifact` calls that ran, failed ones included; argument-validation rejections do not count |
| `read_artifact_repeats` | successful recoveries of a digest already recovered in the session |
| `edit_mismatches` | `edit_file` calls rejected with `must appear exactly once` |
| `elide_only_compactions` | `elide` passes with `summary_averted` set |

## Research backlog

[Context Language Models](context-language-models-research.md) is a concept to investigate (2026-10-01); the note describes a proposed comparison with the current implementation.
