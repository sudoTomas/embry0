# Question cards: embry0 asks people through interactive chat cards

Status: decided (2026-12-10). Step 1 of section 18 (the core) is built; nothing sends yet.
- Section 3 holds the decisions.
- Section 20 says what is left open.
- Microsoft platform facts were checked against Microsoft Learn on 2026-12-10, and package facts against PyPI the
  same day.

Refs: decisions spec (2026-10-27), people and agent questions (2026-11-23), #295 (asks expiry), #369 (an optional
collaborator nobody passes), #410 (accepted-case dead-man), #541 (presigned URLs name an internal host). Line
numbers are at `1aa2a4be2`.

## 1. Why

embry0 asks people things in four places. Each loop has its own transport, its own idea of who answered and its own
expiry, and none of them offers a button.

| Loop | How the question leaves | How the answer comes back |
|---|---|---|
| Agent questions and pauses (`awaiting_input`, `paused`) | The `agent.question` and `job.paused` webhooks to one URL, plus per-issue channels (Telegram text, Slack, a GitHub comment, a Linear or GitLab comment) | Dashboard, REST, MCP, a Telegram reply, a GitHub `/answer` comment |
| Decisions and asks (offered and finished work) | Nothing: an outside chat assistant polls `GET /asks/due` and sends what it leases | `POST /asks/answer`, posted back by that assistant |
| Merge approvals | The `merge.approval_requested` webhook to a relay that posts into one chat | `POST /merge-approvals/{id}/decide`, with a `decided_by` the relay asserts |
| Watcher drafts (healing cases) | A Telegram message and the `watcher.proposed` webhook | A label on the tracker ticket, or `POST /cases/{id}/accept` |

What that costs:

- **A silent relay stops everything, silently.** Asks are pull-only. When a deployment's chat assistant stopped
  polling, every ask stayed `queued` for weeks and the queue grew into the thousands. Nothing alerted: the ask loop
  kept planning and nobody received anything.
- **Questions lose their options.** `ask_user` takes `options` and a `suggested_answer`, but `_format_question_text`
  (`embry0/workflows/issue_to_pr/nodes/_common.py:124`) folds them into text, and `issue_inputs` has no column for
  them. Every answer is free text.
- **Pauses and merges carry choices that are buttons in all but name.** A pause offers a subset of
  `continue_retrying`, `merge_as_is` and `abandon`. A merge ask carries a recommendation (`merge`, `review_first`,
  `dont_merge`). Both reach people as prose.
- **Answers are attributed three ways.**
  - An asks answer names a person the outside assistant verified.
  - A merge decision names whoever the relay says.
  - A job answer is recorded as the API key's name.
  - Telegram and GitHub answerers are never matched to a person.
- **No question carries a picture.** The QA screenshots exist, but nothing ties one to the question, and the
  presigned URLs name a host browsers cannot reach (#541).
- **Expiry is uneven.**
  - `awaiting_input` never expires and never reminds, so a job waiting on an unanswered question holds its sandbox
    for good.
  - A pause expires after 48 hours.
  - An ask reminds once and expires after `expire_days`.
  - A merge ask expires after 7 days.
  - A watcher draft never expires.

Chat platforms render **interactive cards**: facts, buttons (one marked recommended, some destructive), a text box,
images. The platform calls the bot synchronously when someone presses a button, and the bot can edit its own message
afterwards. embry0 becomes that bot itself, rather than depend on an external assistant to relay its questions.

## 2. Goals and non-goals

Goals:

1. Every question that blocks a job reaches a named person, or the configured group, as a card within seconds.
   - The choices are buttons and the text box is the answer or guidance.
   - The job moves the moment they press.
2. Offered and finished work reaches its owners through the same cards, paced by the ask loop that already decides
   who and when.
3. One answer path. A card's answer runs the same service function, under the same authorization, as the dashboard
   button it stands for, and is recorded as the person who pressed.
4. A card always shows the truth. When its subject is answered elsewhere, times out, expires or is withdrawn, embry0
   edits the card in place.
5. No job holds a sandbox forever waiting on a person: an unanswered blocking question becomes a pause, which expires.
6. Images where they help a decision (QA screenshots on merge and finished-work cards), only for repositories that
   opt in.
7. A chat-agnostic core. One interface for interactive channels, with Microsoft Teams as the first implementation;
   Telegram, Slack and others can follow.
8. Self-hostable. Everything one operator needs is configuration in the database, plus a bot registration in their
   own tenant. No service outside embry0 sits in the path.

Non-goals:

- No new decision kinds. Cards carry the questions embry0 already asks.
- No conversational assistant. The bot answers presses and a few commands (`help`, `my questions`). It does not chat.
- Held leads (low-severity cracks, weeds, tickets below `ask_min`) stay on the dashboard. Cheap delivery is a reason
  to send less, not more.
- Multi-tenant bots. One embry0 deployment serves one Microsoft tenant (D5).
- **Telegram buttons.** The existing Telegram channel keeps its text messages in this build. Moving it onto this
  interface (inline keyboards, `editMessageText`, callback queries) gets a spec of its own.

## 3. Decisions

1. **D1. embry0 is the bot.** embry0 ships a first-party Teams adapter and talks to the Bot Connector service
   directly. There is no relay protocol and no third-party card API.
2. **D2. Asks are push-only.**
   - `GET /asks/due`, its lease (`lease_minutes`, `asks.lease_until`, the hand-out stamp of #295) and
     `POST /asks/{id}/sent` are retired.
   - The ask loop plans; the card sender sends.
   - With no interactive channel configured, asks stay on the dashboard.
3. **D3. Merge approvals** go to the configured approval group, with the repository's named approvers, when a group
   is configured. Otherwise they go as a direct card to the PR's owner: the job's starter when embry0 knows them as a
   person, else the repository's owners.
4. **D4. A blocking card for a job without a known starter** (the watcher, the scout, a webhook) goes to the
   configured group only: `question_cards.group`, for the deployment or the job's organization. A starter is
   unknown when embry0 cannot name them, an unknown forge login and an unknown address alike, and such a job is
   then any person's of the job's organization to answer or stop (one who owns a repository of it, by its `owners`
   preference or an area's owners), besides its owners and an admin (section 15).
5. **D5. One tenant, one app registration.** The operator registers a single-tenant Microsoft Entra app and an Azure
   Bot resource in their own tenant.
   - The app id, tenant id and app catalog id are integration configuration.
   - The client secret or certificate is a credential in the registry. A certificate is the documented preference.
   - Activities from any other tenant are refused.
6. **D6. One answer path.**
   - Where a dashboard route still holds the logic, that logic moves into a service function the route and the card
     handler both call. This covers the asks answer mapping and `_may_decide` (`embry0/api/v1/asks.py:357`), the
     resume choices (`embry0/api/v1/jobs.py`) and merge decide.
   - A test pins that both call the same function.
   - Step 3b built it: each subject's answer is one function the dashboard's route, a key, the chat relay and (from
     3c) the card handler share (`answer_job_input_as`, `answer_issue_input_as`, `skip_job_input_as`,
     `resume_job_as`, merge `record_decision`/`carry_out`, `acknowledge_merge_as`), each judged by one person rule
     (`embry0/services/answer_rule.py`, section 15) and audited with `via` and the card id.
7. **D7. The presser is the actor.** The platform says who pressed (for Teams, the Entra object id). embry0 maps that
   to a person and applies its own authorization. An answer from someone it cannot map, or who may not decide, is
   refused in the card, with the reason.
8. **D8. A thin Connector client, not an SDK** (section 7.6).
   - It speaks the documented Bot Connector REST protocol with `httpx`, and verifies inbound tokens with `joserfc`
     and `cryptography`, all three already dependencies.
   - No Teams SDK, no Agents SDK, no Bot Framework SDK.
   - The JWT verification ships with contract tests, each shown to fail on a bad token (section 17).
9. **D9. embry0 installs its app for each person it needs to reach,** through Microsoft Graph, with one
   admin-consented application permission: `TeamsAppInstallation.ReadWriteSelfForUser.All` (section 7.4). A
   personal install link on the dashboard is the fallback.
10. **D10. A dedicated bot hostname.** The messaging endpoint and card images are published on a hostname of their
    own, on the deployment's webhooks ingress, apart from the forge-webhook host.
11. **D11. embry0 hosts card images itself,** at signed, expiring, revocable URLs on that hostname, for repositories
    that opt in.
    - QA screenshots are captured within 1024×1024 at the source.
    - No image library is added (section 11).
12. **D12. An unanswered blocking question becomes a pause after `agent_questions.unanswered_pause_days`** (default
    7, with organization and repository layers). The pause then expires under the existing paused TTL, which frees the
    sandbox (section 13.2).
13. **D13. Defaults.**
    - The bot is named "embry0" and carries the project's mark. An operator can override both.
    - Telegram buttons are out of this build (section 2).

## 4. Architecture

```
            ┌──────────── embry0 core (chat-agnostic) ───────────────┐
 subjects → │ CardBuilder → Card ─→ CardSender ─→ InteractiveChannel │ ─→ Teams (Bot Connector REST)
 (inputs,   │                         ↑  question_cards (outbox)     │      Telegram, Slack (later specs)
  pauses,   │ CardActions ←── Action ─┘  chat_conversations          │ ←─ POST /api/v1/teams/messages
  merges,   │   ↓ shared service functions (D6), authorization (D7)  │     (JWT-verified, bot hostname)
  asks)     └────────────────────────────────────────────────────────┘
```

- **Core** (`embry0/interactive/`):
  - `Card` is a platform-neutral model. It has a title, body and facts; options (`id`, `label`, `style`,
    `recommended`, `note`); an optional note (`label`, `placeholder`); images and links; and optional `items`, rows
    that each carry their own subject and up to two actions, used by digest cards (section 19). Its views are
    `open`, `answered`, `timed_out`, `expired`, `superseded`, `withdrawn`, `refused` and `working`.
  - An option's `note` says whether it takes the note (`none`, `optional` or `required`): "Skip" takes none, "Send my
    answer" and "Send to someone" need it. The note is required on a card when every option that takes it needs it;
    otherwise the press is checked.
  - A card has at most five options, so a sixth action is left for its link (section 17).
  - What each option does to its subject (the service's verb and value) is not part of the `Card`: the builder
    returns it beside the card, and the card's row keeps it (`options`, section 10).
  - `CardBuilder`, one per subject kind, turns a subject into a `Card`.
  - `CardSender` holds the outbox, retries, pacing and recipient resolution.
  - `CardActions` turns a channel's `Action` into the right service call and returns the view to show.
  - The core never imports a platform module.
- **The interface** (`embry0/interactive/channel.py`):

  ```python
  class InteractiveChannel(Protocol):
      name: str                                   # "teams"
      capabilities: Capabilities                  # max_options, note, images, group_views, edit, max_view_users
      async def send(self, card: Card, to: Address, *, card_id: str, attempt_id: str) -> Delivery
      async def update(self, delivery: Delivery, card: Card, view: str) -> None   # edit in place
      def parse_action(self, request: VerifiedRequest) -> Action | ViewRequest | ChannelEvent | Ignored
  ```

  - **Ids.** `send` is told the card's id, which each button's data carries back (7.5) and which the card's image
    tokens are minted for (section 11), and the attempt's id. Each attempt has an id of its own, and a retry is a new
    attempt: a platform that takes a client key for a message can be given it, so a request the adapter repeats
    within one attempt is one message. A `Delivery` is the card's id, its `Address` and the platform's message id,
    so `update` knows the card too.
  - An `Action` is a card id, an optional item id, a choice id, a note, the actor's platform identity, the delivery
    it came from, and whether the platform waits for the answer (`synchronous`): Teams' `adaptiveCard/action`
    invoke does, the `Action.Submit` fallback, a plain message, does not (7.5).
  - A `PlatformIdentity` carries both of the platform's names for a person: the identity a person holds (`kind`,
    `value`: `teams` and `from.aadObjectId`, section 9) and the platform's own user id in the conversation
    (`user_id`: Teams' `29:` id, `from.id`), which group views name and `chat_conversations.platform_user_id`
    keeps.
  - A `ViewRequest` is a group chat asking for one person's own view of a card (the `embry0.view` refresh, 7.5): the
    card id, the person's platform identity and the delivery. It is answered with that person's view; nothing is
    applied.
  - A `ChannelEvent` covers installs, removals, and the bot being added to or removed from a chat.
  - Anything else (a typed message, another member joining, an invoke of another name) is `Ignored`, with why.
  - `CardActions` answers a press with a `PressReply`: the card as the presser now sees it (`ViewReply`) or a
    `Refusal` in words, and a `ViewRequest` with a `ViewReply` (`embry0/interactive/actions.py`).
  - An `Address` whose `view_users` is empty names no approvers, so everyone in a group sees the buttons. A card
    that names approvers none of whom can be reached is never sent: it waits (section 12).
- **Teams** (`embry0/interactive/teams/`) consists of five parts:
  - a renderer, from `Card` to an Adaptive Card;
  - a Connector client;
  - an inbound verifier;
  - a Graph installer;
  - a manifest generator.

  Teams is a platform, like the Telegram channel already in the tree (`embry0/notifications/telegram.py`), so it is
  named for itself.

## 5. What gets a card

### 5.1 Agent questions (blocking)

- **Where:** after `_handle_needs_info` (`embry0/services/_executor_outcomes.py:1426`) commits the input rows and the
  `awaiting_input` transition. One card per blocking question.
- **To:** the job's starter, when embry0 knows them as a person; otherwise the configured group (D4).
- **Buttons**, at most five (section 4):
  - The question's `options`, as many as fit beside the buttons below: three, or two when the suggestion needs a
    button of its own. Any extra options are folded into the body with "or type it below".
  - The suggestion, marked recommended, when there is a `suggested_answer`: the option it names, or "Use the
    suggestion" when it names none of those shown.
  - "Send my answer", which needs the note, so a person can always answer in their own words.
  - "Skip", which takes no note.
  - With no options, the buttons are "Send my answer" (the note is then required) and "Skip", and "Use the
    suggestion" when there is one.
- **The note** is the answer for "Send my answer". With an option, it is appended as context.
- **Facts:**
  - repository, issue or job, asking node;
  - round `n` of the cap;
  - the date the job will pause if nobody answers (D12).
- **Several questions** get one card each. The job resumes when the last blocking one is answered, as it does today.
- **Nobody answers:** section 13.2.

### 5.2 Pauses (blocking)

- **Where:** `_handle_interrupt` (`embry0/services/_executor_run.py:1461`), when it sets `paused`, beside the
  `job.paused` webhook.
- **To:** the starter, else the configured group.
- **Buttons:** the options the pause itself offers, in words.
  - For `max_retries` these are `continue_retrying`, `merge_as_is` and `abandon`, with one marked recommended:
    - `merge_as_is` when the latest review approved;
    - `abandon` when the budget's `continue_max` is reached;
    - otherwise `continue_retrying`.
  - The builder renders whatever options a pause offers, so a new pause reason (the unanswered-question pause of
    13.2, the exhausted verification of section 19) needs no card code.
- **The note** is the `guidance`.
- **Facts:** retries, budget spent against cap, what continuing adds, the latest review's verdict.
- **Expiry:** the card expires with the pause (`pause_expires_at`).
- **Account-wait pauses** get an information card, because there is nothing to decide.

### 5.3 Merge approvals (blocking)

- **Where:** the merge sweep's `_emit` (`embry0/services/merge_approvals.py:818`).
- **To:** as D3 says.
- **Buttons:** Merge (recommended when the recommendation is `merge`), Hold, Reject (destructive).
- **Hold means acknowledged** (plan decision 4): it records who saw the pending ask and when
  (`merge_approvals.acknowledged_by`, `acknowledged_at`), spares the next reminder of every live ask about the
  merge (each recipient's, not only the acknowledger's), and decides nothing. Its
  answer path is `POST /merge-approvals/{id}/acknowledge` (step 3b); the card's button is step 3c's.
- **Facts:** CI, review verdict, diffstat, denylisted paths, head sha.
- **Images:** the QA run's final screenshots, when the repository opts in.
- **In a group:** the base card shows the summary and "Waiting for an approver" to everyone. The approvers alone see
  the buttons (section 7.5).
- **Moved head:** a press on a card whose head sha has moved is refused by decide, as today. The sweep's fresh ask
  supersedes the old card, which is edited to say so.

### 5.4 Offers and finished work (paced)

The ask loop (`embry0/services/ask_loop.py:53`) keeps deciding who is asked about what and when: working hours, a
person's own hours, `max_open_per_person`, reminders, expiry and hand-offs. Each due ask is handed to the card sender
instead of waiting in a feed (D2).

- **Offered work:** Start (recommended when `yes_starts`), Not this, Later (7 days), Send to someone. For "Send to
  someone" the note names the person by email or login.
- **Finished work:** Merge (only while a merge approval is pending) and Send to someone, with the PR and job linked.
- **Held decisions are never carded.** `include_held` is retired together with the feed it governed.

### 5.5 Information cards

These have no buttons and use the `info`, `success`, `warning` or `attention` level:
- an account-wait pause;
- "your answer could not be applied", when it cannot be shown in the card itself.

A notice's subject names what it is about, so each recipient gets one card for it:
- **An account wait: one notice per wait run.** A run lasts from the job's first park until it leaves the wait (it
  resumes or ends), however often it is parked again in between. A job waiting on a busy local model re-parks about
  every 20 minutes, which would otherwise be about three cards an hour per job, eating the per-person ceiling.
  - The notice's card stays live for the whole run, so a re-park within it queues nothing new.
  - It is superseded when the job leaves the wait (`end_subject`), so the job's next run gets one card more. Step 4
    wires that supersession to the resume and to the job's end.
  - Its subject is `wait:<job>:<first parked>`, the job and the run's first park, which no re-park changes.
    `account_wait` holds no such time today: each park writes its own `since`. Step 4 adds it, carried across
    re-parks. Until then the subject is `wait:<job>`, which no re-park changes either.
  - A park with no `since` (a re-park for the proxies, `REENROLL_RETRY`) is no account wait and gets no notice.
  - `since`, and the first-park time step 4 adds, are written by the database (`NOW()` in `JobsRepository.update`),
    and the write returns neither. Whatever queues the notice re-reads the job after the park commits.
- An answer not applied is about the card whose answer it was (`not-applied:<card>`).

### 5.6 Not carded

- **Watcher drafts** reach people as offers, because a case is an offered decision.
- **Dashboard only for now:** repository-setup and area-map proposals, organization needs and job reviews.

## 6. Configuration

Following the settings-in-DB rule, this build adds:

**Integration configuration** (`integration_config`, beside `webhook_notify_url`, audited the same way in
`embry0/api/v1/audit.py`):

| Key | Meaning |
|---|---|
| `teams_app_id` | The Entra application (client) id, which is also the bot id. |
| `teams_tenant_id` | The single tenant this deployment serves (D5). |
| `teams_catalog_app_id` | The id the organization's app catalog gave the uploaded app (section 7.4). |
| `bot_public_base_url` | The dedicated bot hostname's HTTPS origin (D10), used for the messaging endpoint, image URLs and the manifest's `validDomains`. |
| `teams_bot_name`, `teams_bot_short_description` | Default "embry0" and the project's tagline; an operator may override them. |

**Credentials** (the registry, `docs/credentials.md`):
- A new kind, `bot_app`, with provider `teams`, added to `KINDS` and `NOT_LLM_PROVIDERS`
  (`embry0/storage/repositories/credentials.py:27`).
- Its secret is either a client secret or a certificate. The certificate is preferred and documented as such: the
  client signs a JWT assertion with `joserfc`.
- Rotation needs no restart, because the client resolves the credential when it renews its token.
- A second new kind, `signing_key`, with provider `card_images`, signs image URLs (section 11). It is generated at
  first use when absent.

**Icons:** embry0's color (192×192) and outline (32×32, white on transparent) icons ship in the tree. An operator may
replace them by uploading theirs to the dashboard's Teams panel, which stores them as integration configuration.

**Settings section `question_cards`** (`embry0/settings/sections/question_cards.py`, modelled on `asks.py`):

| Key | Default | Layers | Meaning |
|---|---|---|---|
| `enabled` | false | deployment | Master switch. While false nothing is sent; live cards are still kept true (edited on expiry or supersession). |
| `dry_run` | false | deployment | Build, render and store each card, and log its id, kind, subject and counts (never its text or its recipient). Send nothing. A card stored so is live as a sent one is, so a dry run counts what a live run would send, and it ends with its subject as a sent one does (13.1), so the subject's next occurrence is carded. |
| `channels` | `[teams]` | deployment | The interactive channels to use, in order of preference per person. |
| `agent_questions` | false | all | Card each blocking `ask_user` question. |
| `pauses` | false | all | Card each pause. |
| `merge_approvals` | false | all | Card each merge ask. |
| `offers` | false | deployment, organization | Card due asks. |
| `group` | empty | deployment, organization | The chat that takes blocking cards for jobs with no known starter (D4). |
| `approval_group` | empty | deployment, organization | The chat for merge approvals (D3). When empty, merge approvals go as direct cards. |
| `merge_approvers` | empty | deployment, repository | The repository's named approvers (D3), by person id or email: who decides its merges (section 15). When empty, an owner of the repository does. |
| `send_blocking_outside_hours` | true | all | When false, blocking cards wait for the recipient's working hours. |
| `remind_hours` | 24 | all | One reminder after this many pending hours, sent in working hours. |
| `images` | false | repository | Attach QA screenshots for this repository. |
| `image_ttl_hours` | 48 | deployment | The lifetime of an image URL. It is never longer than its card's. |
| `max_cards_per_person_per_hour` | 10 | deployment | A ceiling across tiers. Offers wait before blocking cards do. |

- **Tiers:** each tier is its own top-level key, as the `background` section's switches are: a layer replaces a key
  whole, so a layer that turns one tier on must not restate the others (settings layers spec, L2).
- **Layering:** the deployment's `enabled` is required for any tier. While it is off, no tier is on anywhere,
  whatever a layer sets. With it on, the deployment's document, an organization's layer or a repository's layer turns
  a tier on or off for its own scope, the repository's winning for it: that is how step 4 turns a tier on for one
  repository first. A tier is read only through `tier_on(tier)` on the section's values (as one repository reads
  them, or the deployment), which applies the master switch; reading a tier's field is refused, so no reader can skip
  the switch. Nothing refuses a layer's write, which is kept as written.
- **Group names:** `group` and `approval_group` name a row of `chat_conversations` (section 7.4), not a raw
  platform id.

**The `agent_questions` section** (`embry0/settings/sections/agent_questions.py`) gains
`unanswered_pause_days`:
- default 7;
- every layer may set it;
- `null` keeps today's behaviour, where the job waits indefinitely.

A job reads the section once, when it starts, as it does for the caps.

**Retired from `asks`:** `lease_minutes` and `include_held`. They go through the settings framework's path for
retired keys.

## 7. The Teams adapter

### 7.1 Registration and the app package

**The operator registers** (documented in `docs/teams.md`, new):
1. A single-tenant Entra app, with a certificate (preferred) or a client secret.
2. An Azure Bot resource of type single-tenant, with the Teams channel enabled and the messaging endpoint set to
   `{bot_public_base_url}/api/v1/teams/messages`.
3. Admin consent to one application permission, `TeamsAppInstallation.ReadWriteSelfForUser.All` (D9). No other Graph
   permission is needed.

**`embry0 teams manifest --out embry0-teams.zip`** (CLI) generates the app package from the configuration:
- `manifest.json` at the schema version the generator was checked against (1.30, pinned in code), with the app id as
  its `id`;
- `bots[0].botId` = the app id, with scopes `personal` and `groupChat`, `supportsFiles: false`;
- `validDomains` = the bot hostname;
- `webApplicationInfo` = `{id: app id, resource: api://<bot hostname>/<app id>}`, which the self-installation
  permission requires;
- the name and descriptions from configuration;
- the two icons, drawn by the generator with no image library.

The operator uploads the package to the organization's app catalog, then records the catalog id embry0 needs for
installs (section 7.4).

### 7.2 The inbound endpoint and its authentication

**`POST /api/v1/teams/messages`** (`embry0/api/v1/teams.py`). The Bot Connector service posts every activity here:
messages, `invoke` (`adaptiveCard/action`), `conversationUpdate` and `installationUpdate`. Every request is verified
as Microsoft's "Authenticate requests from the Bot Connector service" requires. Each rule has a contract test that
shows it refusing (section 17):

1. `Authorization: Bearer <JWT>` is present. Otherwise 401.
2. The signing keys come from `jwks_uri` in the OpenID metadata at
   `https://login.botframework.com/v1/.well-known/openidconfiguration`.
   - Both are cached. The keys are refreshed on an unknown `kid`, at most once a minute, and every 24 hours.
   - One read runs at a time. Concurrent requests use the keys held while it runs, or wait for it when none are
     held. A failed read keeps the held keys and is retried after a minute, doubling with each failure in a row up
     to 15 minutes. Held keys serve until they are 48 hours old. However many requests arrive, the keys are read at
     most once per window.
   - The metadata and the keys are fetched without following a redirect.
   - The algorithm must be an RSA signature (`RS256`, `RS384`, `RS512`) that the metadata lists.
3. `iss` = `https://api.botframework.com`.
4. `aud` = the configured app id (or a list that holds it).
5. `exp` holds, and `nbf` when present; both must be JSON numbers. Five minutes of clock skew.
6. The `serviceUrl` claim equals the activity's `serviceUrl`.
7. The signing key's `endorsements` include the activity's `channelId` (`msteams`). Otherwise 403.
8. The activity's tenant (`channelData.tenant.id`) is the configured tenant. Otherwise 403 (D5).
9. The activity's `serviceUrl` is a Bot Framework service URL. The bot sends its token to that URL, so a forged one
   would leak it.
   - It must be printable ASCII with no blank, `https`, with a host on the allowlist matched exactly
     (`smba.trafficmanager.net` and the documented government clouds), never by suffix.
   - It may carry no user, port, query or fragment, and its path only plain segments: none `.`, `..` or
     percent-encoded.
   - Every request is built from the parsed parts (`https://<host><path>/`), never from the string received.
10. The `conversation.id` matches a conservative character set, and is not made of dots alone, because it becomes
    part of a URL path. Message and user ids are held to the same rule before any request.

**There is no bypass.** Microsoft's guidance is that an implementer must not expose a way to disable this
validation, so `WEBHOOK_DEV_MODE` does not touch it. Tests inject a test key set; the running service cannot be
told to skip a check.

**Ingress:**
- The bot hostname (D10) publishes exactly two anchored paths, `/api/v1/teams/messages` and the card-image route
  (section 11), and nothing else.
- Both are added to "What each ingress reaches" in `docs/ops/deploy.md` and to the `cloudflare-tunnel` module. They
  are a separate hostname with its own path rules, behind an `expose_bot` variable. The module's anchoring rule
  extends to the image route's token pattern.
- The dashboard's public vhost refuses both, as it refuses the Telegram callback.
- `/api/v1/teams/` and `/api/v1/card-images/` join the CSRF exemptions (`embry0/api/middleware/csrf.py:14`). Their
  allowlist test rows record their authentication: the Bot Framework JWT, and a capability URL respectively.

### 7.3 The Connector client

**Outbound authentication:**
- The client-credentials grant against `https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token`, scope
  `https://api.botframework.com/.default`, with a certificate assertion or a secret.
  - A certificate assertion is signed PS256, with the certificate's SHA-256 thumbprint in `x5t#S256`, as
    Microsoft's
    [certificate credentials](https://learn.microsoft.com/en-us/entra/identity-platform/certificate-credentials)
    specify.
  - The secret is at most 16 KiB, checked before it is parsed. A certificate bundle may carry the chain; the
    certificate used is the one whose key it holds.
- Graph calls (7.4) use the same grant with scope `https://graph.microsoft.com/.default`.
- Tokens are cached per scope until five minutes before they expire (at most 24 hours). A token response that is
  not JSON, not an object, or lacks a token or a numeric lifetime is a failure, retried like any other.
- A failure is counted and alerted (section 16).

**Calls:**

| Operation | Request |
|---|---|
| Create a personal conversation | `POST {serviceUrl}/v3/conversations` with `{bot: {id: "28:<app id>"}, members: [{id: <Entra object id>}], tenantId, channelData: {tenant: {id}}, isGroup: false}`. Used only when an installed person's conversation id was lost. |
| Send | `POST {serviceUrl}/v3/conversations/{conversationId}/activities`, with an `application/vnd.microsoft.card.adaptive` attachment. The returned activity id is stored. |
| Update | `PUT {serviceUrl}/v3/conversations/{conversationId}/activities/{activityId}` |
| Member lookup | `GET {serviceUrl}/v3/conversations/{conversationId}/members/{userId}`. Its `TeamsChannelAccount` gives email and UPN (section 9). |

`serviceUrl` comes from the stored conversation reference; nothing hardcodes it.

**Errors:**
- **Retry with exponential backoff and jitter:** 429, 412, 502, 504 (all named by Microsoft's rate-limit guidance)
  and other 5xx. `Retry-After` is honoured when present, as ASCII seconds or an HTTP date, up to one hour; any other
  value leaves the default backoff. The attempt and the next try are recorded on the card row.
- **403 with `MessageWritesBlocked`:** the person blocked or uninstalled the app. Their conversation is marked
  `uninstalled_by_user` (a group's, `removed`) and the card is marked `undeliverable`. The installer (7.4) does not
  reinstall for someone who removed the app; the dashboard says so.
- **413 `MessageSizeTooBig`:** the card is re-rendered without images and with a shortened body, then retried once.
  The documented limit is about 100 KB of message (stay under 80 KB), so a card well inside it never meets this.

### 7.4 Conversations, installation and cold start

A bot can message a person only after its app is installed for them. It can post in a group chat only after it has
been added to that chat. embry0 keeps every conversation it may use:

**`chat_conversations`:**

| Column | Meaning |
|---|---|
| `id` | |
| `channel` | `teams` |
| `kind` | `personal` or `group` |
| `person_id` | For personal conversations. |
| `name` | For groups: the name settings use. Set by an admin. |
| `conversation_id` | |
| `service_url` | |
| `tenant_id` | |
| `platform_user_id` | The `29:` id Teams uses in `refresh.userIds`. |
| `entra_object_id` | |
| `state` | `installing`, `active`, `removed`, `uninstalled_by_user` or `pending_name` |
| `install_attempted_at`, `installed_at`, `removed_at`, `updated_at` | |
| `account_email`, `account_name`, `account_role` | The email (else sign-in name), display name and directory role (`user` or `guest`) the member lookup gave for a checked account (section 9), so an account linked to no person can be listed, and only a member's email links it by itself. |
| `install_problem` | Why the install last asked for has not arrived, when known: Graph's refusal (`user_not_found`, `forbidden`, `bad_request`, `not_configured`), `unavailable`, `no_address`, or `installed_without_event`. |

Uniqueness: `(channel, conversation_id)`, and `(channel, person_id)` for personal conversations.

**Installing for a person** (D9). When the sender has a card for a person with no active personal conversation:
0. **Link.** An account already installed and linked to no one, whose object id is the person's `teams` identity or,
   failing that, whose email is the person's (one account only), is linked to them, and the card goes out. Graph is
   not asked.
1. **Check.** `GET /users/{user}/teamwork/installedApps`. Under the self-only permission this lists only embry0's own
   installation, so no catalog lookup is needed to check.
2. **Install.** If it is absent, `POST /users/{user}/teamwork/installedApps` with
   `teamsApp@odata.bind = …/appCatalogs/teamsApps/{teams_catalog_app_id}`.
   - `{user}` is the person's `teams` identity's object id when they have one, else their email. Graph takes either;
     embry0 keeps no separate UPN.
   - The call is made once per person per day at most, again after 15 minutes when Graph could not be reached, and
     never for a person whose conversation is `removed` or `uninstalled_by_user`.
   - The row is `installing` until the install event arrives.
3. **Install event.** Teams sends `installationUpdate` (add) with the personal conversation.
   - embry0 checks the account and maps it to a person (section 9) and fills in that person's `installing` row with
     the conversation: a person has one personal conversation, never a second row beside the waiting one. When the
     conversation already has a row of its own, that row is kept and the waiting one dropped; a conversation already
     linked to a person keeps them. A newer conversation of the same account replaces a person's older one, which
     keeps its row for the cards sent to it, linked to no one and `removed`; another account's does not.
   - Teams sends two events for one install (`installationUpdate` and `conversationUpdate`); they may arrive at
     once, and the second records itself on the row the first wrote.
   - It skips the welcome message when `channelData.settings.backgroundInstall` is true, as Microsoft advises.
   - The waiting card goes out.
4. **Fallback.** If the install is refused (the user is not found, policy blocks custom apps for that user, the
   catalog id is not set, the person has neither an email nor a `teams` identity, or Graph says the app is installed
   though no install event came) or no event arrives within an hour:
   - the person is shown on the People page as "not reachable in Teams", with the reason when one is known and the
     app's deep link in the catalog (`https://teams.microsoft.com/l/app/{teams_catalog_app_id}`) to install it
     themselves;
   - a person an admin took an account from, with no `teams` identity, is never installed for by email (that email
     led to the wrong account), and is shown there too (`account_declined`), for an admin to give them their own
     `teams` identity;
   - their cards wait;
   - opening the link and adding the app produces the same install event. An app installed whose install event never
     reached embry0 is removed and added again for it to be sent.

**Why this permission and not a broader one.** `TeamsAppInstallation.ReadWriteSelfForUser.All` lets the app install,
check, upgrade and remove only itself, for any user. Microsoft lists it as the least-privileged application
permission for each of those calls, and the Teams platform guidance is to use it when "a Teams app only needs to
install itself, instead of permission to manage other apps". `TeamsAppInstallation.ReadWriteForUser.All` would also
let embry0 install or remove any app for any user, which it never needs.

What the narrower permission costs:
- The manifest must carry `webApplicationInfo` with the same app id. The generator writes it.
- The catalog id cannot be looked up without a second permission (`AppCatalog.Read.All`), so the operator records
  it once. It is shown on the app's page in the Teams admin center, or returned by
  `GET /appCatalogs/teamsApps?$filter=externalId eq '<manifest id>'` run once by an admin.
- A wrong `webApplicationInfo` id makes the check return an empty list rather than an error. The installer treats
  "installed per the event but missing from the list" as a configuration fault and alerts.

**Group chats:**
- The bot is added to a chat by one of its members. Teams sends `conversationUpdate` with the bot in `membersAdded`,
  and embry0 stores the chat as `pending_name`. Only a thread id (`@thread.`) is stored as a group, whatever the
  event calls the chat: a personal chat's id never is.
- An admin names it on the dashboard's Chats panel, and settings can then point `group` or `approval_group` at it.
- Removing the bot (`membersRemoved`) marks the row removed. The settings referring to it then fail their check,
  loudly, in the panel and the metrics.

**Upgrades:** when a new embry0 version raises the manifest version, the operator uploads the new package. Personal
installations upgrade with `POST /users/{id}/teamwork/installedApps/{installationId}/upgrade`, which the same
permission allows, on the person's next card.

### 7.5 Rendering and actions

**Card format:**
- Adaptive Card version 1.5, which Universal Actions require.
- Each option is an `Action.Execute` with verb `embry0.answer` and data `{card: <id>, choice: <id>}` (plus `item` on
  digest rows).
- Each also has a `fallback` `Action.Submit` with the same data, as Microsoft's compatibility guidance asks; the
  endpoint handles both.
- The note is an `Input.Text` (`id: note`, multiline, `isRequired` when the answer needs it).
- Facts are label and value columns of `TextRun`s, and images are `Image` elements (section 11). A `FactSet` is not
  used: Teams reads its values as markdown, which could carry a link.
- Digest rows are a `Container` with an `ActionSet` each.
- The dashboard link is an `Action.OpenUrl`.
- No user-supplied text is rendered as markdown that could carry links, except embry0's own links.

**A press** arrives as an `invoke` named `adaptiveCard/action`. The handler:
1. verifies the request (7.2);
2. parses the `Action`;
3. calls `CardActions` (section 8), which applies the answer;
4. responds 200 with `{statusCode: 200, type: "application/vnd.microsoft.card.adaptive", value: <view>}`, the
   `ViewReply` rendered. The card changes in place for the presser.

The `Action.Submit` fallback arrives as a plain message, which takes no answer (`Action.synchronous` is false):
what it changed is shown by editing the card (`update`), and a refusal is sent as a message.

A refusal, such as "you aren't one of the approvers", answers with `type: "application/vnd.microsoft.activity.message"`.
The presser sees the text and the card keeps its buttons.

**Group views** (merge approvals, and group cards generally):
- The sent card is the base view, which everyone sees: no buttons, "Waiting for an approver" (section 5.3).
- It carries `refresh: {action: Action.Execute verb embry0.view, userIds: [<approvers' 29: ids>]}`. Teams then asks
  the bot for those users' view, which embry0 answers with the buttons.
- Microsoft limits a card to 60 user-specific views, so a group card names at most 60 approvers; the configuration
  check refuses more.
- When a group card has no named approvers (a blocking card for an ownerless job, D4), everyone sees the buttons.
  Authorization happens on press.
- A card that names approvers none of whom can be reached is held (section 12), never sent as a card anyone in the
  chat could answer.

**Editing in place:** when a card's subject changes anywhere, embry0 updates the sent activity (`PUT`). The same
changes end a card a dry run stored (`dry_run`), as they end a sent one, without the edit: nothing was sent to edit.
- answered on the dashboard, by API, or by another approver;
- timed out;
- expired;
- superseded by a reminder or a fresh merge ask;
- withdrawn because its decision closed.

The base view and every user view say what happened and who did it. This replaces the follow-up messages and the
missed-callback reconciliation a relay would need: the press is a synchronous request, and embry0 is the only writer
of its cards.

### 7.6 Why a thin client (D8)

| Option considered | For | Against |
|---|---|---|
| **A thin client** (chosen): about seven REST calls, plus the JWT rules in 7.2 | No new dependencies: `httpx`, `joserfc` and `cryptography` are already in `pyproject.toml`. Every behaviour is in embry0's tests. The protocol is versioned (`/v3`) and stable. | embry0 owns the security-critical verification. That is mitigated by the rule-by-rule contract tests in section 17 and by following Microsoft's published checklist. |
| Teams SDK v2 (`microsoft-teams-apps`, 2.2.2 on 2026-12-08, 36 releases since 2025-08) | Card builders and activity models. | It brings its own FastAPI app, uvicorn, `dependency-injector`, websockets, `python-dotenv` and Graph packages. It releases often and has broken callers: a 2.1.x release removed `App.activity_sender`, which a production bot depended on. Running it inside an existing server needs an adapter shim. |
| Microsoft 365 Agents SDK (`microsoft-agents-*`, 1.10.0, GA) | Microsoft's supported successor for bots in general. | It is aiohttp-hosted beside embry0's FastAPI, adds `opentelemetry-sdk`, `requests` and `azure-core`, and is built for agent hosting rather than one card endpoint. |
| Bot Framework SDK (`botbuilder-python`) | | The repository is archived. Microsoft named the Agents SDK as its replacement. |

## 8. Card actions: applying an answer

`CardActions.handle(action)`:

Each outcome is a `PressReply` (`embry0/interactive/actions.py`). A `ViewReply` is the card as the presser now sees
it; a `Refusal` is words, and the card keeps its buttons.

1. **Find the card** (and the item, on a digest) by id, under a row lock. An unknown or foreign card is a `Refusal`:
   "this card is no longer valid". There is no card of embry0's to view.
2. **Idempotency.**
   - If the card or item is already answered, a `ViewReply` of its answered view. Teams may repeat an invoke, and a
     second approver may press late.
   - A different choice after an answer is the same `ViewReply`, which says "Already answered by <name>: <choice>".
3. **Identity** (section 9). An unmapped presser gets a `Refusal`: "embry0 doesn't know your Teams account yet; ask
   an admin to link it." Nothing is applied.
4. **Authorization:** the same rule as the dashboard for that subject (D6). A person it refuses gets a `Refusal`
   saying why ("you aren't one of the approvers").
   - The starter or an owner for inputs and pauses.
   - The `_may_decide` rule for asks and digest rows.
   - Approver membership for merges.
   - For group cards with no approvers, any person the dashboard rule allows.
5. **Apply** through the shared service function, as that person, with `via="teams"` and the card id in the audit
   row:
   - inputs: `record_answer` (`embry0/services/answer_recorder.py:83`), then resume when no blocking question is left;
   - pauses: the resume service with `choice` and `guidance`, and the same "was this choice offered" check;
   - merges: decide;
   - asks and digest rows: the asks answer service.
6. **Respond** with a `ViewReply`.
   - Applied: the answered view.
   - A slow subject (a merge that calls the forge) records the decision and answers the `working` view
     ("Merging…"). It edits the card again when `merge.completed` or `merge.failed` lands.
   - Refused by the service because the subject moved on (the job ended, the decision was answered elsewhere): the
     view of what became of it (`withdrawn`, `expired`), saying so in words. Its buttons can do nothing any more.
7. **Edit the other copies.** When the same subject has cards for several people (an ask sent to several owners), the
   others are edited to "Answered by <name>".

## 9. Identity mapping

- A Teams presser is identified by `from.aadObjectId` (their Entra object id). embry0 stores it as a
  `person_identities` row of kind `teams` (a kind the people spec already defines), value = the object id. Installs
  go by that object id, else by the person's email (7.4); no UPN is kept.
- The press also names the user's `29:` id (`from.id`). The channel hands both on (`PlatformIdentity.value` and
  `user_id`): the object id maps the presser to a person, the `29:` id is what a group card's per-person views name.
- **An install event is checked before anything it says is kept** (a captured token lets anyone send one, 15):
  1. embry0 reads the sender's record in the event's conversation with the Connector's member lookup (7.3). No Graph
     permission is needed. The lookup fails unless the sender is a member of that conversation.
  2. The record must be the account the event names: its `aadObjectId` equals the event's object id (case aside)
     and its `tenantId` is the configured tenant. An install that fails either check, or whose lookup fails, is
     linked to no one and keeps nothing of its account (a conversation not stored yet is kept as a placeholder that
     nothing matches, which a group chat's own event takes over).
  3. An install naming another account than the one its conversation already holds changes nothing.
  4. A personal chat is one by its id, not by the event's `conversationType`: only the shapes Microsoft documents for
     an account's personal chat with the bot pass, `a:…` or `19:<object id>_<app id>@unq.gbl.spaces`. A thread id
     (a group chat's, a meeting chat's or a channel's: `@thread.v2`, `@thread.tacv2`) is never stored as a personal
     chat. Any other install maps to no one and keeps no object id: its account is listed, marked as not a personal
     chat, and nothing links it. The member list is not checked: Microsoft does not document what it holds for a
     personal chat. The smoke test's `check` verb shows, at the first real install, whether a personal chat's id
     passes.
- **A checked account maps** to the enabled person holding its object id. **One no person holds:**
  1. is linked by its email to the one enabled person with that email, audited as `person.identity.added` (the
     people spec's action, actor `system`) with `via="teams-install"` in its details, only when the email is ASCII
     on both sides (no database case folding can make another address of it), the account is a member of the
     directory (`userRole` `user`; a guest's email is only the address it was invited with, and a role not given
     counts as a guest's), the person has no `teams` identity yet, and no admin took this account from them;
  2. otherwise is listed as unlinked on the People page, with the email, name and role the lookup gave, for an
     admin to link: giving a person that `teams` identity, or that email when they have no `teams` identity and the
     account is a member's, links the account to them, unless it is another person's identity or they already
     have an active personal conversation. Such a link is audited as the admin's, with `via="teams-link"`. Taking
     a `teams` identity from a person unlinks that account's conversation from them, and the decision is kept
     (`chat_account_declines`, audited as `chat_account.declined`), both in the transaction that removes the
     identity: no email path links that account to them again. When the installer runs for a person whose active
     conversation is of an account they no longer hold, it unlinks it (reason `not_held`); this repairs the
     person's conversation then, and is not a check at send time (the sender asks the installer only for someone
     with no active conversation; step 3c adds the send-time check). Every link re-checks, in the
     transaction that writes it, what it was found by and that the person is enabled, locking the person's row
     first (`FOR UPDATE`), the order every write to a person or to their personal conversation takes: found by
     the identity, they must still hold it; found by email, the identity is given in the same transaction as the
     link, only while the email is still theirs, they hold no `teams` identity, no admin took the account from
     them and no one else holds it.

  embry0 never creates a person by itself (people spec, D6). Each conversation linked, unlinked or dropped is
  audited (`chat_conversation.linked`, `.unlinked`, `.dropped`).
- **Outbound:** a person is reached through their personal conversation. A person with none is installed for by
  their `teams` identity's object id, else by their email (7.4).

## 10. Data model

Migrations take the next free numbers at merge time: `max+1` on main and on open pull requests, contiguous, because
the runner skips a duplicate. Step 1 took 166 (the Teams configuration and the two credential kinds), 167
(`chat_conversations`) and 168 (`question_cards`), above the open pull requests that took 164 and 165. Step 3a adds
`chat_conversations.account_email`, `account_name`, `account_role` and `install_problem`, and the table
`chat_account_declines`, in the next free number at its merge.

**`question_cards`:**

| Column | Meaning |
|---|---|
| `id` | text PK (`qcard-<12hex>`) |
| `subject_kind` | `input`, `pause`, `merge`, `ask`, `digest`, `info` |
| `subject_id` | |
| `job_id`, `decision_id`, `repo` | |
| `recipient_key` | `person:<id>` or `chat:<ref>`, written at enqueue and never changed: the key of the live card. |
| `recipient_person_id` | For direct cards. |
| `conversation_ref` | FK to `chat_conversations`. |
| `approvers` | The person ids for a group card. |
| `card` | jsonb: the `Card` as built, which the sender renders and a dry run stores. |
| `options` | jsonb: the buttons sent and what each maps to (`[{id, label, action, value}]`); never sent to the chat. |
| `items` | jsonb, for digests: each row's subject, state and buttons. |
| `state` | `queued`, `sending`, `sent`, `answered`, `applied`, `apply_failed`, `timed_out`, `expired`, `superseded`, `withdrawn`, `refused`, `undeliverable`, `failed`, `dry_run` |
| `channel`, `activity_id` | |
| `attempts`, `next_attempt_at`, `last_error` | |
| `attempt_id` | The send in flight, written before the channel is called and cleared by its outcome (section 12). |
| `failing_since` | When the current run of failed sends began, cleared by a send that works: an hour of them fails the card (section 12). |
| `sent_at`, `expires_at`, `answered_at`, `applied_at` | |
| `choice_id`, `note`, `answered_by_person_id` | |
| `via` | |
| `reminder_of` | |
| `created_at`, `updated_at` | |

A partial unique index on `(subject_kind, subject_id, recipient_key)` covers the live states: `queued`, `sending`,
`sent`, `answered` and `dry_run` (a dry run's card stands for a sent one, and ends with its subject as a sent one
does, 13.1). An information card's subject names what it is about (5.5), so it needs no exception: an account wait's
notice is one card for the job's wait run. A personal chat is never a card's recipient: its card
is queued for its person (`person:<id>`), so one person has one key. Each column that references another row
(`recipient_person_id`, `conversation_ref`, `answered_by_person_id`, `reminder_of`) is indexed, so deleting a
person, a chat or a card reads only its own cards.
The key is never built from `recipient_person_id` or `conversation_ref`: a send records its conversation, and
deleting a person or a chat sets them NULL, so a key built on them would let a sent card's subject be queued again
and make such a delete fail on two cards with one key.

A deleted person's cards stay, without them (`ON DELETE SET NULL`); one still queued is then undeliverable. A
`chat_conversations` row's id is `chat-<12hex>`; a deleted person's personal conversation stays, as an account no
person holds.

**The other tables:**
- **`chat_conversations`:** section 7.4.
- **`card_images`:**

  | Column | Meaning |
  |---|---|
  | `token` | PK |
  | `card_id` | |
  | `object_key` | |
  | `content_type` | |
  | `expires_at` | |
  | `revoked_at` | |

- **`issue_inputs`:** adds `options jsonb`, `suggested_answer text` and `timed_out_at timestamptz`, and the status
  value `expired`.
  - `_handle_needs_info` writes the options and suggestion from the `agent_ask_user` event.
  - `_format_question_text` keeps producing the text for the text channels.
- **`asks`:** `lease_until` is dropped. `handed_out_at` is dropped once its rows are settled; until then, its expiry
  rule (#295) reads `sent_at`. `message_ref` holds the card id.

## 11. Images

**Platform facts:**
- Teams fetches a card's images itself, from a publicly reachable HTTPS URL.
- Images must be PNG, JPEG or GIF, at most 1024×1024. WebP and SVG are not supported.
- A bot can send files only in a personal chat, and only through a consent card that lands the file in the person's
  OneDrive. That is wrong for screenshots, and it does not work in group chats.
- Inline base64 in a card is not a documented path for card images.

**Captured to fit:**
- The QA browser backends (`embry0/workflows/qa/browser_backends.py`) capture screenshots within 1024×1024 by default.
- A repository's QA configuration that asks for a larger viewport still gets its screenshots, but they are not
  attached to cards.
- The card builder reads the dimensions from the PNG or JPEG header, a few bytes parsed in code, and leaves out any
  image above the limit. No image library is added.

**Served by embry0:**
- **Route:** `GET /api/v1/card-images/{token}.{png|jpg}`, on the bot hostname only (7.2).
- **The token:** 32 random bytes, stored in `card_images` with the card, the object key, the content type and an
  expiry. The URL also carries an HMAC with the `card_images` signing key, so a guessed token without the MAC is
  refused before any database read.
- **What it returns:**
  - 404 for an unknown token or a bad MAC;
  - 410 when the token has expired, or its card is withdrawn, timed out, expired or superseded (revocation follows
    the card);
  - otherwise the bytes, read server-side from object storage (never a presigned URL; #541), with
    `Cache-Control: private, max-age=<seconds left>`, `X-Content-Type-Options: nosniff` and the stored content type.
- **Lifetime:** `image_ttl_hours`, never longer than the card's.
- **Only for repositories whose `question_cards.images` is true.** Screenshots of an application show its data, and
  the URL works for anyone holding it until it expires or is revoked. `docs/teams.md` says so where an operator turns
  it on.
- **Failures:** an image that cannot be prepared is dropped, and the card goes without it.
- **Which cards:** merge approvals, finished-work asks, and agent questions raised after a QA failure. At most four
  images per card.

## 12. Sending, pacing and reliability

- **Outbox:** the card row is written `queued` in the same transaction as the subject's change, where there is one.
  A worker renders and sends it. A crash leaves a queued row, never a question without a card. A card whose subject
  already has a live card for the same recipient is not queued; that is logged at debug, naming the live card.
- **Attempts:** each send is recorded on the card row (`attempt_id`, counted in `attempts`) before the channel is
  called, and given 30 seconds; a send that takes longer is abandoned and tried again. A card whose handling fails
  before any send is a failed attempt too.
- **Retries:** section 7.3's rules, with exponential backoff from 10 seconds, doubling to at most 10 minutes, and
  jitter that takes up to half of each wait off; a wait the platform names (`Retry-After`) is honoured, up to an
  hour. After an hour of failed attempts the card goes `failed` and is counted. The delivery state, attempts and last
  error are on the card row and shown on the dashboard.
- **Never twice:** after a send that worked, its outcome is written up to 3 times, a second apart. When none
  lands, the sender keeps the message's id and its conversation, logs both, and writes them at the start of each
  tick until one does, before the stale recovery looks at the card, so the card keeps the message it is edited by.
  A card a sender claimed and left for 10 minutes (it stopped, and with it what it kept) is `failed` when its send
  was under way, since it may have reached the chat, and otherwise goes back in the queue as a failed attempt. A
  card failed so may have been delivered: its subject queued again gives its recipient a second card.
- **Waiting:** a card with no conversation yet, no channel set up, or named approvers none of whom can be reached is
  looked at again every 10 minutes, without a failed attempt. A group card's approvers who can be reached see their
  own view; the others see the base view.
- **The loop:** every 5 seconds, or at once when a card is queued, up to 50 cards a tick.
- **Pacing:**
  - Blocking cards go out at once, unless `send_blocking_outside_hours` is false.
  - Offers follow the ask loop.
  - `max_cards_per_person_per_hour` holds offers back before it holds a blocking card.
  - Sends to one conversation are serialized, because Microsoft's guidance is to avoid parallel writes to one
    conversation.
- **Breaker:** sustained 5xx or token failures open a breaker that holds all sends for ten minutes, counted, so an
  outage is not hammered.
- **Wiring:** the sender is a required collaborator of the executor's outcome handlers, the merge sweep and the ask
  loop while the section is enabled. A test pins that production constructs each with it (#369).

## 13. Expiry, reminders and timeouts

### 13.1 Cards follow their subjects

- A pause's or merge ask's card expires with its subject.
- An ask's card follows `expire_days`.
- **A sweep** (every five minutes) edits expired cards to their expired view and revokes their images.
- **Reminders:**
  - Supported platforms cannot move an edited message to the bottom of a chat, so a reminder is a new card. The
    original is edited to "Reminded below".
  - One reminder per card, in working hours.
- **Supersession is event-driven.** Every answer path emits an internal signal (`input.answered`, `pause.resolved`,
  `merge.decided`, `ask.answered`), including dashboard answers, which today emit nothing. The sweep catches any
  signal that was missed.
- **A dry run's cards follow their subjects too.** Supersession, expiry and the sweep end a `dry_run` card exactly as
  they end a sent one, without the edit. A repeating subject (a pause, whose subject is the job) paused during a dry
  run is then carded again when it pauses after the dry run is off.
- **`end_subject`** (`QuestionCardsRepository`) ends every queued, sent or dry-run card of a subject that resolved or
  moved on, so its next occurrence queues a card of its own. A card being sent is left to its sender, and one
  pressed and being applied to its answer.

### 13.2 An unanswered blocking question becomes a pause (D12)

`awaiting_input` gains the end it never had. While a job waits on blocking questions:

1. **Reminders.**
   - A reminder after `question_cards.remind_hours`.
   - A last notice one day before the timeout, in the recipient's working hours: "This job pauses tomorrow if
     nobody answers."
   - Both go whether or not cards are enabled, through the job's other channels too, so a deployment without a chat
     still gets the notice.
2. **The timeout.** When the oldest open blocking question of the job has waited `unanswered_pause_days`, a sweep
   (beside `_expire_paused_jobs`, `embry0/execution/image_manager.py:491`) moves the job from `awaiting_input` to
   `paused`:
   - with the new pause reason `questions_unanswered`;
   - with `pause_expires_at` set by the existing paused TTL (48 hours);
   - with a `job.paused` event naming the reason.

   The graph stays at the same interrupt: nothing re-runs.
3. **The question rows** stay `pending`, with `timed_out_at` set. Answering them still works:
   - `record_answer` accepts an answer for a `paused` job with this reason, exactly as for `awaiting_input`;
   - when the last blocking question is answered, the job goes back to `running` and resumes from the interrupt as
     it always has.
4. **The pause offers:**
   - **answer the questions:** the questions' own buttons, on their cards or the dashboard;
   - **continue without answers:** every pending question is skipped, as GitHub's `/skip` does today, and the job
     resumes with "no answer was given; use your best judgment";
   - **abandon.**
5. **The cards.** Each question card is edited in place to its `timed_out` view: "No answer in <n> days: the job is
   paused until <time> and then expires."
   - It keeps its answer buttons and gains "Continue without an answer" and "Abandon", so the person needs no second
     card.
   - No separate pause card is sent for this reason.
6. **When the pause expires,** the existing expiry (`_expire_paused_jobs`) runs as for any pause: the sandbox is
   destroyed, the checkpoint purged and the issue reopened. Then:
   - The question rows are marked `expired`, not deleted. The start-up purge (`embry0/api/app.py:1514-1534`)
     changes to leave rows of `expired` jobs alone, so the record of what was asked and who was asked survives.
   - The cards are edited to their expired view.

A job's own `unanswered_pause_days` is read once when the job starts. A repository or organization may set a
different value, and `null` keeps today's indefinite wait.

## 14. Deep links

- **Every card has an `Action.OpenUrl`** to the place the subject lives. Opening it applies the dashboard's own
  authorization.
- **Agent questions:** `/jobs/:id` or `/issues/:id`, with an anchor per question (`#question-<input id>`), which the
  questions panels add.
- **Pauses:** `/jobs/:id`.
- **Merge approvals:** `/merge-approvals/:id`.
- **Asks and digest rows:** a new single-decision view, `/decisions/:decisionId`.

## 15. Security

A press can merge code. Four independent checks stand between a card and a state change:
1. Microsoft's signed token, verified rule by rule (7.2).
2. The tenant.
3. The mapping to a known person.
4. embry0's authorization for that person on that subject, the same as the dashboard's. A card never grants more
   than the dashboard would.

**Answer routes are consistent** (step 3b). Every caller of an answer, card, dashboard, key, chat relay and forge
comment, is judged by one person rule (`embry0/services/answer_rule.py`):
- an agent's question, its skip, a pause, or stopping the job (cancel, abandon, deleting or closing its issue,
  and a forge close, judged on the account that closed it): the job's starter, an owner of its repository, or an
  admin. A job whose starter embry0 cannot name (an embry0 actor, or a forge login or an address no person or user
  has) is also any person's of the job's organization, one who owns a repository of it (its `owners` preference or
  an area's owners), while the organization sends such cards to a group (`question_cards.group`,
  deployment or organization, D4); a signed-in user with no person is not one;
- a merge: the repository's named approvers (`question_cards.merge_approvers`) when it names any, else an owner; an
  admin; and the person its decision was handed to;
- asks and digest rows: `_may_decide`, unchanged.

A key with no user is nobody, and a Telegram reply answers nothing, as nothing ties its sender to a person. A
sign-in is matched to an existing user by its address only when the identity provider verified that address, and a
user's address names a person, or counts as theirs anywhere, only when it is verified (an unverified user acts as
`user:<id>`), so whom a session is rests on its subject. Only the relay's own credential (the master key, or a key
with no user of the relay's scopes) names another person; everyone else answers as themselves. A job whose issue
was closed or cancelled takes no answer while it may still go on (409, naming the way out), and a forge close the
rule keeps sends `job.close_kept` to the job's people. A finished job's decision, which carries its merge, is handed
on only by whoever may decide that merge. The named approvers are not a hard boundary for hand-offs: a hand-off may
go to anyone, and its person then decides the merge, but only someone allowed to decide the merge may hand it on.

**Secrets:**
- The bot credential and the image signing key live in the registry. They are never logged, never in card data, and
  never passed to a sandbox.
- Card `data` carries embry0 ids only.
- The bot's token is sent only to allowlisted service hosts.

**What the Bot Framework token does not prove.** The token is not bound to the activity it arrives with. Anyone
who holds a captured token can send activities of their own making for its lifetime, an approver's
`from.aadObjectId` included. So:
- Step 3's authorization stands on its own. A press is applied only when its card and choice ids are those of a
  stored card that is open, and the presser, mapped from `from.aadObjectId` to a person, may decide that card's
  subject. The token says only that Microsoft sent the request.
- The `Authorization` header is never logged, by the route or anything it calls.
- The key fetch never follows a redirect: the keys come only from the address the metadata names.

**Graph scope:** the one permission lets embry0 manage installations of itself and nothing else (7.4).

**The public surface:**
- One dedicated hostname with two routes: the messaging endpoint (authenticated by JWT) and card images (capability
  URLs with a MAC, an expiry and revocation).
- Both are off unless configured.
- The messaging endpoint checks a request's size and its token (rules 1 to 5) before it reads the body, so a token
  the Bot Framework did not sign costs a signature check: no body parsed, no database read (the app id and tenant
  are read at most every 5 seconds, each read given 2 seconds; while a read runs other requests use the last good
  one, and when it fails or times out that one serves for up to 5 minutes, then requests get 503. A read that timed
  out is cancelled without waiting, and no other starts until it has finished, or for 5 minutes, so a connection that
  never answers holds back the configuration that long and holds at most one connection every 5 minutes. A setup
  change made while reads fail waits that long). Once the body has arrived, the app id, the tenant and the token's expiry are checked again.
- Its rate limit counts the requests it refuses, at most a minute's limit per address. Behind a tunnel every
  request seems to come from one address, so the limit cannot tell Microsoft from anyone else by address. Once a
  minute's limit was refused, any request that would be refused is answered 429 instead. A token the Bot Framework signed for this app and tenant passes every
  check, so a verified delivery is never limited. Refusals are logged at most once a minute per reason and status,
  a limited one under its own reason.

**Volume:** the per-person ceiling and the breaker bound what a misbehaving loop can send.

## 16. Metrics and alerts

These are seeded at zero per tier and channel at start-up, so each series exists before its first increment:
- `embry0_cards_sent_total{channel,tier,outcome}` (`ok`, `retried`, `failed`, `undeliverable`, `dry_run`)
- `embry0_cards_answered_total{channel,tier,outcome}` (`applied`, `apply_failed`, `refused_identity`,
  `refused_authz`, `duplicate`)
- `embry0_cards_edited_total{channel,reason}` (`answered_elsewhere`, `timed_out`, `expired`, `superseded`,
  `withdrawn`)
- `embry0_cards_pending{tier}` and `embry0_cards_oldest_pending_seconds{tier}` (gauges)
- `embry0_teams_inbound_rejected_total{reason}` (`no_token`, `signature`, `issuer`, `audience`, `expired`,
  `service_url`, `endorsement`, `tenant`, `conversation`, `not_configured`, `keys_unavailable`,
  `configuration_unavailable`): seeded with every
  reason the verifier gives, read from its `REASONS`, which a test holds equal to the reasons it raises
- `embry0_teams_token_failures_total{scope}` (`connector`, `graph`)
- `embry0_teams_installs_total{outcome}` (`installed`, `already`, `refused`, `no_event`, `config_fault`)
- `embry0_cards_unreachable_people` (gauge): people embry0 should card who have no conversation
- `embry0_jobs_questions_timed_out_total`: jobs paused by D12
- `embry0_asks_due_unsent` (gauge): asks due and not sent

**Alerts** live in `infra/prometheus/question-cards.rules.yml`. Each is shown firing with its threshold relaxed:
- **Sends failing:** more than 15 minutes of `outcome="failed"`. `failed` counts every card the sender fails,
  those the stale recovery fails included (a send whose outcome is unknown, an hour of a stopped sender's
  attempts), not only the recovery's aggregate `question_cards_recovered` warning.
- **Token acquisition failing:** any `embry0_teams_token_failures_total` increase over 10 minutes.
- **Install configuration fault:** any `config_fault`.
- **A blocking card waiting:** pending for more than 24 hours.
- **Inbound rejected:** a burst of `signature` or `tenant` rejections, which means misconfiguration or probing.
- **Asks due and unsent for a full working day.** This is the alert that would have caught the silent relay.

## 17. Testing

Every new test is shown failing on the pre-change tree with its own message (CLAUDE.md).

- **JWT contract (D8):** one valid token passes. Each of the following is refused with the right status and reason,
  and each test is shown failing when its check is removed from the verifier, so a check that stops checking cannot
  pass quietly:
  - a missing header;
  - a wrong issuer;
  - a wrong audience;
  - an expired token;
  - a not-yet-valid token;
  - an unknown `kid`, after one refresh;
  - a signature from a key outside the set;
  - an algorithm outside the metadata;
  - a `serviceUrl` claim different from the activity's;
  - a key without the `msteams` endorsement (403);
  - another tenant (403);
  - a non-allowlisted `serviceUrl` host.

  The tests use a generated RSA key set served by an injected fake metadata endpoint, never a runtime switch.
- **Replay harness:** recorded-shape activities (install, background install, group add, invoke with
  `Action.Execute`, the `Action.Submit` fallback, a refresh for an approver and a non-approver), signed by the test
  key set, are posted to the route. A fake Connector and a fake Graph (`httpx.MockTransport`) record sends, creates,
  updates and installs. The tests assert:
  - rendering: version 1.5, at most five actions on a question card, the fallback present, the note input,
    `refresh.userIds` at most 60, no unescaped user markdown;
  - one action applied once;
  - the edit of other copies;
  - "answered elsewhere" edits;
  - the 429 and `Retry-After` handling;
  - 403 `MessageWritesBlocked`, and 413 re-rendering;
  - the install flow, its fallback, and the empty-list configuration fault.

  A manual smoke checklist on a development tenant (install, direct card, group approval, image, timeout, expiry)
  closes each step of section 18.
- **One rule:** a spy test shows each subject's card answer and dashboard answer call the same service function. A
  person refused on the dashboard is refused by a card.
- **Timeout (D12):**
  - with the setting at a small value, a job with an unanswered question becomes `paused` with
    `questions_unanswered`;
  - its rows stay `pending` with `timed_out_at`;
  - an answer then resumes it;
  - "continue without answers" skips and resumes;
  - expiry marks the rows `expired`, and the start-up purge keeps them;
  - with the setting `null`, nothing changes.
- **Images:**
  - a bad MAC gives 404;
  - an expired or revoked token gives 410;
  - an image over 1024×1024 by its header is left out;
  - a repository that hasn't opted in builds no image;
  - content type and headers are set.
- **Wiring:** production constructs the outcome handlers, the merge sweep and the ask loop with the sender (#369).
- **Database:** the new tables and columns, run with `TEST_DATABASE_URL` (`-n 4`).
- **Alerts:** each rule fires with its threshold relaxed, and each series exists before its first increment.

## 18. Rollout and build order

Each step is one pull request, shippable with its tier off:

1. The core: `Card` (with `items`), the builders, the interface, `question_cards`, `chat_conversations`, the settings
   section, the configuration and credential kinds, and the outbox with a dry-run sender. Nothing sends.
   - The outbox's retries, the `MessageWritesBlocked` and too-large handling of 7.3 are channel-neutral and come
     with it; no channel is set up yet, so with `dry_run` off a card waits.
   - The registry stores the `bot_app` and `signing_key` kinds; no route creates them yet.
2. The Teams adapter: the verifier with its contract tests, the Connector client, the renderer, the install and
   conversation events, the Graph installer, the manifest generator, the route and the bot-hostname ingress rows,
   the `bot_app` credential's create route, and `docs/teams.md`. Dry-run, plus the manual smoke on a development
   tenant. Built in two pull requests, each one review's worth:
   - **2a**, what talks to Microsoft: the verifier, the Connector client with its token acquisition, the `bot_app`
     credential (create and rotate, a client secret or a certificate bundle), the renderer, and the `teams`
     channel that reads each verified activity. Nothing calls them yet.
   - **2b**, what the world reaches: the route, the install and conversation events stored in `chat_conversations`,
     the Graph installer's three calls (not yet called), the manifest generator, the ingress rows and
     `docs/teams.md` with the smoke steps.
3. Card actions and the shared service functions (D6), identity mapping, editing in place, and the sweep.
   - Installing the app for a person comes here, with identity mapping: asking at most once a day for each person,
     and never again for one who removed the app, needs the conversation an install event stores linked to the
     person it was asked for. Its test goes through the stored install event (`record_event`), not around it.
4. Pauses and merge approvals for one repository, then all repositories, with the pacing and the breaker of
   section 12, and the metrics and alerts.
5. Agent questions: the `issue_inputs` columns, the question anchors, and the unanswered-question pause (D12). The
   pause also works with cards off.
6. Offers by push. `GET /asks/due` and its lease are retired in the same pull request. This step comes only after the
   held backlog is cleared and `max_open_per_person` is set to what people will tolerate.
7. Images: the capture limit in the QA backends, the route, the signing key and the per-repository opt-in.

**Rollback:** turn the tier off. Live cards keep being edited true, and answers already given are applied. Setting
`unanswered_pause_days` to `null` turns the timeout off.

## 19. How this connects to the other specs in flight

- **Scout v2** (branch `feat/scout-v2`) sends one **weekly digest card per owner** with one-click accept. It builds on
  this spec:
  - The digest is a `Card` with `items`: one row per lead, each with a Start action and a Not this action. It is sent
    as `subject_kind = digest` through `CardSender`, inside the owner's working hours and the per-person ceiling.
  - A press on a row is an `Action` with that row's item id. `CardActions` applies it through the asks answer service
    (`start` or `decline`), as that person, under `_may_decide`. That service is the one-click accept: it starts the
    job and records the answer. The row is redrawn with its outcome, and the rest stay pressable.
  - Leads that go out in a digest are not also carded one by one as offers. Scout v2 defines which leads and the
    schedule; this spec defines the card, the press and the authorization.
- **PR verification** (branch `feat/pr-verification`) runs verification on embry0's own pull requests.
  - **A failed verification starts a fix round without any card.** The fix rounds are part of the job, not a
    question to a person.
  - **Only when the fix rounds are exhausted** does the job pause with that spec's reason and its own options (for
    example run another round, hand to a person, abandon).
  - That pause is carded by the pause tier (5.2), which renders whatever options a pause offers. It goes to the
    starter, else the configured group, and expires with the pause. This spec needs no change for it.

## 20. Open questions

None that block the build. Settled while designing, for the record:
- **The install permission** is the self-only `TeamsAppInstallation.ReadWriteSelfForUser.All`. Microsoft lists it as
  least-privileged for every install call embry0 makes, and it is sufficient (7.4). A broader one would only be
  needed if embry0 managed other apps.
- **The catalog id** is entered once by the operator rather than looked up, which would need a second permission.
