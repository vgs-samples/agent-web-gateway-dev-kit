# Agent Web Gateway Control Panel source

This directory contains the Chromium extension, local helper, and their tests.

The user guides are in `docs/`:

- [Control Panel: install, create sessions, record traffic, and troubleshoot](../../docs/control-panel.md)
- [MCP companion: connect an assistant to captures and gateway tools](../../docs/mcp.md)
- [Browser proxying: egress, PAC routing, and checkout timing](../../docs/browser-proxying.md)

The MCP companion's agentic adapter tools are split into three modules:
`checkout_profile.py` profiles a finished capture's payment frame and card
requests, `adapter_draft.py` drafts an adapter from that profile using
`adapter_templates/`, and `adapter_deploy.py` deploys a draft to a Sandbox tenant
through the same journaled bridge as `gateway_write` (`mcp_gateway.py`). The helper's
`--adapter-deploy`, `--auto-adapt` and `--auto-follow` switches (set by `./awg start` in Sandbox
unless `--no-adapt`, and by `./awg adapt`;
`--auto-follow` watches every tab, popup and navigation of the kit browser instead of one
test address, and recordings without card traffic are discarded) allow only these
adapter steps, from the panel and the MCP adapter tools; generic `gateway_write`
access still needs `--mcp-write`. For `./awg kernel` and `./awg browserbase`,
`--recording-connect-file PATH` (instead of `--recording-browser-url`) names a
private file holding the cloud browser's DevTools address, read at each recorder
attach and never printed, and `--adapt-relaunch` (requires `--auto-adapt`) prints
`AWG_ADAPTED_SESSION=<session id>` to the helper log after `adapted`, so the
launcher restarts the cloud browser on that session. See
[Adapt to an unknown checkout frame](../../docs/mcp.md#6-adapt-to-an-unknown-checkout-frame).

The panel fills the session's stand-in card into checkout forms by default and never
submits. The helper's `--no-card-autofill` switch sets the panel's toggle to off at
start (the status reports it as `cardAutofillDefault`); the launcher passes it for
`--no-autofill`, `AWG_AUTOFILL=off`, text sessions and `./awg browser-use` (unless
`AWG_AUTOFILL=on`). A helper whose CatalogServer does not accept it refuses to start.

The downloadable package includes the same guides under `docs/`. The package
builder copies them from the repository and adjusts links for the archive.

## Developer checks

`node --test test_session_proxy_extension.mjs` runs offline worker tests.
`python3 -m unittest discover -p 'test_*.py'` tests catalog filtering and localhost
authentication with synthetic fixtures. `test_session_proxy_browser.py` additionally
needs Playwright and a Chrome for Testing executable; it verifies real proxy routing,
session changes at the same endpoint, merchant-cookie preservation, worker restarts,
and exact PAC display using local fixtures only.

Run these commands from this directory. To build the public source package:

```sh
python3 build-package.py
```

The builder uses a fixed file list and checks it for private artifacts. Keep
credentials, generated extensions, sessions, and captures outside the repository.
