# Teams

embry0 is its own Microsoft Teams bot. It sends [question cards](superpowers/specs/2026-12-10-question-cards-design.md) to the people it works for and to group chats, and takes their answers from the cards' buttons. It talks to Microsoft's Bot Connector service and to Microsoft Graph directly, with no Teams SDK and no relay.

**What runs today (question cards step 2).** The bot verifies every request Teams sends it, stores each conversation it is installed in or added to, and writes its app package. It sends no card on its own, and installs its app for nobody: the card sender is given the Teams channel with card actions (step 3), and every tier of the [`question_cards` settings](configuration.md#settings-document) is off until then. A button pressed on a card answers that cards cannot be answered from Teams yet. The smoke test below sends a test card by hand.

## What you need

- A Microsoft 365 tenant with Teams, and an account that may register applications, create an Azure Bot resource, grant admin consent and upload apps to the organization's catalog. A development tenant is fine for the smoke test.
- A public HTTPS hostname of its own for the bot, which Microsoft's cloud can reach: the **bot hostname**. With the `cloudflare-tunnel` module it is a second hostname on the webhooks tunnel ([deploy.md](ops/deploy.md#what-each-ingress-reaches)).
- An admin API key for embry0 (`$API_KEY` below), and the `embry0` CLI.

## Set it up

Each step names what it gives the next. Nothing here goes into `.env`: the ids are integration configuration and the secret is a credential in the [registry](credentials.md).

### 1. Register the app in Microsoft Entra

1. Entra admin center → **App registrations** → **New registration**. Name it as the bot will be named (embry0, unless you set `teams_bot_name`). **Supported account types: Accounts in this organizational directory only** (single tenant). No redirect URI.
2. Record the **Application (client) ID** (the app id) and the **Directory (tenant) ID**.
3. **API permissions** → **Add a permission** → **Microsoft Graph** → **Application permissions** → `TeamsAppInstallation.ReadWriteSelfForUser.All` → **Add**, then **Grant admin consent**. It lets the app install, check and upgrade only itself, for each person; embry0 needs no other permission.
4. **Certificates & secrets.** A certificate is preferred:

   ```bash
   umask 077
   openssl req -x509 -newkey rsa:2048 -nodes -days 730 -subj "/CN=embry0-bot" -keyout bot.key -out bot.crt
   ```

   Upload `bot.crt` under **Certificates**. Keep `bot.key` for step 2, then delete both files. Or create a **client secret** and copy its value. With a certificate, embry0 signs its client assertion PS256 with the certificate's SHA-256 thumbprint (`x5t#S256`), as Microsoft's [certificate credentials](https://learn.microsoft.com/en-us/entra/identity-platform/certificate-credentials) specify; smoke step 2 checks your tenant takes it.

### 2. Give embry0 the app's credential

The credential is a `bot_app`, provider `teams`: a client secret, one line, or a PEM bundle of the unencrypted RSA key and its certificate ([credentials.md](credentials.md)).

```bash
cat bot.key bot.crt > bot.pem
jq -n --rawfile secret bot.pem '{kind: "bot_app", provider: "teams", label: "teams-bot", secret: $secret}' \
  | curl -s -X POST http://localhost:8200/api/v1/credentials \
      -H @<(printf 'Authorization: Bearer %s' "$API_KEY") -H "Content-Type: application/json" \
      -H "X-Requested-With: XMLHttpRequest" --data @- | jq '{id, kind, provider, host, status}'
shred -u bot.key bot.pem
```

Only one `bot_app` may be usable at a time. Rotate it with `POST /api/v1/credentials/{id}/rotate`, which takes the same forms; the bot reads the new one for its next token, with no restart.

### 3. Create the Azure Bot

1. Azure portal → **Create a resource** → **Azure Bot**. **Type of App: Single Tenant**, **Creation type: Use existing app registration**, with the app id and tenant id of step 1. The free pricing tier covers Teams.
2. **Channels** → **Microsoft Teams** → accept the terms → **Apply**.
3. **Configuration** → **Messaging endpoint**: `https://<bot hostname>/api/v1/teams/messages`.

### 4. Publish the messaging endpoint

With the `cloudflare-tunnel` module on the webhooks tunnel (`exposure = "webhooks"`):

```hcl
bot_hostname = "bot.example.org"
expose_bot   = true
```

It routes exactly `^/api/v1/teams/messages$` on the bot hostname, nothing else there, and creates the hostname's proxied CNAME; any rule that would widen it fails the plan. Another ingress must do the same: publish that one path on a hostname of its own. Check it:

```bash
curl -s -w ' %{http_code}\n' -X POST https://bot.example.org/api/v1/teams/messages \
  -H 'Content-Type: application/json' -d '{}'                          # {"error":"no_token"} 401
curl -s -o /dev/null -w '%{http_code}\n' https://bot.example.org/api/v1/health   # 404: nothing else is published
```

### 5. Tell embry0 about the app

```bash
curl -s -X PUT http://localhost:8200/api/v1/config/integrations \
  -H @<(printf 'Authorization: Bearer %s' "$API_KEY") -H "Content-Type: application/json" \
  -H "X-Requested-With: XMLHttpRequest" \
  -d '{"teams_app_id": "<app id>", "teams_tenant_id": "<tenant id>",
       "bot_public_base_url": "https://bot.example.org"}' | jq '{teams_app_id, teams_tenant_id, bot_public_base_url}'
```

`teams_bot_name` (30 characters at most) and `teams_bot_short_description` (80) name the app in Teams; they default to embry0's own. Until the app id and the tenant are set, the endpoint refuses every request with 403 `not_configured`.

### 6. Upload the app package

```bash
embry0 teams manifest --out embry0-teams.zip
```

It writes `manifest.json` (schema 1.30, the app id as its id and its bot's, the bot hostname as its only valid domain, and the `webApplicationInfo` the self-installation permission needs) and the two icons. Upload it: Teams admin center → **Teams apps** → **Manage apps** → **Upload new app**. In a development tenant, **Apps** → **Manage your apps** → **Upload a custom app** in the Teams client also works.

Then record the id the catalog gave it, which embry0 installs by. It is on the app's page in the Teams admin center (**App ID**), or an admin finds it once in Graph Explorer with `GET https://graph.microsoft.com/v1.0/appCatalogs/teamsApps?$filter=externalId eq '<app id>'`:

```bash
curl -s -X PUT http://localhost:8200/api/v1/config/integrations \
  -H @<(printf 'Authorization: Bearer %s' "$API_KEY") -H "Content-Type: application/json" \
  -H "X-Requested-With: XMLHttpRequest" -d '{"teams_catalog_app_id": "<catalog id>"}' | jq .teams_catalog_app_id
```

When a release raises the package's version, write and upload it again; installations upgrade from the catalog.

## People and their Teams accounts

A card for a person goes to their personal chat with the bot, so the app must be installed for them, and embry0 must know which Teams account is theirs.

**Who an account is.** Teams names an account by its Entra object id, which embry0 keeps as the person's `teams` identity. An install event says which account installed the app in which chat, but a captured token lets anyone send one of their own making, so embry0 takes none of it as given. It looks the sender up through the bot, in that chat (no Graph permission is needed): the lookup fails unless the sender is a member of the chat, and the record it returns must have the object id the event names and the configured tenant. An install that does not pass is linked to no one and keeps nothing of its account; if the chat was not stored yet, a placeholder is kept that nothing matches (a group chat's own event takes it over).

**A personal chat is one by its id, not by its label.** An event's `conversationType` is what the event says; the conversation id says what the chat is. embry0 takes a chat for an account's personal chat with the bot only in the shapes Microsoft documents for it: `a:…`, or `19:<id>_<id>@unq.gbl.spaces` whose two ids are the account's object id and the bot's app id (Graph's name for a user's one-on-one chat with an app; two users' chat has that form too, with their two ids). A group chat's, a meeting chat's or a channel's id (`19:…@thread.v2`, `19:…@thread.tacv2`) is never stored as a personal chat. Any other install maps to no one and keeps no object id: the account is listed on the People page, marked as not a personal chat, with its email and name, and nothing links it. If that ever happens to a genuine install (the smoke test's step 3 shows it), report it; the person removing the app and adding it again for themselves sends a new install.

A checked account is then mapped:

- to the person holding its object id as their `teams` identity, unless that person is disabled;
- else, by its email, to the one enabled person with that email, when the account is a member of the directory, both emails are ASCII (so the database's case folding cannot turn one address into another), that person has no `teams` identity yet, and no admin took this account from them. Teams names a member's role `user`; a guest's email is only the address it was invited with, and an account whose role Teams does not give counts as a guest, so neither is linked by email. The link is audited as `person.identity.added`, with the actor `system` and `"via": "teams-install"`;
- else to no one: embry0 never makes a person by itself.

**Accounts linked to no one** are listed on the People page under "Not people yet", with the email and name Teams gave, and in `GET /api/v1/people/suggestions` (`teams.unlinked`). Add the person from there, or give an existing person the account's `teams` identity, or its email when they have no `teams` identity yet and the account is a member's: the account is linked to them at once. It is not linked when it is another person's identity, or when they already have an active Teams chat with the bot, which they keep. Such a link and the identity it gives are audited as the admin's, with `"via": "teams-link"`. **Taking a `teams` identity from a person unlinks that account's chat from them** (`DELETE /people/{id}/identities/teams/<object id>`, or a `PATCH` whose `identities` leave it out), so a wrong link is undone; the chat is listed again. The unlinking is written in the same transaction as the removal, so it cannot be left undone, and so is the decision embry0 keeps, so no install arriving meanwhile can undo it: the account is never linked to them by email again, by an install, a waiting card or an edit of the person. It is audited as `chat_account.declined`. When the installer is asked for a person whose active chat is of an account they no longer hold, it unlinks that chat (audited with the reason `not_held`) and treats them as anyone with no chat. That repairs the person's chat when the installer runs; it is not a check on where a card goes. The card sender asks the installer only for someone with no chat or a waiting one, so a card for someone with an active chat goes to it without passing through the installer. No write leaves such a chat linked: taking the identity unlinks it in the same transaction. Giving them its `teams` identity again links it. Each link is checked again as it is written, under a lock on the person that every write to a person, or to their chat with the bot, takes first: one found by a person's `teams` identity is made only if they still hold it, and neither kind for a person disabled meanwhile. One found by their email gives them the account's identity in the same write as the link, only while that email is still theirs, they hold no `teams` identity, no admin took the account from them and no one else holds it, so the chat is never theirs while the account is someone else's.

**Installing the app for a person.** When a card is waiting for a person who has no chat with the bot, embry0 first links an account already installed for them (by their `teams` identity, else by their email as above), and otherwise asks Graph to install the app for them: by their `teams` identity's object id when they have one, else by their email. It asks at most once a day for each person, again after 15 minutes when Graph could not be reached, and never again for someone who removed the app or whose chat the bot was removed from. For someone an admin took an account from, it never installs by email (that email led to the wrong account): give them their own `teams` identity. The install event that follows fills in the waiting chat, and the card goes out.

**Not reachable in Teams.** The People page lists, with the reason, each person whose install was refused (Teams does not know their email, a policy blocks the app, the catalog id is not set, or they have neither an email nor a `teams` identity), or was asked for an hour ago or more and never arrived. It also lists each enabled person an admin took an account from who has no `teams` identity and no active chat with the bot (nor one they removed the app from), whether or not an install was asked for them before: nothing installs for them by email, so give them their own `teams` identity. Each person is listed once, with the reason the installer itself acts on. It also gives the app's own install link, `https://teams.microsoft.com/l/app/<catalog id>`, which they can open to install it themselves. When Graph says the app is already installed for them but embry0 never received the install event, removing the app and adding it again in Teams sends it. Their cards wait meanwhile.

**One chat per person.** A person has one personal chat with the bot. If a newer install of the same account names another chat for them, that one is theirs from then on; the older one is kept, for the cards sent to it, but linked to no one. A chat of another account (a person given two `teams` identities) does not replace theirs: it is listed for an admin. Each chat linked, unlinked or dropped is audited (`chat_conversation.linked`, `chat_conversation.unlinked`, `chat_conversation.dropped`), with who did it and why.

## Smoke test

Run it once on a development tenant after setting up, and again after a change to the Teams adapter. Each step says what to expect; the orchestrator's log names every refusal (`teams_request_refused`, with its reason) and every stored conversation (`chat_conversation_recorded`).

1. **The endpoint refuses what is not Microsoft's.** Step 4's `curl` answers 401 `no_token`. With a made-up token, `-H 'Authorization: Bearer x.y.z'`, it answers 401 `signature`.
2. **The app signs in.** `signin` asks the tenant for the Connector's token and Graph's, and prints `connector: ok` and `graph: ok`, never a token. With a certificate this is the check that the tenant takes its PS256 client assertion; `teams_token_failed` in the log, with the HTTP status, means it did not.
3. **Installing stores your conversation.** In Teams, open the uploaded app and **Add** it for yourself. The log shows `chat_conversation_recorded` with `kind=personal`, `state=active`; `status` below lists it, and `check <your email or object id>` (step 6) prints `chat <id>: personal, linked to …`. `NOT a personal chat by its id` there means your personal chat's id is not in a form Microsoft documents (`a:…`, or `19:<your object id>_<app id>@unq.gbl.spaces`): embry0 then links it to no one. Report it.
4. **A card reaches you and edits in place.** `send <chat id>` sends a test card to that conversation. Press **Yes**: Teams shows "embry0 cannot take answers from Teams yet. Answer this on the dashboard." and the card keeps its buttons. `answered <chat id> <message id>` edits it to say it was answered, with no buttons.
5. **A group chat waits for its name.** Add the bot to a group chat (the chat's **Add people** or its apps). The log shows `kind=group`, `state=pending_name`. Remove it: `state=removed`. A group is stored only by a thread id (`19:…@thread.v2`, `19:…@thread.tacv2`): an event calling another chat a group stores nothing and logs `chat_conversation_not_a_group`, so no event can take a person's personal chat for a group.
6. **Graph sees the app's own installation.** `check <your sign-in name>` asks Graph whether the app is installed for you, and prints `installed <installation id>`; for someone without it, `not installed`. It only reads: nothing is installed for anyone. `forbidden` means admin consent (step 1.3) is missing; `not installed` for yourself, with the app added, means the manifest's `webApplicationInfo` id is not the app id. It then prints each personal chat embry0 stored for that account (by its object id or email) with whether its id is a personal chat's, as step 3 says.
7. **Removing the app is recorded.** Remove the app in Teams: your conversation's `state` becomes `uninstalled_by_user`.

The smoke script runs inside the orchestrator's container, with its environment: save it as `teams_smoke.py` and run, for example, `docker exec -i embry0-orchestrator python - status < teams_smoke.py`. It reads the same configuration and credential the bot does. It writes nothing in embry0, and sends nothing but the test card, to a chat you name: `send` refuses a chat id embry0 does not have, or whose conversation is not active.

<!-- teams-smoke-script: tests/unit/interactive/teams/test_smoke_script.py runs this block -->
```python
"""embry0's Teams smoke test (docs/teams.md). Verbs: status | signin | send CHAT | answered CHAT MESSAGE | check USER."""

import asyncio
import sys

from embry0.interactive.card import Card, CardNote, CardOption
from embry0.interactive.channel import Address, Delivery
from embry0.interactive.teams.connector import CONNECTOR_SCOPE, GRAPH_SCOPE
from embry0.interactive.teams.runtime import open_from_environment
from embry0.storage.repositories.chat_conversations import is_personal_chat_id

CARD = Card(
    title="embry0 smoke test",
    body="embry0 reached you in Teams. Press a button: Teams answers that cards cannot be answered from Teams yet.",
    options=(CardOption(id="yes", label="Yes", recommended=True), CardOption(id="no", label="No", note="optional")),
    note=CardNote(label="A note", placeholder="Optional"),
)


async def conversation(opened, ref):
    row = await opened.conversations.get(ref)
    if row is None or row["state"] != "active" or not row["conversation_id"]:
        sys.exit(f"no active conversation {ref!r}: run `status` for the ids embry0 has")
    return row


def address(row):
    return Address(
        conversation_ref=row["id"],
        channel="teams",
        kind=row["kind"],
        conversation_id=row["conversation_id"],
        service_url=row["service_url"],
        tenant_id=row["tenant_id"],
    )


async def main(verb, *args, opened=None):
    opened = opened or await open_from_environment()
    try:
        if verb == "status":
            rows = await opened.db.fetch(
                "SELECT id, kind, state, name, platform_user_id, updated_at FROM chat_conversations"
                " WHERE channel = 'teams' ORDER BY updated_at DESC"
            )
            for row in rows:
                print(row["id"], row["kind"], row["state"], row["name"] or "-", row["platform_user_id"] or "-")
        elif verb == "signin":
            for name, scope in (("connector", CONNECTOR_SCOPE), ("graph", GRAPH_SCOPE)):
                await opened.teams.tokens.token(scope)
                print(f"{name}: ok")
        elif verb == "send":
            row = await conversation(opened, args[0])
            delivery = await opened.teams.channel.send(CARD, address(row), card_id="smoke-test", attempt_id="smoke")
            print("sent; message id", delivery.message_id)
        elif verb == "answered":
            row = await conversation(opened, args[0])
            delivery = Delivery(card_id="smoke-test", address=address(row), message_id=args[1])
            await opened.teams.channel.update(delivery, CARD, "answered")
            print("edited")
        elif verb == "check":
            installation = await opened.teams.graph.installation_id(args[0])
            print(f"installed {installation}" if installation else "not installed")
            app_id = str((await opened.integration.get()).get("teams_app_id") or "")
            rows = await opened.db.fetch(
                "SELECT id, conversation_id, entra_object_id, person_id FROM chat_conversations"
                " WHERE channel = 'teams' AND kind = 'personal'"
                " AND (LOWER(entra_object_id) = LOWER($1) OR LOWER(account_email) = LOWER($1))"
                " ORDER BY updated_at DESC",
                args[0],
            )
            for row in rows:
                personal = is_personal_chat_id(
                    row["conversation_id"] or "", object_id=row["entra_object_id"] or "", app_id=app_id
                )
                shape = "personal" if personal else "NOT a personal chat by its id"
                print(f"chat {row['id']}: {shape}, linked to {row['person_id'] or 'no one'}")
        else:
            sys.exit(__doc__)
    finally:
        await opened.aclose()


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:]))
```

## When a request is refused

The endpoint answers a refusal with its status and one reason, `{"error": "<reason>"}`, and logs `teams_request_refused` with it. It never says more, and nothing turns a check off: Microsoft's guidance is that a bot must not offer a way to skip this validation, so `WEBHOOK_DEV_MODE` does not touch it.

| Reason | Status | What it means |
|---|---|---|
| `no_token` | 401 | No `Authorization: Bearer` header: not the Bot Connector service. |
| `signature` | 401 | The token is not signed by a key of the Bot Framework's published set, or with an algorithm its metadata does not list. |
| `issuer` | 401 | The token is not the Bot Framework's. |
| `audience` | 401 | The token is for another app: `teams_app_id` is not the app id the Azure Bot uses. |
| `expired` | 401 | The token expired or is not valid yet, beyond five minutes of clock skew: check the host's clock. |
| `service_url` | 401 or 403 | The token's `serviceUrl` is not the activity's (401), or the activity's is not a Bot Framework host (403). |
| `endorsement` | 403 | The signing key is not endorsed for Teams. |
| `tenant` | 403 | The activity is from another tenant than `teams_tenant_id`. |
| `conversation` | 403 | The conversation id has characters Teams does not use. |
| `not_configured` | 403 | `teams_app_id` or `teams_tenant_id` is not set. |
| `keys_unavailable` | 503 | The Bot Framework's keys could not be read, and none were read before. |
| `configuration_unavailable` | 503 | The integration configuration could not be read (the database is down), and none was read in the last 5 minutes. |

The bot reads the Bot Framework's keys again for a key id it does not know, at most once a minute, and every 24 hours. **Body size.** The endpoint takes a body of at most 1 MiB, far more than an activity, and refuses a larger one (413) before reading it, whatever proxy is in front; a request without a `Content-Length` is refused (411), as on the webhook routes.

**Order of the checks.** The endpoint checks a request's declared size, then its token, and only then reads and parses the body. A token the Bot Framework did not sign costs a signature check and nothing more: no body is parsed and no database is read. The app id and the tenant are read at most every 5 seconds, so a change to them takes effect within that. If reading them fails or takes longer than 2 seconds (the database is down or does not answer), the last good read serves for up to 5 minutes, and the database is asked again at most every 5 seconds; past that, requests are refused with 503 `configuration_unavailable`. While a read runs, other requests use the last good read rather than wait for it; a read that took too long is cancelled and left to finish on its own, and no other read starts until it has, or for 5 minutes, so a database that stops answering holds no request and at most one connection every 5 minutes. Cancelling a read waits for the database to acknowledge it, and a connection that never answers (one left half-open by the network, which nothing in the connection pool times out) never does: the requests that follow are answered from the last good read, then 503 once it is 5 minutes old, until another read is tried 5 minutes after the first was given up on. The body is read after the token is checked, so once it has arrived the app id, the tenant and the token's expiry are checked again: a body that arrives late is refused as the request would have been then. **A change to the Teams setup made while reads are failing, such as removing the app id or moving to another tenant, takes effect only when a read succeeds again, or after up to 5 minutes, when requests start being refused.**

**Rate limit.** Behind a tunnel every request seems to come from the tunnel's own address, Microsoft's deliveries and anyone else's alike, so the limit cannot tell senders apart by address. It counts the requests the endpoint refuses (a 4xx: no token, one the Bot Framework did not sign, another app or tenant, a body that is not an activity), keeping at most a minute's limit for each address. Once 120 (`WEBHOOK_RATE_LIMIT_PER_MINUTE`) were refused in a minute, any request that would be refused is answered 429 instead; one without a bearer token is refused before anything else is read. A token the Bot Framework signed for this app and tenant passes every check, so a verified delivery is never limited. Refusals are logged at most once a minute for each reason and status, with how many were not; a request refused with 429 is logged under its own reason, so a cause such as another tenant still shows during a flood.

## What it does not do yet

- **Send cards by itself, and act on a press.** Card actions and editing in place come with question cards step 3; the tiers come with steps 4 to 6. Until then the card sender has no Teams channel, so it neither sends cards nor installs the app for anyone: it installs only for a card it could then send, and never in a dry run.
- **Upgrade a person's installation** when a release raises the package's version.
- **Welcome a person.** No welcome message is sent on install, background or not.
- **Card images.** They come with step 7, with their route on the bot hostname.
