# Instructions for AI coding agents

Help the developer set up and use the VGS Agent Web Gateway dev kit. `./awg` wraps setup, test sessions, the Control Panel helper, and the browser. Read [docs/setup.md](docs/setup.md) for the actual bootstrap behavior and validation limits.

## Set it up

1. Run `./awg test` for offline setup, helper, and extension coverage. Runtime/package downloads may be needed; test fixtures send nothing to VGS.
2. Run `./awg setup`. It installs its own VGS CLI on a prebuilt Python from `uv`, runs `vgs login`, discovers organizations, and asks which organization to use. The developer completes browser authentication. Never ask for a client ID or secret in chat.
   - Confirm only the organization. If the developer already chose it in this conversation, pass `--organization AC…`; do not ask again.
   - Setup automatically selects an existing Sandbox tenant in that organization, preferring one whose Cards API can store cards, creates a tenant-scoped service account with the CLI, stores the output privately, and checks authentication and Agent Web Gateway read access. It never selects Live. An explicit `--tenant tnt…` may override the documented selection rule.
   - Reruns reuse saved credentials. If an earlier attempt failed or was interrupted, a plain rerun recovers or restarts it; do not edit the private setup files.
   - A documentation or code-editing task does not authorize actually provisioning an account. Test bootstrap offline when that is the task.
3. Run `./awg start` (or `./awg start https://<the site to test>/`). It creates or reuses an active test-card session, starts the helper, and opens CloakBrowser with the Control Panel and optional website tab. It runs until the browser closes, so run it in the background or the developer's terminal.
   - In Sandbox, automatic adaptation is part of `./awg start`: the browser is watched for checkouts (every tab, popup and navigation, through a local Chrome DevTools port the recorder opens), and a checkout with card traffic that has no adapter gets one deployed to the Sandbox tenant with its bindings enabled and a fresh session, without asking. A checkout that an existing adapter already covers gets a fresh session with that adapter and nothing deployed. Running `./awg start` in Sandbox is the developer's authorization for that automatic Sandbox adapter deployment from what is done in that browser. If you must not change the tenant, start with `./awg start --no-adapt` (or `AWG_ADAPT=off`); `--review` keeps the recorder and deploys only with the panel's Deploy button. It never submits or retries a payment, uses only the public test card, and never runs outside Sandbox.
   - The Control Panel fills the session's stand-in card number and security code into checkout forms in the kit browser (card autofill). It never submits: pressing pay stays with the developer or the agent. An agent that enters the card itself starts the kit with `--no-autofill` (or `AWG_AUTOFILL=off`), so it does not type into a field that is already filled. `./awg browser-use` has autofill off by default (`AWG_AUTOFILL=on` turns it on). `--no-autofill` works with `./awg start`, `./awg adapt`, `./awg kernel` and `./awg browserbase`, with or without adaptation.
   - It opens a browser window and starts a helper on a local port. If your sandbox or permission mode refuses the command or blocks either of those, do not retry or work around it: ask the developer to run `./awg start` in their own terminal (in Claude Code, by typing `! ./awg start`).
   - `uv` supplies Python for the kit, the browser and VGS CLI. Do not substitute a system or unrelated existing VGS CLI installation.
   - Nothing is compiled, so no build prerequisites are needed. If credentials, tenant enablement, or permissions fail, report the failure without exposing private CLI output.
   - If CloakBrowser needs a license key, the developer saves it locally with `./awg cloak-login`.
   - Run `./awg adapt [url]` instead when an assistant should finish what automatic adaptation cannot do alone (a frame that encrypts the card in the browser, `needs-function`). It is `./awg start`, with the same automatic adaptation, plus the MCP companion (its adapter tools only, no other gateway writes) on the recorder's Chrome DevTools address, and it prints the `mcp-client.json` to connect. The url is optional and only opens the first tab. `./awg adapt --review` records only what the developer starts and only drafts; deploy then only when the developer asks (`adapter_deploy` or the panel's Deploy button). Never outside Sandbox. Adapt mode never authorizes submitting an order or payment, nor retrying one. Client-side encryption is not generated (`needs-function`). See [the agentic adapter guide](skills/vgs-checkout-adapter/references/agentic-adapter.md).
   - If the developer's agent is built on Browser Use or Browser Harness, run `./awg browser-use` instead: the same browser and Control Panel, plus a Chrome DevTools address on `127.0.0.1:9222` for `Browser(cdp_url=…)` or `BU_CDP_URL`. Any program on the machine can drive the browser through that address. `./awg browser-use --cloud` sends the session's proxy credentials and the browser's traffic to Browser Use Cloud; use it only when the developer asks. The first run asks for the API key and saves it privately; never ask for the key in chat: if none is saved, the developer runs `./awg browser-use-login` in their own terminal. See [docs/browser-use.md](docs/browser-use.md).
4. Only if the developer asks for a Kernel browser, run `./awg kernel` (or `./awg kernel https://<the site to test>/`) instead of step 3. It creates or reuses an active test-card session, registers it with Kernel as a custom proxy, and starts a Kernel cloud browser with the Control Panel open in a tab. It runs until the browser closes, so run it in the background or the developer's terminal.
   - It needs an API key from a Kernel account on a Start-Up or Enterprise plan. The first run asks for it and saves it privately; later runs need nothing. Never ask for the key in chat: if none is saved, the developer runs `./awg kernel-login` in their own terminal.
   - It sends the session's proxy credentials and the browser's traffic to Kernel. Do not choose it on the developer's behalf, and never use it outside Sandbox.
   - Give the developer the live view link it prints, and nobody else: the link controls the browser.
   - The panel's helper runs on the developer's machine and the Kernel browser reaches it through Kernel's SSH tunnel, which needs Kernel's CLI and `websocat`. The command installs them with Homebrew; without them the panel shows only the session and route switching.
   - `insufficient_plan` means the Kernel account's plan lacks custom proxies. Report it; do not work around it. See [docs/kernel.md](docs/kernel.md).
   - In Sandbox, running `./awg kernel` also authorizes automatic Sandbox adapter deployment, as `./awg start` does (it needs the tunnel tools). After an adaptation the Kernel browser is restarted on the new session: its cart, cookies and agent connections are lost, and the live view link and browser ID change. An agent that must not change the tenant runs `./awg kernel --no-adapt`.
5. Only if the developer asks for a Browserbase browser, run `./awg browserbase` (or `./awg browserbase https://<the site to test>/`) instead of step 3. It starts a Browserbase cloud browser with the session as its external proxy and the Control Panel open in a tab, and runs until the browser closes.
   - It needs an API key from a project on Browserbase's Developer plan or higher. The first run asks for it and saves it privately; later runs need nothing. Never ask for the key in chat: if none is saved, the developer runs `./awg browserbase-login` in their own terminal. `BROWSERBASE_PROJECT_ID` is optional.
   - It sends the session's proxy credentials and the browser's traffic to Browserbase. Do not choose it on the developer's behalf, and never use it outside Sandbox.
   - Give the private live view link to the developer only. The connect address contains the API key, so use the template printed by `./awg browserbase` when giving connection instructions. See [docs/browserbase.md](docs/browserbase.md).
   - In Sandbox, running `./awg browserbase` also authorizes automatic Sandbox adapter deployment, as `./awg start` does. After an adaptation the Browserbase browser is restarted on the new session: its cart, cookies and agent connections are lost, and the live view link and session ID change. An agent that must not change the tenant runs `./awg browserbase --no-adapt`.

## If a call is refused with 403

A `403` from VGS means the service account lacks a scope. It is not an installation problem.

0. Check the scopes before debugging anything else. The Control Panel shows them under **Settings → Service account → Permissions** and prints `Scope error: … token is missing …` when the account is not correct; over MCP, `gateway_account` returns the same list as `missingScopes`. The account must have all eight scopes in [docs/setup.md](docs/setup.md#automatic-service-account-creation) in its token's `scope` claim. A scope that is only a role does not count.
1. Read the kit's own output. `./awg setup` and `./awg start` print `Note: … lacks: …` with the exact scope names, and on a Cards API `403` they say whether the account lacks `cards:create` or the refusal is about the tenant (it has no payment account). The second is not a scope problem: do not run `--force`; report the organization and tenant IDs.
2. If the output says `Stored the test card … through the alias API`, the session is complete and the browser opens. The `HTTP 403` printed under it is for reference only: it is not a failure, so do not retry, debug, or call the Cards API yourself. Report the missing scopes and continue.
3. If the kit stopped, tell the developer which scopes are missing and that `./awg setup --force` creates a new service account with every scope the kit uses. It creates an account in their organization, so run it only after they agree. Scopes cannot be added to an existing account.
4. If the note says the account "was granted … but VGS leaves them out of its access token", do not run `--force`: the account was created correctly and only VGS can fix the token. Report the scope names with the organization and tenant IDs.
5. If the new account is still missing scopes, or VGS rejects the creation, stop. The organization has not been granted those scopes, or the developer's login cannot create service accounts. Say which, and that it needs their organization administrator or VGS.

Do not work around a `403` by editing the kit, hand-writing `card.json` or `sandbox.env`, or dropping the CVC. See [missing scopes](docs/setup.md#missing-scopes).

## What success looks like

- Setup reports that Sandbox credentials authenticated and can read Agent Web Gateway resources.
- Offline tests pass. Report skipped optional tests; do not call them end-to-end validation.
- `./awg start` reports that the helper is running and opens the Control Panel.
- `./awg kernel` prints a live view link, `Control Panel: full, connected to the helper on this machine through Kernel's SSH tunnel.` and `Control Panel: open in a tab of the Kernel browser.`
- For `./awg browserbase`, the live view opens the Control Panel with an active Sandbox session. The read-only Stripe probe returns HTTP `401` with `vgs-request-id`, confirming routing without submitting a payment. See [Sandbox verification](docs/browserbase.md#verify-routing-and-the-control-panel).
- The session appears in the panel, a route can be selected, and observed requests through VGS have a `vgs-request-id` response header. Verify actual routing and transformation separately.

## Rules

- **Sandbox and public test cards only.** The wrapper stores the public VGS test card ending 1111. Never enter, request, or store a real card number in this workflow.
- **Never place an order or submit a payment** unless the developer approves that item and maximum total in this conversation.
- **Never print or share** client secrets, access tokens, session proxy credentials, PAC links, private HAR bodies, or private setup/session files.
- **Never commit** `~/.vgs/awg`, `.private-extension`, `sites.yaml`, `card.json`, `.env` files, or `runs/`. Keep an overridden `AWG_HOME` outside the repository.
- Type session stand-ins into payment forms, never raw card data or vault aliases.
- A person completes any 3-D Secure challenge or CAPTCHA. Do not bypass site controls.
- Report observed status codes, request IDs, and reveal counts. Say "unknown" when evidence does not establish the cause.
- MCP provides browser captures and gateway-resource tools. Use REST or the local panel helper for session details; do not invent MCP session tools. Keep captures private.

## Where things are

| Need | Look at |
|---|---|
| Overview and concepts | `README.md`, `docs/training/01-what-is-agent-web-gateway.md` |
| Setup and recovery | `docs/setup.md`, `./awg setup --help` |
| Other wrapper commands | `./awg --help` |
| API and errors | [official OpenAPI spec](https://openapi.gitbook.com/o/hcowjO8ckQ1K5fm3NPZH/spec/agent-web-gateway-api.yaml), `docs/reference/developer-guide.md`, `docs/reference/error-codes.md` |
| Troubleshooting | `docs/training/07-troubleshooting.md` |
| Provider adapters | `skills/vgs-checkout-adapter/SKILL.md`, `docs/training/05-adapters-and-functions.md` |
| Adapter for an unknown checkout frame (`./awg adapt`) | `skills/vgs-checkout-adapter/references/agentic-adapter.md`, `docs/mcp.md` |
| Merchant tests | `docs/training/06-testing-merchant-sites.md`, `tools/sitecheck/AGENTS.md` |
| Control Panel and MCP | `docs/control-panel.md`, `docs/mcp.md`, `docs/browser-proxying.md` |
| Kernel cloud browser (only when the developer asks for it) | `docs/kernel.md` |
| Browser Use agents and Browser Harness | `docs/browser-use.md` |
| Browserbase cloud browser (only when the developer asks for it) | `docs/browserbase.md`, `examples/browserbase/README.md` |
