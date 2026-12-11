"""Exercise the real shell dispatcher with synthetic process boundaries."""
import base64
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import time
import unittest

try:
    import pty
except ImportError:  # Not on every platform.
    pty = None

KIT = Path(__file__).resolve().parents[1]


class WrapperTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        self.awg_root = self.root / 'state'
        self.state = self.awg_root / 'sandbox'
        self.state.mkdir(parents=True)
        self.env = {**os.environ, 'AWG_HOME': str(self.awg_root), 'AWG_ENVIRONMENT': 'sandbox', 'PATH': str(self.bin) + ':' + os.environ['PATH'],
                    'FIXTURE_ROOT': str(self.root), 'CLOAKBROWSER_LICENSE_KEY': 'fixture-license'}

    def script(self, name, body):
        path = self.bin / name
        path.write_text('#!/usr/bin/env bash\nset -eu\n' + body + '\n')
        path.chmod(0o700)
        return path

    def run_awg(self, *args):
        # No terminal on stdin: run from a terminal, the cloud browser commands would wait for Enter.
        return subprocess.run(['/bin/bash', str(KIT / 'awg'), *args], env=self.env, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=20)

    def test_no_apostrophe_inside_a_default_or_alternate_expansion(self):
        # macOS Bash 3.2 reads an apostrophe inside ${NAME:+…} or ${NAME:-…} within double quotes as an opening
        # single quote, so the rest of the script no longer parses. Newer bash accepts it, so scan statically.
        pattern = re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*:[+-][^}]*'[^}]*\}")
        offenders = [f'awg:{number}: {line.strip()}' for number, line in
                     enumerate((KIT / 'awg').read_text().splitlines(), 1) if pattern.search(line)]
        self.assertEqual(offenders, [])

    def test_help_and_invalid_setup_do_not_install_anything(self):
        self.script('uv', 'echo unexpected-install >&2; exit 99')
        help_result = self.run_awg('--help')
        self.assertEqual(help_result.returncode, 0)
        self.assertNotIn('doctor', help_result.stdout)
        for args in [('setup', '--organization'), ('setup', '--from', 'old.env'), ('doctor',)]:
            result = self.run_awg(*args)
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn('unexpected-install', result.stderr)

    def test_setup_installs_cli_with_uv_not_path_vgs_and_forwards_choice(self):
        self.script('fixture-python', 'printf "%s\\n" "$@" > "$FIXTURE_ROOT/setup-args"')
        self.script('fixture-vgs', 'exit 0')
        self.script('vgs', 'echo wrong-vgs >&2; exit 98')
        # Nothing may be compiled: a pyenv on PATH must never be called.
        self.script('pyenv', 'echo unexpected-pyenv >&2; exit 99')
        self.script('uv', '''
printf '%s\\n' "$*" >> "$FIXTURE_ROOT/uv-args"
if [ "$1" = venv ]; then
  for last; do :; done
  mkdir -p "$last/bin"
  cp "$FIXTURE_ROOT/bin/fixture-python" "$last/bin/python"
elif [ "$1" = pip ]; then
  while [ "$#" -gt 0 ]; do
    if [ "$1" = --python ]; then cp "$FIXTURE_ROOT/bin/fixture-vgs" "$(dirname "$2")/vgs"; fi
    shift
  done
else exit 93; fi''')
        result = self.run_awg('setup', '--organization', 'ACExample', '--tenant', 'tntSandbox')
        self.assertEqual(result.returncode, 0, result.stderr)
        uv_args = (self.root / 'uv-args').read_text()
        self.assertIn('venv --quiet --python 3.12', uv_args)
        self.assertIn('vgs-cli==1.37.0', uv_args)
        self.assertNotIn('unexpected-pyenv', result.stderr)
        self.assertIn('--state-dir\n' + str(self.state), (self.root / 'setup-args').read_text())
        self.assertIn('--organization\nACExample\n--tenant\ntntSandbox', (self.root / 'setup-args').read_text())
        # Bash 3.2 + set -u also needs to handle no setup arguments; the CLI is installed once.
        self.assertEqual(self.run_awg('setup').returncode, 0)
        self.assertEqual((self.root / 'uv-args').read_text(), uv_args)

    def test_credentials_lists_all_environments_without_secrets(self):
        # Execute the actual discovery script; uv itself is the only stub.
        self.script('uv', 'while [ "$1" != python ]; do shift; done\nshift\nexec ' + shlex.quote(sys.executable) + ' "$@"')
        for environment in ('dev', 'sandbox', 'live'):
            directory = self.awg_root / environment
            directory.mkdir(exist_ok=True)
            (directory / (environment + '.env')).write_text('VGS_CLIENT_ID=fixture-id\nVGS_CLIENT_SECRET=fixture-secret-never-show\n')
        result = self.run_awg('credentials')
        self.assertEqual(result.returncode, 0, result.stderr)
        for environment in ('dev', 'sandbox', 'live'):
            self.assertIn(environment + '.env', result.stdout)
        self.assertNotIn('fixture-secret', result.stdout + result.stderr)
        self.env['AWG_ENVIRONMENT'] = 'live'
        filtered = self.run_awg('credentials', 'live')
        self.assertEqual(filtered.returncode, 0, filtered.stderr)
        self.assertIn('live.env', filtered.stdout)
        self.assertNotIn('sandbox.env', filtered.stdout)

    def test_dev_uses_its_own_directory_and_rejects_mismatched_endpoints_before_network(self):
        directory = self.awg_root / 'dev'
        directory.mkdir()
        (directory / 'dev.env').write_text('VGS_TENANT=tntFixture\nVGS_CLIENT_ID=fixture\nVGS_CLIENT_SECRET=fixture\nVGS_API=https://sandbox.vgsapi.com\n')
        self.env['AWG_ENVIRONMENT'] = 'dev'
        self.script('curl', 'echo unexpected-network >&2; exit 99')
        result = self.run_awg('session')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('credentials do not match AWG_ENVIRONMENT', result.stderr)
        self.assertNotIn('unexpected-network', result.stderr)

    def test_credentials_from_an_earlier_version_are_pointed_out_instead_of_running_setup(self):
        # Earlier versions saved sandbox.env directly in the root. Setup must not create a second account over it.
        (self.awg_root / 'sandbox.env').write_text('VGS_TENANT=tntFixture\nVGS_CLIENT_ID=fixture\nVGS_CLIENT_SECRET=fixture-secret-never-show\n')
        self.script('uv', 'echo unexpected-runtime >&2; exit 99')
        self.script('curl', 'echo unexpected-network >&2; exit 99')
        result = self.run_awg('start')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('found credentials from an earlier version in ' + str(self.awg_root), result.stderr)
        self.assertIn('cp -p "' + str(self.awg_root / 'sandbox.env') + '" "' + str(self.state / 'sandbox.env') + '"', result.stderr)
        for unexpected in ('unexpected-runtime', 'unexpected-network', 'fixture-secret'):
            self.assertNotIn(unexpected, result.stdout + result.stderr)
        self.assertFalse((self.state / 'sandbox.env').exists())

    def test_live_listing_does_not_enable_provisioning_or_browser_workflows(self):
        self.script('uv', 'echo unexpected-runtime >&2; exit 99')
        self.env['AWG_ENVIRONMENT'] = 'live'
        # Nothing may reach VGS: no session is created before the refusal.
        self.script('curl', 'echo unexpected-network >&2; exit 99')
        for command in ('setup', 'session', 'start', 'adapt', 'kernel', 'browserbase'):
            for args in ((command,), (command, 'https://example.com/checkout')):
                result = self.run_awg(*args)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('dev kit runs in dev or sandbox', result.stderr)
                self.assertNotIn('unexpected-runtime', result.stderr)
                self.assertNotIn('unexpected-network', result.stderr)
        self.assertFalse((self.awg_root / 'live' / 'sessions').exists())

    def test_start_builds_session_and_cleans_up_helper(self):
        (self.state / 'sandbox.env').write_text('VGS_TENANT=tntFixture\nVGS_CLIENT_ID=fixture\nVGS_CLIENT_SECRET=fixture\n')
        # Curl never reaches a network. JSON fixtures model the actual API shapes.
        self.script('curl', '''
out=""
args="$*"
while [ "$#" -gt 0 ]; do
  if [ "$1" = -o ]; then shift; out="$1"; fi
  shift
done
if [[ "$args" = *openid-connect/token* ]]; then
  printf '%s' '{"access_token":"fixture-token"}'
elif [[ "$args" = *sandbox.vgsapi.com/cards* ]]; then
  printf '%s' '{"data":{"id":"CRFixture","attributes":{"pan_alias":"tok_fixture_pan","cvc_alias":"tok_fixture_cvc","bin":"411111"}}}' > "$out"
  printf 201
elif [[ "$args" = *sandbox.vgsapi.com/reveal-sessions* ]]; then
  printf '%s' '{"data":{"id":"RSFixture","attributes":{"expires_at":"2099-01-01T00:00:00Z","allowed_hosts":["example.com"]}}}' > "$out"
  printf 201
else exit 94; fi''')
        self.script('uv', '''
args="$*"
if [[ "$args" = *start-proxy-controls.py* ]]; then
  echo $$ > "$FIXTURE_ROOT/helper-pid"
  echo 'Proxy controls are ready'
  exec sleep 15
elif [[ "$args" = *launch-panel.py* ]]; then
  printf '%s\\n' "$*" > "$FIXTURE_ROOT/browser-args"
else exit 93; fi''')
        result = self.run_awg('start', 'https://example.com/checkout')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Helper is running.', result.stdout)
        self.assertNotIn('fixture-token', result.stdout + result.stderr)
        self.assertTrue((self.state / 'sessions/RSFixture.json').exists())
        browser_args = (self.root / 'browser-args').read_text()
        self.assertIn('https://example.com/checkout', browser_args)
        # Each start loads the panel from its own folder, which is removed afterwards.
        self.assertIn('--extension ' + str(self.state / 'panel-extension') + '/', browser_args)
        self.assertFalse((self.state / 'panel-extension').exists())
        pid = int((self.root / 'helper-pid').read_text())
        # The wrapper owns the helper for the lifetime of the browser.
        with self.assertRaises(ProcessLookupError): os.kill(pid, 0)

    def test_kernel_registers_the_session_as_a_proxy_and_cleans_up(self):
        (self.state / 'sandbox.env').write_text('VGS_TENANT=tntFixture\nVGS_CLIENT_ID=fixture\nVGS_CLIENT_SECRET=fixture\n')
        self.script('curl', '''
out=""
args="$*"
while [ "$#" -gt 0 ]; do
  if [ "$1" = -o ]; then shift; out="$1"; fi
  shift
done
printf '%s\\n' "$args" | sed -E 's/Bearer [^ ]+/Bearer <key>/' >> "$FIXTURE_ROOT/calls"
if [[ "$args" = *openid-connect/token* ]]; then
  printf '%s' '{"access_token":"fixture-token"}'
elif [[ "$args" = *sandbox.vgsapi.com/cards* ]]; then
  printf '%s' '{"data":{"id":"CRFixture","attributes":{"pan_alias":"tok_fixture_pan","cvc_alias":"tok_fixture_cvc","bin":"411111"}}}' > "$out"
  printf 201
elif [[ "$args" = *sandbox.vgsapi.com/reveal-sessions* ]]; then
  printf '%s' '{"data":{"id":"RSFixture","attributes":{"expires_at":"2099-01-01T00:00:00Z","proxy":{"url":"https://US%40fixture:fixture-proxy-secret@tntFixture.sandbox.verygoodproxy.com:3443","ca_bundle":"-----BEGIN CERTIFICATE-----\\nfixture\\n-----END CERTIFICATE-----\\n","pac_url":"https://sandbox.vgsapi.com/reveal-sessions/RSFixture.pac"}}}}' > "$out"
  printf 201
elif [[ "$args" = *"-X POST https://api.onkernel.com/browsers/browser_fixture/playwright/execute"* ]]; then
  cat > "$FIXTURE_ROOT/playwright-body"
  printf '%s' '{"success":true,"result":"extensionfixtureid"}' > "$out"
  printf 200
elif [[ "$args" = *"-X POST https://api.onkernel.com/extensions"* ]]; then
  printf '%s' '{"id":"ext_fixture","name":"awg-panel"}' > "$out"
  printf 201
elif [[ "$args" = *"-X POST https://api.onkernel.com/proxies"* ]]; then
  cat > "$FIXTURE_ROOT/proxy-body"
  printf '%s' '{"id":"proxy_fixture","type":"custom"}' > "$out"
  printf 201
elif [[ "$args" = *"-X POST https://api.onkernel.com/browsers"* ]]; then
  cat > "$FIXTURE_ROOT/browser-body"
  printf '%s' '{"session_id":"browser_fixture","browser_live_view_url":"https://live.example/fixture"}' > "$out"
  printf 201
elif [[ "$args" = *"-X GET https://api.onkernel.com/browsers/browser_fixture"* ]]; then
  printf 404
elif [[ "$args" = *"-X DELETE https://api.onkernel.com/"* ]]; then
  printf 204
else exit 94; fi''')
        # Stands in for building the Control Panel zip.
        self.script('uv', '''
args="$*"
if [[ "$args" = *build-extension.py* ]]; then
  while [ "$#" -gt 0 ]; do
    if [ "$1" = --output ]; then printf fixture-zip > "$2"; fi
    shift
  done
else exit 93; fi''')
        missing = self.run_awg('kernel')
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn('KERNEL_API_KEY is not set', missing.stderr)
        self.assertFalse((self.root / 'calls').exists())

        self.env['KERNEL_API_KEY'] = 'fixture-kernel-key'
        # First without the tunnel tools: the panel is loaded without its helper.
        self.env['AWG_KERNEL_TUNNEL'] = '0'
        result = self.run_awg('kernel', 'https://example.com/checkout')
        self.assertEqual(result.returncode, 0, result.stderr)
        proxy = json.loads((self.root / 'proxy-body').read_text())
        self.assertEqual(proxy['type'], 'custom')
        self.assertEqual(proxy['protocol'], 'https')
        self.assertEqual(proxy['config']['host'], 'tntFixture.sandbox.verygoodproxy.com')
        self.assertEqual(proxy['config']['port'], 3443)
        self.assertEqual(proxy['config']['username'], 'US@fixture')
        self.assertEqual(proxy['config']['password'], 'fixture-proxy-secret')
        self.assertIn('BEGIN CERTIFICATE', proxy['config']['ca_bundle'])
        browser = json.loads((self.root / 'browser-body').read_text())
        self.assertEqual(browser['proxy'], {'id': 'proxy_fixture'})
        # The Control Panel is uploaded, attached to the browser, and removed afterwards.
        self.assertEqual(browser['extensions'], [{'id': 'ext_fixture'}])
        self.assertIn('Control Panel: open in a tab', result.stdout)
        self.assertIn('popup.html', json.loads((self.root / 'playwright-body').read_text())['code'])
        self.assertIn('-X DELETE https://api.onkernel.com/extensions/ext_fixture', (self.root / 'calls').read_text())
        self.assertEqual(list(self.state.glob('kernel-panel*')), [])
        self.assertEqual(browser['start_url'], 'https://example.com/checkout')
        self.assertIn('https://live.example/fixture', result.stdout)
        self.assertIn('Kernel browser session: browser_fixture', result.stdout)
        self.assertIn('Kernel proxy: proxy_fixture', result.stdout)
        # Secrets stay out of the output and off the command line; the proxy and browser are removed.
        calls = (self.root / 'calls').read_text()
        for secret in ('fixture-kernel-key', 'fixture-proxy-secret'):
            self.assertNotIn(secret, result.stdout + result.stderr)
        self.assertNotIn('fixture-proxy-secret', calls)
        self.assertIn('-X DELETE https://api.onkernel.com/browsers/browser_fixture', calls)
        self.assertIn('-X DELETE https://api.onkernel.com/proxies/proxy_fixture', calls)
        self.assertEqual(list(self.state.glob('kernel.*')), [])
        self.assertIn('session details and route switching only', result.stdout)

        # With Kernel's CLI and websocat present, the helper runs locally and the browser reaches it through a tunnel.
        self.script('websocat', 'exit 0')
        self.script('kernel', 'printf "%s\\n" "$*" > "$FIXTURE_ROOT/kernel-args"; exec sleep 30')
        self.script('uv', '''
args="$*"
output=""
while [ "$#" -gt 0 ]; do
  if [ "$1" = --output ]; then output="$2"; fi
  shift
done
if [[ "$args" = *start-proxy-controls.py* ]]; then
  mkdir -p "$output"
  printf '%s\\n' 'const CATALOG = {"url": "http://127.0.0.1:4567", "token": "fixture-helper-token"};' > "$output/background.js"
  echo $$ > "$FIXTURE_ROOT/helper-pid"
  echo 'Proxy controls are ready'
  exec sleep 30
elif [[ "$args" = *build-extension.py*--folder* ]]; then
  printf fixture-zip > "$output"
else exit 93; fi''')
        self.env.update(AWG_KERNEL_TUNNEL='1', AWG_KERNEL_TUNNEL_WAIT='1')
        tunnelled = self.run_awg('kernel')
        self.assertEqual(tunnelled.returncode, 0, tunnelled.stderr)
        self.assertIn('Control Panel: full', tunnelled.stdout)
        self.assertEqual((self.root / 'kernel-args').read_text().strip(), 'browsers ssh browser_fixture -R 4567:localhost:4567')
        self.assertNotIn('fixture-helper-token', tunnelled.stdout + tunnelled.stderr)
        # The helper stops with the command, and the generated panel is removed.
        with self.assertRaises(ProcessLookupError): os.kill(int((self.root / 'helper-pid').read_text()), 0)
        self.assertFalse((self.state / 'panel-extension').exists())

    def test_browser_use_opens_the_local_browser_with_a_devtools_port(self):
        (self.state / 'sandbox.env').write_text('VGS_TENANT=tntFixture\nVGS_CLIENT_ID=fixture\nVGS_CLIENT_SECRET=fixture\n')
        (self.state / 'sessions').mkdir()
        session = self.state / 'sessions/RSFixture.json'
        session.write_text(json.dumps({'data': {'id': 'RSFixture', 'attributes': {'expires_at': '2099-01-01T00:00:00Z', 'allowed_hosts': ['example.com']}}}))
        (self.state / 'latest-session').write_text(str(session))
        self.script('uv', '''
args="$*"
if [[ "$args" = *start-proxy-controls.py* ]]; then
  echo 'Proxy controls are ready'
  exec sleep 15
elif [[ "$args" = *launch-panel.py* ]]; then
  printf '%s\\n' "$*" >> "$FIXTURE_ROOT/browser-args"
else exit 93; fi''')
        result = self.run_awg('browser-use', 'https://example.com/checkout')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('--cdp-port 9222 https://example.com/checkout', (self.root / 'browser-args').read_text())
        text_session = self.state / 'sessions/RSText.json'
        text_session.write_text(json.dumps({'data': {'id': 'RSText', 'attributes': {'expires_at': '2099-01-01T00:00:00Z',
                                                                                   'allowed_hosts': ['example.com']}}}))
        (self.state / 'latest-text-session').write_text(str(text_session))
        result = self.run_awg('browser-use', '--text', 'https://example.com/browsing')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.root / 'browser-args').read_text().splitlines()[-1]
                        .endswith(f'--session {text_session} --cdp-port 9222 https://example.com/browsing'))
        self.env['AWG_CDP_PORT'] = '9333'
        self.assertEqual(self.run_awg('browser-use').returncode, 0)
        self.assertTrue((self.root / 'browser-args').read_text().strip().endswith('--cdp-port 9333'))
        # A plain start opens a DevTools port for the recorder only, picked free and not announced to agents;
        # --no-adapt opens none.
        del self.env['AWG_CDP_PORT']
        (self.root / 'browser-args').unlink()
        self.assertEqual(self.run_awg('start').returncode, 0)
        self.assertRegex((self.root / 'browser-args').read_text(), r'--cdp-port \d+ --cdp-quiet')
        self.assertEqual(self.run_awg('start', '--no-adapt').returncode, 0)
        self.assertNotIn('--cdp-port', (self.root / 'browser-args').read_text().splitlines()[-1])
        refused = self.run_awg('browser-use', '--nope')
        self.assertIn('unknown option for browser-use', refused.stderr)
        self.assertIn('--text is available for local Browser Use.',
                      self.run_awg('browser-use', '--cloud', '--text').stderr)

    def test_start_adapts_by_default_and_adapt_adds_the_mcp_companion(self):
        (self.state / 'sandbox.env').write_text('VGS_TENANT=tntFixture\nVGS_CLIENT_ID=fixture\nVGS_CLIENT_SECRET=fixture\n')
        (self.state / 'sessions').mkdir()
        session = self.state / 'sessions/RSFixture.json'
        session.write_text(json.dumps({'data': {'id': 'RSFixture', 'attributes': {'expires_at': '2099-01-01T00:00:00Z', 'allowed_hosts': ['example.com']}}}))
        (self.state / 'latest-session').write_text(str(session))
        self.script('uv', '''
args="$*"
if [[ "$args" = *start-proxy-controls.py* ]]; then
  printf '%s\\n' "$*" >> "$FIXTURE_ROOT/helper-args"
  echo 'Proxy controls are ready'
  exec sleep 15
elif [[ "$args" = *launch-panel.py* ]]; then
  printf '%s\\n' "$*" >> "$FIXTURE_ROOT/browser-args"
else exit 93; fi''')
        port = self.free_port()
        self.env['AWG_CDP_PORT'] = str(port)
        devtools = f'http://127.0.0.1:{port}'
        adaptation = f'--recording-browser-url {devtools} --adapter-deploy --kit-wrapper {KIT}/awg'

        def last(name):
            return (self.root / name).read_text().splitlines()[-1]

        # ./awg start in Sandbox: automatic adaptation (follow mode) by default, and no MCP companion.
        result = self.run_awg('start', 'https://example.com/checkout')
        self.assertEqual(result.returncode, 0, result.stderr)
        helper = last('helper-args')
        self.assertIn('--with-requirements ' + str(KIT / 'tools/vgs-proxy-controls/requirements-recording.txt'), helper)
        self.assertRegex(helper, r'--exit-with-pid \d+ ' + re.escape(f'{adaptation} --auto-adapt --auto-follow') + '$')
        for flag in ('--enable-mcp', '--mcp-write', 'requirements-mcp.txt', '--auto-record-url'):
            self.assertNotIn(flag, helper)
        self.assertIn(f'--cdp-port {port} https://example.com/checkout', last('browser-args'))
        self.assertIn('Automatic adaptation: this browser is watched for checkouts', result.stdout)
        self.assertIn('--no-adapt turns it off', result.stdout)
        self.assertNotIn('MCP client configuration', result.stdout)
        # Off switches: --no-adapt and AWG_ADAPT=off are the plain start, with no recorder and no DevTools port.
        del self.env['AWG_CDP_PORT']
        for args, env in ((('start', '--no-adapt'), {}), (('start',), {'AWG_ADAPT': 'off'})):
            result = subprocess.run(['/bin/bash', str(KIT / 'awg'), *args], env={**self.env, **env},
                                    stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn('--recording-browser-url', last('helper-args'))
            self.assertNotIn('--adapter-deploy', last('helper-args'))
            self.assertNotIn('--cdp-port', last('browser-args'))
            self.assertNotIn('Automatic adaptation', result.stdout)
        # --text sessions have no card: no adaptation.
        text_session = self.state / 'sessions/RSText.json'
        text_session.write_text(json.dumps({'data': {'id': 'RSText', 'attributes': {'expires_at': '2099-01-01T00:00:00Z'}}}))
        (self.state / 'latest-text-session').write_text(str(text_session))
        self.assertEqual(self.run_awg('start', '--text').returncode, 0)
        self.assertNotIn('--adapter-deploy', last('helper-args'))
        # --review: the recorder is available, nothing is deployed automatically.
        self.env['AWG_CDP_PORT'] = str(port)
        result = self.run_awg('start', '--review')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(last('helper-args').endswith(adaptation), last('helper-args'))
        self.assertIn('Adaptation: review.', result.stdout)
        self.assertIn('cannot be combined', self.run_awg('start', '--review', '--no-adapt').stderr)
        # ./awg adapt = start plus the assistant's MCP companion; no generic gateway writes.
        result = self.run_awg('adapt', 'https://example.com/checkout')
        self.assertEqual(result.returncode, 0, result.stderr)
        helper = last('helper-args')
        mcp = self.state / 'mcp'
        self.assertIn('--with-requirements ' + str(KIT / 'tools/vgs-proxy-controls/requirements-mcp.txt'), helper)
        self.assertTrue(helper.endswith(f'--enable-mcp --mcp-directory {mcp} --mcp-browser-url {devtools} '
                                        f'{adaptation} --auto-adapt --auto-follow'), helper)
        self.assertNotIn('--mcp-write', helper)
        self.assertNotIn('--auto-record-url', helper)
        self.assertIn(f'--cdp-port {port} https://example.com/checkout', last('browser-args'))
        self.assertNotIn('--cdp-quiet', last('browser-args'))
        self.assertIn('MCP client configuration: ' + str(mcp / 'mcp-client.json'), result.stdout)
        self.assertIn('Automatic adaptation:', result.stdout)
        self.assertEqual(mcp.stat().st_mode & 0o777, 0o700)
        result = self.run_awg('adapt', '--review')
        self.assertEqual(result.returncode, 0, result.stderr)
        helper = last('helper-args')
        self.assertTrue(helper.endswith(f'--mcp-browser-url {devtools} {adaptation}'), helper)
        for flag in ('--mcp-write', '--auto-adapt', '--auto-follow', '--auto-record-url'):
            self.assertNotIn(flag, helper)
        self.assertIn("deployed to this Sandbox tenant only from the panel's Deploy button or the assistant's", result.stdout)
        # Variables from the environment cannot add MCP or writes to a start, nor review to adapt.
        self.env.update(ADAPT_REVIEW='1', HELPER_ARGS='--mcp-write', ADAPT_MCP_CONFIG='/tmp/fixture.json', ADAPT_MCP_DIR='/tmp')
        result = self.run_awg('start')
        self.assertEqual(result.returncode, 0, result.stderr)
        for flag in ('--enable-mcp', '--mcp-write', 'requirements-mcp.txt'):
            self.assertNotIn(flag, last('helper-args'))
        self.assertTrue(last('helper-args').endswith('--auto-adapt --auto-follow'))
        self.assertNotIn('MCP client configuration', result.stdout)
        self.run_awg('adapt')
        self.assertTrue(last('helper-args').endswith('--auto-adapt --auto-follow'))
        self.assertIn('unknown option for adapt', self.run_awg('adapt', '--deploy').stderr)
        self.assertIn('unknown option for adapt', self.run_awg('adapt', '--text').stderr)
        self.assertIn('Usage: ./awg adapt', self.run_awg('adapt', '--help').stdout)
        self.assertIn('Usage: ./awg start', self.run_awg('start', '--help').stdout)

    def test_start_picks_a_free_recorder_port_when_none_is_set(self):
        (self.state / 'sandbox.env').write_text('VGS_TENANT=tntFixture\nVGS_CLIENT_ID=fixture\nVGS_CLIENT_SECRET=fixture\n')
        (self.state / 'sessions').mkdir()
        session = self.state / 'sessions/RSFixture.json'
        session.write_text(json.dumps({'data': {'id': 'RSFixture', 'attributes': {'expires_at': '2099-01-01T00:00:00Z'}}}))
        (self.state / 'latest-session').write_text(str(session))
        self.script('uv', '''
args="$*"
if [[ "$args" = *start-proxy-controls.py* ]]; then
  printf '%s\\n' "$*" >> "$FIXTURE_ROOT/helper-args"
  echo 'Proxy controls are ready'
  exec sleep 15
elif [[ "$args" = *launch-panel.py* ]]; then
  printf '%s\\n' "$*" >> "$FIXTURE_ROOT/browser-args"
else exit 93; fi''')
        ports = set()
        for _ in range(2):
            self.assertEqual(self.run_awg('start').returncode, 0)
            browser = (self.root / 'browser-args').read_text().splitlines()[-1]
            port = int(browser.split('--cdp-port ')[1].split()[0])
            self.assertTrue(20000 <= port < 60000)
            self.assertIn('--cdp-quiet', browser)  # Not announced as an agent address.
            self.assertIn(f'--recording-browser-url http://127.0.0.1:{port} ',
                          (self.root / 'helper-args').read_text().splitlines()[-1])
            ports.add(port)
        self.assertTrue(ports)

    def test_card_autofill_switches(self):
        (self.state / 'sandbox.env').write_text('VGS_TENANT=tntFixture\nVGS_CLIENT_ID=fixture\nVGS_CLIENT_SECRET=fixture\n')
        (self.state / 'sessions').mkdir()
        session = self.state / 'sessions/RSFixture.json'
        session.write_text(json.dumps({'data': {'id': 'RSFixture', 'attributes': {'expires_at': '2099-01-01T00:00:00Z', 'allowed_hosts': ['example.com']}}}))
        (self.state / 'latest-session').write_text(str(session))
        text_session = self.state / 'sessions/RSText.json'
        text_session.write_text(json.dumps({'data': {'id': 'RSText', 'attributes': {'expires_at': '2099-01-01T00:00:00Z'}}}))
        (self.state / 'latest-text-session').write_text(str(text_session))
        self.script('uv', '''
args="$*"
if [[ "$args" = *start-proxy-controls.py* ]]; then
  printf '%s\\n' "$*" >> "$FIXTURE_ROOT/helper-args"
  echo 'Proxy controls are ready'
  exec sleep 15
elif [[ "$args" = *launch-panel.py* ]]; then
  printf '%s\\n' "$*" >> "$FIXTURE_ROOT/browser-args"
else exit 93; fi''')
        line = 'Card autofill: the Control Panel fills'

        def run(*args, **env):
            (self.root / 'helper-args').unlink(missing_ok=True)
            result = subprocess.run(['/bin/bash', str(KIT / 'awg'), *args], env={**self.env, **env},
                                    stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20)
            helper = (self.root / 'helper-args').read_text() if (self.root / 'helper-args').exists() else ''
            return result, helper

        # On by default for start and adapt, with or without adaptation; off with --no-autofill or AWG_AUTOFILL=off.
        for args, env, off in ((('start',), {}, False),
                               (('start', '--no-adapt'), {}, False),
                               (('start', '--no-autofill'), {}, True),
                               (('start', '--no-adapt', '--no-autofill', 'https://example.com/'), {}, True),
                               (('start', '--review', '--no-autofill'), {}, True),
                               (('start',), {'AWG_AUTOFILL': 'off'}, True),
                               (('start', '--no-adapt'), {'AWG_AUTOFILL': 'off'}, True),
                               (('start',), {'AWG_AUTOFILL': 'on'}, False),
                               (('start', '--no-autofill'), {'AWG_AUTOFILL': 'on'}, True),  # The option wins.
                               (('start', '--text'), {}, True),  # A text session has no card to fill.
                               (('adapt',), {}, False),
                               (('adapt', '--no-autofill'), {}, True),
                               (('browser-use',), {}, True),  # The agent types the card itself.
                               (('browser-use', '--text'), {}, True),
                               (('browser-use', '--no-autofill'), {}, True),
                               (('browser-use',), {'AWG_AUTOFILL': 'on'}, False)):
            result, helper = run(*args, **env)
            self.assertEqual(result.returncode, 0, (args, env, result.stderr))
            self.assertEqual('--no-card-autofill' in helper, off, (args, env, helper))
            self.assertEqual(line in result.stdout, not off, (args, env))
        # Adaptation flags are unchanged by autofill.
        result, helper = run('start', '--no-autofill')
        self.assertIn('--auto-adapt --auto-follow', helper)
        result, helper = run('adapt', '--no-autofill')
        self.assertIn('--enable-mcp', helper)
        # A value that is neither on nor off stops before anything starts.
        result, helper = run('start', AWG_AUTOFILL='maybe')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('AWG_AUTOFILL must be on or off', result.stderr)
        self.assertEqual(helper, '')
        # Options go before the url, and the usage texts name the option.
        self.assertIn('options go before the url', run('start', 'https://example.com/', '--no-autofill')[0].stderr)
        self.assertIn('--no-autofill', run('start', '--help')[0].stdout)
        self.assertIn('--no-autofill', run('adapt', '--help')[0].stdout)
        self.assertIn('AWG_AUTOFILL=on', run('browser-use', '--help')[0].stdout)

    def test_kernel_card_autofill_switches(self):
        self.kernel_stubs(running_polls=0)
        self.save_cloud_sessions('RSFixture')
        for args, env, off in ((('kernel',), {}, False),
                               (('kernel', '--no-autofill'), {}, True),
                               (('kernel', '--no-adapt', '--no-autofill'), {}, True),
                               (('kernel', '--no-adapt'), {}, False),
                               (('kernel',), {'AWG_AUTOFILL': 'off'}, True)):
            (self.root / 'helper-args').unlink(missing_ok=True)
            result = subprocess.run(['/bin/bash', str(KIT / 'awg'), *args], env={**self.env, **env},
                                    stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual('--no-card-autofill' in (self.root / 'helper-args').read_text(), off, args)
            self.assertEqual('Card autofill: the Control Panel fills' in result.stdout, not off, args)
        (self.root / 'helper-args').unlink(missing_ok=True)
        invalid = subprocess.run(['/bin/bash', str(KIT / 'awg'), 'kernel'], env={**self.env, 'AWG_AUTOFILL': 'x'},
                                 stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20)
        self.assertNotEqual(invalid.returncode, 0)
        self.assertIn('AWG_AUTOFILL must be on or off', invalid.stderr)
        self.assertFalse((self.root / 'helper-args').exists())  # Stopped before anything was created.
        self.assertIn('[--no-autofill]', self.run_awg('kernel', '--help').stdout)
        # Without the tunnel tools no helper runs, so the default cannot be preset: the launcher says so.
        (self.root / 'helper-args').unlink(missing_ok=True)
        self.env['AWG_KERNEL_TUNNEL'] = '0'
        result = self.run_cloud('kernel', '--no-autofill')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Card autofill cannot be preset without the local helper', result.stdout)
        self.assertFalse((self.root / 'helper-args').exists())

    def free_port(self):
        import socket
        with socket.socket() as probe:
            probe.bind(('127.0.0.1', 0))
            return probe.getsockname()[1]

    def test_adapt_stops_when_another_browser_holds_the_devtools_port(self):
        import socket
        (self.state / 'sandbox.env').write_text('VGS_TENANT=tntFixture\nVGS_CLIENT_ID=fixture\nVGS_CLIENT_SECRET=fixture\n')
        self.script('uv', 'printf "%s\\n" "$*" >> "$FIXTURE_ROOT/uv-args"; exit 0')
        self.script('curl', 'echo unexpected-network >&2; exit 99')
        with socket.socket() as other_browser:
            other_browser.bind(('127.0.0.1', 0))
            other_browser.listen()
            port = other_browser.getsockname()[1]
            self.env['AWG_CDP_PORT'] = str(port)
            result = self.run_awg('adapt', 'https://example.com/checkout')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f'port {port} is in use; close the other browser or set AWG_CDP_PORT', result.stderr)
        self.assertNotIn('unexpected-network', result.stderr)  # Stopped before any session was created.
        self.assertFalse((self.root / 'uv-args').exists() and 'start-proxy-controls.py' in (self.root / 'uv-args').read_text())

    def test_browser_use_cloud_passes_the_session_as_a_custom_proxy_and_cleans_up(self):
        (self.state / 'sandbox.env').write_text('VGS_TENANT=tntFixture\nVGS_CLIENT_ID=fixture\nVGS_CLIENT_SECRET=fixture\n')
        self.script('curl', '''
out=""
args="$*"
while [ "$#" -gt 0 ]; do
  if [ "$1" = -o ]; then shift; out="$1"; fi
  shift
done
api=https://api.browser-use.com/api/v4
printf '%s\\n' "$args" | sed -E 's/API-Key: [^ ]+/API-Key: <key>/' >> "$FIXTURE_ROOT/calls"
if [[ "$args" = *openid-connect/token* ]]; then
  printf '%s' '{"access_token":"fixture-token"}'
elif [[ "$args" = *sandbox.vgsapi.com/cards* ]]; then
  printf '%s' '{"data":{"id":"CRFixture","attributes":{"pan_alias":"tok_fixture_pan","cvc_alias":"tok_fixture_cvc","bin":"411111"}}}' > "$out"
  printf 201
elif [[ "$args" = *sandbox.vgsapi.com/reveal-sessions* ]]; then
  printf '%s' '{"data":{"id":"RSFixture","attributes":{"expires_at":"2099-01-01T00:00:00Z","proxy":{"url":"https://US%40fixture:fixture-proxy-secret@tntFixture.sandbox.verygoodproxy.com:3443","ca_bundle":"-----BEGIN CERTIFICATE-----\\nfixture\\n-----END CERTIFICATE-----\\n","pac_url":"https://sandbox.vgsapi.com/reveal-sessions/RSFixture.pac"}}}}' > "$out"
  printf 201
elif [[ "$args" = *"-X POST $api/extensions"* ]]; then
  printf '%s' '{"id":"ext-fixture","name":"Agent Web Gateway Control Panel"}' > "$out"
  printf 201
elif [[ "$args" = *"-X POST $api/browsers"* ]]; then
  cat > "$FIXTURE_ROOT/browser-body"
  if [ -f "$FIXTURE_ROOT/refuse" ]; then
    printf '%s' '{"detail":[{"loc":["body","customProxy"],"msg":"not enabled","input":{"password":"fixture-proxy-secret"}}]}' > "$out"
    printf 403
  else
    printf '%s' '{"id":"browser-fixture","status":"active","liveUrl":"https://live.example/fixture","cdpUrl":"wss://cdp.example/fixture-cdp-secret","extensions":[{"id":"ext-fixture","runtimeId":"runtimefixture","version":"1"}]}' > "$out"
    printf 201
  fi
elif [[ "$args" = *"-X GET $api/browsers/browser-fixture"* ]]; then
  printf '%s' '{"status":"stopped"}' > "$out"
  printf 200
elif [[ "$args" = *"-X PATCH $api/browsers/browser-fixture"* ]]; then
  cat > "$FIXTURE_ROOT/stop-body"
  printf 200
elif [[ "$args" = *"-X DELETE $api/extensions/ext-fixture"* ]]; then
  printf 204
else exit 94; fi''')
        self.script('uv', '''
args="$*"
if [[ "$args" = *build-extension.py* ]]; then
  printf '%s\\n' "$args" > "$FIXTURE_ROOT/build-args"
  while [ "$#" -gt 0 ]; do
    if [ "$1" = --output ]; then printf fixture-zip > "$2"; fi
    shift
  done
elif [[ "$args" = *open-tabs.py* ]]; then
  printf '%s\\n' "$args" > "$FIXTURE_ROOT/tabs-args"
  cat > "$FIXTURE_ROOT/tabs-stdin"
elif [[ "$args" = *start-proxy-controls.py* ]] && [ -f "$FIXTURE_ROOT/helper" ]; then
  printf '%s\\n' "$args" > "$FIXTURE_ROOT/helper-args"
  while [ "$#" -gt 0 ]; do
    if [ "$1" = --output ]; then mkdir -p "$2"; printf 'const CATALOG = {"url": "http://127.0.0.1:4567"};' > "$2/background.js"; fi
    shift
  done
  echo 'Proxy controls are ready. Keep this Terminal open.'
  exec sleep 15
elif [[ "$args" = *helper-relay.py* ]]; then
  printf '%s\\n' "$args" > "$FIXTURE_ROOT/relay-args"
  cat > "$FIXTURE_ROOT/relay-stdin"
  exec sleep 15
else exit 93; fi''')
        missing = self.run_awg('browser-use', '--cloud')
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn('BROWSER_USE_API_KEY is not set', missing.stderr)
        self.assertFalse((self.root / 'calls').exists())

        self.env['BROWSER_USE_API_KEY'] = 'fixture-browser-use-key'
        result = self.run_awg('browser-use', '--cloud', 'https://example.com/checkout')
        self.assertEqual(result.returncode, 0, result.stderr)
        # The key is saved privately on first use, so later runs need nothing in the environment.
        saved = self.state / 'browser-use-key'
        self.assertEqual(saved.read_text().strip(), 'fixture-browser-use-key')
        self.assertEqual(saved.stat().st_mode & 0o777, 0o600)
        del self.env['BROWSER_USE_API_KEY']
        browser = json.loads((self.root / 'browser-body').read_text())
        self.assertEqual(browser['customProxy'], {
            'host': 'tntFixture.sandbox.verygoodproxy.com', 'port': 3443, 'protocol': 'https', 'username': 'US@fixture',
            'password': 'fixture-proxy-secret', 'caBundle': '-----BEGIN CERTIFICATE-----\nfixture\n-----END CERTIFICATE-----\n'})
        self.assertEqual(browser['extensionIds'], ['ext-fixture'])
        # The panel is built without the proxy permission, and opened with the page through DevTools.
        self.assertIn('--managed-route', (self.root / 'build-args').read_text())
        tabs = (self.root / 'tabs-args').read_text()
        self.assertIn('chrome-extension://runtimefixture/popup.html https://example.com/checkout', tabs)
        self.assertEqual((self.root / 'tabs-stdin').read_text().strip(), 'wss://cdp.example/fixture-cdp-secret')
        self.assertNotIn('fixture-cdp-secret', tabs)
        self.assertIn('Control Panel: open in a tab', result.stdout)
        self.assertIn('https://live.example/fixture', result.stdout)
        # The browser is stopped and the panel removed; secrets stay out of the output and off the command line.
        calls = (self.root / 'calls').read_text()
        self.assertEqual(json.loads((self.root / 'stop-body').read_text()), {'action': 'stop'})
        self.assertIn('-X DELETE https://api.browser-use.com/api/v4/extensions/ext-fixture', calls)
        for secret in ('fixture-browser-use-key', 'fixture-proxy-secret'):
            self.assertNotIn(secret, result.stdout + result.stderr)
        self.assertNotIn('fixture-proxy-secret', calls)
        self.assertEqual([path.name for path in self.state.glob('browser-use*')], ['browser-use-key'])

        # With the local helper running, the panel built by the helper is uploaded and its helper
        # requests are relayed over the DevTools address, which again stays off the command line.
        (self.root / 'helper').touch()
        full = self.run_awg('browser-use', '--cloud')
        self.assertEqual(full.returncode, 0, full.stderr)
        self.assertIn('--managed-route', (self.root / 'helper-args').read_text())
        # The agent types the card itself: no card autofill by default, AWG_AUTOFILL=on turns it on.
        self.assertIn('--no-card-autofill', (self.root / 'helper-args').read_text())
        self.assertNotIn('Card autofill:', full.stdout)
        filling = subprocess.run(['/bin/bash', str(KIT / 'awg'), 'browser-use', '--cloud'], env={**self.env, 'AWG_AUTOFILL': 'on'},
                                 stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20)
        self.assertEqual(filling.returncode, 0, filling.stderr)
        self.assertNotIn('--no-card-autofill', (self.root / 'helper-args').read_text())
        self.assertIn('--folder', (self.root / 'build-args').read_text())
        relay = (self.root / 'relay-args').read_text()
        self.assertIn('helper-relay.py 4567 runtimefixture', relay)
        self.assertNotIn('fixture-cdp-secret', relay)
        self.assertEqual((self.root / 'relay-stdin').read_text().strip(), 'wss://cdp.example/fixture-cdp-secret')
        self.assertIn('connected to the helper on this machine', full.stdout)
        self.assertEqual([path.name for path in self.state.glob('browser-use*')], ['browser-use-key'])
        self.assertFalse((self.state / 'panel-extension').exists())
        (self.root / 'helper').unlink()

        # A project without custom proxies is told so, and the echoed request is not printed.
        (self.root / 'refuse').touch()
        refused = self.run_awg('browser-use', '--cloud')
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn('custom proxies are not enabled', refused.stdout)
        self.assertIn('body.customProxy: not enabled', refused.stdout)
        self.assertNotIn('fixture-proxy-secret', refused.stdout + refused.stderr)
        self.assertEqual([path.name for path in self.state.glob('browser-use*')], ['browser-use-key'])

    BROWSERBASE_CURL = '''
out=""
args="$*"
while [ "$#" -gt 0 ]; do
  if [ "$1" = -o ]; then shift; out="$1"; fi
  shift
done
api=https://api.browserbase.com/v1
printf '%s\\n' "$args" | sed -E 's/API-Key: [^ ]+/API-Key: <key>/' >> "$FIXTURE_ROOT/calls"
if [[ "$args" = *openid-connect/token* ]]; then
  printf '%s' '{"access_token":"fixture-token"}'
elif [[ "$args" = *sandbox.vgsapi.com/cards* ]]; then
  printf '%s' '{"data":{"id":"CRFixture","attributes":{"pan_alias":"tok_fixture_pan","cvc_alias":"tok_fixture_cvc","bin":"411111"}}}' > "$out"
  printf 201
elif [[ "$args" = *sandbox.vgsapi.com/reveal-sessions* ]]; then
  printf '%s' '{"data":{"id":"RSFixture","attributes":{"expires_at":"2099-01-01T00:00:00Z","allowed_hosts":["example.com"],"proxy":{"url":"https://US%40fixture:fixture-proxy-secret@tntFixture.sandbox.verygoodproxy.com:3443","ca_bundle":"-----BEGIN CERTIFICATE-----\\nfixture\\n-----END CERTIFICATE-----\\n","pac_url":"https://sandbox.vgsapi.com/reveal-sessions/RSFixture.pac"}}}}' > "$out"
  printf 201
elif [[ "$args" = *"-X POST $api/certificates"* ]]; then
  file="${args#*file=@}"
  cp "${file%%;*}" "$FIXTURE_ROOT/certificate-upload"
  printf '%s' '{"id":"cert-fixture"}' > "$out"
  printf 200
elif [[ "$args" = *"-X POST $api/extensions"* ]]; then
  printf '%s' '{"id":"ext-fixture","fileName":"panel.zip"}' > "$out"
  printf 200
elif [[ "$args" = *"-X POST $api/sessions/browser-fixture"* ]]; then
  cat > "$FIXTURE_ROOT/release-body"
  printf 200
elif [[ "$args" = *"-X POST $api/sessions"* ]]; then
  cat > "$FIXTURE_ROOT/browser-body"
  if [ -f "$FIXTURE_ROOT/refuse" ]; then
    printf '%s' '{"statusCode":403,"error":"Forbidden","message":"External proxies are not available"}' > "$out"
    printf 403
  else
    printf '%s' '{"id":"browser-fixture","status":"RUNNING","connectUrl":"wss://connect.example/fixture-cdp-secret"}' > "$out"
    printf 201
  fi
elif [[ "$args" = *"-X GET $api/sessions/browser-fixture/debug"* ]]; then
  if [ ! -f "$FIXTURE_ROOT/debug-polled" ] || [ -f "$FIXTURE_ROOT/no-panel-debug" ]; then
    touch "$FIXTURE_ROOT/debug-polled"
    printf '%s' '{"debuggerFullscreenUrl":"https://live.example/blank","pages":[]}' > "$out"
  else
    printf '%s' '{"debuggerFullscreenUrl":"https://live.example/blank","pages":[{"url":"about:blank","debuggerFullscreenUrl":"https://live.example/blank"},{"url":"chrome-extension://abcdefghijklmnopabcdefghijklmnop/popup.html","debuggerFullscreenUrl":"https://live.example/fixture"},{"url":"https://example.com/checkout","debuggerFullscreenUrl":"https://live.example/site"}]}' > "$out"
  fi
  printf 200
elif [[ "$args" = *"-X GET $api/sessions/browser-fixture"* ]]; then
  printf '%s' '{"status":"COMPLETED"}' > "$out"
  printf 200
elif [[ "$args" = *"-X DELETE $api/"* ]]; then
  printf 204
else exit 94; fi'''

    # ---- automatic adaptation in cloud browsers (Kernel, Browserbase)

    CLOUD_ADDRESS = 'wss://cdp.example/fixture-cdp-address-secret'
    BINDINGS_LINE = 'New bindings can take up to two minutes to take effect'

    def save_cloud_sessions(self, *ids):
        (self.state / 'sessions').mkdir(exist_ok=True)
        for sid in ids:
            (self.state / 'sessions' / f'{sid}.json').write_text(json.dumps({'data': {'id': sid, 'attributes': {
                'expires_at': '2099-01-01T00:00:00Z', 'allowed_hosts': ['example.com'],
                'proxy': {'url': 'https://US%40fixture:fixture-proxy-secret@tntFixture.sandbox.verygoodproxy.com:3443',
                          'ca_bundle': '-----BEGIN CERTIFICATE-----\nfixture\n-----END CERTIFICATE-----\n',
                          'pac_url': f'https://sandbox.vgsapi.com/reveal-sessions/{sid}.pac'}}}}))
        (self.state / 'latest-session').write_text(str(self.state / 'sessions' / f'{ids[0]}.json'))

    # A helper that records its arguments, waits for the connect file, records its mode and content, then prints
    # the markers listed for this launch in FIXTURE_ROOT/markers-<n> (one line each).
    CLOUD_HELPER = r'''
  n=$(( $(cat "$FIXTURE_ROOT/launches" 2>/dev/null || echo 0) + 1 ))
  echo "$n" > "$FIXTURE_ROOT/launches"
  echo 0 > "$FIXTURE_ROOT/polls"
  printf '%s\n' "$args" >> "$FIXTURE_ROOT/helper-args"
  connect=""; output=""
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --recording-connect-file) connect="$2" ;;
      --output) output="$2" ;;
    esac
    shift
  done
  mkdir -p "$output"
  printf '%s\n' 'const CATALOG = {"url": "http://127.0.0.1:4567"};' > "$output/background.js"
  echo 'Proxy controls are ready'
  if [ -n "$connect" ]; then
    for _ in $(seq 1 50); do [ -f "$connect" ] && break; sleep 0.1; done
    if [ -f "$connect" ]; then
      ls -l "$connect" | cut -c1-10 >> "$FIXTURE_ROOT/connect-modes"
      cat "$connect" >> "$FIXTURE_ROOT/connect-contents"
    fi
    [ ! -f "$FIXTURE_ROOT/markers-$n" ] || cat "$FIXTURE_ROOT/markers-$n"
  fi
  exec sleep 30'''

    def kernel_stubs(self, running_polls=1000):
        """Kernel API, tunnel tools and helper stand-ins. GET /browsers answers 200 until the last launch has been
        polled `running_polls` times."""
        self.script('websocat', 'exit 0')
        self.script('kernel', 'printf "%s\\n" "$*" >> "$FIXTURE_ROOT/kernel-args"; exec sleep 30')
        self.script('curl', '''
out=""
args="$*"
while [ "$#" -gt 0 ]; do
  if [ "$1" = -o ]; then shift; out="$1"; fi
  shift
done
printf '%s\\n' "$args" | sed -E 's/Bearer [^ ]+/Bearer <key>/' >> "$FIXTURE_ROOT/calls"
if [[ "$args" = *"-X POST https://api.onkernel.com/browsers/browser_fixture/playwright/execute"* ]]; then
  printf '%s' '{"success":true,"result":"extensionfixtureid"}' > "$out"; printf 200
elif [[ "$args" = *"-X POST https://api.onkernel.com/extensions"* ]]; then
  printf '%s' '{"id":"ext_fixture"}' > "$out"; printf 201
elif [[ "$args" = *"-X POST https://api.onkernel.com/proxies"* ]]; then
  cat > /dev/null; printf '%s' '{"id":"proxy_fixture"}' > "$out"; printf 201
elif [[ "$args" = *"-X POST https://api.onkernel.com/browsers"* ]]; then
  cat > /dev/null
  printf '%s' "{\\"session_id\\":\\"browser_fixture\\",\\"browser_live_view_url\\":\\"https://live.example/fixture\\",\\"cdp_ws_url\\":\\"$FIXTURE_ADDRESS\\"}" > "$out"
  printf 201
elif [[ "$args" = *"-X GET https://api.onkernel.com/browsers/browser_fixture"* ]]; then
  polls=$(( $(cat "$FIXTURE_ROOT/polls" 2>/dev/null || echo 0) + 1 )); echo "$polls" > "$FIXTURE_ROOT/polls"
  if [ "$(cat "$FIXTURE_ROOT/launches" 2>/dev/null || echo 0)" -ge "$(cat "$FIXTURE_ROOT/last-launch")" ] && [ "$polls" -gt "$FIXTURE_RUNNING_POLLS" ]; then
    printf 404
  else printf 200; fi
elif [[ "$args" = *"-X DELETE https://api.onkernel.com/"* ]]; then
  printf 204
else exit 94; fi''')
        self.script('uv', '''
args="$*"
if [[ "$args" = *start-proxy-controls.py* ]]; then''' + self.CLOUD_HELPER + '''
elif [[ "$args" = *build-extension.py* ]]; then
  while [ "$#" -gt 0 ]; do
    if [ "$1" = --output ]; then printf fixture-zip > "$2"; fi
    shift
  done
else exit 93; fi''')
        self.env.update(KERNEL_API_KEY='fixture-kernel-key', AWG_KERNEL_TUNNEL='1', AWG_KERNEL_TUNNEL_WAIT='1',
                        AWG_CLOUD_WAIT='1', AWG_CLOUD_POLL='1', FIXTURE_ADDRESS=self.CLOUD_ADDRESS,
                        FIXTURE_RUNNING_POLLS=str(running_polls))
        (self.root / 'last-launch').write_text('1')
        (self.state / 'sandbox.env').write_text('VGS_TENANT=tntFixture\nVGS_CLIENT_ID=fixture\nVGS_CLIENT_SECRET=fixture\n')

    def run_cloud(self, *args, timeout=90):
        return subprocess.run(['/bin/bash', str(KIT / 'awg'), *args], env=self.env, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=timeout)

    def assert_address_private(self, result):
        seen = result.stdout + result.stderr
        for name in ('calls', 'helper-args', 'kernel-args'):
            if (self.root / name).exists():
                seen += (self.root / name).read_text()
        if (self.state / 'helper.log').exists():
            seen += (self.state / 'helper.log').read_text()
        self.assertNotIn('fixture-cdp-address-secret', seen)

    def test_kernel_adapts_and_restarts_the_browser_on_the_adapted_session_at_most_three_times(self):
        self.kernel_stubs(running_polls=3)
        self.save_cloud_sessions('RSFixture', 'RSAdapt1', 'RSAdapt2', 'RSAdapt3', 'RSAdapt4')
        for n in range(1, 5):
            (self.root / f'markers-{n}').write_text(f'AWG_ADAPTED_SESSION=RSAdapt{n}\n')
        (self.root / 'last-launch').write_text('4')
        result = self.run_cloud('kernel', 'https://example.com/checkout')
        self.assertEqual(result.returncode, 0, result.stderr)
        helpers = (self.root / 'helper-args').read_text().splitlines()
        self.assertEqual(len(helpers), 4)  # The first browser plus 3 restarts, then the cap.
        for line in helpers:
            self.assertIn('--with-requirements ' + str(KIT / 'tools/vgs-proxy-controls/requirements-recording.txt'), line)
            self.assertRegex(line, r'--recording-connect-file \S+/kernel-connect\.\d+ --adapter-deploy --kit-wrapper \S+/awg '
                                   r'--auto-adapt --auto-follow --adapt-relaunch$')
        for n in range(1, 4):
            self.assertIn(f'--session {self.state}/sessions/RSAdapt{n}.json', helpers[n])
            self.assertIn(f'Using the adapted session: RSAdapt{n}', result.stdout)
            self.assertIn(f'(restart {n} of 3)', result.stdout)
        self.assertIn('already restarted the browser 3 times', result.stdout)
        # Each restart, and not the first launch, says the new bindings need time; printed after the live link.
        self.assertEqual(result.stdout.count(self.BINDINGS_LINE), 3)
        self.assertGreater(result.stdout.index(self.BINDINGS_LINE), result.stdout.index('(restart 1 of 3)'))
        self.assertIn('the Kernel browser is then restarted on that session', result.stdout)
        # Every launch's browser, proxy and panel are removed, and so is its connect file.
        calls = (self.root / 'calls').read_text()
        self.assertEqual(calls.count('-X DELETE https://api.onkernel.com/browsers/browser_fixture'), 4)
        self.assertEqual(calls.count('-X DELETE https://api.onkernel.com/proxies/proxy_fixture'), 4)
        self.assertEqual(set((self.root / 'connect-modes').read_text().split()), {'-rw-------'})
        self.assertEqual(set((self.root / 'connect-contents').read_text().split()), {self.CLOUD_ADDRESS})
        self.assertEqual(list(self.state.glob('kernel-connect.*')), [])
        self.assert_address_private(result)

    def test_kernel_ignores_a_bad_or_unknown_adapted_session_marker(self):
        self.kernel_stubs(running_polls=3)
        self.save_cloud_sessions('RSFixture')
        (self.root / 'markers-1').write_text('AWG_ADAPTED_SESSION=RSNotSaved\nAWG_ADAPTED_SESSION=RS$(touch x)\n'
                                             'note AWG_ADAPTED_SESSION=RSFixture\n')
        result = self.run_cloud('kernel')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len((self.root / 'helper-args').read_text().splitlines()), 1)  # No restart.
        self.assertNotIn('Restarting the Kernel browser', result.stdout)
        self.assertNotIn('Using the adapted session', result.stdout)
        self.assertNotIn(self.BINDINGS_LINE, result.stdout)
        self.assert_address_private(result)

    def test_kernel_adaptation_switches(self):
        self.kernel_stubs(running_polls=0)
        self.save_cloud_sessions('RSFixture')
        for args, env, present, absent in (
                (('kernel', '--no-adapt'), {}, [], ['--recording-connect-file', '--adapter-deploy', 'requirements-recording']),
                (('kernel',), {'AWG_ADAPT': 'off'}, [], ['--recording-connect-file', '--adapter-deploy']),
                (('kernel', '--review'), {}, ['--recording-connect-file', '--adapter-deploy'],
                 ['--auto-adapt', '--auto-follow', '--adapt-relaunch'])):
            (self.root / 'helper-args').unlink(missing_ok=True)
            result = subprocess.run(['/bin/bash', str(KIT / 'awg'), *args], env={**self.env, **env},
                                    stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr)
            helper = (self.root / 'helper-args').read_text()
            for flag in present:
                self.assertIn(flag, helper, args)
            for flag in absent:
                self.assertNotIn(flag, helper, args)
            self.assertNotIn('Restarting', result.stdout)
        self.assertIn('Adaptation: review.', result.stdout)
        self.assertIn('cannot be combined', self.run_awg('kernel', '--review', '--no-adapt').stderr)
        self.assertIn('options go before the url', self.run_awg('kernel', 'https://example.com', '--review').stderr)
        self.assertIn('Usage: ./awg kernel', self.run_awg('kernel', '--help').stdout)
        # Without the tunnel tools no helper runs, so adaptation is off for that run.
        (self.root / 'helper-args').unlink(missing_ok=True)
        self.env['AWG_KERNEL_TUNNEL'] = '0'
        result = self.run_cloud('kernel')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Automatic adaptation is off for this run', result.stdout)
        self.assertFalse((self.root / 'helper-args').exists())

    def test_kernel_without_a_devtools_address_runs_without_adaptation(self):
        self.kernel_stubs(running_polls=0)
        self.save_cloud_sessions('RSFixture')
        self.env['FIXTURE_ADDRESS'] = ''
        result = self.run_cloud('kernel')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Automatic adaptation is unavailable for this run', result.stdout)
        self.assertEqual(list(self.state.glob('kernel-connect.*')), [])

    @unittest.skipUnless(pty is not None, 'needs a pseudo-terminal')
    def test_kernel_in_a_terminal_waits_through_timeouts_restarts_on_a_marker_and_closes_on_enter(self):
        # In a terminal the wait is `read -t`. Bash 3.2 returns 1 on a timeout, like end of input, so a timeout
        # must not be taken for Enter: the command has to keep running until a marker or a newline arrives.
        self.kernel_stubs()
        self.save_cloud_sessions('RSFixture', 'RSAdapt1')
        self.env['AWG_CLOUD_WAIT'] = '3'  # The shortest wait in a terminal (smaller values are raised to 3).
        master, slave = pty.openpty()
        out_path, err_path = self.root / 'tty-stdout', self.root / 'tty-stderr'
        with open(out_path, 'w') as out, open(err_path, 'w') as err:
            process = subprocess.Popen(['/bin/bash', str(KIT / 'awg'), 'kernel', 'https://example.com/checkout'],
                                       env=self.env, stdin=slave, stdout=out, stderr=err)
        os.close(slave)

        def read(name):
            path = self.root / name
            return path.read_text() if path.exists() else ''

        def wait_for(condition, seconds=60):
            deadline = time.monotonic() + seconds
            while time.monotonic() < deadline:
                if condition():
                    return True
                if process.poll() is not None:
                    return condition()
                time.sleep(0.2)
            return False

        prompt = 'Press Enter to close the Kernel browser'
        try:
            self.assertTrue(wait_for(lambda: prompt in out_path.read_text()), err_path.read_text())
            # (a) Two 3-second timeouts with no input: still running, nothing closed.
            time.sleep(7)
            self.assertIsNone(process.poll(), out_path.read_text() + err_path.read_text())
            self.assertNotIn('Closing the Kernel browser', out_path.read_text())
            self.assertNotIn(self.BINDINGS_LINE, out_path.read_text())  # Not on the first launch.
            self.assertNotIn('-X DELETE https://api.onkernel.com/browsers/', read('calls'))
            # (b) The helper reports an adapted session: one restart on it.
            with open(self.state / 'helper.log', 'a') as log:
                log.write('AWG_ADAPTED_SESSION=RSAdapt1\n')
            self.assertTrue(wait_for(lambda: out_path.read_text().count(prompt) >= 2), out_path.read_text())
            self.assertIn('(restart 1 of 3)', out_path.read_text())
            self.assertEqual(out_path.read_text().count(self.BINDINGS_LINE), 1)
            self.assertEqual(len(read('helper-args').splitlines()), 2)
            self.assertIn(f'--session {self.state}/sessions/RSAdapt1.json', read('helper-args').splitlines()[1])
            self.assertIsNone(process.poll())
            # (c) Enter closes the browser and removes what was registered.
            os.write(master, b'\n')
            process.wait(timeout=60)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            os.close(master)
        stdout, stderr = out_path.read_text(), err_path.read_text()
        self.assertEqual(process.returncode, 0, stderr)
        self.assertIn('Closing the Kernel browser', stdout)
        calls = read('calls')
        self.assertEqual(calls.count('-X DELETE https://api.onkernel.com/browsers/browser_fixture'), 2)
        self.assertEqual(calls.count('-X DELETE https://api.onkernel.com/proxies/proxy_fixture'), 2)
        self.assertEqual(list(self.state.glob('kernel-connect.*')), [])
        self.assert_address_private(subprocess.CompletedProcess([], 0, stdout, stderr))

    def test_browserbase_adapts_and_restarts_on_the_adapted_session(self):
        (self.state / 'sandbox.env').write_text('VGS_TENANT=tntFixture\nVGS_CLIENT_ID=fixture\nVGS_CLIENT_SECRET=fixture\n')
        self.save_cloud_sessions('RSFixture', 'RSAdapt1')
        # Browserbase reports the browser RUNNING until the second launch's helper has started.
        curl = self.BROWSERBASE_CURL.replace('wss://connect.example/fixture-cdp-secret', self.CLOUD_ADDRESS).replace(
            '''  printf '%s' '{"status":"COMPLETED"}' > "$out"''',
            '''  if [ -f "$FIXTURE_ROOT/stop" ]; then printf '%s' '{"status":"COMPLETED"}' > "$out"; else printf '%s' '{"status":"RUNNING"}' > "$out"; fi''')
        self.script('curl', curl)
        self.script('uv', '''
args="$*"
if [[ "$args" = *start-proxy-controls.py* ]]; then
  [ ! -f "$FIXTURE_ROOT/launches" ] || touch "$FIXTURE_ROOT/stop"''' + self.CLOUD_HELPER + '''
elif [[ "$args" = *build-extension.py* ]]; then
  while [ "$#" -gt 0 ]; do
    if [ "$1" = --output ]; then printf fixture-zip > "$2"; fi
    shift
  done
elif [[ "$args" = *panel-id.py* ]]; then
  cat > /dev/null; echo abcdefghijklmnopabcdefghijklmnop
elif [[ "$args" = *open-tabs.py* ]]; then
  cat > /dev/null
elif [[ "$args" = *helper-relay.py* ]]; then
  cat > /dev/null; exec sleep 30
else exit 93; fi''')
        (self.root / 'markers-1').write_text('AWG_ADAPTED_SESSION=RSAdapt1\n')
        self.env.update(BROWSERBASE_API_KEY='fixture-browserbase-key', AWG_CLOUD_WAIT='1', AWG_CLOUD_POLL='1')
        result = self.run_cloud('browserbase', 'https://example.com/checkout')
        self.assertEqual(result.returncode, 0, result.stderr)
        helpers = (self.root / 'helper-args').read_text().splitlines()
        self.assertEqual(len(helpers), 2)
        self.assertRegex(helpers[0], r'--recording-connect-file \S+/browserbase-connect\.\d+ --adapter-deploy '
                                     r'--kit-wrapper \S+/awg --auto-adapt --auto-follow --adapt-relaunch$')
        self.assertIn(f'--session {self.state}/sessions/RSAdapt1.json', helpers[1])
        self.assertIn('Restarting the Browserbase browser on session RSAdapt1 (restart 1 of 3)', result.stdout)
        self.assertEqual(result.stdout.count(self.BINDINGS_LINE), 1)
        self.assertGreater(result.stdout.index(self.BINDINGS_LINE), result.stdout.index('(restart 1 of 3)'))
        self.assertEqual(set((self.root / 'connect-modes').read_text().split()), {'-rw-------'})
        self.assertEqual(set((self.root / 'connect-contents').read_text().split()), {self.CLOUD_ADDRESS})
        self.assertEqual(list(self.state.glob('browserbase-connect.*')), [])
        calls = (self.root / 'calls').read_text()
        self.assertEqual(calls.count('-X DELETE https://api.browserbase.com/v1/certificates/cert-fixture'), 2)
        self.assert_address_private(result)
        # --no-adapt: no recorder, no connect file.
        (self.root / 'helper-args').unlink()
        (self.root / 'launches').unlink()
        result = self.run_cloud('browserbase', '--no-adapt')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('--recording-connect-file', (self.root / 'helper-args').read_text())
        self.assertNotIn('--adapter-deploy', (self.root / 'helper-args').read_text())
        # Card autofill does not depend on adaptation: on by default, --no-autofill turns it off.
        self.assertNotIn('--no-card-autofill', (self.root / 'helper-args').read_text())
        self.assertIn('Card autofill: the Control Panel fills', result.stdout)
        (self.root / 'helper-args').unlink()
        result = self.run_cloud('browserbase', '--no-adapt', '--no-autofill')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('--no-card-autofill', (self.root / 'helper-args').read_text())
        self.assertNotIn('Card autofill:', result.stdout)
        self.assertIn('Usage: ./awg browserbase [--no-adapt | --review] [--no-autofill] [url]',
                      self.run_awg('browserbase', '--help').stdout)

    def test_browserbase_rejects_unusable_proxy_details_before_calling_any_api(self):
        (self.state / 'sandbox.env').write_text('VGS_TENANT=tntFixture\nVGS_CLIENT_ID=fixture\nVGS_CLIENT_SECRET=fixture\n')
        self.env['BROWSERBASE_API_KEY'] = 'fixture-browserbase-key'
        self.env.pop('AWG_EGRESS', None)
        self.script('curl', 'touch "$FIXTURE_ROOT/curl-called"; exit 94')
        self.script('uv', 'touch "$FIXTURE_ROOT/uv-called"; exit 93')
        session = self.state / 'RSFixture.json'
        (self.state / 'latest-session').write_text(str(session))

        for url, ca_bundle, error in (
            ('https://proxy.example:3443', 'fixture-ca', 'no usable proxy details'),
            ('https://user:pass@proxy.example:3443bad', 'fixture-ca', 'no usable proxy details'),
            ('https://user:pass@proxy.example:99999', 'fixture-ca', 'no usable proxy details'),
            ('https://user:pass@proxy.example:3443', '', 'no certificate authority'),
        ):
            with self.subTest(url=url, ca_bundle=ca_bundle):
                session.write_text(json.dumps({'data': {'attributes': {
                    'expires_at': '2099-01-01T00:00:00Z',
                    'proxy': {'url': url, 'ca_bundle': ca_bundle},
                }}}))
                result = self.run_awg('browserbase')
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(error, result.stderr)
                self.assertFalse((self.root / 'curl-called').exists())
                self.assertFalse((self.root / 'uv-called').exists())

    def test_browserbase_passes_the_session_as_an_external_proxy_and_cleans_up(self):
        (self.state / 'sandbox.env').write_text('VGS_TENANT=tntFixture\nVGS_CLIENT_ID=fixture\nVGS_CLIENT_SECRET=fixture\n')
        self.script('curl', self.BROWSERBASE_CURL)
        self.script('uv', '''
args="$*"
if [[ "$args" = *build-extension.py* ]]; then
  printf '%s\\n' "$args" > "$FIXTURE_ROOT/build-args"
  while [ "$#" -gt 0 ]; do
    if [ "$1" = --output ]; then printf fixture-zip > "$2"; fi
    shift
  done
elif [[ "$args" = *panel-id.py* ]]; then
  printf '%s\\n' "$args" > "$FIXTURE_ROOT/panel-id-args"
  cat > "$FIXTURE_ROOT/panel-id-stdin"
  echo abcdefghijklmnopabcdefghijklmnop
elif [[ "$args" = *open-tabs.py* ]]; then
  printf '%s\\n' "$args" > "$FIXTURE_ROOT/tabs-args"
  cat > "$FIXTURE_ROOT/tabs-stdin"
elif [[ "$args" = *start-proxy-controls.py* ]] && [ -f "$FIXTURE_ROOT/helper" ]; then
  printf '%s\\n' "$args" > "$FIXTURE_ROOT/helper-args"
  while [ "$#" -gt 0 ]; do
    if [ "$1" = --output ]; then mkdir -p "$2"; printf 'const CATALOG = {"url": "http://127.0.0.1:4567"};' > "$2/background.js"; fi
    shift
  done
  echo 'Proxy controls are ready. Keep this Terminal open.'
  exec sleep 15
elif [[ "$args" = *helper-relay.py* ]]; then
  printf '%s\\n' "$args" > "$FIXTURE_ROOT/relay-args"
  cat > "$FIXTURE_ROOT/relay-stdin"
  exec sleep 15
else exit 93; fi''')
        missing = self.run_awg('browserbase')
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn('BROWSERBASE_API_KEY is not set', missing.stderr)
        self.assertFalse((self.root / 'calls').exists())
        self.assertIn('unknown option for browserbase', self.run_awg('browserbase', '--nope').stderr)

        self.env['BROWSERBASE_API_KEY'] = 'fixture-browserbase-key'
        panel = 'chrome-extension://abcdefghijklmnopabcdefghijklmnop/popup.html'
        result = self.run_awg('browserbase', 'https://example.com/checkout')
        self.assertEqual(result.returncode, 0, result.stderr)
        # The key is saved privately on first use, so later runs need nothing in the environment.
        saved = self.state / 'browserbase-key'
        self.assertEqual(saved.read_text().strip(), 'fixture-browserbase-key')
        self.assertEqual(saved.stat().st_mode & 0o777, 0o600)
        del self.env['BROWSERBASE_API_KEY']
        # The session's certificate authority is uploaded and trusted, rather than certificate errors ignored.
        self.assertIn('BEGIN CERTIFICATE', (self.root / 'certificate-upload').read_text())
        browser = json.loads((self.root / 'browser-body').read_text())
        self.assertEqual(browser, {
            'timeout': 1800, 'keepAlive': True, 'extensionId': 'ext-fixture',
            'proxies': [{'type': 'external', 'server': 'https://tntFixture.sandbox.verygoodproxy.com:3443',
                         'username': 'US@fixture', 'password': 'fixture-proxy-secret'}],
            'proxySettings': {'caCertificates': ['cert-fixture']},
            'browserSettings': {'solveCaptchas': False}})
        # Browserbase sets the route, so the panel is built without the proxy permission and opened through DevTools.
        self.assertIn('--managed-route', (self.root / 'build-args').read_text())
        tabs = (self.root / 'tabs-args').read_text()
        self.assertIn(panel + ' https://example.com/checkout', tabs)
        for name in ('tabs-stdin', 'panel-id-stdin'):
            self.assertEqual((self.root / name).read_text().strip(), 'wss://connect.example/fixture-cdp-secret')
        self.assertNotIn('fixture-cdp-secret', tabs + (self.root / 'panel-id-args').read_text())
        self.assertIn('Control Panel: open in a tab', result.stdout)
        # The Control Panel link can arrive after the first poll. The website gets its own link.
        self.assertIn('Open the Control Panel in Browserbase. Keep this link private.\n'
                      '  https://live.example/fixture', result.stdout)
        self.assertIn('Website live view (keep this link private): https://live.example/site', result.stdout)
        self.assertNotIn('https://live.example/blank', result.stdout)
        self.assertIn('Browserbase browser session: browser-fixture', result.stdout)
        self.assertIn('wss://connect.browserbase.com?apiKey=<BROWSERBASE_API_KEY>&sessionId=browser-fixture',
                      result.stdout)
        # The browser is released and what was uploaded is removed; secrets stay out of the output and off the command line.
        calls = (self.root / 'calls').read_text()
        self.assertEqual(json.loads((self.root / 'release-body').read_text()), {'status': 'REQUEST_RELEASE'})
        for removed in ('extensions/ext-fixture', 'certificates/cert-fixture'):
            self.assertIn('-X DELETE https://api.browserbase.com/v1/' + removed, calls)
        for secret in ('fixture-browserbase-key', 'fixture-proxy-secret', 'fixture-cdp-secret'):
            self.assertNotIn(secret, result.stdout + result.stderr)
        self.assertNotIn('fixture-proxy-secret', calls)
        self.assertEqual([path.name for path in self.state.glob('browserbase*')], ['browserbase-key'])

        # With the local helper running, its panel is uploaded and its requests are relayed over the connect address.
        (self.root / 'helper').touch()
        self.env['BROWSERBASE_PROJECT_ID'] = 'project-fixture'
        full = self.run_awg('browserbase')
        self.assertEqual(full.returncode, 0, full.stderr)
        self.assertEqual(json.loads((self.root / 'browser-body').read_text())['projectId'], 'project-fixture')
        self.assertIn('--managed-route', (self.root / 'helper-args').read_text())
        self.assertIn('--folder', (self.root / 'build-args').read_text())
        relay = (self.root / 'relay-args').read_text()
        self.assertIn('helper-relay.py 4567 abcdefghijklmnopabcdefghijklmnop', relay)
        self.assertNotIn('fixture-cdp-secret', relay)
        self.assertEqual((self.root / 'relay-stdin').read_text().strip(), 'wss://connect.example/fixture-cdp-secret')
        self.assertIn('connected to the helper on this machine', full.stdout)
        self.assertEqual([path.name for path in self.state.glob('browserbase*')], ['browserbase-key'])
        self.assertFalse((self.state / 'panel-extension').exists())
        (self.root / 'helper').unlink()

        # The generic link may target about:blank. The dashboard can still open the panel's tab.
        (self.root / 'no-panel-debug').touch()
        fallback = self.run_awg('browserbase')
        self.assertEqual(fallback.returncode, 0, fallback.stderr)
        self.assertIn('Use the Browserbase dashboard to find the Control Panel tab.', fallback.stdout)
        self.assertIn('Browserbase live view (keep this link private): https://live.example/blank', fallback.stdout)
        self.assertNotIn('Open the Control Panel in Browserbase.', fallback.stdout)

        # A refusal is reported with Browserbase's reason, and the uploaded certificate is still removed.
        (self.root / 'refuse').touch()
        (self.root / 'calls').unlink()
        refused = self.run_awg('browserbase')
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn('HTTP 403: External proxies are not available', refused.stdout)
        self.assertIn('Developer plan', refused.stdout)
        self.assertNotIn('fixture-proxy-secret', refused.stdout + refused.stderr)
        self.assertIn('-X DELETE https://api.browserbase.com/v1/certificates/cert-fixture', (self.root / 'calls').read_text())
        self.assertEqual([path.name for path in self.state.glob('browserbase*')], ['browserbase-key'])

    def test_session_adapter_option_names_the_adapter_and_is_validated(self):
        (self.state / 'sandbox.env').write_text('VGS_TENANT=tntFixture\nVGS_CLIENT_ID=fixture\nVGS_CLIENT_SECRET=fixture\n')
        self.script('curl', '''
out=""
args="$*"
while [ "$#" -gt 0 ]; do
  case "$1" in
    -o) shift; out="$1" ;;
    @*) cp "${1#@}" "$FIXTURE_ROOT/session-request" ;;
  esac
  shift
done
if [[ "$args" = *openid-connect/token* ]]; then
  printf '%s' '{"access_token":"fixture-token"}'
elif [[ "$args" = *sandbox.vgsapi.com/cards* ]]; then
  printf '%s' '{"data":{"id":"CRFixture","attributes":{"pan_alias":"tok_fixture_pan","cvc_alias":"tok_fixture_cvc","bin":"411111"}}}' > "$out"
  printf 201
elif [[ "$args" = *sandbox.vgsapi.com/reveal-sessions* ]]; then
  printf '%s' '{"data":{"id":"RSAdapted","attributes":{"expires_at":"2099-01-01T00:00:00Z","allowed_hosts":["shop.example","pay.example"]}}}' > "$out"
  printf 201
else exit 94; fi''')
        # The argv the helper's automatic adaptation uses; stdin is closed.
        result = self.run_awg('session', '--adapter', 'ADfixture1', 'shop.example,pay.example')
        self.assertEqual(result.returncode, 0, result.stderr)
        attributes = json.loads((self.root / 'session-request').read_text())['data']['attributes']
        self.assertEqual((attributes['adapter'], attributes['allowed_hosts']), ('ADfixture1', ['shop.example', 'pay.example']))
        self.assertEqual(result.stdout.count('"id": "RSAdapted"'), 1)
        self.assertTrue((self.state / 'sessions/RSAdapted.json').exists())
        # Without --adapter the request names none, exactly as before.
        self.assertEqual(self.run_awg('session', 'shop.example').returncode, 0)
        self.assertNotIn('adapter', json.loads((self.root / 'session-request').read_text())['data']['attributes'])
        (self.root / 'session-request').unlink()
        for args, message in ((('--adapter', 'not-an-id'), 'begins with AD'), (('--adapter',), 'needs an adapter ID'),
                              (('--text', '--adapter', 'ADfixture1'), 'a --text session cannot use one'),
                              (('--nope',), 'unknown option for session'),
                              # An option after the hosts is never ignored silently.
                              (('pay.example.com', '--adapter', 'ADfixture1'), 'options go before the hosts')):
            refused = self.run_awg('session', *args)
            self.assertNotEqual(refused.returncode, 0)
            self.assertIn(message, refused.stderr)
        self.assertFalse((self.root / 'session-request').exists())

    def test_text_session_omits_cards_and_preserves_the_checkout_session(self):
        (self.state / 'sandbox.env').write_text('VGS_TENANT=tntFixture\nVGS_CLIENT_ID=fixture\nVGS_CLIENT_SECRET=fixture\n')
        card_pointer = self.state / 'latest-session'
        card_pointer.write_text('existing-checkout-session.json\n')
        self.script('curl', '''
out=""
target=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    -o) shift; out="$1" ;;
    @*) cp "${1#@}" "$FIXTURE_ROOT/text-session-request" ;;
    https://*) target="$1" ;;
  esac
  shift
done
case "$target" in
  */openid-connect/token)
    printf '%s' '{"access_token":"e30.eyJzY29wZSI6ImFsaWFzZXM6d3JpdGUgcmV2ZWFsLXNlc3Npb25zOndyaXRlIn0.sig"}' ;;
  */aliases)
    printf '%s' '{"data":[{"aliases":[{"alias":"tok_fixture_text","format":"UUID"}]}]}' > "$out"
    printf 201 ;;
  */reveal-sessions)
    printf '%s' '{"data":{"id":"RSText","attributes":{"expires_at":"2099-01-01T00:00:00Z"}}}' > "$out"
    printf 201 ;;
  *) exit 94 ;;
esac''')

        result = self.run_awg('session', '--text', 'echo.example.test')

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads((self.root / 'text-session-request').read_text())['data']['attributes'], {
            'aliases': [{'alias': 'tok_fixture_text', 'format': 'text', 'storage': 'VOLATILE', 'label': 'browsing-test'}],
            'allowed_hosts': ['echo.example.test'],
        })
        self.assertEqual(card_pointer.read_text(), 'existing-checkout-session.json\n')
        self.assertEqual((self.state / 'latest-text-session').read_text().strip(),
                         str(self.state / 'sessions' / 'RSText.json'))

    def test_session_uses_alias_api_when_cards_api_refuses(self):
        (self.state / 'sandbox.env').write_text('VGS_TENANT=tntFixture\nVGS_CLIENT_ID=fixture\nVGS_CLIENT_SECRET=fixture\n')
        # Token payload: {"scope":"aliases:write reveal-sessions:write"} - no card scope.
        self.script('curl', '''
out=""
args="$*"
while [ "$#" -gt 0 ]; do
  if [ "$1" = -o ]; then shift; out="$1"; fi
  shift
done
if [[ "$args" = *openid-connect/token* ]]; then
  printf '%s' '{"access_token":"e30.eyJzY29wZSI6ImFsaWFzZXM6d3JpdGUgcmV2ZWFsLXNlc3Npb25zOndyaXRlIn0.sig"}'
elif [[ "$args" = *sandbox.vgsapi.com/cards* ]]; then
  printf '%s' '{"errors":[{"status":"403","title":"Forbidden"}]}' > "$out"
  printf 403
elif [[ "$args" = *tntFixture.sandbox.vault-api.verygoodvault.com/aliases* ]]; then
  printf '%s' '{"data":[{"aliases":[{"alias":"tok_fixture_pan","format":"UUID"}]},{"aliases":[{"alias":"tok_fixture_cvc","format":"UUID"}]}]}' > "$out"
  printf 201
elif [[ "$args" = *sandbox.vgsapi.com/reveal-sessions* ]]; then
  # The request body reaches curl as a private file, not on the command line.
  for arg in $args; do case "$arg" in @*) cat "${arg#@}" > "$FIXTURE_ROOT/session-request" ;; esac; done
  printf '%s' '{"data":{"id":"RSFixture","attributes":{"expires_at":"2099-01-01T00:00:00Z"}}}' > "$out"
  printf 201
else exit 94; fi''')
        result = self.run_awg('session')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('HTTP 403', result.stdout)
        self.assertIn('created without cards:create', result.stdout)
        # The success line comes first, so the 403 does not read as a failure.
        self.assertLess(result.stdout.index('through the alias API'), result.stdout.index('HTTP 403'))
        # The Cards API can be skipped outright.
        skipped = subprocess.run(['/bin/bash', str(KIT / 'awg'), 'session'], env={**self.env, 'AWG_CARD_STORE': 'aliases'},
                                 capture_output=True, text=True, timeout=20)
        self.assertEqual(skipped.returncode, 0, skipped.stderr)
        self.assertIn('through the alias API', skipped.stdout)
        self.assertNotIn('HTTP 403', skipped.stdout)
        # An account the kit did not create is told what it lacks before anything is refused.
        note = result.stdout.split('Note: this service account lacks: ')[1].splitlines()[0]
        self.assertIn('cards:create', note)
        self.assertIn('agent-gateway:read', note)
        self.assertNotIn('aliases:write', note)
        self.assertLess(result.stdout.index('Note:'), result.stdout.index('HTTP 403'))
        request = (self.root / 'session-request').read_text()
        self.assertIn('tok_fixture_pan', request)
        self.assertIn('tok_fixture_cvc', request)

    def test_session_goes_out_through_a_saved_egress_proxy_when_asked(self):
        (self.state / 'sandbox.env').write_text('VGS_TENANT=tntFixture\nVGS_CLIENT_ID=fixture\nVGS_CLIENT_SECRET=fixture\n')
        proxy = {'type': 'custom', 'scheme': 'https', 'hostname': 'egress.example', 'port': 8443,
                 'username': 'fixture-user', 'password': 'fixture-egress-secret'}
        (self.state / '.proxy-controls-egress.json').write_text(json.dumps(
            {'version': 1, 'profiles': [{'id': 'a' * 32, 'name': 'Fixture Proxy', 'proxy': proxy}]}))
        self.script('curl', '''
out=""
args="$*"
while [ "$#" -gt 0 ]; do
  if [ "$1" = -o ]; then shift; out="$1"; fi
  shift
done
if [[ "$args" = *openid-connect/token* ]]; then
  printf '%s' '{"access_token":"fixture-token"}'
elif [[ "$args" = *sandbox.vgsapi.com/cards* ]]; then
  printf '%s' '{"data":{"id":"CRFixture","attributes":{"pan_alias":"tok_fixture_pan","cvc_alias":"tok_fixture_cvc","bin":"411111"}}}' > "$out"
  printf 201
elif [[ "$args" = *sandbox.vgsapi.com/reveal-sessions* ]]; then
  printf '%s' "$args" > "$FIXTURE_ROOT/session-args"
  printf '%s' '{"data":{"id":"RSFixture","attributes":{"expires_at":"2099-01-01T00:00:00Z","egress_proxy_settings":{"type":"custom","scheme":"https","hostname":"egress.example","port":8443,"username":"fixture-user","has_password":true}}}}' > "$out"
  printf 201
else exit 94; fi''')

        def session(name):
            return subprocess.run(['/bin/bash', str(KIT / 'awg'), 'session'], env={**self.env, 'AWG_EGRESS': name},
                                  capture_output=True, text=True, timeout=20)
        result = session('fixture proxy')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('"egress_proxy": "egress.example:8443"', result.stdout)
        # The proxy's password stays off the command line and out of the output.
        self.assertNotIn('fixture-egress-secret', (self.root / 'session-args').read_text() + result.stdout + result.stderr)
        # The Control Panel reads the proxy's credentials for the session from the saved request.
        saved = json.loads((self.state / 'sessions/RSFixture.request.json').read_text())
        self.assertEqual(saved['data']['attributes']['egress_proxy_settings'], proxy)
        self.assertEqual(list((self.state / 'sessions').glob('new.*')), [])
        unknown = session('Other Proxy')
        self.assertNotEqual(unknown.returncode, 0)
        self.assertIn('Saved: Fixture Proxy', unknown.stderr)

    def test_a_refusal_with_the_card_scope_is_reported_as_the_tenants_not_the_accounts(self):
        (self.state / 'sandbox.env').write_text('VGS_TENANT=tntFixture\nVGS_CLIENT_ID=fixture\nVGS_CLIENT_SECRET=fixture\n')
        every = ['cards:create', 'cards:read', 'cards:update', 'aliases:write', 'reveal-sessions:read',
                 'reveal-sessions:write', 'agent-gateway:read', 'agent-gateway:write']
        token = 'e30.' + base64.urlsafe_b64encode(json.dumps({'scope': ' '.join(every)}).encode()).decode().rstrip('=') + '.sig'
        self.script('curl', '''
out=""
args="$*"
while [ "$#" -gt 0 ]; do
  if [ "$1" = -o ]; then shift; out="$1"; fi
  shift
done
if [[ "$args" = *openid-connect/token* ]]; then
  printf '%s' '{"access_token":"''' + token + '''"}'
elif [[ "$args" = *sandbox.vgsapi.com/cards* ]]; then
  printf '%s\\n' "$args" | sed -E 's/Bearer [^ ]+/Bearer <token>/' > "$FIXTURE_ROOT/card-call"
  printf '%s' '{"errors":[{"status":"403","detail":"synthetic: no account for these credentials"}]}' > "$out"
  printf 403
elif [[ "$args" = *vault-api.verygoodvault.com/aliases* ]]; then
  printf '%s' '{"data":[{"aliases":[{"alias":"tok_fixture_pan","format":"UUID"}]},{"aliases":[{"alias":"tok_fixture_cvc","format":"UUID"}]}]}' > "$out"
  printf 201
elif [[ "$args" = *sandbox.vgsapi.com/reveal-sessions* ]]; then
  printf '%s' '{"data":{"id":"RSFixture","attributes":{"expires_at":"2099-01-01T00:00:00Z"}}}' > "$out"
  printf 201
else exit 94; fi''')
        result = self.run_awg('session')
        self.assertEqual(result.returncode, 0, result.stderr)
        # The card request names the tenant, as the session request does.
        self.assertIn('VGS-Tenant: tntFixture', (self.root / 'card-call').read_text())
        self.assertIn('through the alias API', result.stdout)
        # VGS's own reason is shown, then what it means and who can act on it.
        self.assertIn('synthetic: no account for these credentials', result.stdout)
        self.assertIn('the refusal is about tenant tntFixture, not the account', result.stdout)
        self.assertIn('no payment account', result.stdout)
        self.assertNotIn('service account lacks', result.stdout)
        self.assertNotIn('setup --force', result.stdout)

    def test_scope_granted_as_a_role_but_absent_from_the_token_is_reported_as_such(self):
        (self.state / 'sandbox.env').write_text('VGS_TENANT=tntFixture\nVGS_CLIENT_ID=fixture\nVGS_CLIENT_SECRET=fixture\n')
        every = ['cards:create', 'cards:read', 'cards:update', 'aliases:write', 'reveal-sessions:read',
                 'reveal-sessions:write', 'agent-gateway:read', 'agent-gateway:write']
        # All eight are roles; the scope claim, which the APIs read, omits two.
        claims = {'scope': ' '.join(s for s in every if s not in ('cards:create', 'cards:update')),
                  'resource_access': {'fixture': {'roles': every}}}
        token = 'e30.' + base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip('=') + '.sig'
        self.script('curl', '''
out=""
args="$*"
while [ "$#" -gt 0 ]; do
  if [ "$1" = -o ]; then shift; out="$1"; fi
  shift
done
if [[ "$args" = *openid-connect/token* ]]; then
  printf '%s' '{"access_token":"''' + token + '''"}'
elif [[ "$args" = *sandbox.vgsapi.com/cards* ]]; then
  printf '%s' '{"errors":[{"status":"403"}]}' > "$out"
  printf 403
elif [[ "$args" = *vault-api.verygoodvault.com/aliases* ]]; then
  printf '%s' '{"data":[{"aliases":[{"alias":"tok_fixture_pan","format":"UUID"}]},{"aliases":[{"alias":"tok_fixture_cvc","format":"UUID"}]}]}' > "$out"
  printf 201
elif [[ "$args" = *sandbox.vgsapi.com/reveal-sessions* ]]; then
  printf '%s' '{"data":{"id":"RSFixture","attributes":{"expires_at":"2099-01-01T00:00:00Z"}}}' > "$out"
  printf 201
else exit 94; fi''')
        result = self.run_awg('session')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('was granted cards:create, cards:update, but VGS leaves them out of its access token', result.stdout)
        self.assertNotIn('service account lacks', result.stdout)
        self.assertNotIn('setup --force', result.stdout)
        self.assertIn('its access token does not carry it', result.stdout)


if __name__ == '__main__': unittest.main()
