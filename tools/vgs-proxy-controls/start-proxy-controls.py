#!/usr/bin/env python3
"""Run the shareable proxy controls with your own private session files."""
import sys

if sys.version_info < (3, 10):
    print('Python 3.10 or newer is required.', file=sys.stderr)
    raise SystemExit(1)

import argparse
import inspect
import json
import os
from pathlib import Path
import threading
from urllib.parse import urlsplit

from environments import EnvironmentClient, ENVIRONMENTS
from saved_accounts import default_account
from session_catalog import Catalog, CatalogServer, alive, session_config
from session_proxy_extension import write_extension


def catalog_server_options(args, connect_file, accepted):
    """The CatalogServer keywords for the switches that were given. A switch this CatalogServer does not accept
    stops the helper instead of being ignored."""
    # --auto-adapt implies the panel's deploy permission. Both are the developer's opt-in (./awg adapt).
    options = {'adapter_deploy': args.adapter_deploy or args.auto_adapt, 'auto_adapt': args.auto_adapt,
               'auto_record_url': args.auto_record_url, 'auto_follow': args.auto_follow,
               'recording_connect_file': str(connect_file) if connect_file else None,
               'adapt_relaunch': args.adapt_relaunch}
    requested = {name: value for name, value in options.items() if value}
    flags = {name: '--' + name.replace('_', '-') for name in requested}
    if args.no_card_autofill:  # The panel fills the stand-in card by default; its own toggle still applies.
        requested['card_autofill'] = False
        flags['card_autofill'] = '--no-card-autofill'
    missing = [flags[name] for name in requested if name not in accepted]
    if missing:
        raise ValueError('This helper does not support ' + ', '.join(missing) + ' yet. Update the kit.')
    return requested


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--environment', choices=list(ENVIRONMENTS), default='sandbox')
    parser.add_argument('--profiles-file', type=Path, help='Private JSON mapping of additional environment profiles')
    parser.add_argument('--session', required=True, type=Path, help='Original saved reveal-session creation response')
    parser.add_argument('--credentials-file', type=Path, help='Private service-account file; defaults to saved credentials in ~/.vgs/awg/<environment>')
    parser.add_argument('--sessions-dir', type=Path, help='Directory of RS….json creation responses and matching .request.json files')
    parser.add_argument('--output', type=Path, default=Path(__file__).resolve().parent / '.private-extension', help='Private generated extension directory')
    parser.add_argument('--exit-with-pid', type=int, help='Stop when this process is gone')
    parser.add_argument('--managed-route', action='store_true', help='Build the panel for a hosted browser that sets the session route itself and reaches this helper through a relay')
    parser.add_argument('--egress-profile', type=Path, help='Private JSON egress profile for new sessions')
    parser.add_argument('--tokenizer-socket', type=Path, help='Private card tokenizer Unix socket')
    parser.add_argument('--capture-profile', type=Path, help='Browser profile used to report sensitive-HAR preference status')
    parser.add_argument('--slot-file', type=Path, help='Optional shared session-work lock file')
    parser.add_argument('--recording-browser-url', help='Dedicated browser local debugging URL (defaults to capture profile, otherwise port 9222)')
    parser.add_argument('--captures-directory', type=Path, help='Private local folder for panel HAR recordings')
    parser.add_argument('--repair-policy', type=Path, help='Private local DEV automatic-repair policy; see REPAIRS.md')
    parser.add_argument('--enable-mcp', action='store_true', help='Enable the local MCP companion; see the MCP guide')
    parser.add_argument('--mcp-browser-url', default='http://127.0.0.1:9222', help='Dedicated browser local debugging URL')
    parser.add_argument('--mcp-directory', type=Path, default=Path(__file__).resolve().parent / '.private-mcp', help='Private MCP configuration, operation journal and captures')
    parser.add_argument('--mcp-write', action='store_true', help='Allow explicit MCP gateway writes using this account')
    parser.add_argument('--adapter-deploy', action='store_true', help='Allow the Control Panel to deploy drafted adapters in Sandbox')
    parser.add_argument('--auto-adapt', action='store_true', help='Profile recordings and deploy a drafted adapter to Sandbox automatically')
    parser.add_argument('--recording-connect-file', type=Path,
                        help='Private file holding the cloud browser\'s DevTools address, read at each recorder attach (Kernel, Browserbase)')
    parser.add_argument('--adapt-relaunch', action='store_true',
                        help='With --auto-adapt: the launcher restarts the cloud browser on an adapted session')
    parser.add_argument('--auto-follow', action='store_true',
                        help='With --auto-adapt: watch every tab, popup and navigation of the kit browser and adapt each checkout seen')
    parser.add_argument('--auto-record-url', help='With --auto-adapt: the test address whose tab the panel records without a click')
    parser.add_argument('--kit-wrapper', type=Path, help="The kit's awg script, used to create a fresh session after automatic adaptation")
    parser.add_argument('--no-card-autofill', action='store_true',
                        help='The Control Panel does not fill the session\'s stand-in card into checkout forms by default (its toggle still can)')
    parser.add_argument('--check', action='store_true', help='Validate local inputs without starting a server or contacting VGS')
    args = parser.parse_args()
    os.umask(0o077)
    session_path = args.session.expanduser().resolve()
    output = args.output.expanduser().resolve()
    server = None
    mcp_server = None
    mcp_lock = None
    connection_file = None
    try:
        credentials_file = args.credentials_file or default_account(args.environment)
        document = json.loads(session_path.read_text())
        if not alive(document['data']['attributes']):
            raise ValueError('Session expired or revoked')
        client = EnvironmentClient(credentials_file.expanduser().resolve(), args.environment)
        config = session_config(session_path, document['data']['attributes']['proxy']['ca_bundle'], args.environment, client.tenant)
        profiles = json.loads(args.profiles_file.read_text()) if args.profiles_file else None
        if args.mcp_write and not args.enable_mcp:
            raise ValueError('--mcp-write requires --enable-mcp')
        if (args.adapter_deploy or args.auto_adapt) and args.environment not in ('sandbox', 'dev'):
            raise ValueError('Adapter deployment is available only in Sandbox')
        if args.auto_record_url is not None:
            parsed = urlsplit(args.auto_record_url)
            if not args.auto_adapt or parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
                raise ValueError('--auto-record-url needs --auto-adapt and an HTTP(S) address without credentials')
        if args.auto_follow and not args.auto_adapt:
            raise ValueError('--auto-follow requires --auto-adapt')
        if args.adapt_relaunch and not args.auto_adapt:
            raise ValueError('--adapt-relaunch requires --auto-adapt')
        connect_file = None
        if args.recording_connect_file is not None:
            # The file may not exist yet (the launcher writes it once the cloud browser is created); its content
            # controls the browser, so it is never read or printed here.
            if args.recording_browser_url:
                raise ValueError('--recording-connect-file and --recording-browser-url cannot be combined')
            connect_file = args.recording_connect_file.expanduser()
            if not connect_file.is_absolute() or connect_file.is_symlink() or (connect_file.exists() and not connect_file.is_file()):
                raise ValueError('--recording-connect-file must be an absolute path to a private file')
            if not connect_file.parent.is_dir():
                raise ValueError('--recording-connect-file must be in an existing private folder')
        kit_wrapper = None
        if args.kit_wrapper is not None:
            if not args.kit_wrapper.is_absolute() or args.kit_wrapper.is_symlink() or not args.kit_wrapper.is_file():
                raise ValueError('--kit-wrapper must be the absolute path of the kit\'s awg script')
            kit_wrapper = str(args.kit_wrapper)
        if args.enable_mcp:
            from mcp_gateway import GatewayBridge, McpGatewayServer, loopback_url, runtime_lock
            from session_operations import private_json
            browser_url = loopback_url(args.mcp_browser_url)
            # Check optional dependencies before generating runtime configuration.
            from mcp.server.mcpserver import MCPServer
            import playwright.async_api
        if args.check:
            print('Local inputs valid. No network requests made.')
            return 0
        if output.exists() and any(output.iterdir()) and not (output / '.proxy-controls-generated').is_file():
            raise ValueError('Choose an empty output directory')
        catalog = Catalog(session_path, client=client, sessions_directory=args.sessions_dir or session_path.parent, egress_file=args.egress_profile,
                          tokenizer_socket=args.tokenizer_socket, capture_profile=args.capture_profile, slot_file=args.slot_file)
        server = CatalogServer(session_path, catalog=catalog, profiles=profiles,
                               recording_browser_url=args.recording_browser_url, captures_directory=args.captures_directory,
                               repair_policy=args.repair_policy,
                               **catalog_server_options(args, connect_file, inspect.signature(CatalogServer).parameters))
        if kit_wrapper:
            # Every workflow the panel builds, now or later, creates fresh sessions through ./awg session --adapter.
            for workflow in [getattr(server, 'adapt', None), *getattr(server, 'adapt_workflows', {}).values()]:
                if workflow is not None:
                    workflow.kit_wrapper = kit_wrapper
            factory = getattr(server, 'adapt_factory', None)
            if factory is not None:
                def with_wrapper(environment, factory=factory):
                    workflow = factory(environment)
                    workflow.kit_wrapper = kit_wrapper
                    return workflow
                server.adapt_factory = with_wrapper
        if args.enable_mcp:
            directory = args.mcp_directory.expanduser().resolve()
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            directory.chmod(0o700)
            mcp_lock = runtime_lock(directory)
            adapt = getattr(server, 'adapt', None)
            if adapt is None:
                from adapter_deploy import AdapterWorkflow
                adapt = AdapterWorkflow(server.registry, args.environment, server.repair.directory, kit_wrapper=kit_wrapper)
            # The adapter tools follow the panel's switches; only --mcp-write grants generic gateway writes.
            mcp_server = McpGatewayServer(GatewayBridge(server.registry, args.environment, directory, args.mcp_write,
                                                        repair=server.repair, adapt=adapt,
                                                        adapter_deploy=args.adapter_deploy or args.auto_adapt,
                                                        auto_adapt=args.auto_adapt))
            connection_file = directory / 'connection.json'
            private_json(connection_file, {**mcp_server.config, 'browserUrl': browser_url,
                         'capturesDirectory': str(server.repair.directory)})
            client_config = {'mcpServers': {'awg-testing': {'command': sys.executable,
                'args': [str(Path(__file__).resolve().parent / 'awg_mcp.py'), '--connection', str(connection_file)]}}}
            private_json(directory / 'mcp-client.json', client_config)
            server.mcp_status = {'enabled': True, 'environment': args.environment,
                'writesEnabled': args.mcp_write, 'adapterDeployEnabled': bool(args.mcp_write or args.adapter_deploy or args.auto_adapt),
                'autoAdaptEnabled': bool(args.mcp_write or args.auto_adapt), 'autoFollowEnabled': bool(args.auto_follow),
                'adaptRelaunchEnabled': bool(args.adapt_relaunch),
                'clientConfig': client_config}
        # The panel's autofill toggle starts from this default.
        server.mcp_status = {**(getattr(server, 'mcp_status', None) or {'enabled': False}),
                             'cardAutofillDefault': not args.no_card_autofill}
        write_extension(output, config['pacUrl'], config['credentials'], config['proxies']['session'],
                        config['proxies']['egress'], session_id=config['sessionId'],
                        expires_at=config['expiresAt'], catalog=server.config, managed_route=args.managed_route)
        marker = output / '.proxy-controls-generated'
        marker.write_text('Private generated extension; do not share this directory.\n')
        marker.chmod(0o600)
        print('Proxy controls are ready. Keep this Terminal open.', flush=True)
        print('In your test browser: Extensions → Developer mode → Load unpacked.', flush=True)
        print('Select this private directory: ' + str(output), flush=True)
        print('If already loaded, click Reload for Agent Web Gateway Control Panel.', flush=True)
        print('Open Agent Web Gateway Control Panel from the extensions menu. Ctrl-C stops the local helper.', flush=True)
        if args.auto_adapt:
            print('Automatic adaptation is on: recordings with card traffic deploy adapters to this Sandbox tenant.'
                  + (' Every tab of the kit browser is watched; pause and resume in the panel.' if args.auto_follow else ''),
                  flush=True)
        elif args.adapter_deploy:
            print('The Control Panel may deploy reviewed adapter drafts to this Sandbox tenant.', flush=True)
        if args.enable_mcp:
            print('MCP client configuration: ' + str(directory / 'mcp-client.json'), flush=True)
            print('MCP capture is available for a selected tab. See Diagnostics and the MCP guide.', flush=True)
        # Stop with the process that started this helper, so no helper outlives its browser.
        while not threading.Event().wait(2):
            if args.exit_with_pid:
                try: os.kill(args.exit_with_pid, 0)
                except ProcessLookupError: break
                except OSError: pass
    except KeyboardInterrupt:
        print('\nLocal session helper stopped. Restart this command and reload the extension to reconnect.')
    except Exception:
        # Session JSON, API errors and URLs can contain secrets. Never print them.
        print('Setup could not complete. Check Python version, active session, credentials file, matching egress request file, and output directory. For MCP, install requirements-mcp.txt and use a separate directory for each helper. See the Control Panel and MCP guides linked from README.md.', file=sys.stderr)
        return 1
    finally:
        if mcp_server is not None:
            mcp_server.close()
        if connection_file is not None:
            connection_file.unlink(missing_ok=True)
        if mcp_lock is not None:
            mcp_lock.close()
        if server is not None:
            server.close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
