# SCAFFOLD (route.request), drafted from a checkout capture by adapter_draft.py.
# Adapted from tools/sitecheck/adapters/_template-cse/encrypt.star. Complete every line carrying
# the adapter-draft TODO marker, delete the marker, then test locally with independent decryption under a test
# key you own (skills/vgs-checkout-adapter/references/local-larky.md). Deployment refuses this file
# while a marker remains. Do not guess the envelope: read the provider's public SDK.@@EXAMPLE@@
#
# The browser encrypted the agent's stand-ins with the provider's key. Nobody can decrypt that and
# nobody needs to: this function replaces those fields with the real values, revealed from the vault
# and encrypted with the same key (stored by capture.star) in the same format.
#
# Ciphertext the capture showed (entry, host, path, field, shape):
@@CIPHER_EVIDENCE@@
load("@vgs//agent_gateway", session="session")
load("@vgs//vault", vault="vault")
load("@stdlib//json", json="json")
adapter_input = None

SESSION_KEY = "psp_public_key"
# Where the ciphertext sits: JSON key paths as lists, or form field names as strings.
CIPHER_FIELDS = @@CIPHER_FIELDS@@
@@ROLES@@
# Non-secret values come from the session context, never from the vault: role -> context key.
CONTEXT_ROLES = {"expiryMonth": "expiry_month", "expiryYear": "expiry_year"}


def public_key(stored):
    fail("TODO(adapter-draft): convert the stored key (kind @@KEY_KIND@@) into what envelope() needs")


def plaintext(role, value):
    fail("TODO(adapter-draft): build the exact plaintext the provider SDK encrypts for this role")


def envelope(text, key):
    fail("TODO(adapter-draft): encrypt text with key exactly as the provider SDK does (shape @@SHAPES@@)")


def field_key(field):
    # The ROLES key: "$.a.b[0]" for a JSON key path, the name itself for a form field.
    if type(field) != "list":
        return field
    return "$" + "".join(["[" + str(k) + "]" if type(k) == "int" else "." + k for k in field])


def child(node, key):
    if type(key) == "int":
        if type(node) == "list" and key >= 0 and key < len(node):
            return node[key]
        return None
    if type(node) == "dict":
        return node.get(key)
    return None


def json_parent(document, keys):
    node = document
    for key in keys[:-1]:
        node = child(node, key)
        if node == None:
            return None
    return node


def form_decode_ascii(value):
    output = []
    skip = 0
    for i in range(len(value)):
        if i < skip:
            continue
        if value[i] == "+":
            output.append(" ")
        elif value[i] == "%" and i + 2 < len(value) and all([c in "0123456789abcdefABCDEF" for c in [value[i + 1], value[i + 2]]]):
            code = int(value[i + 1:i + 3], 16)
            output.append(chr(code) if code < 128 else value[i:i + 3])
            skip = i + 3
        else:
            output.append(value[i])
    return "".join(output)


def form_value(value):
    return str(value).replace("%", "%25").replace("&", "%26").replace("=", "%3D").replace("+", "%2B").replace(" ", "+")


def values_for(input, present):
    # present: role names whose fields the request carries. Reveal only what is submitted and the card has.
    label = adapter_input(input, "card_label")
    card = session.card(label) if label else session.card()
    aliases = {"number": card.number, "cvc": getattr(card, "cvc", None)}
    secret = [role for role in present if role in aliases and aliases[role]]
    values = {}
    if secret:
        for role, value in zip(secret, vault.reveal([aliases[role] for role in secret])):
            values[role] = value
    for role in present:
        if role in CONTEXT_ROLES and session.context(CONTEXT_ROLES[role]) != None:
            values[role] = str(session.context(CONTEXT_ROLES[role]))
    return values


def process(input, ctx):
    text = input.body()
    if type(text) != "string" or text == "":
        return input
    is_json = text.strip()[:1] in ["{", "["]
    document = json.loads(text) if is_json else None
    pairs = [] if is_json else text.split("&")
    found = {}
    for field in CIPHER_FIELDS:
        role = ROLES.get(field_key(field))
        if role == None:
            continue
        if is_json and type(field) == "list":
            parent = json_parent(document, field)
            if parent != None and type(child(parent, field[-1])) == "string":
                found[field_key(field)] = role
        elif not is_json and type(field) == "string":
            for pair in pairs:
                if form_decode_ascii(pair.split("=", 1)[0]) == field:
                    found[field_key(field)] = role
    if not found:
        return input
    stored = session.get(SESSION_KEY)
    if not stored:
        fail("Load the payment form in this session first: the provider's key was not captured")
    key = public_key(stored)
    values = values_for(input, [found[k] for k in found])
    for field in CIPHER_FIELDS:
        role = found.get(field_key(field))
        if role == None or role not in values:
            continue
        sealed = envelope(plaintext(role, values[role]), key)
        if is_json:
            json_parent(document, field)[field[-1]] = sealed
        else:
            pairs = [p.split("=", 1)[0] + "=" + form_value(sealed) if form_decode_ascii(p.split("=", 1)[0]) == field else p for p in pairs]
    input.set_body(json.dumps(document) if is_json else "&".join(pairs))
    return input
