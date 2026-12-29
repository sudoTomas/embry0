# Watching embry0 itself

embry0's log watcher can watch the deployment it runs in: its own
orchestrator, MCP server, frontend, Postgres and registry containers. A fault
in those logs becomes a draft issue on embry0's own repository, deduped by
signature like any other stack, and a human accepts it by adding the trigger
label. Nothing about the self stack is special in the code — it is one more
`watcher_stacks` row — except the one thing that would otherwise make it
unsafe, the recursion guard below.

Issue: #378. Per-stack configuration: `docs/configuration.md` (the
`WATCHER_*` table gives the global defaults a row can override) and
`PUT /api/v1/watcher/stacks/{owner}/{name}`.

## The recursion guard

The watcher logs. A broken watcher logs errors. A stack whose logs include
embry0's own would therefore see the watcher's `watcher_tick_failed` lines,
analyse them, and — if that analysis fails — produce more of them for the
next tick: a loop, and a paid one. Measured on a production deployment
over the week before the guard, 43 of the 60 lines the self-stack selector
matched were the watcher's own.

So the tick drops every structured line whose `event` starts with one of
`OWN_EVENT_PREFIXES` (`watcher_`, `log_signatures_`, `log_clustering_`)
before counting, clustering or analysing its window
(`embry0/services/watcher_recursion.py`). A window that was nothing but
watcher lines is a quiet tick. This holds whatever the stack's LogQL says; a
test reads every `logger.<level>("…")` event name in the watcher family from
the source and fails if one falls outside the prefixes.

The same guard drops embry0's own log reads. An analysis drills down through
`GET /api/v1/logs/query`, and so do the dashboard's Logs page and
`logs_query` over MCP. Each read leaves lines that quote its query: every
hop's access line carries it in the URL, and the route logs it as
`logs_queried`. A query is made of the words a selector looks for
(`Traceback`, `ERROR`), so before this guard each analysis seeded the next
tick with its own drill-down, and the tick paid to read it: 10 of 50 runs on
one deployment. A line counts as a log read when it carries
`/api/v1/logs/query?` or its `event` is `logs_queried` (`LOG_QUERY_URL`,
`LOG_QUERY_EVENTS`); a traceback raised inside the route is a separate line
and is kept.

"The watcher is broken" is deliberately not the watcher's to report. The
dead-man alerts in the monitoring stack (`Embry0WatcherNoVerdict3h`,
`Embry0WatcherBacklogStall`, `Embry0WatcherAnalysisFailureRate`,
`Embry0WatcherNeverAnalyses24h`, `Embry0WatcherOnlyQuiet2d`) evaluate per
stack and do that.

A quiet tick (`skipped_quiet`: fewer than `WATCHER_MIN_LOG_LINES` matches
once the watcher's own lines are gone) is a **verdict**, not a stall: a stack
that logs nothing for a night is the loop finding nothing. It refreshes the
dead-man gauge (`embry0_watcher_last_verdict_tick_timestamp_seconds`), and
so does the startup seed after a restart — but it does not advance the query
window, which keeps widening until it holds enough lines for one analysis,
and it leaves `embry0_watcher_last_analysed_tick_timestamp_seconds` alone.
Until 2026-09-27 the dead-man read the analysed gauge, so it paged for this
stack on every quiet night; a busy application stack never showed it because it is
never quiet. The hole that opens — a LogQL that matches nothing, forever,
looks exactly like a calm stack — is `Embry0WatcherOnlyQuiet2d`'s to cover:
verdicts fresh, no analysis in two days. Both are seeded gauges, so a
counter-reset on deploy cannot fake either condition.

## The selector

embry0's orchestrator writes structured JSON (`{"event": …, "level": "error",
…}`); uvicorn, nginx, Postgres and the registry write plain text. Two
consequences shape the selector:

- The body-text regex an application stack typically uses (`(?i)(error|exception|traceback)`)
  is far too loud here — 429 lines a day, almost all of them the watcher
  logging its own LogQL string, `docker_cmd` debug lines quoting SQL, and
  Postgres statements. The level is what matters, and for a JSON line the
  level is a field.
- No `| json` stage. On a stream that mixes JSON and plain text the stage
  errors on every plain-text line, and while a log query still returns those
  lines (tagged `__error__`), every **metric** query over the pipeline fails
  outright (`pipeline error: 'JSONParserErr'`) — which is what the partition
  checks below, and any dashboard, would run. Line filters (`|~`, `!~`) never
  touch a plain-text line. The level of a JSON line is therefore read
  in-process, by parsing it (`embry0/services/log_levels.py`); the selector
  only narrows on the literal `"level": "(error|critical)"`.

The selector; the second line is `LOGQL_OWN_EVENTS_EXCLUSION` and the third
`LOGQL_LOG_QUERY_EXCLUSION`, both from `embry0/services/watcher_recursion.py`,
so neither can drift from the guard:

```
{compose_project="embry0"}
  |~ "\"level\": \"(error|critical)\"|Traceback"
  !~ "\"event\": \"(watcher_|log_signatures_|log_clustering_)"
  != "/api/v1/logs/query?" !~ "\"event\": \"(logs_queried)\""
```

Measured on a production deployment (2026-09-24, Loki 2.9.8):

| query, over 7 days | lines |
|---|---:|
| `{compose_project="embry0"}` | 254,522 |
| `… \|~ "\"level\": \"(error\|critical)\"\|Traceback"` | 60 |
| of which the watcher's own events (dropped by the guard) | 43 |
| after the exclusion | 17 (≈2.4 a day) |

Each filter was shown to partition the stream exactly (matched + inverse =
total), which is the proof that nothing is lost to a parse error — the same
check #368 used for the level filter.

Deliberately **not** selected:

- Postgres `ERROR:` lines. They are real when they come from the
  orchestrator, but the same container may also serve unit-test scratch
  databases (the test recipe in `CLAUDE.md`, "The local test baseline is not
  green", used it until #529 moved it to a throwaway server), and every test
  run logs foreign-key and unique-constraint violations that are the tests'
  own. On this deployment that was eight bursts in a week, every one
  a test run.
- The registry's logfmt `level=error` lines. `blob unknown` and `manifest
  unknown` are how a `docker push` asks whether a layer exists; the bootstrap
  push produces a burst of them on every restart.

## Caps

Around two matching lines a day means the global `WATCHER_MIN_LOG_LINES`
(5 per hourly window) would never let a tick analyse. The self stack sets
`min_log_lines: 1` — a single error in embry0 is worth reading — and tighter
spend caps to go with the lower floor. All of these are row `settings`
overrides; every key is in `OVERRIDABLE`
(`embry0/services/watcher_stacks.py`).

```json
{
  "min_log_lines": 1,
  "max_open_proposals": 2,
  "max_full_cap_analyses_per_day": 2,
  "job_budget_usd": 1.0
}
```

The `skip_unchanged` comparator (#291) and signature dedupe (#290) apply as
on any stack, so the same fault firing every hour is analysed once, once
skipping is on: the settings document's `watcher.skip_unchanged_mode`, `shadow`
by default, or the stack's own (the deployment's to set).

## Signature masks

A finding is keyed on its log signature: the line with its variable parts
masked (`embry0/services/log_signatures.py`). The built-in masks cover
timestamps, pids, e-mail addresses, UUIDs, IP addresses, hex, Kubernetes
Deployment pod names such as `checkout-7d9f8c6b5-x2k4p`, read as
`checkout-<pod>` (#833: a JSON logger writes the pod's name as the host,
and a deploy renames every pod; the five-character suffix is Kubernetes' own
alphabet, which has no vowels, and the pod-template hash ten of its
characters, `4` to `9`, `b`, `c`, `d` and `f`, read before the hex rule, so a
hex run of another shape is no hash; a DaemonSet's or a Job's
`<name>-<suffix>` is not read so, as `proxy-https` has that shape, nor is a
name that ends in one of 16 words of that alphabet such as `https`, `pgsql`
or `html5`; a `<hex>` or `<n>` before a suffix is a pod's hash only in a
template stored before the rule, never a stack mask's on a line. Two lines
that differ only in a token the rule reads as a pod are one signature, whose
window is sized from both, so a case on it can read healed sooner than it
would alone: a number then a five-letter word with no vowel that is not one
of the 16 (`build-20261215-sshfs`) still reads as a pod. A hex run that is
no hash, a decimal or a number of 13 digits or more before such a word is
kept as `<hex>` or `<n>`, so the template reads as a pod's when read again;
a case on it is judged by its own raw samples, which still give its
template, and one with no sample is never settled),
long opaque tokens, upper-case record numbers such as `ORD00000000001`,
numbers, thread names, and, last, per-request correlation ids such as
`checkout-lq3k9z2a-x81fp0ce`, read as `checkout-<id>`: a name, then two
parts that are not a name's. Beside a run of hex or a leading number
(`trace-<hex>-…`, `upload-<n>-…`) the other part is a name only as a word
to say with no digit in it (`node-22-alpine`). Otherwise two parts are a
name's when both read as names (a word with a number after it or inside
it, a year, a version) and one of them is a word to say or a version
number after it, or both are words with a number after them:
`redis-cache01-primary`, `react-i18next-provider`, `node-c5xlarge-useast1`,
`acme-invoices-2026q4`, `bcprov-jdk18on-1.78.jar` and `db-mssql19-sqlsrv1`
keep their words, quoted or not, and a token the earlier masks folded
keeps the template it had (`sess-<hex>-<hex>`, `order-<n>-<n>`). What a
rule on one token cannot tell apart: about one base-36 clock-and-random id
in twenty-four reads as a name and a word and is not masked; a random part
beside a word (`payment-intent-<random>`) reads as a numbered name two
times in five; and two numbered names side by side
(`pg15primary-pg15replica`) read as an id. A stack whose ids are of these
shapes adds a mask of its own for them.
Each takes time linear in the line and reads its first 16,384 characters;
a template keeps 320, so a longer line reads as its first 16,384 would.
A record id in a format of the stack's own passes through them, so one
recurring fault becomes a new signature on every line: always new, never
deduplicated, counted once per id. A stack adds masks for its own formats
in its `signature_masks` setting (#172):

```
PUT /api/v1/watcher/stacks/{owner}/{name}
{"logql": "...", "settings": {"signature_masks": [
  {"pattern": "(?a)\\brec_[a-z0-9]{7}\\b", "replacement": "<record>"}
]}}
```

`WARN invoice sync failed for record rec_7hq2kx9: upstream timeout` and the
same line for `rec_m4p8zt1` are then one signature, `WARN invoice sync
failed for record <record>: upstream timeout`.

- **In addition to the built-in masks, and first.** The stack's masks run on
  the raw line, in order, before the built-in ones, so a pattern is written
  against the line as Loki shows it. After the built-in masks
  `rec-000123-a7` would already read `rec-<n>-a7`, and a pattern for the
  whole id would match nothing.
- **This stack's lines only, everywhere.** The clustering, the signature
  memory (`log_signatures`) and the attribution of a finding to the line
  its evidence quotes all use the same masks, so a line has one signature.
- **Read every tick.** A PUT applies to the next tick without a restart, as
  does every other change to the stack's row (#746). A row that cannot be
  read keeps the masks of the tick before.
- **Checked at write.** `pattern` is a Python regular expression of 1 to 500
  characters that compiles, that the mask engine below can match, and that
  cannot match an empty string anywhere. `replacement` is a placeholder like
  the built-in ones: a lower-case word in angle brackets, at most 32
  characters with them, that the built-in masks leave as it is (`<deadbeef>`
  is hex to them); `<id>` when left out. A mask that writes `<hex>` or `<n>`
  over a pod's hash (`\b[0-9a-f]{6,}\b` → `<hex>`) turns the pod rule off for
  the stack, since the rule reads those as a hash only in a template stored
  before it: each new pod's line is then a line of its own, similar to the
  last pod's, so a case whose error goes on in new pods reads inconclusive
  rather than healed, and each new pod's line is filed again. At most 50 masks. Anything else is a
  422 naming the entry, such as `settings.signature_masks.0.pattern: Value
  error, 'rec_[' is not a Python regular expression: unterminated character
  set at position 4`, or `... 'rec_(?=\d)\w+' cannot be used as a mask:
  look-ahead and look-behind ((?=, (?!, (?<=, (?<!) are not supported`.
- **A stored mask that no longer checks is left out alone.** Masks stored
  before they were matched by the engine below can hold one it refuses
  (look-around and back-references were accepted before). The tick leaves
  out that entry and applies the stack's others; the stack's view
  (`GET /watcher/stacks`, `GET /watcher/stacks/{owner}/{name}`) lists each in
  `refused_signature_masks` (`index` in the stored list, `pattern`,
  `reason` as a write would refuse it); `watcher_signature_masks_refused` is
  logged once per stack at error level, and at startup written once to the
  audit log under the same name, by `embry0:watcher`. A PUT of the list as
  read back is a 422 until those entries are fixed or removed.
- **They run on every line of every tick, in time linear in the line.** A
  mask is read with Python's own parser, so it means what it means to `re`,
  and matched by RE2 (`google-re2`, `embry0/services/linear_regex.py`),
  which never backtracks: a pattern such as `(\w+\s?)+$`, which `re` would
  take exponential time on, takes time linear in the line like any other.
  How long depends on the pattern and how often it matches, within bounds
  checked at write: one mask on a 4,096-character line took at most about
  15 ms (a pattern matching every character, measured on generated
  patterns), most well under a millisecond. The masks read the first 4,096
  characters of a line, and of what each leaves: a template keeps 320, so
  only a line whose first 4 KiB its masks and the built-in ones shorten
  below that reads otherwise than it would whole.
- **The same meaning as `re`, but for `\b`.** `\d`, `\w`, `\s`, `.` and
  `(?i)` keep their Unicode meaning, and `^`, `$`, `\A` and `\Z` theirs, in
  and out of multi-line mode. `\b` and `\B` count ASCII letters, digits and
  `_` as word characters, so beside a non-ASCII letter or digit (`é`, `中`,
  `٣`) they differ from `re`'s; under `(?a)` they are the same. A stack with
  such a mask logs `watcher_signature_masks_ascii_word_boundary` once, as a
  warning naming the masks; start the pattern with `(?a)` to say that is
  meant (it reads `\w`, `\d` and `\s` as ASCII too), or match the edge
  itself (`[^A-Za-z0-9_]`).
- **Refused at write**, being what RE2 cannot match with `re`'s meaning:
  look-ahead and look-behind, back-references (`\1`), conditional groups,
  atomic groups and possessive quantifiers (`(?>...)`, `a++`), `(?a:...)`
  around part of a pattern (start the pattern with `(?a)` instead), `$`
  outside multi-line mode together with a multi-line `^` or `$`. And, as
  they bound what one mask costs: repetition counts that make more than 100
  copies, a count inside another counting once for each repetition of the
  outer one (`[0-9a-f]{64}` makes 64, a UUID's groups 32,
  `(?:\d{1,3}\.){3}` 12, `(?:a{10}){10}` 110); and a pattern that compiles
  to more than 10,000 RE2 instructions. A Unicode class costs about 1,300 of
  them each time it is repeated (`\w{6}` is about 9,400), an ASCII one a
  few: write `[A-Za-z0-9_]{64}`, not `\w{64}`, for a long id.
- **A new or changed mask re-keys the lines it matches.** Their folded
  signature is new to the signature memory, so the next tick reads it as new;
  the per-id signatures it replaces go quiet. A case already open on one of
  those is moved to its line's new id on the first tick that sees the line:
  its stored template, normalized again with today's masks, is the line's
  template, so the watcher re-keys it (a `signature_rekeyed` event in its
  history, naming the id it had). From then on the dedupe, `skip_unchanged`
  and confirm-healed read the line's live id, and a proposal about it is a
  recurrence on that case, not a new draft. Only a case whose template
  today's masks change is re-keyed, and only to the one line it fits among
  those logged in the last 30 days, when that line is in the window and its
  own line is not among them: a template that fits two lines stays where it
  is, however the windows that follow fall. The database matches the
  template against all of those days' lines, however many others the stack
  logged, and only on a tick whose window shows one of the case's lines. A
  closed case keeps its id, and a regression of its line is still linked to
  it by its template, or by an id a re-key moved it from. The same holds
  when a built-in mask is added.
- **What confirm-healed reads for a watcher case.** Any sighting since the
  deploy is `not_healed`: under the case's id, under an id it had before a
  re-key, or under a line that one of its templates fits, the one it has or
  one it had before a move, matched with the stack's own masks as the
  watcher made the lines. So a case left where it was because its template
  fits two lines, or moved to one of two when the other was older than the
  watcher's 30 days, is not healed while the other fires. A case whose
  stored template today's rules would change (a built-in rule or a stack
  mask added since it was opened), and that no line it fits shows since the
  deploy, is `inconclusive`. A case's rate counts episodes of its line, not
  lines (#838): at most one per tick that recorded it and one per hour of
  its history, since a burst, a retry loop or a stack trace's lines say once
  that the fault happened, not how often. It is those episodes over the time
  from the first of them to the deploy, so the silence before the fix
  counts, and never faster than once per the silence that came just before
  the fix, nor once per the longest the line went unseen between two ticks
  that recorded it (`log_signatures.longest_silence`): the window is at
  least three times each. So a line that fires in business hours, in a
  nightly loop, or in bursts that ticks shorter than an hour read as several
  episodes, waits out the silence it shows every day, and a line that had
  already stopped days before the fix is too rare to judge. A silence is
  the time the stack's ticks read between two sightings (the spans they
  wrote and the windows quiet ticks read), summed, so the watcher or Loki
  down past the look-back, the part of a window Loki cut at the line cap or
  lines a tick could not keep are not the line's silence, and read time on
  either side of them still is; and it counts for 15 to 30 days after the sighting
  that ended it (kept per 15-day period, the current one and the one
  before), so the days an earlier fix held do not keep a regression's next
  fix from being confirmed for good. A weekday-only line whose last 15 to
  30 days hold a weekend is too rare to judge. A history of
  one episode (a burst, or a line seen once) has at most the longest
  window's rate, so it waits seven days, or is too rare to judge when it
  came long before the fix. A case too rare to judge stays pending for the
  longest window, watching for a sighting: `not_healed` if its line is seen,
  `inconclusive` once seven days pass silent. A loud, steady line counts
  one episode an hour, so its window is about three hours. A re-keyed case counts every id it
  had, a per-request id seen once included; with no row for any id it had
  before the move, its history starts at the move and it is read as one
  episode. The verdict's evidence says how: `episodes`, `rate_basis`
  (`episodes`, `silence_before_fix`, `longest_silence` or `one_episode`),
  `longest_silence_s` and `line_rate_per_hour`, the rate from lines
  alone. A stack whose masks or
  lines cannot be read waits
  for the next sweep. The sweep reads each stack's lines once, without
  their samples, and the database returns only the lines a template fits.
- **A case's line today** (#835). Every rule leaves a placeholder as it is,
  so a case's stored template, normalized again, shows a mask added since
  it opened but not one removed, renamed or narrowed: the template still
  carries `<record>` while the line no longer has it. So the sweep and the
  watcher also read the case's own line: the raw sample lines its signature
  rows kept from its first windows (`log_signatures.sample_lines`, each cut
  to the 16,384 characters a template reads), normalized with today's rules
  and the stack's masks now. When one of them gives a template the stored
  one is not, nor holds, the case is not settled, and the sweep reads the
  lines those templates are too: a renamed placeholder's line seen since the
  deploy is `not_healed`; after a mask removed, each record's line is its
  own, and silence is `inconclusive`. A watcher case none of whose ids was
  ever recorded is not settled either. The watcher moves a case to the line
  its samples give when they give one, the window shows it and does not show
  the case's own (`watcher_case_signature_rekeyed`, `by=line_today`); samples
  that give two lines leave the case where it is, and a proposal about one of
  them is counted on the case rather than filed. A case moved that way is
  never read as settled again: after a mask removed, narrowed past its
  samples or no longer compiling, the line its samples give carries their
  record's raw id, so its silence says nothing of the error's other
  records. A renamed placeholder cannot be told from that (a rename can
  narrow the mask too). So any rule change that gives the case's line
  another placeholder after the move (a rename, a wider mask or one under
  another placeholder, the mask restored, a built-in placeholder renamed in
  a release, a part learned to be a name) costs a working fix its `healed`,
  on every later attempt too (a fix retried after a reopen): it reads
  `inconclusive`. The verdict says why a case
  is not settled (`unsettled_by`: `rules`, `line_today`,
  `moved_on_line_today`, `no_row`). Each stack's samples are read once per
  sweep; the watcher keeps each open case's samples and line today until its
  template, its samples or the stack's masks change, and drops a closed
  case's, so a tick costs a lookup per open case. Raw lines stay in the
  process: the evidence holds ids and counts only.
- **Similar lines** (#833). A line can change under a case in a token no
  rule masks: a DaemonSet's pod, a host name of another shape, an id the
  rules let through. Its new template is then another signature, which the
  case's templates do not fit. So the sweep also reads, for each case, the
  lines whose outline is its own: the template with every token that holds a
  digit or a placeholder, and every hyphenated token ending in five
  characters of Kubernetes' alphabet, written `<*>`
  (`log_signatures.outline`, computed by the database with one function for
  the stored lines and for the case's templates). One seen since the deploy
  turns a would-be `healed` into `inconclusive`, never into `not_healed`, as
  two lines that differ only in such a token may be two problems (`HTTP2` and
  `HTTP3`, two node types). It does not end the wait: the case is judged once
  its window has passed, so a sighting of its own line can still give
  `not_healed`. The verdict names them (`similar_signature_ids`, the first
  50, and `similar_lines`). Cut templates compare their outlines whole, so a
  cut that falls elsewhere because a token before it changed length is not
  similar.
  The read answers one row per waiting case, the count and the first 50
  ids, however many lines share an outline.
  What it cannot see: a line that changed in a token with no digit, no
  placeholder and no pod's suffix, which no rule masks; its silence can still
  read as healed once the window has passed. The common ones at a deploy are
  blue/green host names (`checkout-blue` → `checkout-green`), Argo Rollouts'
  `active` and `preview`, and a primary/secondary failover; a stack mask
  (#172) that folds the name, such as `checkout-(blue|green)` → `checkout`,
  makes them one line. Among them too: a stack mask narrowed so that the
  case's own samples still fit it, while its other ids, which no longer do,
  hold no digit (#835).

The analysis is told what is already reported: every finding of the stack
still open in the ledger, whatever its age (the most recently seen 50, the
rest counted), then the titles filed in the proposal window. The tracker's
own list of open tickets is its most recently updated, so a draft nobody
touched for a while is not on it.


## Learned ids

The correlation-id mask judges a `<name>-<part>-<part>` token by its
characters. Some generated ids read as names to it (a random part beside a
word, `payment-intent-w02707bq`), so each occurrence is a signature of its
own, and some twin names read as one id (`node-c5xlarge-useast1a` and
`node-m5xlarge-uswest2b`), so two problems share a signature. A stack can
learn instead which of those tokens vary between lines that are otherwise
the same (#832):

- **What it reads.** For each fresh line of a tick (one after the end of
  the last window the stack's ticks read and recorded, so a window read
  again is not counted again), its frame: the template the built-in rules
  make of it under the stack's masks, cut where that template is cut, with
  each correlation-id token left out. Lines that share a template share a
  frame. For each token, its place in the frame and a hash of its name and
  parts; never the value (`signature_parts`, migration 179). Beside each
  signature row, every template the shape rule alone made of its lines
  where the decisions gave them another, and those lines' frames, each at
  its latest line (`signature_shapes`, `signature_frames`, uncapped, going
  with their row; a quiet sighting keeps its own templates): what `main`
  would have filed them under. These are kept from every line a tick
  reads, not only the fresh ones: a window read again (after a tick that
  did not move it) may hold a late line of another template in a row that
  moved on with a later line. They hold no count, so a line read twice
  changes nothing. A row and what is kept beside it are written in one
  transaction.
- **What it decides.** A place that shows `learned_ids_min_values` (3)
  distinct values, brought by more than one tick, is an id: its token is
  written `<name>-<id>` whatever its characters. A value from a second
  tick is needed, so a frame whose only values came in one window is not an
  id; but values from one noisy window count toward it, so one ordinary
  value in a later tick folds it, and one noisy line folds a frame whose
  earlier ticks already brought values. One seen in
  `learned_ids_min_ticks` (3) ticks with fewer values is a name: kept
  whole. A name that later shows enough values becomes an id; an id stays
  one, also when `learned_ids_min_values` is raised. A token with no
  decision is judged by its characters, as before, so a line seen once is
  templated exactly as it was.
- **Undoing it.** Delete the stack's rows from `signature_parts`
  (`DELETE FROM signature_parts WHERE repo = '<stack>'`, one place by its
  `frame_id` and `part`). Its running watcher finds its store holds fewer
  decisions than it read and reads them all again on its next tick, and the
  sweep reads the store on every pass, so no restart is needed. Turning the
  stack `off` or `shadow` stops applying them at once, for both. A stack
  forgets, once a day, the frames it has not logged for 30 days.
- **`learned_ids`**, a key of the watcher section that a stack may set in its
  own row, like every key of that section: `off` learns nothing; `shadow`,
  the default, learns and logs each tick how many lines its decisions would
  give another template (`watcher_learned_ids_shadow`, with `would_change`
  and `would_mask`), applying none; `on` applies them in every signature the
  stack's lines make: clustering, the signature memory, the attribution of a
  finding, the move of a case, and the confirm-healed sweep.
- **What turning it on does to open cases.** A token learned to be an id
  folds into the `<name>-<id>` its other values already had, so the line
  lands on a signature that exists, and an open case on the escaped template
  moves to it as on any mask added. Twins learned to be names split: the
  case's own raw line, read under the decisions, moves the case to its twin's
  line (see *A case's line today* above). Each split line is new to the
  signature memory, so one analysis is paid for it.
- **A case opened after its line moved** (#931). A decision applied, the
  stack turned `on`, or turned `off` or `shadow` again moves a line to
  another template, and a case open then moves with it. One opened
  afterwards is keyed on the new template only, whose row starts at the
  move, so the silence between the line's old row and its new one would
  be in neither. Confirm-healed reads every decision the stack made,
  whatever it applies now, and finds the line's rows under any of them by
  the shape-rule template kept beside every row a decision moved
  (`signature_shapes`), and by the shapes kept beside the case's own rows:
  those whose template the case's raw samples or templates may have had,
  each decided place whole or `<name>-<id>` as its decision allows, are
  the line's. Where the row the case is keyed on holds every value of a
  place (its template writes it `<name>-<id>`, or is cut before it), any
  value of its name there may be the line's: a row keeps its first
  window's samples only, which may be another value's. A row read only so
  counts for the line's history, and a line in it since the deploy is a
  similar line (`inconclusive`), as it may be another value's. A row the
  case left does not count: there a twin a name keeps apart is another
  line. A sighting in the other rows since the deploy is one, and their
  silences and the gaps between them and the case's rows count toward its
  longest silence (never toward its episodes, so the window only grows),
  for 15 to 30 days after the line came back, as the store counts any
  silence. The shape rule's row holds every value of a name, and was last
  written when the frame was decided: so a new value of a name decided
  long ago (an instance id a restart changed) counts the time since as its
  silence, and its case reads `inconclusive` after the full week, for a
  person to decide, where `main` reads `healed`.
- **A name keeps its token whole**, so another value of it is another
  template: the other twin's line, or the same instance id after a deploy
  restarted it, and on a long line one cut elsewhere. `main` masks both
  values and files that line under the case's own template. So for a case
  whose frame has a place decided a name, confirm-healed reads a line that
  `main` would have filed, since the deploy, under a template one of the
  case's lines had as a similar line, whatever its characters:
  `inconclusive`, where `main` reads `not_healed`. The templates are the
  ones kept beside the case's rows, whenever their lines came, and those
  of its raw samples and templates; a line counts by the time it last made
  that template. Twins `main` keeps apart (`svc-orders-primary` and
  `svc-billing-primary`, which the shape rule keeps whole) stay apart, as
  on `main`. Where a place of the frame is also decided an id, the case's
  rows hold the lines of every value `main` kept apart, so another
  value's line under a changed name (tenant 5's, where the case opened on
  tenant 0's) is similar too: `inconclusive` where `main`, reading only
  tenant 0's template, says `healed`. As the case itself: its own row
  firing for tenant 5 reads `not_healed`.
- **A bound on that read.** Each template a case's rows held costs a
  probe or two on every sweep pass (7 to 9 µs). Past 1,000 of them
  (`SHAPES_ASKED_MAX`) the case asks its frames' question instead: a row
  of one of the frames its rows held, seen since its deploy, is a similar
  line, and so is a row or a quiet sighting since then whose own template
  one of its rows held. That holds every line the templates would and
  more, so it errs safe: a working fix reads `healed` only when nothing of
  those frames was logged since the deploy, and a line of another value
  since then makes it `inconclusive`. Its templates are then read once,
  whole, and hashed against the rows the stack logged since the earliest
  such case's deploy, so the read grows with two things, neither of them
  probed one by one: the case's own templates (about 0.5 to 1 µs each) and
  the stack's rows since that deploy (read once a pass for every such case,
  under 0.5 µs each). On a store of 50,000 rows, with 2,000 to 50,000 of
  them seen since the deploy, a case of 10,000 templates read in 10 to 20
  ms (asked one by one, 69 to 75 ms) and one of 100,000 in 50 to 90 ms
  (610 to 930 ms). Just past the bound, on the busiest of those stacks, one
  case reads slower than asked one by one (23 ms against 13), and ten
  cases faster (32 against 106): the rows since the deploy are read once
  for all of them.
- **Lines longer than a template** (320 characters) whose token a name
  decision keeps whole are cut elsewhere than the shape rule cuts them, so
  their stored template, read again, does not find its line's decision: a
  case on one is never settled while the stack is `on`, and a working fix
  reads `inconclusive` rather than `healed`. The safe way; a cost.

## What confirm-healed counts as observed

Confirm-healed reads a case's silence from the signature memory
(`log_signatures`), which a tick fills with the lines of its window. So a
silence counts only over time a tick recorded, not over all the time since
the deploy (#841):

- **A tick says which time it recorded.** A tick that wrote its window's
  lines to the signature memory stores that span on its run row
  (`watcher_runs.recorded_from`, `recorded_to`). It starts at the window's
  start, or, when Loki answered with as many lines as
  `watcher_max_log_lines` and so left out the window's oldest ones, at its
  oldest returned line. It ends two minutes before the tick's own clock: a
  line stamped in those two minutes may reach Loki after the tick read the
  window (a shipper's batching, a source's clock ahead of the
  orchestrator's), and the next window starts where this one ended. A tick
  with clustering off, or whose write failed, stores no span. The table
  refuses half a span or one that runs backwards.
- **A window with no matching line** holds nothing to write, but is
  silence only where a service was seen logging in it: a stopped service or
  log shipper matches nothing too. The tick asks Loki one question, with a
  10-second timeout for the whole call: for each service (the
  `container_name` label, as a signature's `services` are read), in which
  five-minute buckets of the time the tick may claim did it log any line at
  all (`sum by (container_name) (count_over_time(… [300s]))`, stepped at the
  buckets' ends, over the `{…}` the stack's LogQL starts with). The count
  leaves out the watcher's own events and the log-query route's lines, as
  every watcher query does, so on the stack that watches embry0 the last
  tick's own lines never make it read alive. Each service claims the newest
  run of consecutive buckets that each hold one of its lines
  (`watcher_live_spans`, per run and service). No answer, or no line,
  claims nothing. A service that died after its last line is claimed for
  less than a bucket past it, and one line vouches for no more than its own
  bucket, under the shortest window (15 minutes), however often a quiet
  tick reads the window again.
- **Whose silence that is.** Confirm-healed counts a service's live time
  only for a case whose lines came from that service: the services its
  signature rows name (its own and each it had before a re-key), every one
  of which must have been seen logging. Another service that went on
  logging says nothing about a dead one. A case whose rows name no service,
  or one whose list is full (12) and may have dropped some, counts recorded
  windows only.
- **What quiet stacks get.** A quiet tick (fewer lines than
  `watcher_min_log_lines`) that matched nothing claims its services' live
  time, and a fix that silences its stack is confirmed once its window has
  passed in time its service was seen logging. A stack whose minimum is 0
  follows the same rule for an empty window. A stack with clustering off
  claims nothing.
- **A quiet window's lines.** A quiet window with a few matching lines
  claims nothing and asks Loki nothing. Its lines are not written to the
  memory, and quiet ticks do not move the window on, so on a quiet stack
  they can fall past the look-back unwritten while the empty windows around
  them claim live time. So the tick keeps each of their signatures, at its
  last line (`watcher_quiet_sightings`; a line whose time cannot be read, at
  the window's end), and confirm-healed reads them as sightings: under the
  case's own id, one it had before a re-key, or a line one of its templates
  fits, since the deploy, is `not_healed`. Another fault's line is not the
  case's and holds nothing back. They are kept apart from `log_signatures`
  on purpose: a line counted there is never counted again (its
  `last_seen_at`), and the window's change read (new, regressed) is made
  from it, so writing a sighting there would lose the line's count when the
  window fills and hide it from the analysis.
- **Written after the run row.** Live time and sightings are written after
  the tick's run row, each on its own, so a database that refuses them costs
  them and never the row (#347). Losing live time only leaves less time
  observed. Losing sightings would leave a case's line unseen while the empty
  windows after it count, so the row is written with `lines_unrecorded` set,
  and it is cleared only once they commit.
- **Lines a tick could not keep.** A run says `lines_unrecorded` when its
  sightings were not written, a quiet window's lines could not be clustered,
  or a window's lines could not be written to the memory (clustering or the
  write failed). A case deployed before such a run counts no observed time:
  it waits, and is `inconclusive` at eight days unless a sighting says
  `not_healed`. A character the database refuses (a NUL byte, a lone
  surrogate) is read as U+FFFD in every template, sample and service name
  first, so one odd line cannot fail the write of the lines beside it.
- **Kept for fifteen days** (`KEPT_FOR`, the eight days within which a case
  is decided plus the longest window). Each tick drops its stack's older
  live time and sightings; the sweep reads no further back, and a case judged
  later than that counts no observed time, so it reads `inconclusive`, never
  `healed`.
- **A case's window is recorded time.** The sweep reads each stack's spans
  once per sweep and measures, for each case with a signature, how much of the
  time since its deploy they cover. The window sized from the line's rate
  must pass in that time. Until then the case waits: up to a tick behind the
  clock, longer across a gap (a window clamped to `watcher_max_lookback_seconds`,
  a window cut at the line cap, the watcher stopped).
- **A case whose window is not recorded within eight days of its deploy is
  `inconclusive`**, the longest window and a day, so a stack whose watcher
  stopped holds no case pending for good and calls none healed. A sighting
  since the deploy is `not_healed` whatever was recorded.
- **The verdict says how much was recorded.** Its evidence carries
  `observed_s` beside `elapsed_s`, and the ticket comment both.
- **Before this change no tick stored a span,** so a case deployed before it
  counts only the time recorded after it, and waits or reads `inconclusive`
  rather than being judged on time that cannot be told apart from a gap.
- **What it still cannot see:**
  - a line Loki takes in more than two minutes after it was stamped, or a
    log source whose clock runs more than two minutes ahead of the
    orchestrator's. The next window starts where the one that missed it
    ended, so the line is never recorded; each such delay costs about its
    length ÷ the interval of a tick's time as false silence;
  - a window with matching lines is recorded for every service: if the
    case's service died while another service's errors filled the window,
    its silence there reads as observed, as on `main`;
  - a fault that goes on in a form the stack's LogQL does not match: a fix
    that also changes the log format (`level=error msg=…` where the filter
    reads `ERROR`) leaves every window quiet while the service keeps
    logging, and the case reads `healed`. Any watcher that reads text has
    this limit, `main` included;
  - a service that logs but has stopped doing the work that failed (hung
    behind a lock, heartbeats only) is live to the count;
  - a case whose service's name changes after the deploy (a container
    renamed) is never confirmed on quiet time, and ends `inconclusive`;
  - every stream without a `container_name` label is the service `?`,
    both in a signature's `services` and in the count. On a stack where no
    stream carries it, the live time is the whole stack's; on a mixed stack,
    the unlabelled streams share one: any of them that logs keeps the
    silence of every case whose lines came from one of them observed.

## What the analysis job carries

Since #378 an analysis job carries its stack's `repo` (before, `NULL`). That
is what lists it under the repo and routes its notifications, so proposals,
jobs and runs about embry0 reach whatever the deployment's webhook consumer
routes that repo to. The workspace stays `type: none` — nothing is cloned,
the log excerpt rides the task — but the repo **must be registered** (#360
refuses jobs for unregistered repos: a tick on an unregistered stack records
an `error` naming `ERR_REPO_UNREGISTERED`, before any logs are fetched or an
analysis is paid for). This applies to every stack, not only the self stack.
Its organization must not be removed either (#721): a tick then records an
`error` saying the organization was removed, at every tick, before any logs
are fetched or signatures recorded, until the stack is unwatched (`DELETE
/watcher/stacks/{owner}/{name}`) or the organization made active again.

## Setting it up

The self stack is configuration: it lives in the database of the deployment
that watches itself, never in this tree. `<owner>/embry0` below is that
deployment's fork or clone of this repository.

1. **A GitHub token that can read the repo and write its issues.** The
   filer uses the orchestrator's per-owner routing
   (`GITHUB_TOKEN__<OWNER>`, falling back to `GITHUB_TOKEN`). Check before
   enabling — a token that returns 404 for the repo files nothing and every
   tick ends with a deferred finding:
   ```bash
   docker exec embry0-orchestrator sh -c 'printf "Authorization: Bearer %s" "$GITHUB_TOKEN" \
     | curl -s -o /dev/null -w "%{http_code}\n" -H @- https://api.github.com/repos/<owner>/embry0'
   ```
2. **Register the repo** (`POST /api/v1/repos`, `repo_register` over MCP, or
   the dashboard).
3. **Write the stack row.** `tracker: github` files into the stack repo
   itself; `tracker_target` may name another repo to file into.
   ```bash
   curl -X PUT -H @<(printf 'Authorization: Bearer %s' "$API_KEY") -H "X-Requested-With: XMLHttpRequest" \
     -H "Content-Type: application/json" \
     http://localhost:8200/api/v1/watcher/stacks/<owner>/embry0 -d '{
       "logql": "{compose_project=\"embry0\"} |~ \"\\\"level\\\": \\\"(error|critical)\\\"|Traceback\" !~ \"\\\"event\\\": \\\"(watcher_|log_signatures_|log_clustering_)\" != \"/api/v1/logs/query?\" !~ \"\\\"event\\\": \\\"(logs_queried)\\\"\"",
       "tracker": "github",
       "settings": {"min_log_lines": 1, "max_open_proposals": 2, "max_full_cap_analyses_per_day": 2, "job_budget_usd": 1.0},
       "enabled": true
     }'
   ```
   Writes are admin-tier and, like every state-changing call, need the
   `X-Requested-With` header (the CSRF guard answers 403 "Missing
   X-Requested-With header" without it). Unknown `settings` keys are dropped
   and echoed back under `ignored_settings` — read the response. A known key
   with the wrong type or a value out of range is refused with a 422 that
   names it (`settings.auto_accept_max_per_day: Input should be a valid
   integer`): numbers are JSON numbers, switches JSON booleans, modes and
   severities one of their words. A value stored before these checks that no
   longer passes is ignored with a `watcher_stack_setting_invalid` warning,
   and the deployment's value applies.
4. **Wait a minute; no restart.** The orchestrator looks at the table every
   minute: a new or re-enabled row starts ticking (`watcher_stacks_synced`),
   and a disabled or deleted one stops after the tick it is running, if any.
   Each watcher reads its row before every tick, so a changed setting,
   LogQL or tracker applies to its next tick (#746). `GET /api/v1/health/ready` then lists it under
   `checks.watcher_stacks` to a caller with a key or a session (send
   `Authorization: Bearer <key>`; without one the check answers only its
   overall `checks.watcher`, the worst state across the stacks), and the per-stack metrics
   (`embry0_watcher_ticks_total{stack="<owner>/embry0"}`) appear after its
   first tick.

## The deploy marker

A case walks `merged → deployed` when `DeployLedgerSync` finds a deploy
marker — a `deployed <sha>: <services>` line matched by the stack's
`deploy_logql` — whose commit contains the case's merge (proved through the
forge's compare API). The global `WATCHER_DEPLOY_LOGQL` selects the *watched
application's* deploys; embry0's own are a different stream, so the self
stack overrides it:

```
PUT /api/v1/watcher/stacks/{owner}/{name}   settings: {"deploy_logql": "{job=\"embry0-deploy\"}", …}
```

`infra/deploy.sh` pushes that line to Loki after a healthy deploy (the URL
is `EMBRY0_DEPLOY_LOKI_URL`, else `WATCHER_LOKI_URL` from the root `.env`);
`infra/deploy.sh marker <sha> <services>` pushes it for a deploy done by
hand. The line format is pinned to the parser by
`tests/unit/infra/test_deploy_marker.py`. Until 2026-09-27 nothing pushed one
for embry0, so every self case stopped at `merged` — the fix was live and
the ledger could not know.

## Which log line a case is about

A watcher case is keyed on the signature of its finding's log line: dedup, the
count above and confirm-healed all read that line. An analysis quotes other
lines too (what it ruled out, what happened beside it), and its own line may
come from a log query rather than the window, so it names the line itself, on
a `LOG_LINE:` contract line copied from the log (#975). The name only points.
embry0 looks the line up among the lines it has and computes the signature
from it with the stack's masks. `signature_source` on the case says what came
of it:

| `signature_source` | The case's signature is | Takes the line's whole count, and is judged by confirm-healed |
|---|---|---|
| `evidence` | the finding's own line, which embry0 found: in the window or in the results of the job's own log queries | yes |
| `named` | the line the analysis named, found nowhere, or only in the signature memory | no: it tells the same finding again, and each time a later analysis does, the case grows by that window's lines of it |
| `fallback` | none: the finding's line is not known | no |

- **The name is read as strictly as the `FIXABILITY:` line below**, since a log
  line may carry a contract line of its own: one whole message, one proposal,
  and `LOG_LINE:` once in it, between `TITLE:` and `BODY:`. Anything else names
  no line, and so does a line the evidence quotes only among those it rules
  out.
- **A line is matched whole first**, then as a shortened copy with no word of
  its own. So a line from a log query is never taken for a window line it only
  resembles.
- **A kept query result is redacted and cut at 4,000 characters.** A line past
  the cut, or one that lost a token to redaction, is not found there, and the
  case is `named`. If the signature memory holds exactly one line that reads the
  same once redacted, the case gets that line's signature, still as `named`: the
  memory gives the id, never the count, even where the evidence quotes the line.
- **Without a usable name,** the case takes the line its `## Evidence` quotes
  that shares the most words with its title. Lines the evidence sets aside
  ("everything else in this window is known: …", in the analysis's own words, not
  a log line's) are not read, and a line that
  shares no telling word with the title is not taken. With none left, the case
  is `fallback`.
- **Dedup without a known line** is by the analysis's `FINGERPRINT:`: a finding
  counts on the open case with the same one when the line of either is not
  known, and one proposed in the last `proposal_window_days` is not proposed
  again. A rewording under another fingerprint can file a second ticket: what
  prevents repeats is the list of open findings in the analysis's prompt, and
  the old match on the loudest line only ever joined different problems.

**Cases opened before this** are not rewritten. A `fallback` one carries its
window's loudest line, and so does a watcher case with no source, opened before
the source was recorded (#657): every reader takes it for `fallback`. No
finding is matched to either by that line any more, the line is analysed again,
and confirm-healed answers `inconclusive`. An `evidence` one may be keyed on a line its ticket
rules out, which cannot be told from its row. When a person finds one, marking
it is enough, and its count, its dedup and its verdict then leave the line out:

```sql
UPDATE healing_cases SET signature_source = 'fallback' WHERE id = '<case id>';
```

The case still does not know its real line. A later finding on that line files
a new ticket unless its fingerprint is the case's, which is rare, so settle the
marked case rather than leave it open.

## Accepting a finding without a person

A stack whose `auto_accept` setting is on accepts its own drafts once they
clear its bar, so a finding does not wait days for someone to say yes (spec
2026-10-25). The deployment sets these keys in the settings document's
`watcher` section ([the settings reference](configuration.md#watcher)), and a
stack may set any of them for itself in its own settings, which win over the
section. Each tick reads the section, so a change needs no restart. Each tick, after it reconciles drafts a person cancelled, it
takes the stack's tracked drafts oldest first and accepts each whose
analysis labelled it fixable by a code change, that has waited `auto_accept_after_hours` (24), is at least `auto_accept_min_severity`
(`high`) and whose signature was seen at least `auto_accept_min_occurrences`
(10) times, until `auto_accept_max_per_day` (2) were accepted for this
stack's repository in the last 24 hours; each stack's cap is its own. A retry after a `not_healed` verdict, and a draft an owner declined or
snoozed as a proposal, are left for a person. The acceptance is the one below,
recorded as `embry0:auto-accept` with a `case_auto_accepted` audit row; the
actor is rate-limited and the spend caps apply. Off by default.

A case's `occurrence_count` counts log lines, not windows or analyses. While a
watcher case is open it is read from the signature memory (`log_signatures`),
which counts each line of a recorded window once, whether the window was then
analysed or skipped (`no_change`, `skipped_known`, a cap or a back-off), and
closing the case keeps the last count. So it covers the signature's whole
history, from before the case too. Some cases count less:

- A case that follows a closed one (a regression) counts from its own opening:
  the lines before it were its parent's. A closed case is found by the
  signature it closed with, by one a rule change moved it from, or by its line
  under today's rules. One opened before embry0 kept that start (#956) counts
  only what analyses report again.
- A case a rule change moved to another signature counts what each signature
  gained while the case was on it, not what the new one held before. A case
  moved before embry0 kept those totals (#956) counts only what analyses report
  again.
- A case whose signature is not known to be its own line's (`signature_source`
  is `named`, `fallback` or empty) counts only what analyses report again
  ([which line a case is about](#which-log-line-a-case-is-about)).
- **Lines of a quiet window are not counted.** A window under `min_log_lines`
  (`skipped_quiet`) is not recorded. Its lines count only if a later window
  that reaches the minimum still holds them, so a fault that logs a line or two
  at a time on a quiet stack may never reach the bar.
- If the signature memory cannot be written for a while, the count stays where
  it was, even when analyses reported the finding again meanwhile. If that
  happens on the tick that moves a case to another signature, the lines of that
  window the case had already counted are left out when a later tick reads the
  window again. If none does, the case counts that many lines too few.

For every stack:

```yaml
watcher:
  auto_accept: true
  auto_accept_min_severity: medium
```

For one stack:

```
PUT /api/v1/watcher/stacks/{owner}/{name}
{"logql": "...", "settings": {"auto_accept": true, "auto_accept_min_severity": "medium"}}
```

### Only what a code change can fix

A coding job on a missing permission or an expired credential spends its
budget and fixes nothing, so each analysis labels its finding with what would
fix it (#957). The case keeps the label in `fixability`:

| `fixability` | The finding needs | Accepted without a person |
|---|---|---|
| `code` | a change to the watched repository's code | when it clears the bar |
| `configuration` | a setting or value kept outside the repository | never |
| `access` | a permission, a role or a working credential | never |
| `external` | an outside service to act or recover | never |
| null | not clearly said, or filed before the label existed | never |

The label comes from a model that read log lines anyone may have written, so
it is read strictly, and every doubt is null. The message must hold one
`TITLE:` line, one `BODY:` line and no other verdict, and one `FIXABILITY:`
line between them, spelled as asked. A second mention of the word anywhere,
however it is written, is a doubt. So is a message of 7,500 characters or
more, narration included: a run's output is cut at its start when it is too
long, so its real first lines may be gone. The finding is still filed. The
label only ever takes a draft away from auto-accept: the severity,
the count, the wait, the day's cap and the spend caps still apply to `code`.

When the same finding is seen again, the later analysis can only take `code`
away: any other label replaces it, and no label removes it. Nothing turns a
case into `code` after it was opened. Auto-accept reads the case again just
before it starts the job, and a later analysis waits for an acceptance under
way.

For a label other than `code`, or none, the analysis also names the step a
person must take (`action_needed`; two such lines count as none). The draft
ticket opens with it, and the notification, the proposal, `GET /cases` and
the dashboard's Proposals list carry it.

Why a draft waits is never silent. `auto_accept_blocked` on the case, and the
Proposals list, say when no bar could let it through (its label, or a retry).
Every other reason (the wait, the severity, the count, the cap, an owner's
answer) is logged on each tick as `watcher_auto_accept_held` with the case id
and the reason.

A person can still accept any of these drafts, labelled or not, exactly as
before: the trigger label on the ticket, the Accept button, or
`POST /cases/{id}/accept`. A draft filed before the label existed keeps no
label, so accepting it that way is the only way it starts.

## Accepting a finding without the label

A draft embry0 files on its own repository is a GitHub issue, and GitHub's
label trigger needs a webhook installed on that repository. The self stack
does not depend on one: a watcher finding is accepted through the API, and
the acceptance is the same dispatch the label webhook would have run — the
embry0 issue row mirrors the draft, the job is linked to the case, and the
case walks `accepted → pr_open → merged → deployed → verified` from there.

```
POST /api/v1/cases/{case_id}/accept        {"accepted_by": "<who said yes>"}
→ 202 {"case_id", "repo", "tracker_key", "issue_id", "job_id", "status": "dispatched"}
```

The `watcher.proposed` notification carries the `case_id` (and `tracker`,
`repo`, `fixability`, `action_needed`), so whoever relays the human's "accept it" — a chat relay,
through the `case_accept` MCP tool, or the Accept button on the dashboard's
Proposals list — has the address in hand. Refusals, with nothing created:
`404` unknown case; `409` not a watcher finding, no draft yet, already
accepted, closed, the draft closed on GitHub, or a GitLab draft (those keep
the label: add it in GitLab); `403` a repo that is not an **enabled** watcher
stack of this orchestrator; `502` GitHub could not serve the draft. Accepting
twice starts no second job: the issue row is already `triaging`.

### A draft filed in Linear

A stack whose drafts go to Linear is accepted through the same route (#460).
In Linear the label is not only a trigger, it is a precondition — the
dispatch refuses a ticket that does not carry it — and it is how the ticket
shows that it was accepted. So the acceptance does what the person would
have done by hand, in this order:

1. **Decide first, touching nothing.** The ticket is read and the whole
   dispatch decision is taken as a dry run with the label assumed present:
   the ticket's state, a job already on it, the repo its project resolves
   to, the dispatch caps. Anything that would refuse the job is answered
   here, and the ticket is left exactly as it was.
2. **Check the repo.** The dispatch takes the repo from the Linear project's
   `repo:` stamp (or `LINEAR_REPO_MAP`); the case carries the stack's repo.
   If they differ the job would run against the other repo and never be
   linked to this case: `409`, nothing labelled.
3. **Put the trigger label on the ticket** (`issueAddLabel`). The label is
   the configured trigger label as Linear holds it for that ticket's team.
4. **Dispatch through the Linear trigger path** — the function the label
   webhook and the reconciler end in, with `created_by="case-accept"` on
   the issue row and the accepting person as the job's dispatcher.

Step 1 comes before step 3 for a reason that is easy to miss: once the label
is on, Linear sends its label webhook, and that delivery is a dispatch
request in its own right. Taking the label off a moment later does not
recall it. A ticket that should not be dispatched must therefore never be
labelled, rather than labelled and cleaned up.

That same webhook arrives after every successful acceptance too. The
orchestrator that put the label on expects it and ignores it once (for 15
minutes, in memory); an orchestrator that has no such memory — a second
process, or the same one after a restart — falls back to the ordinary dedupe
on the tracked ticket (`already dispatched`). Either way one acceptance is
one job.

Refusals specific to a Linear draft. Every one says what was done to the
ticket:

| Status | When | The ticket |
|---|---|---|
| `503` | Linear is not configured on this orchestrator | untouched |
| `502` | Linear could not serve the ticket | untouched |
| `502` | Linear did not confirm the label (it refused, or did not answer) | no job; a label that landed after all is an ordinary label, dispatched by its own webhook |
| `409` | the ticket's state does not take a job, it is already dispatched, its project names no repo, it resolves to another repo, or Linear has no trigger label for its team | untouched |
| `429` | the dispatch rate limit or the budget cap is reached | untouched |
| `409` / `429` / `502` | the dispatch was refused or failed *after* the label went on (the ticket changed, or a cap was reached, in that instant) | the label is taken off again; if that fails the error says the ticket is **left labelled with no job** and asks for the label to be removed in Linear |

A `202` always carries a `job_id`; there is no success without one.

GitLab drafts are not accepted here yet. The route dispatches per tracker
(`_ACCEPTORS` in `embry0/api/v1/cases.py`), so adding GitLab is one more
entry that labels through the GitLab client and dispatches through
`gitlab_sync`; until then a GitLab draft answers `409` and is accepted by
its label.

### A finding sent back by a `not_healed` verdict

When an accepted finding's fix ships and the confirm-healed sweep still sees
its error after the deploy, the verdict is `not_healed` and the sweep
reopens the case, once per case (`MAX_NOT_HEALED_RETRIES`). The reopen
dispatches nothing. The case goes back to `tracked`, the ticket is told,
and the retry waits for a person, as the first attempt did:

- It is listed by `awaiting_decision` (the Proposals list, and
  `case_list(awaiting_decision=true)`). It holds no slot of the watcher's
  draft cap: its draft was answered once, and the watcher filed nothing new.
- Its age in `tracked` starts at the reopen, and the failed attempt's
  `accepted_at` is cleared.
- Accepting it through this route starts a new job on the issue the failed
  attempt ran on, whatever the tracker. That issue was closed when the
  attempt's PR merged; it is reopened and dispatched like a retry from the
  dashboard, and the ticket is not touched. The job's link accepts the case.
- `POST /api/v1/cases/{case_id}/close` settles it instead.

The tracker's own trigger does not start a retry: a label never repeats
delivered work, so a trigger label left on the ticket, or a reconciler
sweep, cannot dispatch it unasked. A GitHub issue a person reopens and
labels again is the exception, because reopening it there is the same
decision.

Why not straight back to `accepted`: that stage means a job should be
starting, and `Embry0HealingAcceptedCaseNotDispatched` pages on a case that
waits there. Why not an automatic dispatch: the sweep is a ledger write by
design, and a verdict that measured the wrong error would pay for a fix of
the wrong thing.

Refusals specific to a retry: `409` when the issue was `cancelled` (a person
stopped it) or a job is already on it, and `502` when the dispatch failed
(the issue is left `open`; accept again).

### What the narrow key can do

The `403` is the point of the design. The route is on the merge-scope
allowlist, so the chat bot's narrow key can call it — and because the route
refuses every stack this orchestrator does not watch, that key still cannot
start a job anywhere else. "Only findings this instance surfaced" is
enforced here, not in a prompt. Within those findings the key holds the
whole acceptance, whichever tracker the draft is in: for a Linear draft that
means labelling the ticket and starting its job.

## Proving it in production

A deliberately induced error in the orchestrator (a bad env value in a
scratch deploy, or any endpoint made to raise) should produce, on the next
tick, exactly one `watcher_own_lines_dropped`-free analysis, one GitHub
draft issue, one notification — and no second issue on the tick after that.
A burst of the watcher's own failures (point its LogQL at an unreachable
Loki for an hour) should produce `skipped_quiet` ticks with a
`watcher_own_lines_dropped` line each, no analysis and no issue.
`Embry0WatcherNoVerdict3h` stays quiet — those ticks are verdicts — and
after two days of nothing else `Embry0WatcherOnlyQuiet2d` warns.
