# Google Chat

aanya reads Google Chat (spaces, direct messages, members) through Composio's
`google_chat` toolkit (46 actions). Composio has no sign-in of its own for
Google Chat: Google requires each product to register its own OAuth app. Until
that app exists, Google Chat is hidden in Connectors and cannot be connected.

## One-time setup (the operator, about ten minutes)

1. **Google Cloud project.** console.cloud.google.com, create or pick a project.
2. **Enable the Google Chat API** (APIs & Services, Library).
3. **Configure the Chat app.** In the Chat API page open *Configuration* and fill
   in an app name, avatar and description. Google refuses API calls from a
   project with no Chat app configured, even for user sign-in.
4. **OAuth consent screen.**
   - *Internal* if only people in your own Google Workspace will connect. No
     review needed.
   - *External* for anyone else. While it is in "Testing" only the test users
     you list can connect (up to 100) and their sign-in lapses after 7 days.
     Publishing needs Google's verification, because the Chat scopes are
     sensitive.
   - Scopes to add: `chat.spaces.readonly`, `chat.messages.readonly`,
     `chat.memberships.readonly`, `userinfo.email`.
5. **OAuth client.** Credentials, Create credentials, OAuth client ID, type
   *Web application*. Authorized redirect URI, exactly:
   `https://backend.composio.dev/api/v1/auth-apps/add`
6. **Server `.env`:**
   ```
   AANYA_OAUTH_GOOGLE_CHAT_CLIENT_ID=...
   AANYA_OAUTH_GOOGLE_CHAT_CLIENT_SECRET=...
   ```
   Then `sudo systemctl restart aanya-server` (a deploy alone does not re-read
   `.env`).

After the restart Google Chat appears in Connectors with a Connect button, and
aanya offers the connect link herself when someone asks about their chats.

## What it can do

Read access by default: list spaces, read messages, list members. To let her
post or manage spaces, set `AANYA_OAUTH_GOOGLE_CHAT_SCOPES` to a comma-separated
list that includes the write scopes (`chat.messages`, `chat.spaces`), add the
same scopes on the consent screen, delete the `aanya-google_chat` auth config
in Composio so it is created again, and have people reconnect.

Google Chat's API is for Google Workspace accounts. A personal @gmail.com
account may be refused by Google at sign-in.

## How it works in the code

`orchestrator/composio_link.py`, "our own OAuth apps": `operator_oauth(slug)`
reads `AANYA_OAUTH_<APP>_CLIENT_ID/_SECRET/_SCOPES`; `_auth_config_id` registers
them with Composio once as an auth config named `aanya-<slug>` (reused on later
starts); every session is created with `auth_configs={slug: id}`, so the
Connectors tab, the connect link and the actions all use it. `connect_kind`
reports such an app as `sign_in`. The mechanism is not specific to Google Chat:
any Composio toolkit whose OAuth Composio does not run itself works the same
way with its own pair of variables.
