# Plurapack

New to Plurapack? The text-only, website-ready user guide lives in [`documentation/`](documentation/README.md), with onboarding, everyday workflows, configuration, privacy, and troubleshooting documentation.

Plurapack is an early alpha, Railway-hosted [Stoat](https://stoat.chat) and [Fluxer](https://web.fluxer.app/) member/headmate proxy. It welcomes plural systems of every origin and people who are questioning. It never asks for an origin, diagnosis, or proof of identity. It is a communication tool, **not** a diagnostic service.

Invites:

Stoat: https://stoat.chat/bot/01M1ZB80QNH00RN1XEWH3D38TH

Fluxer: https://web.fluxer.app/oauth2/authorize?client_id=1548168978344448000&scope=bot&permissions=536983552

## Dashboard and Web API

The repository includes a dependency-free dashboard prototype that can be hosted on GitHub Pages or any static web server. It provides responsive desktop and mobile layouts, independently scrollable member and profile panels on larger screens, member search, profile switching, and an interactive new-member dialog.

The dashboard is backed by a FastAPI server that uses the same `Store` and
`PLURAPACK_DATABASE` SQLite file as the bot. Start it with:

```bash
export PLURAPACK_SESSION_SECRET="$(python -c 'import secrets; print(secrets.token_urlsafe(48))')"
python -m plurapack.web
# equivalently, after installation: plurapack-web
```

Then visit `http://127.0.0.1:8000`. Set `PLURAPACK_WEB_HOST` and
`PLURAPACK_WEB_PORT` to change the bind address. Run the bot and Web API in two
terminals with the same `PLURAPACK_DATABASE` to run both. SQLite WAL mode and
short per-operation connections allow safe concurrent access. The existing
`owners.account_id` primary key intentionally limits each account to one linked
system; the account response uses a `systems` list only as a stable API shape.

### Desktop and Android app

[`native/`](native/README.md) wraps the dashboard as a [Tauri 2](https://v2.tauri.app/) app: WebKit on macOS and Linux, WebView2 on Windows, and an Android APK. The **App builds** GitHub Actions workflow builds every platform; [`native/README.md`](native/README.md) has step-by-step instructions for downloading or building it yourself. The dashboard's **🔑 API tokens** page creates, lists, and revokes `read:public`, `read:private`, and `write` tokens.

### Railway deployment

Railway automatically builds the included `Dockerfile`. It installs Plurapack
and all declared Python dependencies (including Uvicorn), then starts the bot
and dashboard together with `python -m plurapack`; no custom start command is
required. By default the image installs both the Stoat and Fluxer libraries. To
install only one, add a service variable named `PLURAPACK_PLATFORMS` with the value
`stoat` or `fluxer` (the default is `stoat,fluxer`) and redeploy so the image
rebuilds. Locally, the same choice is a Docker build argument:
`docker build --build-arg PLURAPACK_PLATFORMS=stoat .` Remove any existing Railway start-command override such as `uvicorn
...` so the image command is used. The server automatically listens on
Railway's `PORT` and on all interfaces.

If the Stoat connection goes quiet (it connects but never becomes ready, or
stops answering heartbeats for about two and a half minutes), the bot logs why
and exits. The included `railway.toml` sets the restart policy to **Always**,
so Railway starts it again on its own.

Railway's container filesystem is ephemeral. To retain systems, members,
settings, login state, and other SQLite data across redeployments or container
replacement:

1. Create or attach a Railway Volume to the existing Plurapack service.
2. Mount the volume at `/data`.
3. Add `PLURAPACK_DATA_DIR=/data` to the service variables.
4. Keep the unified Start Command as `python -m plurapack` (or let the
   `Dockerfile` command run).

A Railway Volume is required for SQLite data to survive container replacement;
setting `PLURAPACK_DATA_DIR` alone does not make an ephemeral filesystem
persistent. Keep both the bot and dashboard in the **same Railway service** for
this deployment model. The launcher prints the selected database path at
startup so `/data/plurapack.sqlite3` is easy to verify.

`PLURAPACK_DATABASE` remains supported and takes precedence when set, using its
exact path. Otherwise, `PLURAPACK_DATA_DIR` places the default database at
`<data-dir>/plurapack.sqlite3`. With neither variable, the existing
`plurapack.sqlite3` current-directory default remains unchanged. Plurapack
creates missing database directories and fails startup rather than falling back
if configured storage cannot be used. It never automatically moves or deletes
an existing database; operators changing paths must deliberately move any data
they want to retain while the service is stopped.

At minimum, also configure `PLURAPACK_SESSION_SECRET` as a stable random value
of at least 32 characters and configure `STOAT_BOT_TOKEN` and/or
`FLUXER_BOT_TOKEN`.

### Public API for outside tools

A token-authenticated API under `/api/v1` lets outside dashboards and member
viewers read a system's data, from any website origin. Everything starts private.
Owners choose what is public with `p;privacy` and create hashed, revocable tokens in a
DM with `p;token create`. `write` tokens can also switch fronts and edit member
profiles. A dark member viewer built on the API is served at `/viewer?system=ID`.
See the [public API guide](documentation/docs/guides/public-api.md).

The API provides `/api/account`, authorized system/member/form CRUD, front
retrieval and switching, and `/api/health`; interactive OpenAPI documentation is
at `/docs`. Plurapack does not rely on Stoat OAuth. Instead, `/login` creates a
one-hour, one-time code and asks the user to send `<prefix>login CODE` to the
Plurapack bot. The bot obtains the real account ID from the authenticated Stoat
message author, and the initiating browser exchanges its separate private secret
for the existing signed `plurapack_session` cookie. Neither the public attempt ID
nor the browser can select an account ID.

Run the bot and web process against the same `PLURAPACK_DATABASE`; otherwise the
bot cannot approve the web process's pending codes. Login codes use eight
unambiguous characters displayed as `XXXX-XXXX`, and both those codes and the
browser credentials are stored only as SHA-256 hashes. Attempts are single-use,
expire after one hour, and records more than a day past expiration are
removed when another login begins. `POST /api/auth/logout` removes the local
session; it does not alter the user's Stoat account.

The session secret must be at least 32 random, private characters and must remain
stable across host-process restarts; changing it immediately invalidates every
existing login. Session cookies are `HttpOnly`, `SameSite=Lax`, scoped to `/`,
and last seven days, including across browser and host-process restarts when the
same secret is retained. `PLURAPACK_COOKIE_SECURE`
defaults to `true`, as required for production HTTPS. For local HTTP development
only, explicitly set `PLURAPACK_COOKIE_SECURE=false`; never use that setting on a
public deployment. No Stoat token, password, account ID, login code, browser
secret, or session value should be entered into the dashboard or written to logs.
Login creation is limited to 10 attempts per directly connected client per
minute per web process by default; change `PLURAPACK_LOGIN_START_LIMIT` if needed.
This small in-memory limit does not retain permanent IP history and intentionally ignores
`X-Forwarded-For`, so deployments behind a reverse proxy should enforce any
client-aware rate limit at that trusted proxy.

### Optional image uploads

Set `PLURAPACK_IMAGE_HOST_KEY` to add an upload button to the dashboard's image picker and let `p;avatar` / `p;banner` take an attached picture (default host: freeimage.host; override with `PLURAPACK_IMAGE_HOST_URL`, limit with `PLURAPACK_IMAGE_MAX_BYTES`; pictures over `PLURAPACK_IMAGE_COMPRESS_OVER`, 1 MB by default, are shrunk to WebP first). Plurapack removes metadata such as GPS location before every upload and stores only the returned link.

**Uploads are anonymous and permanent:** with the shared API key they belong to no account, so nobody can delete them later. People who want that control should upload at <https://freeimage.host> themselves and paste the link. See the install guide for details.

### Browser voice playback

Voice playback modes have destination-based meanings: `send` uploads the one
generated WAV to Stoat or Fluxer, `local` offers it only to the authenticated dashboard,
and `both` routes that same synthesis result to both destinations. Dashboard
playback is opt-in per browser tab through **Enable voice playback**, is ordered,
and uses authenticated polling plus one-use audio retrieval. If several tabs for
the same account are open, the first one to retrieve a clip consumes it.

Tap **Enable voice playback** once per page session. A brief audible confirmation
initializes the persistent browser player, which then reuses the same audio
element for every WAV. **Disable voice playback** stops local playback and new
audio retrieval without changing member settings or platform attachments. Reloads
require another tap; blocked playback waits for an explicit enable tap to retry.

Android may show lock-screen/notification controls through Media Session, with
generic metadata only. These controls are browser-controlled, not a guaranteed
permanent notification. Browsers may suspend idle background pages; reopen/refocus
Plurapack to resume polling, or enable again if reloaded or blocked. Uninterrupted
background playback is not guaranteed. A future native Android wrapper could
provide a true foreground media playback service. See the
[mobile playback guide and Android checks](documentation/docs/guides/speech.md#browser--local-playback-on-mobile).

The unified supervisor runs the bot and Web API as separate child processes, so
ephemeral audio uses a private cross-process spool rather than SQLite. Both
processes use the same `PLURAPACK_DATABASE` (or explicitly share
`PLURAPACK_BROWSER_AUDIO_DIR`). Opaque clips expire after 120 seconds and the
spool retains at most 100 clips by default; operators can adjust these bounds
with `PLURAPACK_BROWSER_AUDIO_TTL` and `PLURAPACK_BROWSER_AUDIO_LIMIT`.
The default spool stays in the operating system's temporary directory even when
`PLURAPACK_DATA_DIR` is set, so a persistent volume does not become an audio
archive.

The existing frontend contract is: `GET /api/account` initializes account and
system identity; `GET /api/systems/:systemId` loads members; `POST
/api/systems/:systemId/members` accepts the new-member fields; `POST
/api/systems/:systemId/members/:memberId/forms` accepts the new-form fields; and
`PATCH /api/systems/:systemId/members/:memberId` currently changes a default
form. Member creation requires an explicit proxy tag (a prefix, a suffix, or
both, or a `proxy` template like `text-a`), matching the bot's `member` command; the API does not derive one from the member name. Successful
creates return the new object, patches return the updated
object, deletes return `204`, validation errors return `422`, unauthenticated
requests return `401`, unauthorized systems return `403`, and missing or
mismatched nested resources return `404`.


## What works in this initial release

- Persistent SQLite systems (random 10-character SHA-256 fragments), members (5 characters), display names, proxy tags, avatar URLs, username colors, and voice preferences. Names select members; IDs remain stable across renames.
- Multiple authorized Stoat accounts (or one Fluxer and one Stoat account) can share one system and its stable IDs through a 15-character, one-use, 15-minute code. Only the hash of the code is stored.
- Text proxying through stoat.py masquerades. The replacement is posted and recorded before the source is deleted. Bot messages, commands, in-flight messages, and persisted duplicate source IDs are ignored.
- Stoat group DMs support the normal prefix commands and masqueraded proxies, including member/form names and avatars. If the bot lacks permission to delete another user's message, the original tagged message remains visible beside the successful proxy.
- Every proxy record retains platform message IDs, system/member IDs, channel and initiating owner, but **not message content**.
- Edit a proxy with `p;edit NEW_TEXT` (reply to it, or send it alone to edit your latest proxy in the channel), or react with ✏️ or 📝 and then send its replacement text in the same channel. React with ❌ or 🗑️ to delete it. Shared-system owners may manage one another's proxies.
- Re-proxy an existing message with `p;reproxy MEMBER` (reply to it, or send it alone to re-proxy your latest proxy in the channel), or by replying to it with only the new member's display name, stable five-character ID, or proxy prefix. `pk;reproxy`, `pk;rp`, `tul;reproxy`, and `tup;rp` work too. The replacement is posted and recorded before the old proxy and selector reply are removed.
- A bounded, cancellable, asynchronous speech queue and Chatterbox HTTP backend. Playback is Off by default. Edits and re-proxy operations invalidate stale audio and queue speech for the replacement text and selected member.

No live Stoat messages or Chatterbox requests were sent while developing this release.

## Install and run

Requires Python 3.11+. Plurapack installs only the chat platform libraries you
use, so choose Stoat, Fluxer, or both.

The easiest way is the interactive installer. It asks which platform(s) you host,
offers to create a virtual environment, and installs the right libraries:

```bash
python install.py
cp .env.example .env
```

To skip the questions, pass the platform (`stoat`, `fluxer`, or `both`), and
add `--dev` to also install the test tools:

```bash
python install.py --platform stoat
python install.py --platform both --dev
```

Prefer to do it by hand? Pick the extra that matches your platform:

```bash
python -m venv .venv
. .venv/bin/activate                 # Windows: .venv\Scripts\activate
python -m pip install -e '.[stoat]'          # Stoat only
python -m pip install -e '.[fluxer]'         # Fluxer only
python -m pip install -e '.[stoat,fluxer]'   # both (also available as '.[all]')
cp .env.example .env
```

Installing the plain package (`pip install -e .`) adds the dashboard and core
code but neither chat library, and Plurapack tells you which extra is missing if
you start a platform whose library is not installed. `'.[dev]'` installs both
libraries plus the test tools.

Create a bot in Stoat, Fluxer, or both, and place its token in your environment
(the program does not automatically read `.env`). When both tokens are set,
one Plurapack process connects to both services and shares the configured database:

```bash
export STOAT_BOT_TOKEN='...'
export FLUXER_BOT_TOKEN='...'
export PLURAPACK_PREFIX='p;'
plurapack
```

To run directly from a source checkout on Windows or another PC without using
the installed console script, set the same environment variables and launch
the repository's entry point:

```powershell
$env:STOAT_BOT_TOKEN = "..."
$env:FLUXER_BOT_TOKEN = "..."
$env:PLURAPACK_PREFIX = "p;"
python main.py
```

From Windows Command Prompt, use `set STOAT_BOT_TOKEN=...` and/or
`set FLUXER_BOT_TOKEN=...`, then
`python main.py` instead.

Never commit `.env`, the SQLite database, or reference voice files. On Fluxer,
Plurapack uses a channel webhook named **Plurapack Proxy**, so it also needs
Manage Webhooks. The bot needs permission in each target channel to view/send
messages, upload files (when speech delivery is enabled), add/read reactions,
and edit its own messages. Stoat also requires masquerade permission. In Stoat
group DMs, `ManageMessages` is optional: it enables seamless source cleanup,
but proxying still succeeds without it and leaves the original tagged message
visible. Operators should grant only the permissions needed in intended proxy
channels.

Initial commands (every `p;` command also works as `pk;`, `tul;`, or `tup;`):

```text
p;setup My system
p;member Alex [alex]            # proxy with: [alex] hello
p;memberproxy Alex A: :A        # add another tag; repeat for more
p;memberproxy Alex              # list Alex's tags (up to 100)
p;memberproxy-clear Alex        # clear all of Alex's tags
p;alias abc12 Al                # short selector; proxies still display the full name
p;form abc12 "Alex at Sea" https://example/avatar.png Blue fins and a long tail.
p;formproxy 4f8ac sea: :sea     # sea: proxy with this form even off-front :sea
p;formnickname 4f8ac sea        # unique short selector for the form, e.g. p;front sea
p;front 4f8ac                   # a form ID selects its linked member and form together
p;autoproxy Alex                # proxy Alex's untagged messages (Off by default)
p;autoproxy on                  # follow whoever is fronting (same as p;autofront on)
p;member Sam S: :S              # proxy with: S: hello :S
p;color abc12 7b68ee            # color that member's username (also accepts #7b68ee)
p;import pluralkit {"name":"...","members":[...]}  # paste a PluralKit JSON export
p;import tupperbox {"tuppers":[...]}                 # paste a Tupperbox JSON export
p;import fishingbucket <attached fishing_bucket.json> # Fishing Bucket export
p;export plurapack              # attached backup; also: pluralkit or tupperbox
p;link                          # run on the existing owner account
p;verify abc123...              # run on the other account
p;viewinfo                     # system card, then member cards with arrow reactions
p;viewsystem                   # p;vs: like p;viewinfo, but only ever shows a system
p;viewmember abc12             # one member card by stable ID, or a name or alias in your system
p;viewgroup pals               # one group; every member's ID, color, and description
p;view abc12                   # same as p;info; p;view alone shows your own system
p;viewmembers                  # member cards only, two embeds per responsive page
p;deletemember abc12           # permanently remove member, forms, and records
p;deletesystem                 # reply to its warning with the exact system ID

p;edit fixed text              # edit the proxy you reply to, or your latest one
p;reproxy Sam                  # repost the proxy you reply to, or your latest one, as Sam
React ✏️ / 📝, then send text   # edit one of your system's proxies
React ❌ / 🗑️                  # delete one of your system's proxies
Reply "Alex", "abc12", or "[alex]" to a proxy to change its member
```

Every command also has a one- or two-letter shortcut: `s` (setup), `m` (member),
`i` (import), `x` (export), `l` (link), `c` (color), `v` (verify), `vo` (voice),
`of` (voiceoff), `vf` (voiceformat), `a` (alias), `f` (form), `mt` (memberproxy),
`mc` (memberproxy-clear), `ft` (formproxy), `fc` (formproxy-clear), `fn` (formnickname), `fr` (front),
`ap` (autoproxy), `af` (autofront), `e` (edit), `rp` (reproxy), `vi` (viewinfo), `vs` (viewsystem), `vg` (viewgroup), `ml`
(viewmembers), `vm` (viewmember), `dm` (deletemember), and `ds` (deletesystem).

View pagers use Unicode left/right arrows by default and accept configured Stoat
custom emoji IDs through `PLURAPACK_PREVIOUS_EMOJI_ID` and
`PLURAPACK_NEXT_EMOJI_ID`. Only the requesting account can turn its pages.
Before using `p;deletesystem`, create a private `p;export plurapack` JSON backup
if needed. The bot requires an exact system-ID reply to its warning before it
erases the system and all associated data.

Aliases are short selectors only: the member's full name remains the name shown
on ordinary proxy messages and member cards. Forms are alternate presentations
with their own stable five-character IDs, display names, optional picture URLs,
and soma descriptions. A form can also have a nickname, a short selector that must
be unique within the system (no member name, member alias, other form nickname,
or other form name may match it, ignoring capitalization). A form ID is permanently connected to its member ID.
Passing it to `p;front` switches the current member and form atomically; using it
as a reply selector re-proxies with that form's display name and picture.

Change `PLURAPACK_PREFIX` to change the **command** prefix. Member input prefixes/suffixes are shortcuts, never identity keys.
Username colors are stored against stable member IDs and used on both new and re-proxied messages. Colors must be six-digit hex RGB values. Stoat requires the bot to have the Manage Roles permission to apply a masquerade color.

## Moving systems

`p;import pluralkit JSON` accepts the `name` and `members` fields from a PluralKit
JSON export, including the first `proxy_tags` entry, `avatar_url`, and `color`.
`p;import tupperbox JSON` accepts a `tuppers` array with each tupper's `name`,
two-item `brackets`, avatar, and color. `p;import fishingbucket JSON` (or `fb`)
accepts the file from Fishing Bucket's `export` command: proxies become members,
plain triggers become proxy tags, forms become forms, and tags become groups.
The JSON may be pasted directly or in a
fenced code block. An account without a system gets one automatically; otherwise
members are added to its existing system. Imports are all-or-nothing when a name
or proxy tag conflicts. Members without external proxy tags receive `Name:` as a
predictable default. Voice configuration is deliberately not inferred or enabled.

`p;export` sends a versioned Plurapack JSON attachment. Use `p;export pluralkit`
or `p;export tupperbox` for a best-effort file shaped for that service. Transfer
files include system/member names, proxy tags, avatar URLs, and colors. They never
include owner account IDs, linking codes, proxy-message records, message content,
or voice settings. External IDs are not reused, so imported members receive new
Plurapack IDs. Treat exports as private files because member metadata can still be
sensitive. Service formats may evolve; inspect a generated file before relying on
it as your only backup.

## Optional Modal Chatterbox speech

The existing speech queue uses the protected Modal Chatterbox Turbo v03 endpoint.
Set `PLURAPACK_TTS_URL` to its full URL and `PLURAPACK_TTS_API_KEY` to the Modal
proxy Bearer credential (`wk-....ws-....`). Queue limit defaults to 8 and workers
to 1; their ranges remain 1–1000 and 1–4 respectively. No local model/GPU is needed.

Custom uploads are validated WAVs (chat MP3 uploads are converted with `ffmpeg`),
assigned UUIDs, and stored at `custom/<UUID>.wav` in private Forgejo. Configure
`VOICE_STORAGE_PROVIDER=forgejo`, base URL `https://git.gay`, owner `TechyNestBots`,
repo `plurapack-voice-index`, branch `main`, and `VOICE_STORAGE_API_KEY` with a
write-capable Forgejo token. Modal uses its own separate read-only Forgejo token.
Keep the repository private and credentials server-only.

Use `p;voice generic MEMBER Jordan.wav`, or attach audio to
`p;voice upload MEMBER "My voice" send`. Upload/list/default/rename/delete and
multiple voices per member remain supported. Renaming never changes the UUID.
Use `p;voice server off` in a server to keep your whole system silent there
(`p;voice server on` undoes it, `p;voice server list` shows muted servers).
Use `p;voice gcs off` (or `p;voice groupchats off`) to keep your system silent in
every group chat, and `p;voice gcs on` to undo it. `p;voice gc off` (or
`p;voice groupchat off`) silences only the group chat you are in, and
`p;voice gc CHAT_ID off` silences one by ID. `p;voice gcs list` shows where voice
is off. `p;vc` works as a short form of `p;voice`, including `p;vc off MEMBER`
and `p;vc format MEMBER on|off [MODE]` for `p;voiceoff` and `p;voiceformat`.
The dashboard's system page has the same switches under **Voice in servers and
group chats**: add a server or group chat ID to turn voice off there, press
**Turn voice on** to undo it, or tick **Voice off in every group chat**.
During speech Plurapack sends only text and `generic:Jordan` or `custom:<UUID>`;
Modal retrieves the recording independently. Reference audio is not fetched or
uploaded by Plurapack for every TTS message. Generic WAV files keep their filenames
under `generic/`; no index JSON is required.

`send` attaches one WAV to the Stoat/Fluxer proxy, `local` publishes to the
authenticated dashboard browser after the user enables playback, `both` routes
the same WAV to both, and `off` disables speech. Browser audio uses `audio/wav`.
Text proxying continues even if speech fails. Modal currently accepts at most
**500 spoken characters** per request; longer text fails explicitly without
silent truncation or logging private contents.

Semantic formatting remains opt-in with `p;voiceformat MEMBER on normal`.
Stage directions and optionally crossed-out words are omitted. Stored voice
settings and emphasis/mumble/whisper preferences remain intact, but Modal v03
currently accepts no style controls. Spoken parts are joined into one request
producing one WAV; WAV containers are never concatenated.

No new database schema is needed. Existing generic and UUID custom selections
are preserved. Legacy clones without matching member-owned UUID metadata require
re-upload or explicit generic selection and otherwise fail with a sanitized
configuration error. The default Forgejo repository is now `plurapack-voice-index`;
set `VOICE_FORGEJO_REPO` explicitly if keeping an existing different repository,
and point Modal at the same repository. Configuration changes do not move audio.
See [speech setup](documentation/docs/guides/speech.md) and
[configuration](documentation/docs/reference/configuration.md) for details.

## Verified versus integration-pending

`pytest` mock-tests ID shape, authorization, shared stable identity, one-use account codes, attribution, command/duplicate suppression, reaction editing/deletion, reply re-proxying, and preservation of a source when posting fails. The installed stoat.py 1.2.1 API was locally inspected for message creation/reaction events, masqueraded sends, edits, fetches, and deletion. Live Stoat behavior, permissions, attachments, and Chatterbox synthesis remain untested; authorize a private test channel before testing them.

## Privacy and backups

The database necessarily maps Stoat account IDs to system/member IDs. Protect it like account data, restrict filesystem permissions, and back it up to preserve permanent IDs. Proxy content and raw link secrets are not retained. SQLite does not encrypt at rest; use full-disk encryption if that risk matters to your system.
