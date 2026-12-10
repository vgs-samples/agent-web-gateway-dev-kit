load("@vgs//vault", vault="vault")
load("@stdlib//json", json="json")
adapter_input = None

# Generic field reveal (route.request). One source serves every provider: what to
# reveal comes from the binding's constant inputs, not from this file.
#
# Inputs (constants on the binding):
#   content_type  "form" (application/x-www-form-urlencoded) or "json" (application/json, */*+json)
#   pan_fields    JSON array. form: decoded field names, e.g. ["card[number]"].
#                 json: key paths as arrays, e.g. [["card", "number"], ["items", 0, "pan"]].
#   cvc_fields    JSON array, same shape as pan_fields.
#   path_glob     optional. The request path must match it; "*" matches within one
#                 path segment only, so a broad binding glob cannot reach nested paths.
#                 One trailing slash on either side is ignored.
#
# Behaviour:
#   - Requests on other paths, with other content types, or without a nonempty
#     configured field pass through unchanged and reveal nothing.
#   - Only the stand-ins actually submitted in configured fields are revealed. The
#     function never selects a replacement card, never requires both PAN and CVC,
#     and never reads or changes expiry.
#   - A PAN stand-in typed with spaces or dashes is revealed without them; the real
#     PAN is written back without separators. Values that are not all digits are left alone.
#     A JSON number stand-in is revealed and written back as a number.
#   - Form bodies keep every other pair byte-for-byte. JSON bodies are parsed and
#     serialized again, so whitespace and escaping may change; values are kept.
#   - A reveal that does not return one value per stand-in stops the request with
#     GENERIC_REVEAL_UNAVAILABLE. A malformed configuration stops it with
#     GENERIC_REVEAL_BAD_CONFIG.

FORM_TYPE = "application/x-www-form-urlencoded"


def media_types(input):
    return [v.lower().split(";", 1)[0].strip() for k, v in input.headers() if k.lower() == "content-type"]


def is_json_type(value):
    return value == "application/json" or (len(value) > 5 and value[len(value) - 5:] == "+json")


def all_digits(text):
    if len(text) == 0:
        return False
    for i in range(len(text)):
        if text[i] not in "0123456789":
            return False
    return True


def request_path(input):
    path = input.uri().split("?", 1)[0].split("#", 1)[0]
    if "://" in path:
        rest = path.split("://", 1)[1]
        path = "/" + rest.split("/", 1)[1] if "/" in rest else "/"
    return path


def segment_matches(pattern, text):
    # "*" matches any run of characters inside one segment. No recursion or while loop.
    n = len(text)
    reach = [True] + [False for i in range(n)]
    for p in range(len(pattern)):
        following = [False for i in range(n + 1)]
        if pattern[p] == "*":
            seen = False
            for i in range(n + 1):
                seen = seen or reach[i]
                following[i] = seen
        else:
            for i in range(n):
                if reach[i] and text[i] == pattern[p]:
                    following[i + 1] = True
        reach = following
    return reach[n]


def without_trailing_slash(path):
    # "/v1/tokens/" and "/v1/tokens" are the same route; the root "/" stays as it is.
    if len(path) > 1 and path[len(path) - 1] == "/":
        return path[:-1]
    return path


def path_matches(glob, path):
    if glob == None or glob == "":
        return True
    glob = without_trailing_slash(glob)
    path = without_trailing_slash(path)
    want = glob.split("/")
    have = path.split("/")
    if len(want) != len(have):
        return False
    for i in range(len(want)):
        if not segment_matches(want[i], have[i]):
            return False
    return True


def configured(input, name):
    raw = adapter_input(input, name)
    if raw == None or raw == "":
        return []
    value = raw
    if type(raw) == "string":
        value = json.loads(raw)
    if type(value) != "list":
        fail("GENERIC_REVEAL_BAD_CONFIG")
    return value


def standin(role, value):
    if type(value) == "int" and value >= 0:
        return str(value)
    if type(value) != "string":
        return None
    text = value.strip()
    if role == "pan":
        text = text.replace(" ", "").replace("-", "")
    if not all_digits(text):
        return None
    return text


def reveal(submitted):
    plain = vault.reveal(submitted)
    if plain == None or len(plain) != len(submitted):
        fail("GENERIC_REVEAL_UNAVAILABLE")
    for value in plain:
        if value == None or str(value) == "":
            fail("GENERIC_REVEAL_UNAVAILABLE")
    return [str(value) for value in plain]


def form_decode_ascii(value):
    # Decode once. Non-ASCII escapes stay raw; the native urllib decoder is avoided.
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


def reveal_form(input, body, pan, cvc):
    roles = {}
    for name in pan:
        if type(name) != "string":
            fail("GENERIC_REVEAL_BAD_CONFIG")
        roles[name] = "pan"
    for name in cvc:
        if type(name) != "string":
            fail("GENERIC_REVEAL_BAD_CONFIG")
        roles[name] = "cvc"
    pairs = body.split("&")
    positions = []
    submitted = []
    for i in range(len(pairs)):
        parts = pairs[i].split("=", 1)
        if len(parts) != 2:
            continue
        role = roles.get(form_decode_ascii(parts[0]))
        if role == None:
            continue
        value = standin(role, form_decode_ascii(parts[1]))
        if value == None:
            continue
        positions.append(i)
        submitted.append(value)
    if not submitted:
        return input
    values = dict(zip(positions, reveal(submitted)))
    input.set_body("&".join([pairs[i].split("=", 1)[0] + "=" + form_value(values[i]) if i in values else pairs[i] for i in range(len(pairs))]))
    return input


def child(node, key):
    if type(key) == "int":
        if type(node) == "list" and key >= 0 and key < len(node):
            return node[key]
        return None
    if type(key) == "string" and type(node) == "dict":
        return node.get(key)
    return None


def parent_of(document, keys):
    node = document
    for key in keys[:-1]:
        node = child(node, key)
        if node == None:
            return None
    return node


def reveal_json(input, body, pan, cvc):
    start = body.strip()[:1]
    if start != "{" and start != "[":
        return input
    document = json.loads(body)
    targets = []
    submitted = []
    for role, paths in [("pan", pan), ("cvc", cvc)]:
        for keys in paths:
            if type(keys) != "list" or len(keys) == 0:
                fail("GENERIC_REVEAL_BAD_CONFIG")
            parent = parent_of(document, keys)
            if parent == None:
                continue
            value = standin(role, child(parent, keys[-1]))
            if value == None:
                continue
            targets.append([parent, keys[-1]])
            submitted.append(value)
    if not submitted:
        return input
    plain = reveal(submitted)
    for i in range(len(targets)):
        parent = targets[i][0]
        key = targets[i][1]
        # A stand-in sent as a JSON number is written back as a number.
        parent[key] = int(plain[i]) if type(parent[key]) == "int" and all_digits(plain[i]) else plain[i]
    input.set_body(json.dumps(document))
    return input


def process(input, ctx):
    if not path_matches(adapter_input(input, "path_glob"), request_path(input)):
        return input
    body = input.body()
    if type(body) != "string" or body == "":
        return input
    mode = adapter_input(input, "content_type")
    types = media_types(input)
    if mode == "form":
        if FORM_TYPE not in types:
            return input
        return reveal_form(input, body, configured(input, "pan_fields"), configured(input, "cvc_fields"))
    if mode == "json":
        if not any([is_json_type(t) for t in types]):
            return input
        return reveal_json(input, body, configured(input, "pan_fields"), configured(input, "cvc_fields"))
    fail("GENERIC_REVEAL_BAD_CONFIG")
