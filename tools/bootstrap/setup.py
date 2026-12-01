#!/usr/bin/env python3
"""Provision Sandbox credentials through the kit's private VGS CLI.

CLI YAML (including tenant links and one-time secrets) stays in a private journal.
An attempt whose one-time secret never reached disk is started again, naming the unused account.
"""
import argparse
import base64
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import urlencode
from urllib.request import Request, urlopen
import uuid

import yaml

API = "https://sandbox.vgsapi.com"
AUTH = "https://auth.verygoodsecurity.com/auth/realms/vgs/protocol/openid-connect/token"
SCOPES = (
    "cards:create", "cards:read", "cards:update", "aliases:write",
    "reveal-sessions:read", "reveal-sessions:write",
    "agent-gateway:read", "agent-gateway:write",
)
TEMPLATE = "agent-web-gateway-admin"
LOOKUP_SECONDS = 60  # one tenant lookup; a slow or refused lookup never stops setup
LOOKUP_LIMIT = 4     # other Sandbox tenants examined when the first choice cannot store cards


class SetupError(Exception):
    pass


def private_write(path, text):
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w") as handle:
        os.chmod(temporary, 0o600)
        handle.write(text)
    temporary.replace(path)


def read_yaml(path):
    try:
        value = yaml.safe_load(path.read_text())
        if not isinstance(value, dict):
            raise ValueError()
        return value
    except (OSError, ValueError, yaml.YAMLError):
        raise SetupError("VGS CLI returned unexpected output. Inspect the private setup files locally.") from None


class CLIRejected(SetupError):
    """The CLI ran to completion and reported an error."""


def apply_was_rejected(directory):
    """True when an earlier apply finished with an error and printed no account."""
    try:
        return ((directory / "apply-output.yaml").stat().st_size == 0
                and (directory / "apply-output.yaml.stderr").stat().st_size > 0)
    except OSError:
        return False


class CLI:
    def __init__(self, executable, directory):
        self.executable, self.directory = executable, directory
        # A personal login must not silently become inherited service-account auth.
        self.environment = {k: v for k, v in os.environ.items() if not k.startswith("VGS_")}

    def run(self, args, filename, timeout=None):
        output = self.directory / filename
        with output.open("w") as stdout, (self.directory / (filename + ".stderr")).open("w") as stderr:
            try:
                result = subprocess.run([self.executable, *args], cwd=self.directory, env=self.environment,
                                        stdout=stdout, stderr=stderr, timeout=timeout)
            except subprocess.TimeoutExpired:
                raise SetupError(f"VGS CLI {' '.join(args[:2])} did not answer in {timeout} seconds.") from None
        if result.returncode:
            # A positive exit code is the CLI reporting an error; a signal is an interruption.
            raise (CLIRejected if result.returncode > 0 else SetupError)(f"VGS CLI {' '.join(args[:2])} failed. Inspect {output.name}.stderr in the private setup directory.")
        return output

    def login(self):
        print(f"Complete VGS login in your browser. If it does not open, inspect {self.directory / 'login.log'} locally.", flush=True)
        self.run(["login"], "login.log")


def choose_organization(document, requested=None, prompt=input):
    organizations = document.get("data", [])
    if not isinstance(organizations, list) or not organizations:
        raise SetupError("No organizations are available to this VGS login.")
    choices = {item["id"]: item for item in organizations
               if isinstance(item, dict) and re.fullmatch(r"AC[A-Za-z0-9]+", item.get("id", ""))}
    if requested is None:
        print("Available organizations:")
        for identifier, item in choices.items():
            # Keep terminal control characters out of names from remote data.
            name = str(item.get("attributes", {}).get("name", ""))
            print(f"  {identifier}  {''.join(c for c in name if c.isprintable())}")
        try:
            requested = prompt("Which organization should this dev kit use? Enter its AC… ID: ").strip()
        except EOFError:
            raise SetupError("Confirm an organization, then run ./awg setup --organization AC….") from None
    if requested not in choices:
        raise SetupError("The selected organization is not in the VGS login's organization list.")
    return requested


def sandbox_tenants(document, organization):
    """The organization's Sandbox tenants in selection order, as (not the dedicated tenant, tenant ID)."""
    candidates = []
    for item in document.get("data", []):
        attributes = item.get("attributes", {})
        owner = item.get("relationships", {}).get("organization", {}).get("data", {}).get("id")
        tenant = attributes.get("identifier", "")
        if (owner == organization and attributes.get("environment") == "SANDBOX"
                and re.fullmatch(r"tnt[A-Za-z0-9]+", tenant)):
            candidates.append((attributes.get("name") != "Agent Web Gateway Dev Kit", tenant))
    return sorted(candidates)


def choose_tenant(document, organization, requested=None):
    candidates = sandbox_tenants(document, organization)
    allowed = {tenant for _, tenant in candidates}
    if requested and requested not in allowed:
        raise SetupError("The requested tenant is not a Sandbox tenant in the confirmed organization.")
    if not candidates:
        raise SetupError("This organization has no accessible Sandbox tenant. Have its administrator provision one, then retry.")
    return requested or candidates[0][1]


def has_payment_account(cli, tenant):
    """Whether VGS lists a payment account for the tenant, which the Cards API looks up. None if the CLI cannot say."""
    try:
        data = read_yaml(cli.run(["get", "tenant", "--tenant", tenant], f"tenant-{tenant}.yaml", timeout=LOOKUP_SECONDS)).get("data")
    except SetupError:
        return None
    accounts = data.get("accounts") if isinstance(data, dict) else None
    return bool(accounts) if isinstance(accounts, list) else None


def reads_sessions(cli, tenant):
    """Whether this login can read the tenant's reveal sessions, the same read setup checks for the new account."""
    try:
        cli.run(["get", "reveal-sessions", "--tenant", tenant], f"sessions-{tenant}.yaml", timeout=LOOKUP_SECONDS)
        return True
    except SetupError:
        return False


def tenant_that_stores_cards(cli, document, organization, tenant, requested=None):
    """The tenant setup chose, unless VGS shows it cannot store cards and another Sandbox tenant can.

    A tenant without a payment account answers the Cards API with 403 whatever the service account holds.
    Setup moves only on evidence: the other tenant has that account and its reveal sessions can be read.
    A requested tenant and the dedicated one are kept; the kit then stores the test card through the alias API.
    """
    if has_payment_account(cli, tenant) is not False:
        return tenant
    candidates = sandbox_tenants(document, organization)
    kept = requested or (False, tenant) in candidates
    for _, other in ([] if kept else candidates[:LOOKUP_LIMIT + 1]):
        if other != tenant and has_payment_account(cli, other) and reads_sessions(cli, other):
            print(f"Sandbox tenant {tenant} has no payment account, so its Cards API refuses cards. "
                  f"Choosing {other}, which has one.")
            return other
    print(f"Note: Sandbox tenant {tenant} has no payment account, so its Cards API refuses cards.")
    print("      The kit stores the test card through the alias API instead; nothing else is needed.")
    print("      To use the Cards API on this tenant, report the organization and tenant IDs to VGS.")
    return tenant


def missing_scopes(token):
    """Requested scopes the issued token does not carry; empty if the token cannot be read."""
    try:
        claims = json.loads(base64.urlsafe_b64decode(token.split(".")[1] + "==="))
        granted = set(claims.get("scope", "").split())
    except (IndexError, ValueError, AttributeError):
        return []
    if "cards:write" in granted:
        # Older accounts carry the broad card scope, which covers creating and updating cards.
        granted |= {"cards:create", "cards:update"}
    return [scope for scope in SCOPES if scope not in granted] if granted else []


def report_missing_scopes(token):
    missing = missing_scopes(token)
    if not missing:
        return
    print("Note: VGS issued this service account without: " + ", ".join(missing) + ".")
    if "cards:create" in missing:
        print("      The kit will store the test card through the alias API (aliases:write) instead of the Cards API."
              if "aliases:write" not in missing else
              "      The kit cannot store a test card with this account. Ask your VGS administrator to enable these scopes for the organization.")


def verify(credentials):
    """Read-only authentication and Agent Web Gateway permission checks; never echo responses."""
    try:
        request = Request(AUTH, data=urlencode({"grant_type": "client_credentials",
                          "client_id": credentials["VGS_CLIENT_ID"],
                          "client_secret": credentials["VGS_CLIENT_SECRET"]}).encode())
        with urlopen(request, timeout=30) as response:
            token = json.load(response)["access_token"]
        report_missing_scopes(token)
        headers = {"Authorization": "Bearer " + token,
                   "VGS-Tenant": credentials["VGS_TENANT"], "Accept": "application/vnd.api+json"}
        for endpoint in ("/reveal-sessions?limit=1", "/agent-gateway-destinations?limit=1"):
            with urlopen(Request(API + endpoint, headers=headers), timeout=30) as response:
                if response.status != 200:
                    raise ValueError()
    except Exception:
        raise SetupError("The saved account could not authenticate or read Sandbox Agent Web Gateway resources. "
                         "Check tenant enablement and permissions with your administrator, then rerun setup. "
                         "The saved creation result will be reused; no additional account will be created.") from None


def credentials_from_result(result, tenant):
    data = result.get("data", {})
    if (result.get("kind") != "ServiceAccount" or data.get("vaults") != [tenant]
            or not all(isinstance(data.get(k), str) and data[k] and not any(c in data[k] for c in "\r\n\0")
                       for k in ("clientId", "clientSecret"))):
        raise SetupError("The creation output has no usable tenant-scoped credentials. Inspect it privately; do not repeat creation.")
    return {"VGS_TENANT": tenant, "VGS_CLIENT_ID": data["clientId"],
            "VGS_CLIENT_SECRET": data["clientSecret"], "VGS_API": API, "VGS_AUTH_URL": AUTH}


def output_is_complete(path, tenant):
    """True when a saved apply output holds usable credentials for the tenant."""
    try:
        credentials_from_result(read_yaml(path), tenant)
        return True
    except SetupError:
        return False


def account_definition(cli, tenant, name):
    """The account to create: the CLI's Agent Web Gateway template when it has one, else the same scopes on a supported template."""
    try:
        template = read_yaml(cli.run(["generate", "service-account", "--template", TEMPLATE, "--tenant", tenant], "generated.yaml"))
        data = template.get("data")
        scopes = data.get("scopes") if isinstance(data, dict) else None
        if not isinstance(scopes, list):
            raise SetupError()
        # Keep everything the template defines. Its scopes stay only if they are exactly the kit's,
        # so a template can never widen what the kit asks for (cards:write also grants delete).
        if {item.get("name") if isinstance(item, dict) else None for item in scopes} != set(SCOPES):
            data["scopes"] = [{"name": scope} for scope in SCOPES]
        data.update(name=name, vaults=[tenant])
        return template
    except SetupError:
        pass
    # CLI releases without that template: generate a supported one and replace its permissions before any remote write.
    template = read_yaml(cli.run(["generate", "service-account", "--template", "vgs-cli", "--tenant", tenant], "generated.yaml"))
    template["data"] = {"name": name, "vaults": [tenant], "scopes": [{"name": scope} for scope in SCOPES]}
    return template


def onboard(state, executable, organization=None, tenant=None, force=False):
    credentials_file = state / "sandbox.env"
    pending = state / "setup-pending.json"
    if credentials_file.exists() and not force and not pending.exists():
        saved = dict(line.split("=", 1) for line in credentials_file.read_text().splitlines() if "=" in line)
        if organization or tenant:
            metadata = json.loads((state / "setup-selection.json").read_text()) if (state / "setup-selection.json").exists() else {}
            if ((organization and metadata.get("organization") != organization)
                    or (tenant and saved.get("VGS_TENANT") != tenant)):
                raise SetupError("Saved credentials target a different selection. Use --force to provision a replacement.")
        os.chmod(credentials_file, 0o600)
        verify(saved)
        print("Saved Sandbox credentials verified. No service account was created.")
        return

    if pending.exists():
        attempt = json.loads(pending.read_text())
        earlier = Path(attempt["directory"])
        if not (earlier / "created.yaml").exists():
            if output_is_complete(earlier / "apply-output.yaml", attempt["tenant"]):
                # Setup stopped after VGS answered: the account details are on disk, so use them.
                (earlier / "apply-output.yaml").replace(earlier / "created.yaml")
            else:
                # The one-time secret never reached this machine, so that attempt cannot be recovered.
                if not apply_was_rejected(earlier):
                    print("An earlier setup stopped before VGS returned the account's one-time secret. If a service "
                          f"account named awg-kit-{earlier.name[:12]} exists in the organization, it is unused and "
                          "an administrator can delete it.")
                print("Starting again.", flush=True)
                pending.unlink()
                organization = organization or attempt["organization"]

    if pending.exists():
        if ((organization and organization != attempt["organization"])
                or (tenant and tenant != attempt["tenant"]) or force):
            raise SetupError("A previous creation attempt needs recovery first. Rerun setup without --force or a different selection.")
        directory = Path(attempt["directory"])
        tenant = attempt["tenant"]
    else:
        directory = state / "setup" / uuid.uuid4().hex
        directory.mkdir(parents=True, mode=0o700)
        cli = CLI(executable, directory)
        cli.login()
        organization = choose_organization(read_yaml(cli.run(["get", "organizations"], "organizations.yaml")), organization)
        tenants = read_yaml(cli.run(["get", "tenants"], "tenants.yaml"))
        requested = tenant
        tenant = choose_tenant(tenants, organization, requested)
        tenant = tenant_that_stores_cards(cli, tenants, organization, tenant, requested)
        print(f"Using Sandbox tenant {tenant} in organization {organization}.", flush=True)
        # VGS rejects service-account names longer than 20 characters.
        template = account_definition(cli, tenant, "awg-kit-" + directory.name[:12])
        definition = directory / "service-account.yaml"
        private_write(definition, yaml.safe_dump(template))
        attempt = {"organization": organization, "tenant": tenant, "directory": str(directory)}
        # Persist before apply: the CLI create API has no idempotency key.
        private_write(pending, json.dumps(attempt))
        try:
            output = cli.run(["apply", "service-account", "-O", organization, "--file", str(definition)], "apply-output.yaml")
        except CLIRejected:
            # The CLI finished and returned no credentials: nothing to recover, so the next run may try again.
            pending.unlink()
            raise SetupError("VGS did not create the service account. The reason is in "
                             f"{directory / 'apply-output.yaml.stderr'}. Your login may lack permission to create "
                             "service accounts in this organization. Rerun ./awg setup once that is resolved.") from None
        credentials_from_result(read_yaml(output), tenant)
        output.replace(directory / "created.yaml")

    credentials = credentials_from_result(read_yaml(directory / "created.yaml"), tenant)
    verify(credentials)
    private_write(credentials_file, "".join(f"{key}={value}\n" for key, value in credentials.items()))
    private_write(state / "setup-selection.json", json.dumps(attempt))
    pending.unlink()
    (state / "sessions").mkdir(exist_ok=True, mode=0o700)
    print(f"Sandbox credentials saved privately and verified for {tenant}.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path,
                        default=Path(os.environ.get("AWG_HOME", Path.home() / ".vgs" / "awg")) / "sandbox",
                        help="Private Sandbox directory (default: ~/.vgs/awg/sandbox)")
    parser.add_argument("--vgs", required=True)
    parser.add_argument("--organization")
    parser.add_argument("--tenant")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    state = args.state_dir.expanduser().resolve()
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(state, 0o700)
    with (state / "setup.lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.exit(1, "error: another setup process is running.\n")
        try:
            onboard(state, args.vgs, args.organization, args.tenant, args.force)
        except (SetupError, OSError, ValueError, KeyError):
            error = sys.exc_info()[1]
            message = str(error) if isinstance(error, SetupError) else "Setup could not read or save its private state. Inspect it locally."
            parser.exit(1, "error: " + message + "\n")
        except KeyboardInterrupt:
            parser.exit(130, "\nSetup interrupted. Rerun setup to recover any saved creation result.\n")


if __name__ == "__main__":
    main()
