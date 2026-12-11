# Agent Web Gateway Control Panel

[Docs](README.md) · [Control Panel](control-panel.md) · [MCP companion](mcp.md) · [Browser proxying](browser-proxying.md)

A VGS-branded, full-page Chromium extension with a local companion. It displays
the selected tenant and service-account permissions, creates/selects reveal sessions,
shows the actual PAC file, and selects one of four browser routes:

1. VGS Reveal Session PAC File — the session's host-based routing rules.
2. VGS Reveal Session Proxy — VGS proxy followed by that session's configured egress.
3. Egress Proxy — the session's egress or a manually configured proxy, without VGS replacement.
4. No Proxy — direct connection from this computer.

The documentation shortens the first two names to **PAC File** and **VGS Proxy**.

In **Add card**, Sandbox offers the same **Test cards** shortcuts as the dashboard: Visa · 4242, Visa · 4111, and Mastercard · 5454. Choosing one fills the hosted fields with its public test PAN, CVC 123, and December expiry three years ahead when expiry is required. It does not create aliases or a session. Test shortcuts are hidden in Live and never save the selected card between openings.

Contextual documentation links open the official reveal-session, PAC, Collect, adapter, and service-account references in a new tab, keeping your form open.

Version 1.10.0. Choose Sandbox or Live in **Settings → Environment**. Each environment
uses its own service-account credentials and saved session directory. New tabs
default to Sandbox. The screenshots below use synthetic data from local fixtures;
actual service availability and permissions depend on your account.

## Start with the dev kit

From the cloned repository, run:

```sh
./awg setup
./awg start
```

`./awg start` creates or reuses an active test-card session and opens CloakBrowser
with the Control Panel. The [setup guide](setup.md) covers account setup and
recovery. The [browser launch examples](training/10-proxy-controls-extension.md#browser-launch-examples)
cover Chrome for Testing, Chromium, Chrome, Edge, and Brave.

Browse through **Egress Proxy**, then create a fresh payment reveal session with
the same egress near checkout. Follow [Browser proxying best practices](browser-proxying.md)
for the route changes, session timing, and cleanup.

For the standalone extension package, use the [download and build guide](training/extension-distribution.md#download-or-build-the-kit).
Artifacts require GitHub sign-in and expire after 30 days. The download contains
source and a helper; run the helper with your own account and session before
loading the generated extension. The manual installation steps follow below.

## Install

Requires Python 3.10+ and a Chromium browser that supports unpacked Manifest V3
extensions (for example, your existing CloakBrowser or Chrome for Testing).
The base helper uses Python's standard library; no Python packages are needed.
The optional [MCP companion](mcp.md) adds selected-tab recording, full HAR access
and gateway authoring tools for a connected assistant, with its own dependencies.
In **Settings → Service account**, choose from **Saved credentials** or enter a
credentials-file path directly, then click **Connect account**. The helper lists
valid account files in `~/.vgs/awg/<environment>` for the selected environment.
**Refresh** rescans that folder. `AWG_HOME` overrides the common root. Filenames
reach the extension; secrets remain in the helper. The helper can also discover
credentials when launched without `--credentials-file`: it uses `<environment>.env`
when present, otherwise the only saved account. Multiple alternatives require an
explicit file path.
Use a dedicated browser already configured with the reveal session's
VGS CA through your team's approved browser setup. This extension does not install
certificates or disable TLS verification.

1. Unzip the standalone package into a folder you will keep. If you cloned the
   repository and want to run the helper by hand, copy its source to a private
   working folder outside the checkout:

   ```sh
   cp -R tools/vgs-proxy-controls "$HOME/vgs-proxy-controls"
   ```

   Keep the folder intact. Run the commands below from that folder.
2. If you cloned the full dev kit, run `./awg setup` at its root. It installs VGS CLI
   with `uv`, runs `vgs login`, asks for your organization, and creates the
   Sandbox service credentials automatically. Use `~/.vgs/awg/sandbox/sandbox.env`.
   See the [setup guide](setup.md).
   For this standalone package, use an existing private credentials file or copy
   `sandbox.env.example` outside the package and fill it locally. Session operations need both
   `reveal-sessions:read` and `reveal-sessions:write` access to the selected vault.
   Card creation needs `cards:create`; Vault API tokenization needs `aliases:write`.
   The dev kit's setup definition includes `cards:create`, `cards:read`, and
   `cards:update`, without card deletion or PAN/CVC read access. It uses
   VGS CLI 1.37.0, which includes the `agent-web-gateway-admin` template. The panel
   displays the exact granted scope names and also supports existing accounts
   with legacy `cards:write`; it does not change the account’s permissions.
   **Settings → Service account → Permissions** lists all eight scopes the kit uses
   and whether each is in the token's `scope` claim, which is what the APIs check.
   If any is missing, the panel shows `Scope error: … token is missing …` in
   Settings and on the main view, and says whether a new account
   (`./awg setup --force`) fixes it or whether VGS left a granted scope out of
   the token. The MCP `gateway_account` tool returns the same list as `missingScopes`.
   Use plain `KEY=value` lines, without shell `export`
   prefixes or quotes. On macOS/Linux, restrict it with `chmod 600 /path/sandbox.env`.
3. Keep the original reveal-session creation responses in a private directory,
   named `RS….json`. The API list cannot retrieve their one-time proxy credentials.
   For a session with authenticated custom egress, keep its original creation
   request beside it as `RS….request.json`; the response masks the egress password.
   Create sessions using your existing approved workflow.
4. From that working folder, run:

   ```sh
   python3 start-proxy-controls.py \
     --environment sandbox \
     --session /path/to/sessions/RS_EXAMPLE.json \
     --credentials-file /path/to/sandbox.env \
     --sessions-dir /path/to/sessions
   ```

   Replace `RS_EXAMPLE.json` with your actual session file. Keep this Terminal open.
   Use `--check` to validate these inputs locally without contacting VGS.
5. In the test browser, open `chrome://extensions`, enable Developer mode, choose
   **Load unpacked**, and select the `.private-extension` directory printed by the
   command. Pin **Agent Web Gateway Control Panel** from the extensions menu and open it.

After restarting the helper, click **Reload** for this extension on
`chrome://extensions` to reconnect to the new local helper. The browser's selected
session survives worker restarts. A newly installed extension starts in PAC mode.
Stop the helper with Ctrl-C when finished. An already selected route continues to
use its session; Refresh and changing sessions need the helper running.

### Load from the command line on macOS

Run the helper above first, with an active session, and leave its Terminal open.
In a second Terminal, launch **Chrome for Testing** or Chromium with the generated
directory. This example uses Chrome for Testing installed in `/Applications`:

```sh
AWG_EXTENSION_DIR="/absolute/path/to/.private-extension"
"/Applications/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing" \
  --user-data-dir="$HOME/Library/Application Support/AWG Testing/chrome-for-testing" \
  --load-extension="$AWG_EXTENSION_DIR" \
  --no-first-run
```

Use the actual browser executable path on your computer and a dedicated profile.
Close that dedicated browser before running the command again; an existing process
may ignore the new launch flags. The control panel opens automatically. A new
installation starts in PAC mode; choose **No Proxy** in the panel to turn it off.
Use the same profile directory for later launches to retain extension settings.
The VGS CA still needs to be trusted through your approved browser setup before
using reveal proxy routes.

Regular Google Chrome removed `--load-extension` in Chrome 137; see the
[Chrome team's announcement](https://groups.google.com/a/chromium.org/g/chromium-extensions/c/1-g8EFx2BBY/m/S0ET5wPjCAAJ).
For regular Chrome, load it once through `chrome://extensions` → **Developer mode**
→ **Load unpacked**, selecting the generated `.private-extension` folder containing
`manifest.json`. On macOS, **Cmd+Shift+G** in the folder chooser lets you enter the
hidden folder's full path. Keep the folder in place and keep the helper running.
After that first installation, you can launch Chrome normally from the CLI:

```sh
open -a "Google Chrome"
```

Share the clean ZIP, not the generated private directory. Each recipient runs the
helper with their own account and session before loading their generated extension.

## Recommended browser workflow

Browse through **Egress Proxy** first. When checkout is ready, add the card aliases,
create a fresh reveal session using the same egress settings, select it, and enable
VGS before loading checkout or its payment frames. Manual browser egress settings
are not automatically copied into new sessions, and session selection preserves
the current route. See [Browser proxying best practices](browser-proxying.md)
for the full sequence, PAC routing, recording and cleanup. The current installer
still requires an active saved session for initial setup and starts in PAC mode;
select **Egress Proxy** before browsing.

## Walkthrough screenshots

All screenshots use synthetic Sandbox data and local fixtures. They do not show
real credentials, a live session or merchant traffic.

**Browser Settings:** select a saved session, then choose a route. **No Proxy** turns proxying off.

![Session selection and proxy routing diagrams](../tools/vgs-proxy-controls/screenshots/control-panel.png)

**Settings:** confirm the environment and tenant; browse for your service-account file.

![Environment and local service-account settings](../tools/vgs-proxy-controls/screenshots/settings.png)

**New session:** open the form when needed and use hosted card fields or existing aliases.

![Create reveal session form using a synthetic Sandbox account](../tools/vgs-proxy-controls/screenshots/create-session.png)

**Diagnostics:** inspect the actual PAC script and sensitive-HAR export setting,
or expand **Connect an assistant with MCP** for its local client configuration.

![PAC file and HAR export details](../tools/vgs-proxy-controls/screenshots/diagnostics.png)

**Agent Web Gateway Config:** inspect destinations and adapters. Each adapter
contains its functions and connected destinations; destination details show the
function inputs. This panel is read-only.

![Adapter functions and connected destinations](../tools/vgs-proxy-controls/screenshots/gateway-config.png)

## Use

### Fill the stand-in card

The panel fills the selected session's stand-in card into checkout card fields, so
you do not copy and paste it. It fills the stand-in card number and the stand-in
security code. It does not fill an expiry date or a cardholder name, because the
panel does not hold them; enter those yourself.

**Fill the stand-in card automatically**, next to the session aliases in Browser
Settings, is on by default. Start the kit with `--no-autofill` (or set
`AWG_AUTOFILL=off`) to make it off by default; the toggle you set wins. While it is
on, a card field is filled when all of these hold:

- you have clicked or typed on that tab's page;
- the browser's route goes through the session (PAC or session proxy, or a cloud
  browser's own route); otherwise the panel says the browser is not routed through
  the session;
- the field is one a person can see: shown, not transparent, at least 10 by 10
  pixels, on screen (not scrolled away, clipped or covered, where the browser can
  tell), in the tab in front. It is filled when it becomes visible, not when the page
  loads.

**Fill card** fills the card fields of the web tab you used last, once, even while
the toggle is off and in any route; it skips the screen and click checks, not the
size and visibility ones. A line under them says what happened, for example "Filled
the card number and security code on HOST" or "No card field found on HOST".

It fills only an empty card field. A field it filled is updated when you switch to a
new session, so the new stand-ins replace the old ones, also when the page has added
spaces to the number. When you type or paste into a filled field, your input
replaces the stand-in and the field stays yours. It never touches other fields,
never clicks, never submits and never sends key presses. It fills nothing without
an active card session; a browsing (text) session has no card to fill. If the local
helper does not answer, it tries again after about half a minute.

Not filled: an expiry date or cardholder name; a card number split across several
boxes; a security code in a password-type field; fields inside a shadow root; fields
in `about:blank`, `srcdoc` or `blob:` frames. Fields that react only to key presses
may not accept the value (not yet verified).

Limit: a page you have used that shows a visible card field receives the session's
stand-in, and can read it. A stand-in is useless outside the session's proxy and
allowed hosts, and no real card number ever reaches the panel.

### Automatic test recording

In the **Recording** tab, enter a merchant address and click **Start test**.
The helper attaches its recorder before opening the address in a new tab. Use
**Find tabs** to select an existing tab instead; leave the address blank to start
recording without reloading it. Redirects and requests from payment frames remain
in the same HAR without opening DevTools or enabling its Preserve log checkbox.

The panel shows recording progress and **Stop and save HAR**. Closing the test tab
also saves automatically. Closing only the panel leaves recording active. HARs
are checkpointed every five seconds to the private `test-captures` directory next
to the sessions directory; `--captures-directory` overrides it. Files use mode
0600 and the directory 0700. Failed/in-flight requests, unavailable bodies and
capture limits are reported. An abrupt helper exit may leave an incomplete checkpoint.

Install `requirements-recording.txt` into the helper's Python environment. Launch
the dedicated testing browser with local debugging as described in [the MCP guide](mcp.md#2-launch-a-dedicated-browser-with-local-debugging).
The panel recorder discovers the debugging port from `--capture-profile` when provided,
otherwise it uses `http://127.0.0.1:9222`; pass
`--recording-browser-url` to the helper for another loopback port. No MCP client,
`--enable-mcp`, gateway-write access, or additional service-account scopes are
required. If the browser cannot be reached, no test navigation starts.

Only the selected test tab and its frames are recorded; new tabs/popups require
their own recording. Secure VGS tokenization and loopback helper requests are
excluded. Other captured headers and bodies are unredacted and may include checkout
details. Panel status never returns them. The HAR shows the browser's requests
before gateway transformations, not proof that a payment or reveal succeeded.

### Adapt to this checkout

After a recording is saved, **Adapt to this checkout** in the **Recording** tab
profiles it and drafts an adapter. The profile finds the frame that holds the card
fields and the requests that carry the session's stand-in card. The panel then
explains the result in plain words:

- **Plain card fields** posted to a host: no function is needed. The host must be
  an allowed host of the session.
- **A card in another shape**, for example spaced digits or JSON inside a field: the
  drafted function reveals those fields, and the panel lists where they are.
- **A frame that encrypts the card in the browser**: an encrypt function has to be
  written for that provider. The panel lists what is left to do and offers no
  deployment. The assistant connected over [MCP](mcp.md) can finish it.
- **No card traffic**: type the session's stand-in card into the card form while
  recording, then try again.

Drafting sends nothing to VGS. The panel also lists what a deployment would create:
guarded destinations, the function file and its SHA-256, the adapter and each
binding's host, method and path. Function source, request bodies and stand-in values
are never shown.

**Deploy to Sandbox** appears only when adaptation is on (the default for
`./awg start` and `./awg adapt` in Sandbox; `--review` deploys only from this
button; `./awg start --no-adapt` does not allow it), the environment is Sandbox and
the draft has no open items. Otherwise the panel says why. A confirmation
lists exactly what will be created or reused before anything is sent. If the draft
changes after you reviewed it, for example because the assistant edited it, nothing
is deployed and the panel asks you to review it again. A draft with edits made
outside the panel is marked as such. In adapt mode the assistant connected over
MCP can deploy the drafted adapter, nothing else.
**Enable the new bindings now** is off by default. The panel never submits a
payment or an order, and never reloads or retries a merchant request.

When the card goes to its own host, for example a tokenize call on a payments
host, only that host needs VGS. If the panel is not on the session PAC route, it
says so next to the result and offers **Use the session PAC route**. The PAC sends
the card hosts through VGS and the rest of the site directly or through the egress
proxy. The route changes only when you click it.

A running session keeps its adapter and allowed hosts. After a deployment, create
a fresh session with the new adapter and the listed hosts in **Create session**,
then reload the checkout and enter that session's stand-in card. Deployment shows
that the resources exist in Sandbox, not that the gateway or the merchant accepts
the card. Test the checkout through the new session before relying on it.

### Automatic adaptation

Automatic adaptation is on by default in Sandbox: a plain `./awg start` runs it,
with no extra command. To turn it off, start with `./awg start --no-adapt` (or set
`AWG_ADAPT=off`). `./awg start --review` keeps the recording but deploys only from
the **Deploy to Sandbox** button. `./awg adapt` is the same as `./awg start`, plus
the MCP companion for a coding assistant. If the checkout already has an adapter,
nothing new is deployed.

While it is on, a line above every view of the panel says **Automatic adaptation
is on: watching this browser for checkouts**, with **Pause** (or **Resume** while
paused) and the latest result. Anything it deploys goes to the Sandbox tenant;
nothing is submitted. The **Recording** tab shows the same and more detail.

If the line says **on, but not watching yet**, it gives the reason: for example
the browser is not reachable yet, the panel has not reported a session, or the
selected session has no card stand-in. **No web page is open in this browser yet**
means the recorder is attached but has no web page to watch. **Latest:** shows the
newest check, including "type the session's stand-in card", "waiting for the
security code" and errors, not only final results. When a card number that is not
the session's stand-in was sent, the panel says so and names the host: enter the
stand-in card shown in Browser Settings instead.

The helper also writes one line to its private log whenever the recorder's state
or result changes: the time, the state and reason, the recording ID, counts of
requests, request bodies, hosts, frames and pages, and the result and its message.
It never writes request bodies, stand-ins or proxy details.

Results you may see:

- **An adapter that already existed for this checkout is used. Nothing new was
  deployed.** The tenant already had a matching adapter, and the fresh session uses it.
- **VGS revealed the card on N request(s) in this session**, or **VGS refused N
  request(s)**: what the gateway reports for the adapted session after you reload the
  checkout and enter its stand-in card. A refusal names a problem to check, for
  example a host the session does not allow.
- **No reveal in this session yet. New bindings can take up to two minutes to reach
  the proxy.** Wait, then try the checkout again.
- **Ready: this checkout already has an adapter.** Good news: nothing needed to change.

No address is needed: from the start, the kit
records whatever this dedicated browser loads, in every tab and popup, for the
session selected in the panel. Browse to any checkout and pay with the session's
stand-in card. The panel tab does not need to be in front: the extension runs
automatic mode in the background. Selecting another session, by hand or
automatically, finishes the current recording and starts a new one for that
session.

Each checkout is judged on its own recording. After a final result, the recording
is saved, because it held card traffic, so **Adapt to this checkout** and the MCP
tools can use it, and a new recording starts. A recording that reaches its size
limit or about ten minutes without card traffic is discarded and replaced:
recordings without card traffic are never written to disk. One that reaches its
size limit while waiting for the rest of the card is saved and decided as a
finished recording. The last final result stays visible after a new recording
starts.

**Pause watching** stops recording until you choose **Resume watching**; a pause
lasts across new recordings and extension restarts. A pause also stops an
automatic check that is running, before its next change in Sandbox. A result that
completes anyway is shown, but its session is not selected for you. Follow
recordings do not keep the bodies of images, fonts, media and stylesheets. While watching, the
single-tab **Start test** is unavailable. Pause first to run one; resume after
saving it. Follow mode records only this dedicated browser, and only while the
kit runs with adaptation on (`./awg start` or `./awg adapt` in Sandbox, without
`--no-adapt` or `--review`).

While a recording
runs, the helper checks newly finished requests that have a body. When the
stand-in card appears, it drafts the adapter, deploys it to Sandbox with its
bindings enabled, and creates a fresh session. If the card number and security
code travel in separate requests, the panel says it is waiting for the second one
before adapting. The panel selects that session and
says which host was adapted. Reload the checkout and enter the new session's
stand-in card: stand-ins belong to one session. If the adapter was deployed but
the session could not be created, the panel names the adapter and hosts to choose
in **Create session**. Automatic mode handles plain and
revealed card fields only. A frame that encrypts the card is reported with what
is left to do for the assistant connected over MCP. Nothing is deployed for it.

When the evidence is not clear enough to decide alone, for example when more than
one host received the card, the request did not come from the card frame or a
frame related to it (a sibling frame of the same provider, or the page holding the
provider's frame), or the host is a known analytics or session-replay service,
nothing is deployed and the panel points to **Adapt to this checkout** for review.
A deployment attempt that stops is reported and never retried.

An automatic check that fails never stops or changes the recording. Each recording
is adapted at most once. A repeated check reports that nothing changed. Automatic
mode is available only in Sandbox and never submits a payment.

### Cloud browsers (Kernel and Browserbase)

Automatic adaptation also works when the kit browser is a Kernel or Browserbase
cloud browser. The helper still runs on your computer. It records the cloud
browser through that browser's DevTools connection, whose address the kit keeps
in a private file. The address controls the browser, so the panel, the helper's
status and the saved recordings never show it. Until the cloud browser is ready,
the panel says so and keeps trying.

A cloud browser cannot switch to another session from the panel. When a checkout
is adapted, the panel does not select the fresh session. It says that the cloud
browser is restarting on the new session, and the kit restarts it in the terminal.
Open the new live-view link printed in the terminal, go back to the checkout and
enter the new session's stand-in card. Nothing is submitted for you; whether the
payment is accepted is shown only by the checkout itself.

Kernel's panel reaches the helper through the kit's SSH tunnel; Browserbase's
panel reaches it through the kit's relay over the DevTools connection. Pause and
resume work the same way in both. Browser Use Cloud is unchanged.

The kit announces an adaptation only after it has saved that checkout's recording,
or after 30 seconds at most, so the restart does not lose it. If the cloud browser
refuses the recorder's connection, the kit waits longer between attempts, up to a
minute, and tries again at once when the browser is restarted.

Not yet confirmed with each provider:

- Whether the provider accepts the recorder as one more DevTools client next to
  the kit's own connections and any agent you connect.
- How long a new tab or popup waits at its start. The recorder attaches to each new
  tab and lets it continue over the provider's connection, so every new tab waits
  for at least one round trip to your computer.
- How quickly request and response bodies arrive over the provider's connection.

To record a selected tab for Claude or another assistant, follow [MCP setup](mcp.md).
Start the helper with `--enable-mcp` and launch the dedicated browser with local
debugging. This exposes unredacted captured headers/bodies through explicit MCP
tools. Optional gateway writes require `--mcp-write` and the configured account's
permissions. MCP does not switch proxy routes or submit a checkout automatically.

**Available sessions** lists active sessions from the account. Click **Refresh**
to include sessions created after opening the browser. Entries without locally
saved credentials or a compatible CA explain why activation is unavailable. You can
select an entry to inspect its details; **Use selected session** is enabled only for
a usable session. A current expired session remains visible.

Choose an entry, then click **Use selected session**. The current PAC / VGS /
egress / direct mode is kept. Switching briefly blocks routing and resets cached
authentication for the proxy endpoints so Chrome uses the new session's credentials.
Merchant cookies, tabs and history are preserved. Switching to a session without
custom egress is refused while Egress Proxy mode is selected unless a manual proxy is configured. An interrupted
switch stays blocked until you explicitly choose a route.

Session aliases are specific to the session: re-enter the newly selected session's
session aliases in existing checkout forms. The extension does not fill checkout forms or submit orders/payments. Reload pages after switching;
requests already running may finish on their previous route.

**Proxy Settings** shows four horizontal flow diagrams. Expand **Egress proxy settings**
to choose the session configuration or enter an HTTP/HTTPS hostname, port, and
optional username/password. Save first, then choose **Egress Proxy**. Saving while
already in that mode applies the change immediately. Manual settings persist in
this browser and across session changes. Saved credentials are never returned to
the page; leave both fields empty to retain them for the same endpoint, or turn
off Proxy authentication to remove them. Manual settings only affect Egress Proxy
mode; PAC and VGS Proxy retain their session's egress. The actual PAC script is
authoritative for destination routing.

**Diagnostics → View actual PAC file → Load PAC script** retrieves and displays the actual routing
script, with a fetch timestamp. The displayed PAC source omits its private signature.
PAC means Proxy Auto-Configuration; it chooses routes by host and does not detect
checkout. For checkout-only VGS routing, choose Egress Proxy while browsing, then
VGS Proxy before opening checkout.

## Certificates

**Download CA** in Proxy Settings follows the active browser session. The download
inside Session aliases follows the selected session, which may not yet be active.
Install and trust the certificate through your operating system; the extension does
not change trust. On macOS, the helper checks existing local SSL trust when a session
uses a different CA. On other systems, start a helper/browser configured for that CA.
The extension preserves the proxy host and supported port returned by the session API.

## Environment profiles

The main view contains session selection and Proxy Settings. Open **Settings**
for the environment and service-account file; **Diagnostics** contains HAR and PAC details.

In Settings, choose the environment, enter the full local path to a credentials
file, and click **Connect account**. `~/` paths are supported. The helper reads the
file locally, verifies authentication and session-read access, and remembers the
path in a private `.proxy-controls-accounts.json` beside its sessions directory.
No restart or browser reload is needed. The file contents never enter the extension.
Failure keeps the previously connected account; changing accounts keeps the current
browser route/session. New accounts receive separate session-storage directories.

Use `./awg setup` from the dev kit to create Sandbox credentials in
`~/.vgs/awg/sandbox/sandbox.env`, then refresh **Saved credentials** and connect.
The extension only selects and connects existing accounts; provisioning is handled
by the setup script.

Supported formats are the dashboard's downloaded `clientId="…"` / `clientSecret="…"`
text file, CLI `kind: ServiceAccount` YAML/JSON (with `data.clientId`,
`data.clientSecret`, and `data.vaults`), `VGS_CLIENT_ID` / `VGS_CLIENT_SECRET` environment files, and JSON using
`client_id` / `client_secret` (or the corresponding camelCase/environment keys).
The tenant is detected automatically from the file or the authenticated account’s
`vgs.io/vault-id` token annotation. Tenant discovery uses this metadata locally;
there is no account API or tenant-list lookup. If the metadata is missing, connect
a tenant-scoped account or its CLI credentials export. No extra permission is needed.
A single tenant connects immediately. Several tenants show a selector; no tenant ID
needs to be typed. The chosen tenant must pass session-read authorization before it
is saved. JSON API creation responses using `data.attributes.client_id` /
`client_secret` are also accepted. API/auth domains follow the selected environment automatically;
explicit environment or endpoint values in a file must match it.

**New session…** opens account setup when the environment is unconfigured or lacks
creation permission, with a visible explanation. Connect an account granting
`reveal-sessions:read` and `reveal-sessions:write`, then return to Browser Settings and open
the form. **Add card** opens VGS Collect hosted card-number and security-code fields, authorized by the account connected in Settings. It uses Collect’s card-creation API with `cards:write` / `cards:create`, or `aliases:write` for an account without a card scope; no Terminal tokenizer is required.

API and authentication domains follow the selected environment. The session's signed
PAC URL and proxy credentials come from its original response and are never
rewritten by changing a domain suffix. See the
[VGS API reference](https://docs.verygoodsecurity.com/cmp/developer-resources/api).

Supply matching credentials, session and session directory with `--environment
sandbox` or `--environment live`. Explicit endpoint values in a credentials file
must match that environment; mismatches are rejected before authentication.

For more than one environment, copy `environments.example.json` to a private
location, replace its paths, and pass `--profiles-file /path/to/environments.json`.
Include only **additional** environments (omit the startup environment). Each
profile needs `credentials_file` and a distinct `sessions_directory`; `egress_file`
and `tokenizer_socket` enable creation. Use absolute paths and chmod 600. An app
launcher may instead load this mapping under `environments` in its private
`.proxy-controls.json`. There is no fallback to another environment's credentials,
tokenizer, egress profile, or session directory.

The choice persists across worker restarts. Selecting an unconfigured environment
shows account setup guidance without making remote requests. Changing the
setting updates the list and creation context; the browser keeps its current
session and route until **Use selected session**. The panel identifies that session's
environment, including when it differs from the setting. Sessions requiring another
CA require matching local SSL trust on macOS, or a new helper/browser configured for that CA on other systems. PAC inspection uses the browser's
current session even while another environment is selected in Settings.

Use the same `--environment` with the private tokenizer. Its socket protocol
checks both environment and tenant before accepting aliases.

## Gateway configuration

**Agent Web Gateway Config** follows the dashboard hierarchy: **Destinations** and
**Adapters**. The adapter registry opens each adapter's **Functions** and
**Connected destinations**, grouped by host. Open a function to inspect its code and
inputs; open a destination to inspect its conditions and input mappings. Breadcrumbs
return to the adapter. **Default** contains the review queue and destination policy.
There are no standalone Functions or Connections tabs. This view is read-only and
refreshes while visible; it never approves guarded destinations automatically.

## Create sessions

The **New session…** control opens a dashboard-style creation view on demand,
with **Cards and aliases**, a searchable **Adapter** selector, **Allowed hosts**,
**Allowed client addresses**, and **Egress proxy** settings. Cancel returns to
Browser Settings. Creation never automatically switches this browser to the new session.

**Add card** uses VGS Collect and the connected service account to add both aliases to the
form. **Add alias** accepts existing `tok_sandbox_…` (Sandbox) or `tok_live_…`
(Live) aliases. Each row specifies its format, storage, and applicable BIN/length.
Card number and security code aliases must be paired: PAN is PERSISTENT; CVC is
VOLATILE. Text aliases are also supported. Card inputs stay inside VGS-hosted frames; the panel receives aliases and validation metadata.

Choose **Automatic** for destination bindings, or select an available registered
or tenant adapter. The helper verifies the selected adapter before creating a
session. Exact hosts and client IPs/CIDRs are optional. Adapters requiring extra
context still need their specialized workflow.

When the app loads an egress profile, the creation form shows **Saved proxy** and the
helper supplies its saved endpoint and credentials. Host inputs and route diagrams contain no example hostnames. Its private JSON has `scheme` (`http` or
`https`), `hostname`, integer `port`, `username`, and `password`; keep it outside
the package with mode 0600. Without a loaded profile, the form supports explicit
**None**, a saved proxy, or **Add a new proxy…**. Give each proxy a local name; its credentials remain in the helper’s private `.proxy-controls-egress.json` file. You can also save the current browser egress for reuse. Existing sessions keep their original egress.

The included private tokenizer remains available for CLI workflows (it is optional for the control panel):

```sh
python3 private-card-tokenizer.py --environment sandbox --credentials-file /path/to/sandbox.env \
  --socket /path/to/private/card.sock --method cards
```

Card inputs are hidden Terminal prompts and stay in the tokenizer’s memory for up
to 12 hours or until Ctrl-C. The `cards` method uses POST /cards and requires both
returned aliases. `--method aliases` explicitly uses the tenant’s selected Vault
API and requires `aliases:write`. It tokenizes PAN as PERSISTENT and CVC as VOLATILE.
No raw card values are accepted by the local helper or saved by the tokenizer.
Existing approved-card socket helpers using this protocol are also supported;
use your organization’s approved tokenizer where required.

Creating saves the one-time response and matching request privately (0600), then
returns to **Browser Settings**, selects the new entry for inspection, and shows a
success notice and copyable session aliases under **Session aliases**. **Session settings**
includes expiry, destination and client restrictions, adapter, proxy endpoints, and
a CA download. These details load from the saved creation response when reopening
the panel, so session aliases are available later too. The badge distinguishes the
selected entry from the active browser session. Click **Use selected session** to switch.
The selected route stays unchanged. Creation uses an asynchronous operation ID
and persistent journal: retries cannot duplicate the same POST. After an uncertain
network result, check the list and local files before starting a new request.
A helper interruption is reported as uncertain, never automatically retried.

`--slot-file` optionally coordinates session creation with an existing local test
lock. The helper also accepts private defaults from `.proxy-controls.json` beside
its source: `egress_file`, `tokenizer_socket`, `slot_file`, and `capture_profile`.
Never include that private file or `.proxy-controls-accounts.json` in a distributed package.

## Sensitive HAR and browser startup

`capture_preferences.py` can seed **Allow to generate HAR with sensitive data** and
**Keep log** in a fresh browser profile before its first launch; it refuses to
overwrite existing preferences. A browser launcher has to call it. No launcher in
this repository does, including the one `./awg start` uses. The panel shows
the setting read from `--capture-profile` when provided. For another existing
browser, enable DevTools → Settings → Network → Allow to generate HAR with sensitive
data once. Chromium extensions cannot change DevTools preferences directly.

In Network, select **Export HAR (with sensitive data)**. Merely enabling the
setting adds the export choice; it does not start recording. To record without
DevTools, use the panel's **Recording** tab (see [Automatic test recording](#automatic-test-recording)).
HAR files can contain credentials, cookies, and request/response data; keep them
private. The packaged standalone helper does not include or launch CloakBrowser.

The toolbar button opens or focuses the full control-panel tab. Layout adapts
to narrow windows.

## Share this package

Share the original `vgs-agent-web-gateway-control-panel-1.10.0.zip`, or rebuild it using the included
`build-package.py`. The builder uses a fixed allowlist and produces a clean ZIP.

**Never share `.private-extension`, a loaded browser profile, your environment
file, or saved session/request JSON files.** The generated extension contains your
session's proxy credentials and signed PAC URL. Do not export the installed
extension with Chrome's “Pack extension” button. Each recipient generates their
own private extension using the steps above.

The account API credentials remain in the local helper. Its HTTP interface binds
only to `127.0.0.1`, requires a random access token, rejects website origins, and
supports narrowly defined account-status, session/PAC reads, and journaled session creation. It does not expose a general-purpose
API proxy. Public UI messages omit credentials and signed PAC URLs.

## Troubleshooting

- **No usable sessions:** create a fresh session through your approved workflow,
  save its creation response and matching request in `--sessions-dir`, then Refresh.
- **Proxy credentials not saved:** GET/list API responses are insufficient; use the
  original creation response. Credentials are returned only at creation.
- **Missing saved egress credentials:** put the matching `.request.json` beside the
  response. Do not substitute a different proxy's credentials.
- **Could not refresh:** keep the helper running, confirm the service account's selected-environment
  access, then Refresh. After a helper restart, reload the extension first.
- **Different session CA:** use a fresh browser configured for that session's CA.
- **Session expired:** select a fresh available session. Expiry does not prove that
  a backing CVC alias is still available; use fresh aliases for new checkout tests.

## Inline card entry

Connect your service-account file in Settings, open **New session → Add card**, and enter the card number and security code in the VGS-hosted fields. Choose **Create aliases**, then create the session. PAN uses persistent UUID aliases; CVC uses volatile UUID aliases. The card is not charged. Expiry appears when using the card-creation API. The direct alias flow does not require it.

Card lengths default to 16/3 and adjust to 15/4 for Amex or 14/3 for Diners Club. For other lengths, expand **Card lengths**. Collect validates the number of digits inside the hosted fields before submission, so the session aliases match.

Service-account secrets stay in the helper. Collect receives a transient access token with that account’s existing permissions; the extension does not persist it. It never receives raw PAN/CVC values. A failed or incomplete alias response is rejected. The terminal tokenizer remains available for automated CLI workflows. See [COLLECT-SDK.md](../tools/vgs-proxy-controls/COLLECT-SDK.md) for bundled SDK sources.

Recordings made from the panel's **Recording** tab use `capture_preferences.har_recording_filter()` to exclude VGS Collect, Vault/Cards API, and loopback helper traffic. Card values are visible inside the hosted fields; screen/video captures can include them. This filter applies to panel recordings; a manually exported DevTools HAR is controlled by DevTools.

An account with a card scope uses Collect’s Cards API. An account with only `aliases:write` creates fresh PAN/CVC aliases directly. If the Cards API answers `403` to an account that has the card scope, the refusal is about the tenant (for example, it has no payment account), so the form opens again for the alias API when the account also has `aliases:write`. The hosted fields cannot be read back, so the card is entered once more; a test card is filled in again. Later cards for that tenant go straight to the alias API until the panel is reloaded. A card stored this way has no card ID, so it is not listed under **Saved cards**. If the Cards API returns an existing card without a fresh CVC alias, the panel rejects the incomplete result and the card is not added.

A card created through the Cards API is saved by the local helper in `.proxy-controls-cards.json`, next to the sessions directory, readable only by you. The file holds the card ID, the card number alias, the BIN, the last four digits and the two lengths; it never holds a card number or a security code. **Add card** lists these under **Saved cards**. Choosing one shows only the security-code field and calls Collect’s `updateCard` (`cards:update` or `cards:write`) to get a fresh CVC alias for the saved card. **Forget this card** removes it from the file; it does not delete the card in VGS. Existing CVC aliases are never silently reused.

The [capture review workflow](../tools/vgs-proxy-controls/REPAIRS.md) describes how to inspect HAR evidence and validate destination or adapter changes. Automatic destination repair is unavailable in customer environments; use explicitly authorized gateway operations after validation.

## Use with a coding assistant

Give your assistant this repository and the following setup request:

> Help me install the Agent Web Gateway Control Panel using the repository's
> browser walkthrough. Check my Python and browser versions, use my local Sandbox
> credentials and original saved session response, and create a dedicated browser
> profile. Keep credential contents out of chat and source control. Start the helper,
> launch the browser, and help me verify the tenant, selected session, and proxy route.
> Follow Browser proxying best practices: browse through Egress Proxy, then add the
> card and create a fresh payment reveal session with the same egress near checkout.
> Do not submit a merchant payment.

The assistant needs access to your computer to execute those steps. The repository
and extension alone do not grant it browser control or access to HAR recordings.


Connect the assistant to captures and gateway tools with the [MCP companion guide](mcp.md).
