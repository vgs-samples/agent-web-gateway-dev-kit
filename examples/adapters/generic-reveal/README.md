# Generic reveal: one function, mappings in the binding

The [example binding](adapter.json) covers POST `payments.example/v1/checkouts/*`, a placeholder host. It shows the shape that the adapter draft step (`tools/vgs-proxy-controls/adapter_draft.py`) produces for a provider that posts card fields without encrypting them.

## When the function runs

```mermaid
sequenceDiagram
    participant B as Browser
    participant G as VGS Agent Web Gateway
    participant P as Payment provider
    B->>G: POST /v1/checkouts/*<br/>Card fields containing session stand-ins
    G->>G: Request trigger: reveal.star<br/>Reveal the configured fields
    G->>P: Forward the updated request
```

The [request function](functions/reveal.star) holds no provider names. The binding's constant inputs say what to reveal:

| Input | Meaning |
|---|---|
| `content_type` | `form` (URL-encoded) or `json` |
| `pan_fields`, `cvc_fields` | JSON arrays: decoded form field names, or JSON key paths such as `[["card","number"]]` |
| `path_glob` | Optional. The request path must match; `*` matches within one path segment, so nested paths pass through |

It reveals only the nonempty, all-digit stand-ins submitted in those fields. It never selects a replacement card, never requires both PAN and CVC, and never changes expiry. A PAN typed with spaces or dashes is revealed and written back without them, and a stand-in sent as a JSON number is written back as a number. Form bodies keep every other pair byte-for-byte; JSON bodies are serialized again, so whitespace may change. A reveal that returns no value stops the request with `GENERIC_REVEAL_UNAVAILABLE`; a malformed input stops it with `GENERIC_REVEAL_BAD_CONFIG`.

Providers that encrypt the card in the browser need capture and encrypt functions instead; see the [Adyen](../adyen/README.md) and [CyberSource](../cybersource/README.md) examples.

## Tests

[tests.mjs](tests.mjs) uses inline synthetic requests rather than a HAR fixture. It checks spaced PANs, CVC-only submissions, nested paths, other content types, blank and masked values, JSON bodies, vault failure and a malformed configuration. With the runtime prepared as in [the test instructions](../README.md#run-the-tests):

```sh
node examples/adapters/generic-reveal/tests.mjs --runtime-dir /absolute/private/larky-runtime
```

A passing local run proves the function's logic under host doubles. It does not prove gateway dispatch, host permissions or merchant acceptance.
