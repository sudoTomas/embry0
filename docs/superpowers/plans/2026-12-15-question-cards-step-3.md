# Question cards step 3: plan

Spec: [`2026-12-10-question-cards-design.md`](../specs/2026-12-10-question-cards-design.md), sections 7.4, 8, 9, 13.1, 15 and 18 item 3.

Step 3 is: card actions and the shared service functions (D6), identity mapping, editing in place, the sweep, and installing the app for a person. That is more than one review's worth, so it is split into three pull requests, each shippable with every tier off: 3a, then 3b, then 3c.

## Decisions

1. **The split:** three pull requests, 3a → 3b → 3c, as below. 3a is the least coupled.
2. **Who may answer:** one person-based rule for every caller, the dashboard included (spec 15, D6).
   - Inputs and pauses: the job's starter, an owner of its repository, or an admin.
   - Merges: the named approvers when there are any, else an owner or an admin.
   - Asks and digest rows: `_may_decide`, unchanged.
   - Operators who are none of these lose the dashboard answers they have today. 3b says so in `CHANGELOG.md`, with an upgrade note, and its pull request says plainly who loses what.
3. **Pause choices on a card:** Continue or Abandon only. "Take the work as it is" stays on the dashboard, and the card links there.
4. **The merge card's Hold:** kept, meaning *acknowledged*. Pressing it records that the person saw the merge and skips its next reminder. The merge service gains a small acknowledged state, which its reminder loop reads, audited. The spec is updated to match in 3b.
5. **The identity link's audit name:** the existing `person.identity.added`, with `via="teams-install"` in its details and the actor `system`. No new action.
6. **No UPN column.** An install goes by the person's `teams` identity's object id when known, else by their email. Graph takes either.
7. **Change signals:** one in-process card follower, called at each place a subject changes, with a guard test pinning every such place, as one does for `_announce_finished`. No event bus.

## 3a. Identity and installs

- **Identity mapping** (`embry0/interactive/identity.py`). An install event is checked before anything it says is kept, as section 9 says, since a captured token lets anyone send one (section 15):
  - The Connector's member lookup reads the platform's record of the sender in the event's conversation; it fails unless the sender is a member of it. The record must have the object id the event names and the configured tenant. An install that fails is linked to no one and keeps nothing of its account.
  - A personal chat is one by its id: only `a:…` or `19:<object id>_<app id>@unq.gbl.spaces` pass; a thread id is never stored as a personal chat, and any other install maps to no one and is listed for an admin to see.
  - Taking an identity from a person is kept as a decision: no email path links that account to them again.
  - A checked account maps to the enabled person holding its object id. One no one holds is linked by its email (ASCII only) only when the account is a member of the directory, not a guest, exactly one enabled person has that email, and that person has no `teams` identity yet (decision 5).
  - Otherwise it is linked to no one. Its conversation keeps the email, name and role, and it is listed in `GET /people/suggestions` (`teams.unlinked`) and on the People page. Giving a person its `teams` identity, or its email when they have none and the account is a member's, links it at once, audited as that admin's, unless it is another person's identity or they already have an active personal conversation. Taking the identity from them unlinks it again.
- **The install event fills in the person's `installing` row** (`record_event` with the mapper, `record_personal(person_id=…)`). A person has one personal conversation:
  - the waiting row an install left is filled in, never a second row beside it;
  - when the conversation already has a row of its own, that row is kept and the waiting one dropped;
  - a conversation already linked to a person keeps them;
  - a newer conversation of the same account replaces a person's older one, which keeps its row for the cards sent to it, linked to no one and `removed`; another account's does not;
  - every link, unlinking and dropped row is audited, and two events for one install may arrive at once.
- **`PersonInstaller` returns** (`embry0/interactive/teams/installer.py`). Asked by the sender for a card's person who is not reachable yet:
  - it links an unlinked account already installed for them (their `teams` identity, else their email);
  - otherwise it asks Graph, by object id else email (decision 6), at most once a day, again after 15 minutes when Graph could not be reached, and never for a person whose conversation is `removed` or `uninstalled_by_user`;
  - why an install has not arrived is kept on the waiting row (`install_problem`), so the People page lists a refused install at once, and one with no event after an hour, with the app's install link;
  - its tests go through `record_event` on a real database, never around it.
- **Wiring.** The Teams runtime is built before the card sender, which is given the runtime's installer. The sender asks it only for a card it could then send (its channel set up here) and never in a dry run. The sender has no Teams channel until 3c, so in 3a nothing is sent or installed in production.
- **Migration:** `chat_conversations.account_email`, `account_name`, `account_role` and `install_problem`, in the next free number at merge time.

## 3b. One answer path (D6)

- Each subject's answer logic moves out of its route into a service function, which the route and `CardActions` both call. A test pins that both call the same function.
  - **Inputs:** `record_answer` plus resume, and a skip service with an already-answered guard. Today skip exists only for GitHub comments, with no guard.
  - **Pauses:** a resume service built from `resume_job_as`, with the "was this choice offered" check. A card offers Continue and Abandon (decision 3).
  - **Merges:** `decide`. It is split so a card can record the decision and answer `working` while the merge runs. It takes `via="teams"`. Hold records an acknowledgement (decision 4): a new state in the merge service, read by its reminder loop to skip the next reminder, audited, and modelled and tested on its own.
  - **Asks and digest rows:** an asks answer service built from `answer_ask`, `_do` and `_may_decide`. Today these call route functions that need a `Request`.
- Each writes an audit row with `via` and the card id where there is one. Today inputs and pauses write none.
- **One rule per subject** (decision 2), for the dashboard and cards alike, with the `CHANGELOG.md` entry and upgrade note.
- **Lock note from 3a.** Every write to a person or to their personal conversation locks the person's row `FOR UPDATE` first. A card queued on a caller's transaction (`queue(conn=...)`) holds a foreign-key share on its person until that transaction commits, so that person's installs, links and edits wait for it meanwhile. A review saw them wait and finish, with no deadlock. Keep such transactions short: queue the card last, or after the answer's own write commits.

## 3c. Card actions, editing in place, the sweep

- **A send-time check of the recipient's chat (from 3a's review).** When the sender gets its Teams channel, its read of a person's chat returns only a chat whose account they still hold, or it runs `release_unheld` before it sends. 3a's installer repairs such a chat only when it is asked for that person, which the sender does only for someone with no chat or a waiting one. No write leaves such a chat linked today: taking the identity unlinks it in the same transaction.

- **`CardActions.handle` and `view_for`,** per section 8:
  - find the card under a row lock;
  - make the press idempotent;
  - map the presser (3a) and authorize them (3b);
  - apply the answer, then respond with the view.

  The route calls it in place of today's "not yet" answer.
- **The card sender is given the `teams` channel.**
- **Views name who answered and what they chose.** `ViewReply` and the renderer gain that text: "Answered by <name>: <choice>", "Already answered by …", "Reminded below".
- **Editing in place** (13.1), through the one card follower (decision 7), called where each subject changes:
  - `record_answer`;
  - the resume service;
  - `MergeApprovalService._emit`, plus the merge retirements that emit nothing today;
  - the asks service and the ask loop's `close`;
  - `_announce_finished`;
  - the boot paths that bypass it.

  Each ended card records that it was edited (a column), so the sweep finds edits that failed.
- **The sweep,** every five minutes: expired cards get their expired view, and missed edits are retried.
- **Upgrading a person's installation** on their next card when a release raises the package's version (7.4).
