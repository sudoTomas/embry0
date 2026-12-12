# Teams

embry0 is its own Microsoft Teams bot. It sends [question cards](superpowers/specs/2026-12-10-question-cards-design.md) to the people it works for and to group chats, and takes their answers from the cards' buttons. It talks to Microsoft's Bot Connector service and to Microsoft Graph directly, with no Teams SDK and no relay.

**What runs today (question cards step 2).** The bot verifies every request Teams sends it, stores each conversation it is installed in or added to, installs its own app for a person, and writes its app package. It sends no card on its own: the card sender is given the Teams channel with card actions (step 3), and every tier of the [`question_cards` settings](configuration.md#settings-document) is off until then. A button pressed on a card answers that cards cannot be answered from Teams yet. The smoke test below sends a test card by hand.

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

   Upload `bot.crt` under **Certificates**. Keep `bot.key` for step 2, then delete both files. Or create a **client secret** and copy its value.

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

## Smoke test

Run it once on a development tenant after setting up, and again after a change to the Teams adapter. Each step says what to expect; the orchestrator's log names every refusal (`teams_request_refused`, with its reason) and every stored conversation (`chat_conversation_recorded`).

1. **The endpoint refuses what is not Microsoft's.** Step 4's `curl` answers 401 `no_token`. With a made-up token, `-H 'Authorization: Bearer x.y.z'`, it answers 401 `signature`.
2. **Installing stores your conversation.** In Teams, open the uploaded app and **Add** it for yourself. The log shows `chat_conversation_recorded` with `kind=personal`, `state=active`; `status` below lists it.
3. **A card reaches you and edits in place.** `send <chat id>` sends a test card to that conversation. Press **Yes**: Teams shows "embry0 cannot take answers from Teams yet. Answer this on the dashboard." and the card keeps its buttons. `answered <chat id> <message id>` edits it to say it was answered, with no buttons.
4. **A group chat waits for its name.** Add the bot to a group chat (the chat's **Add people** or its apps). The log shows `kind=group`, `state=pending_name`. Remove it: `state=removed`.
5. **embry0 installs itself for a person.** For a second person who does not have the app, `install <their sign-in name>` prints `requested`, and their install event follows (step 2's log line for them); for yourself it prints `installed`. `forbidden` means admin consent (step 1.3) is missing or a policy blocks the app for them; an empty list where the app is installed means the manifest's `webApplicationInfo` id is not the app id.
6. **Removing the app is remembered.** Remove the app in Teams: your conversation's `state` is `uninstalled_by_user`, and embry0 never installs it for you again.

The smoke script runs inside the orchestrator's container, with its environment: save it as `teams_smoke.py` and run, for example, `docker exec -i embry0-orchestrator python - status < teams_smoke.py`. It reads the same configuration and credential the bot does, and writes nothing but the card it sends.

<!-- teams-smoke-script: tests/unit/interactive/teams/test_smoke_script.py runs this block -->
```python
"""embry0's Teams smoke test (docs/teams.md). Verbs: status | send CHAT | answered CHAT MESSAGE | install USER."""

import asyncio
import sys

from embry0.interactive.card import Card, CardNote, CardOption
from embry0.interactive.channel import Address, Delivery
from embry0.interactive.teams.runtime import open_from_environment

CARD = Card(
    title="embry0 smoke test",
    body="embry0 reached you in Teams. Press a button: Teams answers that cards cannot be answered from Teams yet.",
    options=(CardOption(id="yes", label="Yes", recommended=True), CardOption(id="no", label="No", note="optional")),
    note=CardNote(label="A note", placeholder="Optional"),
)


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
        elif verb == "send":
            row = await opened.conversations.get(args[0])
            delivery = await opened.teams.channel.send(CARD, address(row), card_id="smoke-test", attempt_id="smoke")
            print("sent; message id", delivery.message_id)
        elif verb == "answered":
            row = await opened.conversations.get(args[0])
            delivery = Delivery(card_id="smoke-test", address=address(row), message_id=args[1])
            await opened.teams.channel.update(delivery, CARD, "answered")
            print("edited")
        elif verb == "install":
            print(await opened.teams.graph.install(args[0]))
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

The bot reads the Bot Framework's keys again for a key id it does not know, at most once a minute, and every 24 hours. The endpoint takes 1 MiB at most and refuses a request without a `Content-Length` (411), as the webhook routes do, and is rate-limited by address in a bucket of its own.

## What it does not do yet

- **Send cards by itself, and act on a press.** Card actions, identity mapping and editing in place come with question cards step 3; the tiers come with steps 4 to 6.
- **Welcome a person.** No welcome message is sent on install, background or not.
- **Card images.** They come with step 7, with their route on the bot hostname.
