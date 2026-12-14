# correspond.channels.webhook

Webhook: POST a draft as JSON to an operator-configured URL, optionally HMAC-signed (send only).

### References

`webhook:<alias>`, an alias being 1-64 of `a-z`, `0-9` and `-` (case is
folded). A reference never holds the URL, because a webhook URL is often a bearer secret
(a path token). The alias is resolved, in this order:

1. `$CORRESPOND_WEBHOOK_URL_<ALIAS>` (upper case, `-` as `_`);
2. on macOS, the Keychain item `correspond-webhook-url-<alias>`.

A dry run reads the URL, from the environment or the Keychain, only to name its host in the plan
(an approver needs the destination); the signing secret is looked up when sending, and the plan
says so. The URL must be `http` or `https` with a host and no embedded credentials; any
other scheme is refused, and a redirect is never followed (the answer is a 3xx, so the message
is reported `unconfirmed`: the receiver may have accepted it, and it is not re-posted somewhere else). A URL is kept out of every plan and
error message: they name the host at most.

The body is one JSON object, `{"text": ..., "title": ..., "priority": ...}` (a key whose
value is unset is left out), sent as ASCII JSON (non-ASCII text as `\uXXXX` escapes) with sorted
keys and no extra whitespace. When a
secret is configured (`$CORRESPOND_WEBHOOK_SECRET_<ALIAS>`, else `$CORRESPOND_WEBHOOK_SECRET`,
else the Keychain item `correspond-webhook-secret-<alias>`, else the shared one) the exact body bytes are signed with HMAC-SHA256 and the header named
by `signature_header` (default `X-Signature`) carries `sha256=<hex>`, the form GitHub
and most receivers verify.

```pycon
>>> Webhook().parse_ref("ops").kind
'alias'
```

### Functions

| [`alias_env`](#correspond.channels.webhook.alias_env)(alias)   | The environment variable holding one alias's URL.                |
|---------------------------------------------------------------------|------------------------------------------------------------------|
| [`secret_env`](#correspond.channels.webhook.secret_env)(alias)  | The environment variable holding one alias's own signing secret. |
| [`sign`](#correspond.channels.webhook.sign)(body, secret) | `sha256=<hex>`: the HMAC-SHA256 of `body` under `secret`.        |

### Classes

| [`Webhook`](#correspond.channels.webhook.Webhook)(\*[, http, timeout, keychain, ...])   | A JSON webhook behind an alias: send only.   |
|------------------------------------------------------------------------------------------------|----------------------------------------------|

### *class* correspond.channels.webhook.Webhook(\*, http=<function urllib_http>, timeout=None, keychain=None, keychain_available=None)

Bases: [`object`](https://docs.python.org/3/builtins/functions.html#object)

A JSON webhook behind an alias: send only.

#### audience(ref, `*`, draft=None)

Public and incomplete: a webhook reaches whatever its receiver does, and nothing here can tell what.

* **Return type:**
  [`Audience`](correspond.model.html.md#correspond.model.Audience)

#### *property* capabilities *: [Capabilities](correspond.model.html.md#correspond.model.Capabilities)*

Send only, with a title and a priority carried in the JSON body.

#### parse_ref(id)

An alias: 1-64 of `a-z`, `0-9` and `-`, case folded; never a URL.

* **Return type:**
  [`ConversationRef`](correspond.model.html.md#correspond.model.ConversationRef)

#### send(ref, draft, `*`, dry_run=False)

POST the draft as JSON to the alias’s URL.

* **Return type:**
  [`SendResult`](correspond.model.html.md#correspond.model.SendResult)

### correspond.channels.webhook.alias_env(alias)

The environment variable holding one alias’s URL.

```pycon
>>> alias_env("job-done")
'CORRESPOND_WEBHOOK_URL_JOB_DONE'
```

* **Return type:**
  [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)

### correspond.channels.webhook.secret_env(alias)

The environment variable holding one alias’s own signing secret.

```pycon
>>> secret_env("job-done")
'CORRESPOND_WEBHOOK_SECRET_JOB_DONE'
```

* **Return type:**
  [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)

### correspond.channels.webhook.sign(body, secret)

`sha256=<hex>`: the HMAC-SHA256 of `body` under `secret`.

```pycon
>>> sign(b"hello", "k").startswith("sha256=")
True
```

* **Return type:**
  [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)
