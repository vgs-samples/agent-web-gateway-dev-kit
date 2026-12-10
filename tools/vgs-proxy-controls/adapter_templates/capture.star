# SCAFFOLD (route.response), drafted from a checkout capture by adapter_draft.py.
# Adapted from tools/sitecheck/adapters/_template-cse/capture.star. Complete every line carrying
# the adapter-draft TODO marker, delete the marker, then test locally (skills/vgs-checkout-adapter/references/
# local-larky.md). Deployment refuses this file while a marker remains.
#
# It stores the provider's public key in the session so encrypt.star can read it. A response that is
# not the one expected changes nothing and stores nothing.
#
# Key material the capture showed (entry, host, path, kind):
@@KEY_EVIDENCE@@
load("@vgs//agent_gateway", session="session")
load("@vgs//vault", vault="vault")

SESSION_KEY = "psp_public_key"
KEY_KIND = @@KEY_KIND@@
@@KEY_MARKERS@@


def between(text, start, end):
    found = []
    for piece in text.split(start)[1:]:
        tail = piece.split(end, 1)
        if len(tail) == 2 and tail[0].strip() and tail[0].strip() not in found:
            found.append(tail[0].strip())
    return found


def plausible_key(value):
    # NOTE: tighten for the provider when you can, e.g. Adyen "10001|<hex>" or a JWK with "kty": "RSA".
    return type(value) == "string" and len(value) >= 64


def process(input, ctx):
    text = input.body()
    if type(text) != "string" or not KEY_START or not KEY_END:
        return input
    values = between(text, KEY_START, KEY_END)
    if len(values) != 1:
        return input
    value = KEY_PREFIX + values[0] + KEY_SUFFIX
    if not plausible_key(value):
        return input
    session.put(SESSION_KEY, value)
    # NOTE: store anything else the encryption needs (a server time, a key id) with session.put here.
    return input
