# Confirm-healed follow-ups: recorded time, episodes, a case's line today, pod names, and ids learned from how parts vary

Issues: #841, #838, #835, #833, #832. Follows #792 and #793.

**Goal.** #793 stopped a recurring warning being filed as a new draft each time, moved open cases to their line's new signature id when a rule change gave it one, and hardened confirm-healed. Five gaps remain, and each one lets confirm-healed read a live problem as healed:

| Issue | What goes wrong | What this spec changes |
|---|---|---|
| #841 | Silence is measured to the sweep's clock, while the signature memory is only as fresh as the last window a tick recorded. | A tick stores the time it recorded; a case's window passes in recorded time only. |
| #838 | A burst seen once gets a rate, so a short silence after the fix reads as healed. | The rate counts episodes, not lines, and is never faster than once per the silence that came before the fix. |
| #835 | A stack mask removed or renamed after a case opened leaves its template looking unchanged while its line has a new id. | Confirm-healed and the watcher read the case's own raw sample lines again under today's rules. |
| #833 | A deploy renames pods, and a pod name in a JSON line gives every pod its own signature. | A built-in rule masks the Kubernetes pod name. Confirm-healed also reads lines that differ from the case's only in id-like tokens. |
| #832 | A correlation id is told from a name by its characters, which gets some wrong both ways. | The watcher learns, per stack, which parts vary between otherwise identical lines. |

## The rule every change here serves

Confirm-healed must never call a case healed when it cannot be sure. The four outcomes are not equally costly:

- **`healed`** closes a live problem if it is wrong.
- **`inconclusive`** asks a person.
- **`not_healed`** offers a retry that a person accepts or declines.
- **A late verdict** costs only time.

So every change below may make a verdict later, or turn `healed` into `inconclusive` or `not_healed`. None may do the reverse.

The review rounds of #793 showed how this goes wrong. Each round, a change to the rate or to the move logic opened a new path to `healed` that no example in the tests covered. So, for every change, this spec states the property that shows it cannot open such a path. A test then holds that property over generated histories, not over a handful of examples. The reviewers' probe suites from those rounds are run again on every pull request of this series.

## What a watcher case reads today

For reference; all of it is on `main`.

- **The signature memory.** A case keys on a signature id: the hash of its line's template. `log_signatures` keeps one row per id and stack: the first and last sighting, the number of lines, the number of ticks that recorded fresh lines (`ticks_seen`), and the first two or three raw lines (`sample_lines`). Rows are never deleted, and a row's samples never change once written.
- **The rate.** The case's prior rate is its lines before the fix divided by the time from the first sighting to the deploy (`_prior_rate`). A history whose last sighting is no later than its first has no rate. With no rate, the window is the longest: 7 days. The window is the time in which three sightings would be expected, clamped to 15 minutes to 7 days. A rate under three a week is too rare to judge, which gives `inconclusive`.
- **The lines it holds.** Confirm-healed reads every line one of the case's templates fits under today's rules (`EarlierTemplate`), not only the case's own id. A sighting of any of them since the deploy is `not_healed`.
- **Settled.** A case is settled when re-normalizing its stored template with today's rules leaves it as it is. An unsettled case is `inconclusive` on silence.
- **The move.** The watcher moves an open case to its line's new id when today's rules change its stored template and it fits exactly one line (`signature_rekeyed`).

## 1. #841: silence counts only over recorded time

### Root cause

The sweep reads a case's sightings from the signature memory, but it measured the case's silence from the deploy to its own clock. The memory is only as fresh as the last window a tick recorded: up to an hour behind with the default interval. It also has gaps:

- **a quiet tick** (fewer lines than `watcher_min_log_lines`) records nothing, and its window is read again later;
- **a window clamped** to the look-back (`watcher_max_lookback_seconds`) leaves the time before the clamp unread;
- **a window cut at the line cap**: Loki answers with the newest `watcher_max_log_lines` lines, and the next window starts where this one ended, so the window's older lines are never fetched.

Reproduced on `main`: a case whose line fires 24 times an hour (a 15-minute window), the last recorded window ending five minutes before the deploy, swept twenty minutes after it, reads `healed`. When the next tick records the line firing throughout, the verdict stands, since the sweep reads only pending cases.

### Design

- **A tick says which time it recorded.** A tick that wrote its window's lines to the signature memory stores the span on its run row (`watcher_runs.recorded_from`, `recorded_to`; one migration).
  - **Where the span starts:** its window's start, or, when Loki's answer filled the line cap, the oldest line Loki returned. That count includes noise lines the watcher then drops, since they took a place in Loki's answer. A cut whose line cannot be placed in time claims nothing.
  - **Where it ends:** two minutes before the tick's own clock (see Limits).
  - **No span:** a tick that recorded nothing stores none: clustering off, a write that failed.
  - **Two columns, one rule.** The table refuses half a span or one that runs backwards (a CHECK). Half a span would read as an unbounded range, so all time recorded; an inverted one makes `range_agg` raise, which would leave the stack's cases waiting for good.
- **A window with no matching line.** It holds nothing to write, so it is all in the memory, but it is silence only where a service was seen logging in it: a stopped service or log shipper also matches nothing. The first design (one count of every line over the whole window) failed review: a single line, a startup line before a hang included, claimed a window that quiet ticks grow to the six-hour look-back; a line in the unclaimed margin vouched for the claimed span; the self stack read alive on the watcher's own lines; a sibling service kept a dead one's stack alive. So:
  - **One stepped count per service.** The tick asks Loki one `query_range`, `sum by (container_name) (count_over_time(<selector> <exclusions> [300s]))`, stepped at the ends of the five-minute buckets that fit whole in the time it may claim (from the span's start to its end, two minutes before the clock), with a 10-second timeout for the whole call. The buckets end on whole multiples of five minutes since the epoch, so a Loki that aligns a query to its step answers at the same times, and a point at any other time is not read.
  - **The exclusions.** The count leaves out the watcher's own events and the log-query route's lines (`LOGQL_OWN_EVENTS_EXCLUSION`, `LOGQL_LOG_QUERY_EXCLUSION`), as every watcher query does: the selector is cut off the stack's LogQL before its own filters.
  - **The claim.** Each service claims the newest run of consecutive buckets that each hold one of its lines, on its own row of `watcher_live_spans` (run, stack, service, span). A service that died after its last line is claimed for less than a bucket past it; one line vouches for its own bucket only, and every tick's buckets fall on the same grid, so however often quiet ticks read a grown window again, a lone line claims five minutes, under the shortest window (15 minutes).
  - **Zero, or no answer:** nothing is claimed.
  - **Whose silence it is.** The sweep counts a service's live time only for a case whose lines came from it: the services its signature rows name (`log_signatures.services`, kept since the table began), every one of which must have been seen logging (an intersection, as a line from either may be the fault). A case whose rows name none, or whose list is full and may have dropped some, counts recorded windows only.
  - **Both kinds of tick:** this holds for a quiet tick (fewer lines than `watcher_min_log_lines`) and for a stack whose minimum is 0, which on `main` claimed every empty window, a dead pipeline's included. A stack with clustering off claims nothing, as its sightings are never recorded.
  - **A quiet window with a few matching lines** claims nothing and asks nothing. Its lines are not written to the memory, and quiet ticks do not move the window on, so on a quiet stack they fall past the look-back unwritten while the empty windows around them claim live time: a fault that fires fewer times than the minimum per look-back is never seen (the third review's Q1). So the tick keeps each of their signatures, at its last line, in `watcher_quiet_sightings` (run, signature, template, time). The sweep reads them with the stack's recorded time and counts one as a sighting when it is under the case's id or an earlier one, or its template is held by one of the case's (the memory's lines are matched the same way): `not_healed`. Another fault's line holds nothing back.
    - **Why not in `log_signatures`.** The memory counts a line once: a line older than or equal to its signature's `last_seen_at` is taken as counted, and the window's change read (new, spiking, regressed) is made from the rows before the window is written. A sighting written there, even without a count, would make the window's lines read as counted when it fills, and a new or regressed fault read as known. A separate table changes nothing the memory does.
    - **Refusing live time instead** (no live time for a case once a quiet tick since its deploy saw an unwritten line) would read `inconclusive` where the line is plainly the case's, and, without the line's signature, would stop every case on a stack with an occasional unrelated error.
  - **Written after the run row**, each on its own: a database that refuses live time or sightings costs them, never the row (#347). Losing live time only leaves less time observed. Losing sightings would leave a case's line unseen while the empty windows after it count (the fourth review's e1 and e2), so the run is written with `lines_unrecorded` set and cleared only once they commit: a refusal, or a crash between the two writes, leaves it set.
  - **Lines a tick could not keep fail safe.** `lines_unrecorded` is also set when a quiet window's lines could not be clustered, and when a window's lines could not be written to the memory (clustering or the write failed; the fourth review's e3 on the memory's path). The sweep reads the latest such run's window end with the stack's recorded time, and a case deployed before it counts no observed time. This is the "refuse live time" fallback, used only when a write fails: it never stops a case for another fault's line.
  - **What the database refuses.** A NUL byte (Loki returns it as `\u0000`) or a lone surrogate in a line failed its signature's write, and every line written in the same statement or transaction with it. `normalize_line` reads each as U+FFFD first, and the stores do the same for samples and service names, so templates and their ids never hold one.
  - **Kept for `KEPT_FOR`** (`UNOBSERVED_AFTER` plus `MAX_WINDOW`, fifteen days). Each tick drops its stack's older rows (both tables carry the stack, indexed with the time); the sweep reads no further back; a case judged later counts no observed time, so a sighting that was dropped cannot let it read `healed`.
  - **What quiet stacks get.** A fix that silences its stack is confirmed once its window has passed in time its service was seen logging. A service that stopped, or whose shipper did, records nothing, and its cases end `inconclusive` at eight days.
- **A case's window passes in recorded time.** The sweep reads each stack's spans once per sweep, merged by the database (`range_agg`), from the earliest deploy among its cases with a signature. For each case it measures how much of the time since the deploy they cover. The plan is ready when that recorded time reaches the window; until then it is too early.
- **A bound on waiting.** A case whose window is not recorded eight days after its deploy (the longest window and a day, `UNOBSERVED_AFTER`) is `inconclusive`. So a stack whose watcher stopped neither holds its cases pending for good nor lets them read healed. A sighting since the deploy is `not_healed` whatever was recorded.
- **Evidence.** The verdict carries `observed_s` beside `elapsed_s`, and the ticket comment says how many minutes were recorded.
- **Rows before the migration have no span**, so a case deployed before it counts only time recorded after it: it waits, or reads `inconclusive`.

### Why it cannot read healed sooner than `main`

Recorded time is at most the time since the deploy, so a window passes no sooner than on `main`. The bound on waiting only gives `inconclusive`, where `main` would already have judged. A property test over generated cases holds this: a rate or none, a deploy's age, a recorded share, a sighting or none, settled or not. Wherever the verdict on recorded time is `healed`, `main`'s is too.

### Limits

- **Late lines and clock skew.** A line stamped before a tick's clock but taken in by Loki after the tick read its window is never read: the next window starts where this one ended. That is the same for a shipper's batching delay and for a log source whose clock runs ahead of the orchestrator's. Each costs about the delay ÷ the interval of a tick's time as false silence.
- **The margin.** So a span ends two minutes before the tick's clock (`_RECORDED_MARGIN`). Those two minutes of each window are never claimed, about 3 % of an hourly tick's time, which the eight-day bound has room for. A delay or a skew longer than that still reads as silence, as on `main`.
- **A window with matching lines is recorded for every service.** If the case's service died while another service's errors filled the window, its silence there reads as observed, as on `main`. Scoping it would take a per-service count on busy windows too, a second Loki query per tick.
- **A fault the LogQL stops matching.** A fix that also changes the log format (`level=error msg=…` where the stack's filter reads `ERROR`) leaves every window quiet while the service keeps logging the fault, and the case reads `healed`. Any watcher that reads text has this limit; `main` too.
- **Logging is not working.** A service hung behind a lock that still logs heartbeats is live to the count.
- **A renamed service** (its container's name changed by the deploy) is never seen logging under the case's names, so its case ends `inconclusive`.
- **Streams with no `container_name` label** read every line as the service `?`, in signatures and in the count alike. On a stack where no stream carries the label its live time is the whole stack's, siblings included; on a mixed stack the unlabelled streams share one service. Scoping them would need the label such a stack does carry, a setting per stack.

## 2. #838: the rate counts episodes, not lines

### Root cause

The window is meant to be long enough that, if the fault were still live, several sightings would have come. That reasoning holds for independent sightings. Log lines are not independent: a burst, a retry loop or a stack trace's lines arrive together. Counting lines overstates how often the fault happens, and most of all when the history is short.

#793 caught only the degenerate case, every line at one timestamp. A burst whose lines are a second apart still gets a rate of lines ÷ (deploy − first sighting).

The issue's rows are one instance. The same cause reaches multi-burst histories, which #838 does not list. Measured with `main`'s `_prior_rate` and `observation_window` on generated histories, for a case that never moved:

| The line's history before the fix | `main` | This design |
|---|---|---|
| 50 lines in one tick, a second apart, 2 h before | healed after 15 min | 7-day window |
| 2 lines in one tick, 2 h before | healed after 3 h | 7-day window |
| 50 lines at one timestamp, 2 h before | 7-day window | 7-day window |
| one 500-line burst, 30 days before | healed after 4 h 19 min | too rare: watches 7 days, then inconclusive |
| two 500-line bursts, 10 and 9 days before | healed after 43 min | too rare: watches 7 days, then inconclusive |
| three daily bursts of 50, the last 1 h before | healed after 59 min | 3-day window (a day's silence between bursts) |
| 48 hourly ticks of 10 lines, the last 8 h before | healed after 21 min | 1-day window |
| 48 hourly ticks, then quiet for 8 days before the fix | healed after 15 h | too rare: watches 7 days, then inconclusive |
| 500 an hour for 48 h, the last a minute before | healed after 15 min | 3-hour window |
| one line, 30 days before | 7-day window, then healed | too rare: watches 7 days, then inconclusive |
| every 10 min in business hours, the fix at 17:05 (hourly ticks) | healed after 1 h 30 min | 45-hour window (15 h unseen each night) |
| a 4-hour loop each night, the fix an hour after it | healed after 1 h | 60-hour window |
| a 20-minute burst every 8 h, read by 5-minute ticks | healed after 1 h | 23-hour window |
| hourly for 3 days, the watcher down 60 h while the line went on, hourly for 10 days | healed after about 4 h | 3-hour window: the outage is not the line's silence |
| hourly for 3 days, unseen 4 days while an earlier fix held, hourly for 10 days | healed after about 4 h | healed after about 4 h (the 4 days are the earlier fix holding, not the line's silence) |
| the same, the line back for 2 days before the re-fix | healed after about 5 h 30 | healed after about 5 h 30 |
| every 10 min in business hours on a stack Loki cuts by day (the morning window holds more lines than the cap), the fix at 17:05 | healed after 3 h 30 | 45-hour window (the night is read; the cut part of the morning is not) |

"Healed after X" means a silent case is first judged healed once X has passed since the deploy. The sweep runs every 30 minutes, so the verdict lands up to 30 minutes later.

### What makes a history "one moment"

The watcher looks once per tick, an hour by default. Lines it saw in one look, or within an hour of each other, cannot be told apart as separate occurrences of the fault. So the unit is the **episode**: at most one per tick that recorded the line, and at most one per hour of the history's span.

`ticks_seen` alone counts writes, not time. A long first window, a catch-up after an outage (up to `watcher_max_lookback_seconds`), or a test fixture can put a long history in one tick, and two ticks can split one burst that straddles their boundary. The hour bound handles the straddle. It also bounds a moved case whose earlier per-request ids were each seen once, in the same tick: their `ticks_seen` add up although they were one look.

A history of one episode is **one moment**. One episode says nothing about how often the line fires, so it never gets a rate faster than the longest window's.

### Options

| Option | What it does | Trade-off |
|---|---|---|
| **A. Episodes and the silence before the fix** (recommended) | Rate = episodes ÷ span to the deploy, never faster than once per the silence that preceded the fix, and one episode at most the longest window's rate. | Closes every row above. A loud, steady line waits about three hours instead of 15 minutes, since it counts one episode an hour. Two fixtures are rewritten (below). |
| B. One tick is one moment (#838's candidate) | `sum(ticks_seen) <= 1` gives no rate. | Fixes the issue's four rows only; the multi-burst rows above stay healed within the hour. As written, "no rate" turns some histories that are too rare to judge today into healed after 7 days: two lines a second apart, 30 days before the fix, read `inconclusive` on `main` and `healed` at +7 days with B. Not monotone. |
| C. A minimum span | A history shorter than an hour gives no rate. | Same gaps as B, and the same non-monotone "no rate". |

### Recommendation

Per hour, over every row the case's rate reads (its live id and every id it had before a move):

```
E = min(sum of ticks_seen, whole hours from the first sighting to the last + 1)   # episodes
D = max(deploy, last sighting) − first sighting                                   # span to the deploy
Q = deploy − last sighting                                                        # silence before the fix
rate = E / D
L = the longest the line went unseen between two of its recordings, as the time the stack's ticks read
    between them, summed, in the last 15 to 30 days of its sightings; and between a moved case's ids
if Q > 0:                                    rate = min(rate, 1 / Q)
if L > 0:                                    rate = min(rate, 1 / L)
if E ≤ 1, or a moved case with no earlier row: rate = min(rate, MIN_JUDGEABLE_RATE_PER_HOUR)
```

- **The silence before the fix.** `rate ≤ 1/Q` makes the window at least three times the silence that preceded the fix. A fix gets no credit for a silence the line had already shown without it. When three times that silence exceeds 7 days, the case is too rare to judge, which gives `inconclusive`. For a line firing at random this bound seldom bites: a steady line's last sighting before the fix is usually recent. It always bites for a line that had stopped, or bursts, before the fix.
- **The longest silence** (the first review's R1 to R3). The hour cap on episodes is over the whole history, not each burst: ticks shorter than an hour (`watcher_interval_seconds` under 3600, or ticks run by hand) count a twenty-minute burst as several episodes, and a line that fires in business hours or in a nightly loop counts many episodes while it goes many hours unseen each day. `Q` sees only the last of those silences. The store keeps each signature's longest silence between two recordings (one migration), and `rate ≤ 1/L` makes the window at least three times it: 45 hours for the business-hours line, 60 for the nightly loop, 23 for the bursts read by short ticks, about 3 hours still for a steady hourly line. A row older than the columns keeps none until its next recording, and falls back to the bounds without it.
- **Only time the ticks read** (the second review's O1, the third's C1). Time no tick read is not the line's silence: the watcher or Loki down past the look-back, the part of a window Loki cut at the line cap (before its oldest returned line), a window whose lines a tick could not keep. The watcher passes the time its ticks read since 30 days before the window (`WatcherRunsRepository.read_spans`), with the window's own part from its cut, and the upsert counts a line's silence as the read time between its last sighting and this recording's first, summed: `|read time ∩ (last sighting, first sighting)|`, as #841 counts observed time after a deploy. Read time on either side of a hole still counts: a stack busy by day has its morning window cut, and a business-hours line keeps the night before the cut (15 h 10), where counting only the stretch after the hole kept ten minutes and read the case healed at +6 h 30. Read time is the spans whose lines ticks wrote (#841's `recorded_from`/`recorded_to`) and the windows of quiet ticks that kept what they saw. Not `unanalysed_seconds` alone: an analysed tick after a quiet night is clamped to the look-back every morning, but the quiet ticks read the night, and a business-hours line's fifteen hours unseen are its own. Each span reaches three minutes past its claim, so the two-minute margin each tick leaves is not a hole. Where the runs cannot be read, the silence is all the time between the sightings, as before.
- **A silence ages out** (O1's last row). A silence that was not the line's way of firing, such as the days an earlier fix held before a regression, would otherwise keep every later fix of the line from reading healed. The upsert keeps the longest silence per 15-day period of the line's sightings (`log_signatures.longest_silence` for the period of its last sighting, `longest_silence_before` for the one before; a sighting in a later period moves the current one back, or drops both after a whole period without one), and the reader takes the longer. So a silence counts for at least 15 days after the sighting that ended it and at most 30. Two periods, not one value with a date: one value dropped when old would forget every shorter silence of the same days with it, and a business-hours line would read healed for a day until it showed its night again.
- **An earlier fix that held** (the fourth review's decision). A silence of the line that spans the deploy of an earlier fix of the same line ends at that deploy: the quiet after it is the fix holding, not the line's own rhythm. The fix is linked to the line as a regression is: a case keyed on the line's id, now or before a move, or a closed case whose template is the line's under today's rules and whose own samples do not still give that template (#833: another host's pod line's case is not this line's), and, for a moved case's gaps between ids, the case its regression links back to. It counts only when it held:
  - its case read `healed`. An ineffective fix deployed in the line's natural silence (a weekend, a night, a fortnightly freeze) sees the line back inside its window and reads not healed, or is too rare to judge, and never cuts;
  - its verdict was judged on the episode rate: its evidence names a `rate_basis`, which no sweep before this change wrote (the fourth review's guard (b), the operator's decision). A window sized from the rate of lines was minutes long, so nearly every false `healed` of that time would count as held: a business-hours line's fix judged on `main` and healed at +50 min cut the next night, and the next evening's fix read healed at +6 h 55;
  - its line had been seen, before its deploy, for at least a day (`HELD_SEEN_FOR`, the fourth review's guard (a), the operator's decision) and for at least as long as the fix then had to keep it away (from the deploy to when it counts as held; the fifth review's T1). A fix judged on a history shorter than the line's cycle can read healed only because its window was shorter than the quiet part of that cycle (#870), and the quiet it then appears to hold is the line's own. Without the day, a business-hours line's same-day fix read healed at about +3 h and cut its night, and the next evening's useless fix read healed at +5 h 55; a weekly line's same-day fix cut its week, and the next week's fix read healed at +5 d 11 h 55; a useless fix every weekday evening read six of six healed, each cutting the next night, where round 3 reads two (Monday's and Friday's, #870's own). With the day alone, a line whose quiet part is longer than everything it was watched for still counted: a line of Mondays and Tuesdays fixed uselessly on its first Tuesday evening (a day and a night of history, a 45-hour window) reads healed on Thursday and, away until Monday, counted as held, so its week was cut and the next Tuesday's useless fix read healed on Thursday too; so did the same line fixed the next morning, a Monday-to-Wednesday line, a month-end close (three days every four weeks), a weekly hour fixed the next night, and the Monday-and-Tuesday line moved to a new id over its first weekend. The window is at least three times the longest silence the line had shown, so the quiet a fix must hold is at least six times it, and a line seen for that long before the deploy has shown its cycle's quiet part, or is steady (below, What remains). The sweep's gaps between a moved case's ids take both bounds from the line's first sighting under any of its ids;
  - the line stayed away at least twice its window after the deploy (`HELD_WINDOWS`): once to read healed, and again after. A fix that read healed only because its window was shorter than the line's own silence (#870) sees the line back within its second window when that silence is under twice the window: a weekday line fixed on a Friday reads healed at +45 h and is back at +62 h 55, inside 90 h, so its weekend stays the line's. A longer silence is what the bound above is for, and what it leaves is under What remains. "Stayed away" is to the earliest the line can have come back: the sighting itself where the ticks read every moment back to the line's last sighting, else the start of the hole just before the read stretch that holds the sighting (a window Loki cut at the line cap, the watcher down past the look-back). A fix that counts as held only inside that hole may have seen the line back before it did;
  - no quiet tick saw the line after the deploy in a window that began before the fix counts as held, under the fix's id now or before a move, or, for a fix linked by its template or as a regression's parent, under the line's id today. A quiet window's lines are never written to the memory, so the store's silence does not end at them; the line back once in a quiet stack's second window would otherwise leave the fix held. A quiet window keeps one sighting per line, its last, so a window that began before the fix counts as held drops it wherever its sighting lies: an earlier line of it may lie inside the second window (the fifth review's Q1). That is conservative by up to a window's length;
  - its deploy is within `KEPT_FOR` (15 days) of the write or the sweep that would count it. Quiet sightings are kept that long, so past it a sighting that showed the line back may be gone and nothing says the fix held (the fifth review's Q2): a regression of a line whose earlier fix held longer keeps those days for 15 to 30 days, as #838 alone does;
  - its verdict was recorded before the line came back. A verdict, or a link, that comes later never shortens a silence already written, and the store never rewrites one;
  - its deploy is known, after the stack's ticks began to record time (migration 170), and the silence was written with read time.

  The store cuts a row's own silence when the watcher writes the sighting that ends it (`HealingCasesRepository.held_fixes`, passed per line); the sweep cuts a moved case's gaps between ids the same way. The case being judged is never one: its verdict is pending.

  **`HELD_WINDOWS` is counted in wall time, not read time.** Read time would see no more: a line back inside a hole of the fix's windows is unread either way, and if it fires again in the read time after that hole, the earliest it can have come back is that hole's start, before the fix counts as held, so nothing is cut. Read time would only push "held" later by the holes inside the windows. What neither sees is a line back once inside a hole of the fix's windows and not again until after a later hole. The verdict itself, the first window, is judged on recorded time (#841).
- **One episode.** `MIN_JUDGEABLE_RATE_PER_HOUR` is exactly the rate whose window is 7 days, so a single episode waits the longest window. When one episode over its span to the deploy is already rarer than that, it is too rare to judge, which gives `inconclusive`. Today such a history has "no rate", which waits the same 7 days but then reads `healed` however old the episode was.
- **A moved case with no earlier row.** Its history starts at the move, so its span is not the line's. It gets the same cap. Today it has no rate.
- **What a sighting since the deploy means does not change:** it is `not_healed` before the rate is read.
- **Too rare to judge waits** (the first review's L1). Decided `inconclusive` at the first sweep after the deploy, a case is never read again (the sweep reads pending cases), so a recurrence a day later never makes it `not_healed`. A case too rare for its silence to say anything now stays pending, watching for a sighting, for the longest window (7 days, inside the 8-day bound on waiting): `not_healed` if its line is seen, `inconclusive` once the week passes silent.
- **Undated lines** (from a source other than Loki, which stamps every line) are written again by each tick that reads their window without moving it on, so they can add to `ticks_seen`. The hour cap on episodes bounds what that can do to the rate, and the longest silence only lowers it. An undated line is stamped at the start of its window, so a silence that ends in it is kept short by up to the look-back.

### Why it cannot read healed sooner than `main`

- On every row `ticks_seen ≤ occurrence_count`, since each tick adds at least one line, so `E ≤ lines` and `E/D` is at most today's rate.
- The caps only lower it. Counting a silence over read time only and letting it age out make `L` smaller than round 1's lifetime value, never smaller than nothing: with no `L` the rate is the rule without it, which already holds this bound.
- Where today has no rate, the window is 7 days, which is exactly the rate `MIN_JUDGEABLE_RATE_PER_HOUR`. The new rate there is at most that.
- A lower rate gives a longer window, or "too rare", which gives `inconclusive`. It never gives `healed` sooner, and never `healed` where `main` gave `inconclusive`.

**Property test.** Over at least 100,000 generated histories, the new rate is at most `main`'s, with "no rate" read as `MIN_JUDGEABLE_RATE_PER_HOUR`. The histories cover one row or several, moved or not, `ticks ≤ count`, sightings at one instant, and a deploy before, at and after the last sighting. The test also shows that a sweep over each history never gives `healed` where `main` does not, at the same clock.

### Cost

- **Arithmetic** on the rows the sweep already reads, two columns the store's upsert keeps (`log_signatures.longest_silence`, `longest_silence_before`, one migration), and per tick that writes lines three reads: the stack's read time over its runs of the last 30 days, bounded on an index (the runs are never pruned), the closed cases the regression path reads, and the held fixes of the lines it writes, each checked against the stack's quiet sightings on their index. The sweep reads a moved case's held fixes once per case. No setting.
- **Cases too rare to judge** are held pending for a week, watching for a sighting, where they were `inconclusive` at the first sweep.
- **Bursty lines wait three times their longest silence:** 45 hours for a business-hours line, 60 for a nightly loop, 23 for bursts eight hours apart.
- **A weekday-only line is too rare to judge** once a weekend is in its last 15 to 30 days: its 63 hours unseen give a window longer than a week, so a fix of it reads `inconclusive` after the week, never `healed`.
- **A regression after a fix that held** no longer keeps the days the fix held: the re-fix is judged like `main`. A re-fix after an earlier case that never read healed (the line came back inside its window, or it was too rare to judge), or whose line came back within twice its window, keeps those days for 15 to 30 days, and past 56 hours that is too rare to judge.
- **What remains after the guard** (the fourth and fifth reviews' decisions):
  - **A line steady for longer than the quiet it then needed** (the fifth review's class (ii), O1's own ambiguity). A fix that read healed on the episode rate, on a line seen for longer than it then had to stay away, and kept the line away twice its window counts as held, whether the quiet after it was the fix or a quiet part of the line's cycle that its history, steady for longer than that quiet, never showed. The data cannot tell the two apart: O1's own row is steady three days, then quiet four. Measured on hourly ticks and a sweep every half hour, each fix useless, the first one #870's false healed (which `main` and #838 alone read healed too):

    | The line | Fixes | Line back after the re-fix | Re-fix, #838 alone | Re-fix, with the cut |
    |---|---|---|---|---|
    | weekdays 06:00 to 22:00, every 10 min | Friday 22:05 | +2 d 7 h 55 | not healed | healed at +1 d 0 h 55 |
    | a job every 30 min all day, weekdays | Friday 23:35 | +2 d 0 h 25 | not healed | healed at +4 h 25 |
    | a weekly job, every 10 min for 26 h from Sunday 22:00 | Tuesday 00:05 | +5 d 21 h 55 | not healed | healed at +11 h 55 |

    It chains: a re-fix in the same window of each later cycle reads healed too (3 of 3 cycles in each row), since the quiet each holds is cut in turn; one cycle with no fix held in it teaches the store the quiet, which then protects the next 15 to 30 days. It reaches weekday-only lines active 14.4 h a day or more with Friday-night re-fixes, and weekly jobs that run a day or longer, in every `learned_ids` mode (the first and third rows, measured with the line's ids learned off, in shadow, on, and turned on mid-history). These re-fixes read healed where #838 alone does not: the operator decides whether the cut stays with them.
  - **A fix deployed more than `KEPT_FOR` before the line's return does not count** (above): O1's row with a fix that held 21 days reads, after the regression, as #838 alone does (pending, then `inconclusive`).
  - **A fix on a line seen for less than it then had to hold does not count** (the bound above), so neither does a fix within twice its window of the line's first sighting on a bursty line: a business-hours line fixed on its third day and held twelve days, then a working re-fix, reads pending, then `inconclusive` after the week, as #838 alone does; so does any line fixed before it had been seen for twice its window (90 hours for a business-hours line, 120 for a nightly four-hour loop). The store counts under the id it writes, so after a line moves to a new id it counts from the move; the sweep's gaps count from the line's first sighting under any of its ids.
  - **A fix judged before this change does not count**, however long it held: a regression of a line fixed before the deploy keeps the days that fix held for 15 to 30 days, as #838 alone does.
  - **A line back once inside a hole of a fix's windows**, and not again until after a later hole, is unread, and the fix counts as held (above).
  - **The sweep's gaps between a moved case's ids** are wall time, with no read time, so their cut compares when a fix counts as held with the next id's first sighting: a hole that made that sighting late is not seen there.
- **A line whose own long silence comes back less often than every 15 days**, and which fires steadily in between, can read healed between two of them once the last has aged out. For a 48-hour silence once per cycle, fixed in the hour before one, the case reads healed at about +3 h and the line is back at +49 h, in this share of the period's alignments: 0 of 60 for a 14-day cycle, 15 for 21 days, 43 for 28 days, 51 for 30 days, all 60 for 35 days. Round 2 kept the silence for good, in all of them. A monthly maintenance or batch window shorter than a week of steady firing is the shape. `main` heals these sooner. It is the price of letting the days an earlier fix held age out.
- **A moved case's earlier id never ages.** Its row is not written again after the move, so a silence it kept, the days an earlier fix held among them if it was written before the fix's verdict, counts for good: a case moved months ago may stay too rare to judge (the safe side).
- **Time a tick read and found nothing counts as the line's silence**, though a service or its log shipper may have stopped: a shipper outage longer than the look-back lengthens the window (#841 counts such time as observed only where a service was seen logging; here it is the safe side).
- **The verdict evidence gains four fields:** `episodes`, `rate_basis` (`episodes`, `silence_before_fix`, `longest_silence` or `one_episode`), `longest_silence_s`, and `line_rate_per_hour`, today's rate from lines, for reference. `before_rate_per_hour` is the rate the window was sized from.

### Limits

- **A history shorter than the line's cycle** (#870, older than this change: `main` heals sooner). The longest silence knows only silences the line has shown. A weekday line fixed on a Friday reads healed at +45 h, Sunday afternoon, and its next line comes at +62 h 55 on Monday; a line first seen and fixed the same day reads healed at +3 h, and its next line comes at +15 h 55 the next morning. One option is a window floor for a history shorter than a day or a week.
- **Rows recorded after the migration** know only the silences since it, so round 1's shapes (R1 to R3) can read healed until the line shows its long silence again: up to a day for a daily line, a week for a weekly one. The first recording after the migration keeps the read time since the row's last sighting, so a line that was in its silence when the migration ran knows it, but only the part of it after #841 started writing spans (migration 170): analysed ticks before then claimed none, so their time reads as a hole.
- **The rare-case wait is in wall-clock time,** not recorded time: a line in the last tick before day 7 that the watcher writes after that sweep is not seen. The case reads `inconclusive`, never `healed`.
- **The sweep reads 50 pending cases, oldest deploy first** (`HealingCasesRepository.awaiting_verdict`). A case waits pending at most 8 days after its deploy, so one stack with more than 50 cases deployed within 8 days that are still pending leaves its newest unread until older ones are decided: a liveness delay of up to a week, never a wrong verdict (a sighting since the deploy is read whenever the case is). Cases too rare to judge now hold their place for the full week, which makes it likelier.

### Tests that change

- `test_a_case_on_an_id_its_line_no_longer_has_is_not_judged_healed_on_silence` and `test_a_case_on_an_id_a_stack_mask_took_from_its_line_is_not_healed_on_silence` write 48 sightings over 56 hours in one call: one tick, so one episode, so a 7-day wait. They expect `inconclusive` six hours after the fix because the case is unsettled, not because of the rate. They are rewritten as the 48 hourly ticks they stand for, and keep their verdict: 48 episodes over 50 hours, capped by a two-hour silence, gives a 6-hour window.
- Any other test that writes a long history in one call and expects a verdict within hours is rewritten the same way and named in the pull request.

## 3. #835: a case's line today

### Root cause

Every rule leaves a placeholder as it is. So re-normalizing a stored template with today's rules sees a rule that masks more: the case's raw token gets folded. It cannot see a rule that masks less, or writes a different placeholder:

- **A mask removed.** The case's template still carries `<record>`; the line now carries raw record ids, one signature per record.
- **A placeholder renamed** (`<record>` → `<settlement>`).
- **A mask narrowed**, so that some ids no longer match it.

Each time, the stored template looks unchanged, the case counts as settled, nothing it fits is seen after the deploy, and silence reads `healed`. The watcher does not move the case either.

Checked on #835's line: re-normalizing the stored template changes nothing whether the mask is removed or renamed. Re-normalizing one of the case's raw sample lines gives the raw-id template when the mask is removed. When it is renamed, it gives exactly the template the live line now has.

#832 makes this a design requirement, not one issue. A learned decision that a part is a name unmasks it, the same direction as removing a mask (section 5).

### Options

| Option | What it does | Trade-off |
|---|---|---|
| **A. Re-read the case's raw samples** (recommended) | Normalize the raw sample lines of the case's own signature rows with today's rules. They are the case's line, and their templates today are what it holds. | No migration. Sees added, removed and renamed masks, built-in rule edits and learned decisions, and a narrowed mask that its own samples fall outside (not one they still fit). Follows a rename to the live line. It needs the case's row and its samples, and rows are never deleted. |
| B. Store the masks a case was opened under | A column with the stack's masks (or a digest) at opening and at each move. A case whose stack masks differ now is unsettled. | A migration. Covers stack masks only, not built-in rules or learned decisions. Detects a change but cannot follow a rename, so the case reads `inconclusive` where A finds `not_healed`. A digest makes every open case unsettled whenever any mask changes. |
| C. Keep retired masks on the stack | Placeholders of removed or renamed masks stay known for a while, so a template carrying one reads as changed. | Needs a history of the stack row. Detects but cannot follow. Does nothing for learned decisions. |

### Recommendation: A

**The case's line today.** Take every id the case has had (its signature id and each id it was moved from) and the raw sample lines of each one's `log_signatures` row. Normalize each sample with today's built-in rules, the stack's masks as they are now and, once section 5 lands, the stack's learned decisions. The templates that come out are the case's line today.

- **Settled** when every sample's template today is the case's stored template, or one the stored template holds (a cut template's head opens it, as #793 matches long lines), and today's rules leave the stored template as it is (the check on `main`). Anything else is unsettled.
- **What confirm-healed reads.** The lines it holds gain the samples' templates today, matched exactly through `lines_like`'s `templates` input, which needs no change to its query. A sighting of one since the deploy is `not_healed`. On silence, an unsettled case is `inconclusive`, as today.
  - **A renamed placeholder:** the live line is among those it holds, so the case reads `not_healed` when the error goes on.
  - **A removed mask:** the samples give one raw-id template each. They will not recur, so the case reads `inconclusive`, never `healed`.
- **No row, or no samples.** A watcher case whose signature id has no row was never recorded, so its silence means nothing: it is unsettled. Today it has no rate and reads `healed` after 7 days.
- **The move.** The watcher's move candidates gain the open cases whose samples' templates today differ from their stored one. A case moves when the samples' templates today are one line's and that line is in the window, and its own is not. Samples that disagree leave the case where it is, and confirm-healed reads all their templates.
- **A case moved on its line today is never settled again** (the first review of #835's concern 1). The move is recorded with `by: line_today`, and confirm-healed reads such a case as unsettled (`moved_on_line_today`). When the mask was removed, narrowed past the samples, or no longer compiles, the samples' line carries their record's raw id: it is one record's line, and the samples are one record whenever the row's first window held one (a retried record, two lines of one request). Settled on it, the case's rate and silence would speak for that record alone: the review's probe read it `healed` four hours after the fix, where `main` waits four days, while the error went on for other records. A rename is not told apart from that: a mask renamed and narrowed gives a placeholder line that only some records fit. So a renamed placeholder whose fix works reads `inconclusive` (`main` reads it `healed` four days after the fix).
- **The dedupe.** A proposal anchored on a line that is an open case's line today, but whose case could not be moved (its samples disagree), is a recurrence of that case, not a new draft.

### Why it cannot add a path to `healed`

It only adds lines a case holds, which can only add `not_healed` sightings, and only turns settled cases unsettled, which can only turn `healed` into `inconclusive`.

The one new write is a move. Its target is the template the case's own raw line has today, and a case moved that way is never settled again, so the move adds lines it holds and nothing else.

**Property test.** Over generated lines and rule changes (masks added, removed, renamed, narrowed, renamed and narrowed; built-in rules dropped), with samples of ids the narrower mask still fits and of ids it does not, a case whose line goes on firing after the deploy is never `healed`. Each case first passes through the watcher's own move (`_follow_lines_today`) in a tick that shows its samples' record, and the sweep's own reading of it (`_StackLines.line_today`, `_unsettled_by`). The one shape left out is the limit below.

### Cost

- **Reads.** The samples of every id of the waiting cases, once per stack per sweep, and each case's line today once per sweep. Rows' samples never change after they are written, so the watcher reads an open case's samples once and keeps them, with its line today, until the case's template, its samples or the stack's masks change; a closed case's are dropped. A tick then costs a lookup per open case, where reading every case's line again took up to 3.2 s a tick for 500 cases with 16 KiB samples.
- **Payload.** Each sample is read cut to 16,384 characters in SQL, the most `normalize_line` reads of a line anyway. At most 50 waiting cases × 3 samples × 16 KiB, about 2.4 MB in the worst case; usually a few kilobytes.
- **A case moved on its line today never reads `healed` again.** Any rule change that gives the case's line another placeholder after the move (a rename, a wider mask or one under another placeholder, the mask restored, a built-in placeholder renamed in a release, a part learned to be a name, #832) costs a working fix its `healed`, on every later attempt too (a fix retried after a reopen). Such a case reads `inconclusive` on silence, where `main` may read it `healed`; never sooner than `main`. Settling it again once it is back on its opening template is not safe: the episodes its line today's id gathered fill the gap its opening id had, which shortens the window against `main`.
- **Privacy.** The samples are raw lines, as the signature memory already holds them. They are read in process only. The verdict evidence still carries ids and counts only.

### Limits

- A rule change that narrows a mask so that the row's samples no longer give the case's template, while other lines still do, makes the case unsettled. It reads `inconclusive` where `healed` may have been right: the safe direction, and only after such a change.
- **A mask narrowed so that the case's own samples still fit it** while its other ids no longer do is not seen: the samples give the stored template, so the case is settled, and the records that read raw now are not its lines. It reads `healed` once its window passes, as on `main`. Seeing it would need lines of the case other than its own samples. Section 4's similar lines see it where those ids hold a digit (the case's placeholder and their id outline alike), so silence there is `inconclusive`; ids with no digit remain this limit.
- **A row that kept no samples** is judged on its stored template alone, as on `main`. Every production write keeps a sample, so only rows written by hand have none.
- **A case moved on its line today reads `inconclusive` on silence for good**, a renamed placeholder's working fix included (above). Any rule change that gives the case's line another placeholder after the move (a rename, a wider mask or one under another placeholder, the mask restored, a built-in placeholder renamed in a release, a part learned to be a name, #832) costs a working fix its `healed`, on every later attempt too (a fix retried after a reopen).

## 4. #833: pod names

### Root cause

Many JSON loggers write the host name into every line; on Kubernetes that is the pod name. A Deployment's pod is named `<workload>-<pod-template hash>-<suffix>`. Two facts from the Kubernetes source:

- **The hash** is `SafeEncodeString` of a decimal 32-bit number, so it is 1 to 10 characters from only ten (`4`–`9`, `b`, `c`, `d`, `f`). The hex rule folds it when it is 8 or longer.
- **The suffix** is five characters from the 27-letter alphabet `bcdfghjklmnpqrstvwxz2456789`, which has no vowels.

The suffix is below the correlation-id rule's 6-character minimum, so it stays in the template. Measured over 20,000 generated Deployment pod names in a JSON line, 99.6 % keep their suffix in the template. 2,000 generated DaemonSet pod names (`<name>-<suffix>`) give 1,996 templates.

A deploy renames every pod, so the fix's own deploy silences the case's id while the error goes on under new ids. The line's new id is also new to the signature memory, so the watcher files a new draft after each deploy.

### Options

| Option | What it does | Trade-off |
|---|---|---|
| **A. A built-in rule for the Deployment pod name** (recommended) | `<workload>-<hash>-<suffix>` → `<workload>-<pod>`. The hash is up to 10 of the hash's ten characters (`4`–`9`, `b`, `c`, `d`, `f`) or a decimal number; in a template stored before the rule, also a `<hex>` or `<n>` it folded; the suffix is exactly 5 characters of the alphabet, other than 16 words of it; the token stands alone. | Fixes both symptoms for the common case, from the first line, with no learning. The workload name is kept. A name of that exact shape folds with its siblings (see "Limits of the pod rule"). |
| B. Also the DaemonSet and Job form `<name>-<suffix>` | Same rule without the hash part. | Five vowel-less characters after any name also match `proxy-https`, `db-pgsql`, `render-html5`. Better left to learning (section 5) and to the similar-lines check below. |
| C. Leave out host fields of JSON lines | Drop `hostname`, `host`, `pod` values before templating. | Covers any host naming, but which keys is a policy, and a stack can already do it with a mask of its own (#172), e.g. `"hostname":"[^"]*"` → `<host>`. |
| D. Learning only (#832) | The suffix is learned to vary after enough pods. | Too slow for the case that matters: a single-replica workload shows one new pod per deploy, so the fix's own deploy is the second value at most. |

**The pod rule.**

- **Where it runs:** before the hex rule, and so before the record-id, duration and number rules. A raw hash is read by its own ten characters, so a hex run of another alphabet or length (a git sha, a trace id) is no hash; an all-digit suffix is not first read as a negative number (`-24567` → `<n>`).
- **Templates stored before it:** a stored template is read again with one more step first: a `<hex>` or `<n>` that a rule of its day folded, before a suffix (`checkout-<hex>-x2k4p`, OpenShift's `api-<n>-x2k4p`), is a pod's. Read again today, such a template is its workload's line. The step runs on stored templates only, never on a line: on a line a `<hex>` or `<n>` is a stack mask's (`0x[0-9a-f]+` → `<hex>`), which says nothing about a pod, and two hosts that differ only after it would fold (the second review's F4: `healed` at +4 h, where `main` reads `not_healed` at +7 h).
- **Words that end no pod:** `btrfs dhcp6 html5 http2 httpd https mssql pgsql pkcs7 pkcs8 rtmps smtps tcp46 tmpfs xhtml xmlns` (`NOT_A_POD_SUFFIX`). They are five characters of the suffix's alphabet that name a protocol, a format or a file system, and host and artifact names end in them: the second review measured a port then its protocol (`listener-443-https`) folded at 80 %, 10 % with the list; a ticket id then a word 62 % → 8 %; versions 41 % → 5 %; dated dumps 57 % → 0. A pod's random suffix is one of them for about one pod in 900,000, and its lines are then similar lines (below).
- **Cost:** linear in the line, like the other rules, which the CPU-cost test holds.
- **The forms it covers:** StatefulSet pods (`<name>-<ordinal>`) are already `<name>-<n>`. OpenShift and CronJob forms (`<name>-<number>-<suffix>`) are covered by the decimal alternative.

**At deploy.**

- **New signatures:** every line carrying a Deployment pod name gets a new id. The first window after the deploy reads them as new, so one analysis is paid.
- **Open cases:** an open case on a pod-named template moves by #793's path, since today's rules now change its stored template. Its old ids fold into its rate. Two rarer stored forms are not read again as a pod: a pod whose suffix is all digits (`…-<hex><n>`, about 0.12 % of pods) and one whose suffix reads as a duration (`…-<hex>-<n>m`). Their raw lines do change, so the watcher moves such a case on its line today, and it reads `inconclusive` on silence for good (section 3). Accepted: they are rare, the direction is the safe one, and reading `<hex><n>` or `<n>m` as a hash and suffix would fold numbers and durations that are no pod.

### The similar-lines check

The pod rule covers one naming scheme. A DaemonSet pod, a host name of another shape, or an id the rules let through, can still rename a case's line. In each case the line goes on under a template that differs from the case's only in an id-like token. So confirm-healed also reads **similar lines**: lines whose **outline** is the case's.

- **The outline.** A template with every token that holds a digit or a placeholder, and every hyphenated token ending in five characters of the Kubernetes alphabet, written `<*>`. A token is a run of letters, digits, `_`, `.` and `-`, with any placeholder in it.
  - `{"level":<n>,"hostname":"checkout-<hex>-x2k4p","msg":"payment provider rejected the settlement request"}` and the same line from any other pod share an outline.
  - `... refused for record rec_k3v8...: merchant suspended` and `... for record <record>: ...` share one.
  - A different message does not.
- **The verdict.** A similar line seen since the deploy turns a would-be `healed` into `inconclusive`. Its evidence carries `similar_signature_ids` (the first 50) and `similar_lines` (how many). It never makes a case `not_healed`: an exact or held sighting does that. Two lines that differ only in such a token may be two problems (`HTTP2` vs `HTTP3`, two node types), so a person decides.
- **Timing.** It does not end the wait: a case is judged when its window has passed, as today, so an exact sighting can still come and give `not_healed`.
- **Storage.**
  - **Column:** `log_signatures.outline`, a generated column (`regexp_replace`, immutable) with an index on `(repo, outline)`. The database computes the outline of stored lines and of the case's templates with the one expression, so there is no second implementation to agree with.
  - **Cut templates:** compared by their outlines whole, so a cut that falls elsewhere because a token before it changed length is not similar.
  - **Migration:** one, the next free number at merge time. Its function backs a stored generated column: a later `CREATE OR REPLACE` of it would leave every stored outline computed by the old body while read-time outlines use the new one, so it is changed only by dropping the column and adding it again.
- **Cost:** one indexed read per stack per sweep. Each waiting case asks for the lines like its templates since its own deploy, other than the ids it reads; the database answers one row per case, their count and the first 50 ids, however many rows share an outline (a stack that logs an id the rules let through gains a row per id: 300,000 rows for 10 of 50 cases took 3.1 s a sweep when each came back to the process).
- **Limits:** a renamed token with no digit, no placeholder and no pod suffix is not similar: blue/green host names (`checkout-blue` → `checkout-green`), Argo Rollouts' `active` and `preview`, a primary/secondary failover, a short sha of letters only. The case-line check (section 3) does not see such a rename either; learning (section 5) does once the token varies, and a stack mask (#172) folds it today.

**Why it cannot add a path to `healed`:** it only turns `healed` into `inconclusive`.

### Limits of the pod rule

- **A false fold.** Two lines that differ only in a token the rule reads as a pod are one signature, whose window is sized from both, so a case on it can read `healed` sooner than it would alone (the first review's F1: a rare host's error beside a dense one that stops at the deploy read `healed` at +4 h, where `main` reads `not_healed` at +7 h). Reading the hash by its own ten characters before the hex rule closes the shapes the first review measured (`orders-prd-pgsql`, a hex run then `-https`); the stored forms read on stored templates only close a stack mask's placeholder (F4); the 16 words close most of the rest. What remains is a token whose parts happen to be the hash's and the suffix's characters, ending in a word not on the list: a number then a five-letter vowel-less word (`build-20261215-sshfs`), a short part of the hash's characters before one (`web-4-nfsd4`), a name ending in such a part before a random five (`api-bff-7bxrr`, an EndpointSlice). The rule changes none of the 32,000 lines of the public Loghub sample.
- **A template that reads as a pod's when read again.** A `<hex>` or `<n>` that is no pod's before a five-character vowel-less word that is not on the list is kept as it is: a hex run of another shape (`tls-9f86d081884c7d65-sshfs` → `tls-<hex>-sshfs`), a decimal (`api-1.25-sshfs` → `api-<n>-sshfs`) or a number of 13 digits or more, which the decimal alternative does not read (`sync-1734567890123-sshfs` → `sync-<hex>-sshfs`). Read again, its template is a pod's (`tls-<pod>`), as a template stored before the rule is. So a case on it is judged by its own raw samples (section 3's line today, `LineToday.reads_as`): while they still give its stored template, its line's id is its own. The watcher then does not move it by #793's path, a regression is not linked back to it by that template, and confirm-healed reads it as `main` does, its template not read again by the pod step: its silence counts (`healed` at +1 d 7 h for a working fix, as on `main`), and another host's line of its message that is a pod's today is a similar line, not a sighting of its own, so while that line goes on a working fix reads `inconclusive` where `main`, which has no similar lines, reads `healed` (the third review's F6; before, it read `not_healed` an hour after the fix and went back for a retry). The samples lift only the change the stored pod step makes: a template today's rules change otherwise (a cut inside an id they leave as it is, a stack mask) is unsettled as on `main`, whatever its samples give (the third review's C1 and M1). Without the guard (the second review's F3), the watcher moved such a case onto another host's `tls-<pod>` line as soon as one was logged, and a finding on its own error found no open case. A case none of whose rows keeps a sample (written before #835) has only its template: it is not settled, so it reads `inconclusive` on silence, never `healed`; the watcher moves it onto a single `<name>-<pod>` line of its message; and once it is closed, a finding on such a line is linked back to it as its regression, as it is when its samples cannot be read.
- **A stack mask that folds a pod's hash before the rule** (`\b[0-9a-f]{6,}\b` → `<hex>`) leaves `checkout-<hex>-x2k4p` on every line of that stack, and the rule, reading `<hex>` as a hash only in a template stored before it, leaves the pod as it is: the rule is off for that stack. Its pods' lines are similar lines of each other, so a case whose error goes on in new pods reads `inconclusive`, not `healed` as on `main`, but the dedupe files each new pod's line again. Such a mask is better written to leave the pod's name to the rule, or replaced by one for the whole host (`"hostname":"[^"]*"` → `<host>`).

## 5. #832: ids learned from how parts vary

### Root cause

The correlation-id rule judges each `<name>-<part>-<part>` token by its characters. #793 measured where that fails:

- **Generated ids that read as names:**
  - about 1 in 25 base-36 clock-and-random ids;
  - 2 in 5 random parts beside a word (`payment-intent-<random>`);
  - 1 in 154 lower-case nanoid pairs;
  - every 5-character pod suffix.
- **Names that read as generated ids**, so twin names fold into one signature:
  - `node-c5xlarge-useast1a` and `node-m5xlarge-uswest2b`;
  - `pool-pg15primary-pg15replica` and `pool-pg16primary-pg16replica`;
  - `hls-h264main-aac128k` and `hls-h265main-aac128k`.

A single token does not carry the evidence. What makes a value a variable is that it changes between lines that are otherwise identical.

### Design

- **Candidate tokens.** What the correlation-id rule matches today: a name, then two hyphen-joined parts of 6 to 24 lower-case letters and digits (or parts an earlier rule folded), standing alone. A `<name>-<id>` token, which the shape rule or a decision wrote, also counts as a candidate when a frame is computed. Nothing else is ever a candidate, so nothing else can be merged by this.
- **The frame.** The template the built-in rules make of the line under the stack's masks (the shape rule judging every token), cut where that template is cut, with each candidate token written `<?>`. Two lines with the same frame are otherwise identical, and lines that share a template under the shape rule share a frame (the first review's band: a frame cut at its own length read a few characters further into the line than the template, so two spellings of one cut template got two frames and two decisions, and a case on the first went on settled while the error went on as the second).
  - A raw line and a template made from it, not cut, have the same frame, whether its tokens were masked or not. A property test holds this over a corpus and every decision state.
  - A slot is a frame id and the ordinal of a candidate in it.
  - Beside each signature row, `signature_shapes` keeps every template the shape rule alone made of its lines where the decisions gave them another, each at its latest line: uncapped, one row per (row, template), primary key `(repo, signature_id, shape_id)`, found by template through a btree index on `(repo, shape_id)` that leaves the time out, its pages a fifth free (`fillfactor = 80`), so each tick's update can be a HOT one, and going with its row (`ON DELETE CASCADE`). A quiet sighting keeps its own in an array (a quiet window's lines are few). For confirm-healed (below): what `main` would have filed them under.
  - `signature_frames` keeps those lines' frames the same way (one row per (row, frame), the same keys and room, an index on `(repo, frame_id)`), for a case past the bound below.
  - Both are written from every line a tick reads, fresh or not, in one transaction with the rows (the fourth review's late_skip: a tick that did not move its window is read again by the next, and a late line of the case's error in it, older than its row's last line of another template, was not fresh, so its template was lost and the case read `healed` +5 h while `main` read `not_healed` +2 h). They keep no count and only move a time forward, so a line read twice changes nothing.
- **Evidence, per stack and slot,** in a new table `signature_parts`:
  - lines seen;
  - ticks that saw it;
  - up to K distinct values, each a 12-hex hash of the token's name and two parts and never the value itself, so tokens of two names never pool as one value;
  - how many ticks brought a value it had not kept;
  - first and last seen;
  - the decision and when it was made.
- **Decisions, which only move forward:**
  - **Undecided** until the evidence says otherwise.
  - **Variable** once the slot has shown at least K distinct values, `learned_ids_min_values`, 3 by default, brought by more than one tick: a frame whose only values came in one window is not an id. Values from a noisy window still count toward it, so the next tick's one ordinary value folds it (the second review's x5c), and one noisy line folds a frame whose earlier ticks brought values (x5b).
  - **Name** once it has been seen in at least `learned_ids_min_ticks` ticks (3 by default) with fewer than K values.
  - A name becomes variable if K values appear later. Nothing goes back.
- **Rendering:**
  - a variable token is written `<name>-<id>`, exactly as the shape rule writes it, so a decision never reshapes a masked token;
  - a name is kept whole;
  - an undecided token is judged by today's shape rule.
- **In a tick:**
  1. From the window's raw lines (after the recursion guard), compute frames and candidate values.
  2. Fold them into `signature_parts` in one statement, and read back the decisions for the window's frames and the open cases' frames.
  3. Cluster with those decisions.

  Everything else in the tick that turns a line into a signature uses the same decisions object, as it uses the stack's masks today: the fresh-entry filter, attribution, the move, the closed-case link. Confirm-healed reads the decisions for its cases' frames once per stack per sweep.

### Learning safely

- **What it needs to see.** K distinct values in one slot of one frame, for a part to be called an id. A part seen in K or more ticks with fewer values is called a name.
  - The values are those of lines in the stack's own windows. Another stack's lines never count.
  - A burst of K requests in one window is not enough by itself: a later tick must bring a value too. A warning that comes back weekly with a new id takes K weeks.
- **How it avoids merging distinct problems.**
  - Only candidate tokens can be masked, and only within one frame: every other word of the two lines must be equal.
  - With K = 3, a pair of twin names stays two signatures, and the three pairs above are kept apart once seen.
  - A third sibling (a fleet of names) folds into one signature. For a fault signature that is usually wanted ("disk full on a node of this kind"), but it is a choice, so K is a setting.
  - Name decisions need several ticks, so a single request that logs one line many times is not read as a name.
- **One-line histories.** A slot seen once stays undecided, so the shape rule writes it exactly as today. Learning only changes a template where evidence contradicts the shape rule. A recurring line with a fresh id each time is written as today until its K-th distinct id, and masked from then on whatever its characters: escapes in that frame drop to none.
- **Cost.**
  - **Per line:** one more linear scan, to find candidates and the frame, and a hash. Each line is read once as it reaches the correlation-id rule, for its observations and, in `shadow`, both of its templates. Measured over the first review's 200-line window: clustering, which now keeps each signature's frame, 15.6 → 17.7 ms; `shadow`'s learning and comparison 54 ms → 21 ms (25 ms with a decision in every frame), about 1.2 times clustering on top of it rather than 3.4.
  - **Per tick:** one batched upsert, a count and a read of the decisions made since the last, keyed on the window's frames (at most the window's 200 lines). The watcher's line-today cache is keyed on a version of its decisions, which changes only when they do.
  - **Storage:** one row per stack and slot, at most K short hashes each.
  - The pull request measures all of this with the CPU-cost test and query counts, as #793 did.
- **Migrating existing signatures and cases without re-filing.**
  - **At deploy:** the memory is empty, so every token is undecided, every template is exactly today's, and no id changes.
  - **Afterwards:** decisions change templates only where they contradict the shape rule.
    - **An escape learned to vary** folds into `<name>-<id>`, which already exists for most frames because the shape rule masked most of its values. So it is not new, and nothing is filed. An open case on an escaped template moves by #793's path: today's rules change its stored template.
    - **A twin pair learned to be names** splits into two templates. A rule that masks less is invisible to #793's check. Section 3 handles it: the case's samples give its line today. The case moves if its samples name one twin. The dedupe counts a proposal on either twin as a recurrence while the case cannot move. A split is new to the signature memory, so one analysis is paid per split frame.
    - **A name keeps its token whole**, so another value of it is another template: the other twin, or the same instance id after the fix's deploy restarted it. Neither is held by the case's templates, and #833's outline sees it only when the token holds a digit; the first review found a case healed while its error went on under a letter-only id that changed at the deploy (`healed` +6 h, `main` `not_healed` +1 h), and a case healed while its letter-only twin fired. So confirm-healed reads, for a case whose frame has a place decided a name, a line that `main` would have filed, since the deploy, under a template one of the case's lines had as a similar line, whatever its characters: `inconclusive` where `main`, which masks both values, reads `not_healed`. The case asks with every template kept beside its rows (whenever their lines came) and those of its raw samples and templates (all a row written before the store kept them has); a line counts by the time it last made that template. The reviews found why each part is needed:
      - `main`'s templates, not the frame a row's first line had: a learned template cut where `main`'s is not holds lines of two frames (the second review's rband, tband: `healed` +6 h and +4 h while the error went on).
      - All of them, not 32 a row: a place decided an id folds every value `main` keeps apart (tenants, queues) into one row, and so does a long line's tail past the cut (the third review's cap_rev40, cap_twins_rev40, cap_rand100, rband_tail40: `healed` while the error went on).
      - The rows' templates, not its two samples': a row's samples name two of those values, and the template's own shape (`ten-<id>`) is one `main` never makes (samp_rotate8: `healed` +5 h).
      - Each at its own time: a row that fires since the deploy with another value matched on a template it showed only before (the third review's concern 4: `inconclusive` where `main` reads `healed`).
      - A bound on the cost: every template is a probe or two on every pass (7 to 9 µs each; a case whose rows held 10,000 took 69 to 75 ms, 100,000 took 610 to 930 ms). Past `SHAPES_ASKED_MAX` (1,000) a case asks its frames' question instead: a row of a frame its rows held, seen since the deploy, and a row or quiet sighting since then whose own template its rows held. That holds every line the templates would (a row that showed one of the case's templates since the deploy also showed its frame then, as both are written together), so it errs safe. For the last two, the case's templates are read once from its rows' key and hashed against the rows and sightings since the earliest such case's deploy, with no probe a template or a row (the fifth review's form; its first form probed each row since the deploy, 2.5 µs a row a case, and was slower than the unbounded read past 20,000 rows). So the bounded read grows with the case's own templates (0.5 to 1 µs each) and with the stack's rows since that deploy, read once a pass for all such cases (under 0.5 µs a row). Measured on a store of 50,000 rows with 2,000, 20,000 and 50,000 seen since the deploy: one case of 1,001 templates 3.5, 11 and 23 ms (asked one by one: 6, 14 and 13), of 10,000: 10, 11 and 20 ms (72, 69, 75), of 100,000: 49, 58 and 86 ms (932, 762, 607); ten such cases 6 to 1,022 ms (55 to 6,991). Just past the bound on a busy stack one case is slower than asked one by one; ten are not. The read runs with `jit = off`: the planner cannot tell how few rows the asks bring, and compiling its plan cost about 45 ms against under 2 ms of work.
    - Twins `main` keeps apart (`svc-orders-primary` and `svc-billing-primary`) stay apart, as on `main`: a fixed twin's case reads `healed`. Where the frame also has a place decided an id, another value's line under a changed name is similar too (`inconclusive` where `main`, reading only the case's opening value's template, says `healed`), as the case's own row firing for it reads `not_healed`: a cost of the fold, not of the name.
    - **A cut template whose token a name decision keeps whole** is cut elsewhere than the shape rule cuts it, so it does not have its line's frame: read again, it does not find the decision, and the case is never settled while the stack is `on` (`rules`). A working fix reads `inconclusive` rather than `healed`. Reading its decisions from its raw samples' frame would settle it; not done, a cost on long lines only.
  - **Shadow first.** In `shadow` the watcher learns and logs, per tick, how many lines' templates a decision would change and in which direction (`watcher_learned_ids_shadow`), and applies none. An operator turns a stack `on` after reading that.
- **Undoing and forgetting.** Deleting a stack's rows resets it. A running watcher keeps the decisions it read and reads only those made since, so after each read it compares how many it holds with how many the store decides; when the store holds fewer (rows deleted or pruned), it reads them all again, with no restart. Once a day a watcher forgets the parts its stack has not seen for 30 days.

### Replace the shape rule, or keep it as the first guess

| Option | Trade-off |
|---|---|
| **Learned decisions override; the shape rule judges only tokens with no evidence yet** (recommended) | Today's templates at deploy, so no mass re-keying and no burst of new signatures. A recurring line keeps #793's protection until it is learned. The shape rule's weight shrinks to first sightings. |
| Learning replaces the shape rule outright | With no shape rule, an undecided token is either always kept, which brings #792's repeat drafts back for a line's first K−1 ids, or always masked, which folds every hyphenated name until it is learned and splits it later. Either way, every frame changes template at deploy. |

### Settings

Settings in the watcher section of the settings document, each one a stack may set for itself, as policy belongs there (never an environment variable or a constant). A stack turns learning on by setting `learned_ids` to `on` in its own row. Splitting a twin pair happens only in `on`:

| Key | Values | Default |
|---|---|---|
| `learned_ids` | `off`, `shadow`, `on` | `shadow` |
| `learned_ids_min_values` | 2 to 50 | 3 |
| `learned_ids_min_ticks` | 1 to 1000 | 3 |

## 6. Not in this series

- **Resetting a stack's learned decisions.** Deleting its rows works; an API for it is not designed here.
- **Seeding decisions from stored templates at deploy.** Escapes already stored could seed "variable" decisions. It would change templates at deploy, which the empty start avoids.

## 7. Decisions

Decided before building:

1. **#838:** the rate counts episodes, at most one per tick and per hour, and is never faster than the silence before the fix allows. A loud line's verdict takes about three hours.
2. **#835:** the case's raw samples are read again under today's rules. No migration.
3. **Similar lines:** a similar line since the deploy gives `inconclusive`, never `not_healed`. One migration.
4. **Pod names (#833):** a built-in rule for the Deployment form only.
5. **The shape rule (#832):** kept as the first guess for tokens with no evidence yet.
6. **Thresholds (#832):** a part is an id after 3 distinct values and a name after 3 ticks with fewer. Both are settings, 3 by default.
7. **Splitting twins (#832):** yes, once the evidence says so, and only in `on`.
8. **Learning's mode (#832):** `shadow` by default; a stack's own setting in the settings document turns it on.
9. **Order:** #841 first, as its own pull request, since it is a live false `healed` on `main`; then #838, #835, #833 (pod rule and similar lines), and #832 last.

## 8. Delivery

One pull request per issue, in the order above, each on its own branch. This spec ships in the first. Every pull request:
- shows each new test failing on a clean tree of the commit before it, with its own assertion message;
- reports a mutant for each new condition and the test that kills it;
- runs the full unit suite on a throwaway Postgres and compares its failure set with `main`'s;
- runs the probe suites of #793's review rounds and lists any verdict that changed, each one in the safe direction;
- adds probes of the false-healed kind for its own change: a case whose fault goes on after the fix, in every shape the change touches, must not read `healed`;
- updates `docs/self-watching.md` and adds its terms to `docs/glossary.md`: recorded time, episode, the case's line today, similar lines and outline, frame and learned id.

| # | Issue | Changes | Migration | Setting |
|---|---|---|---|---|
| 1 | #841 | a tick's recorded span, per-service live time and quiet sightings; the sweep's recorded time and its bound on waiting; this spec | `watcher_runs.recorded_from`, `recorded_to` and an index; `watcher_live_spans`; `watcher_quiet_sightings` | none |
| 2 | #838 | `_prior_rate`, the verdict evidence, fixture rewrites | none | none |
| 3 | #835 | the case's line today in the sweep, the move and the dedupe; a samples read | none | none |
| 4 | #833 | the pod rule; similar lines in the sweep | `log_signatures.outline` and its index | none |
| 5 | #832 | `signature_parts`, decisions through every normalizer call, shadow logging | `signature_parts` | `learned_ids`, `learned_ids_min_values`, `learned_ids_min_ticks` |

Migration numbers are taken at merge time, the next free one on `main`. Nothing here runs in a sandbox image, so no image rebuild.

### Tests, by pull request

1. **#841.**
   - The plan on recorded time, clamped to the clock, and the bound on waiting at its edge.
   - The spans measured once however they overlap, and only inside the bounds.
   - What a tick records: a window, none for a quiet tick, clustering off or a failed write, and from the oldest line Loki returned at the line cap, noise included.
   - What an empty window claims, through real ticks against a Loki that holds lines: each service's newest run of buckets; nothing for a dead pipeline, a line in the margin, the watcher's own lines, clustering off or no selector; one line vouching for a bucket at most, however often the window is read again.
   - Whose silence it is: a case's live time from its own services only, every one of them (a sibling's logging, a second service dead, services unknown).
   - A quiet window's sightings, through real ticks: a line after the fix in quiet windows only (the third review's q1a), a fault the fix did not change firing every eight hours (q1c), another fault's line holding nothing back, the case's line before and after the deploy in one window (q2); matched by id, earlier id and template. Live time and sightings unwritten without losing the row; kept for `KEPT_FOR`.
   - Lines a tick could not keep, through real ticks: a NUL byte in a quiet window (e1) and in a full one (e3), sightings the database refuses (e2), a window the memory could not write, a quiet window that could not be clustered.
   - #841's reproduction end to end (too early, then `not_healed`), and a stopped watcher (`inconclusive` at eight days).
   - The property over generated cases.
2. **#838.**
   - The monotonicity property over generated histories.
   - Every row of section 2's table, through the sweep against Postgres, including histories recorded through real watcher ticks.
   - The straddling burst.
   - A moved case whose earlier per-request ids were seen in one tick.
   - A deploy at the last sighting.
   - The longest silence: the reviews' bursty lines (R1 to R3); an earlier id's silence beside a live one's, and two ids each written once; a silence across time no tick read (the watcher down, through real ticks; a window Loki cut, the morning of a stack busy by day), against the same time quiet ticks read; ageing out after one to two periods without forgetting a daily silence, the period and the slack pinned; the runs' read time (holes, quiet windows, errors, lost lines, the margin, another stack); a row older than the columns reporting no silence; a rare case with no recorded time decided on the clock.
   - An earlier fix that held: the re-fixes of O1's held-fix row and of a regression two days old, judged like `main`, and on a busy stack; an ineffective Friday fix of a weekday line (with a weekend in its history, and with the first week only, #870's false healed) leaving the line its weekend; a verdict recorded after the line came back, in the store and between a moved case's ids; several fixes; no deploy, no window, a fix deployed before the stack recorded time; a real tick ending a silence at a held fix's deploy; a moved case whose line came back inside the earlier fix's second window; the first sighting of a window, not its last, against when a fix counts as held.
   - The guard, played in time order: the watcher's ticks hourly, the sweep every half hour, fixes deployed on a schedule, each linked to the one before. A business-hours line's same-day false healed and its next evening's fix (the old test (a)); a daily chain of six useless fixes (two read healed, as round 3); a weekly line's same-day fix and the next week's; the line moved to a new id overnight; a verdict judged before this change; the case's own deploy (the old test (b)), first seen that day and the day before. The fifth review's class (i): a line of Mondays and Tuesdays fixed each Tuesday evening and the next morning, a Monday-to-Wednesday line, a month-end close, a weekly hour fixed the next night, and the Monday-and-Tuesday line moved over its first weekend, none of whose re-fixes reads healed; its class (ii), each re-fix read healed as What remains names. In the store and the sweep: a line seen for less than a day, for less than the fix then had to hold, and for exactly the bounds; a sighting in no read span; a hole before the line's first sighting with the fix held before it and inside it; a hole before the deploy; a quiet sighting inside the second window, after it, before the deploy, in a window begun before the fix held whose last line is after, through the watcher's own quiet sightings, of another line, on another stack, under a moved fix's old id, and under the line's id today for a fix linked by its template; a fix deployed at and just before the kept time; the closed case linked by its template unless its own samples give that template; what the watcher and the sweep ask for.
3. **#835.**
   - #835's reproduction with the mask removed (`inconclusive`), renamed (`not_healed` while the line fires; the case moves), and narrowed.
   - A case with no signature row.
   - Samples that disagree (the case does not move; both lines read).
   - The dedupe of a line the case could not move to.
   - The property over generated rule changes.
   - A query-count test for the samples read.
4. **#833.**
   - Generated Deployment, StatefulSet, OpenShift and CronJob pod names (masked or kept as designed).
   - Names that must stay (`proxy-https`, `db-pgsql`, the twin pairs).
   - #833's reproduction (`not_healed`), and the same with a DaemonSet name (`inconclusive`).
   - The outline computed by the database against hand-written cases, including cut templates at the 160-character floor.
   - The CPU-cost test for the rule.
5. **#832.**
   - Frame invariance between a raw line and its templates.
   - Decisions at K−1 and K, and a name after the tick threshold.
   - Monotone decisions.
   - A weekly warning that becomes one signature at its K-th id and keeps one case.
   - Twins that split: the case never `healed` while a twin `main` would have filed with it fires; twins `main` keeps apart judged apart.
   - A frame with a name place and an id place: the case never `healed` while its error goes on, however many of `main`'s templates its rows hold or a window shows, in whatever order, and whichever two its samples name.
   - A late line of the case's error, read again with its window after a tick that did not move it: kept, never `healed` while it goes on; nothing counted twice.
   - A case past the bound: `healed` only when nothing of its frames was logged since the deploy; every similar-line test, asked both ways.
   - The bound's purpose: past it, a case's templates are not probed one by one (read from the read's own plan, as no verdict can show it).
   - Two writes of one stack at once, naming the same rows in opposite orders: neither deadlocks (rows written by id, the side rows by row and key).
   - A fleet that folds at K.
   - `shadow` changing no template.
   - Attribution with decisions.
   - The CPU-cost test and query counts.
