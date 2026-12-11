# Use a Kernel cloud browser

`./awg start` opens CloakBrowser on your machine. `./awg kernel` is an alternative for teams that run their agents on [Kernel](https://kernel.sh): the browser runs in Kernel's cloud and its traffic passes through your reveal session. No browser or Docker is needed locally; the kit uses `curl`, `jq` and `uv`, plus Kernel's CLI and `websocat` for the tunnel described below.

> Run against Kernel's service: the browser started on the session's proxy, and the Control Panel loaded, opened, and connected to the local helper through the tunnel, showing the tenant, the session and its aliases. A full checkout has not been exercised there yet.

## What you need

- Sandbox credentials from `./awg setup`.
- A Kernel account on the Start-Up or Enterprise plan, and an API key. Kernel requires one of those plans for custom proxies, and bills browser usage to the account.

## Run it

```sh
./awg kernel https://<the site to test>/
```

The first run asks for your Kernel API key and saves it in `~/.vgs/awg/sandbox/kernel-key`, readable only by you. Later runs use the saved key. A key in `KERNEL_API_KEY` is used instead and saved the same way. To replace the saved key, run `./awg kernel-login`.

The command:

1. Creates or reuses a reveal session with the VGS test card, the same way `./awg start` does.
2. Registers that session with Kernel as a [custom proxy](https://www.kernel.sh/docs/proxies/custom), including the session's certificate authority so the browser trusts pages re-signed by VGS.
3. Starts the Control Panel's helper on your machine and uploads the Control Panel extension to Kernel. If Kernel does not accept it, the command says so and continues without the panel.
4. Starts a Kernel browser that uses the proxy and loads the panel and prints its live view link, along with Kernel's browser session ID and proxy ID in case you need Kernel support.
5. Opens [Kernel's SSH tunnel](https://www.kernel.sh/docs/browsers/ssh) so the panel in the cloud browser reaches the helper on your machine. The helper holds your service-account credentials, and they stay local. The tunnel needs Kernel's CLI and `websocat`; the command installs them with Homebrew on first use. Without them, or with `AWG_KERNEL_TUNNEL=0`, the panel shows only the session and route switching.
6. Removes the browser, the panel and the proxy entry, and stops the helper and tunnel, when you press Enter. Without a terminal, it runs until the browser closes after 30 minutes idle.

Type the session's stand-ins into the payment form, as in any other session. Read them with `./awg session` output or the Control Panel.

## What is different from `./awg start`

| | `./awg start` | `./awg kernel` |
|---|---|---|
| Browser | CloakBrowser on your machine | Kernel's cloud, viewed through a link |
| Needs | CloakBrowser license key | Kernel API key |
| Also installed | CloakBrowser | Kernel's CLI and `websocat` |
| Control Panel | Loaded, with the local helper | Loaded and opened in a tab, with the local helper reached through Kernel's SSH tunnel |
| Session details, aliases and route switching | In the panel | In the panel |
| Creating sessions, adding cards, scopes, gateway views | In the panel | In the panel, through the tunnel |
| Recording | In the panel | Not verified in a Kernel browser |
| Automatic adaptation | On in Sandbox | On in Sandbox when the tunnel tools are installed; the browser is restarted on the adapted session. Not verified yet. See [Automatic adaptation](#automatic-adaptation) |

To give the browser an egress proxy, start it with the name of a proxy saved in the Control Panel: `AWG_EGRESS="My proxy" ./awg kernel`. See [Egress proxy](browserbase.md#egress-proxy).

## Card autofill

The Control Panel fills the session's stand-in card number and security code into checkout forms in the Kernel browser. It never submits. If your agent types the card itself, start with `./awg kernel --no-autofill [url]` (or `AWG_AUTOFILL=off`), with or without `--no-adapt`. The default reaches the panel through the local helper: without Kernel's CLI and `websocat` the launcher says it cannot preset it, and you turn autofill off with the panel's toggle.

## Automatic adaptation

In Sandbox, `./awg kernel` adapts checkouts automatically, as `./awg start` does. The local helper attaches a recorder to the Kernel browser. When you reach a checkout whose card fields sit in a payment frame, the helper drafts an adapter, deploys it to your Sandbox tenant, and creates a new session that uses it. The launcher then closes the Kernel browser and starts a new one on that session, at the same starting page, and prints the new live view link and Kernel browser ID. Nothing is submitted. Pause adaptation in the Control Panel.

- `./awg kernel --no-adapt [url]` or `AWG_ADAPT=off ./awg kernel` turns it off for the run. Use it when nothing may change in the tenant.
- `./awg kernel --review [url]` records and proposes an adapter, but deploys nothing until you approve it in the Control Panel. The browser is not restarted.
- Options go before the url. Outside Sandbox, nothing is adapted.

Limits:

- The new browser starts empty. The cart, cookies, sign-ins and any agent connected to the old browser are lost, and the live view link and Kernel browser ID change. Connect your agent again with the new details.
- New bindings can take up to two minutes to take effect: wait until then before entering the card again. The Control Panel shows the reveal count for the session. The restart does not wait for them, so the new browser is often up first; a card entered too soon goes out with its stand-ins unrevealed and is declined.
- The launcher restarts the browser at most 3 times in a run. After that it says so, and you run `./awg kernel` again to use the newer session.
- Run from a terminal, the command does not ask Kernel whether the browser is still open (as before automatic adaptation): a browser Kernel closed is noticed only when you press Enter.
- The recorder is one more DevTools client on the Kernel browser, alongside any agent you connect.
- Adaptation needs Kernel's CLI and `websocat`, because the recorder runs in the local helper reached through the tunnel. Without them, the launcher says adaptation is off for the run. If Kernel's response has no DevTools address for the recorder, it says adaptation is unavailable for the run and continues without it.
- The DevTools address (`cdp_ws_url` in Kernel's response) carries an access token and controls the browser. The launcher writes it to a private file (mode 600) in the kit's state folder, never to a command line, the output or the helper log, and removes it when the browser closes.
- This has not been verified in a Sandbox run with Kernel yet.

## What Kernel receives

The session's proxy address, proxy username and password, and certificate authority are sent to Kernel's API, both as the proxy definition and inside the uploaded panel, and the browser's traffic runs in Kernel's cloud. The live view link controls the browser, so keep it private. Use Sandbox and the public test card only. Your VGS client secret is never sent to Kernel: the helper that holds it runs on your machine. The panel in the Kernel browser can call that helper through the tunnel while the command runs, and adding a card there uses a short-lived VGS access token in the browser.

## If it fails

| Output | Meaning |
|---|---|
| `KERNEL_API_KEY is not set and no Kernel API key is saved` | The command had no terminal to ask in. Run `./awg kernel-login` in your own terminal once. |
| `Kernel answered HTTP 401` | Kernel did not accept the key. Save a new one with `./awg kernel-login`. |
| `Kernel did not create the proxy` | Kernel rejected the proxy definition; the line above it has Kernel's reason. |
| `insufficient_plan` | Custom proxies need Kernel's Start-Up or Enterprise plan. Upgrade the Kernel account. |
| Pages fail to load in the Kernel browser | The session expired, or Kernel cannot reach the session's proxy host and port. |
