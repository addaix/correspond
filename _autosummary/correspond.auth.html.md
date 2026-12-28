# correspond.auth

`correspond auth <channel>`: the one-time OAuth consent of a channel that logs in with OAuth (email, gmail, gdrive, gforms).

An operator command, never a tool: it opens a browser, so no agent surface (MCP, the skill)
offers it. The mechanism is `correspond.channels._oauth`; this module only reads the
settings, runs it and stores the refresh token: in the macOS Keychain (the item
`correspond-email-refresh_token`), else in a private file under the data root that
`$CORRESPOND_EMAIL_REFRESH_TOKEN` can be loaded from. The token is never printed, only
its length.

```pycon
>>> usage().splitlines()[0]
'usage: correspond auth email [--client CLIENT.json] [--user ADDRESS]'
```

### Module Attributes

| [`AUTH_COMMANDS`](#correspond.auth.AUTH_COMMANDS)     | they open a browser or prompt.   |
|--------------------------------------------------------------------|----------------------------------|
| [`OPERATOR_COMMANDS`](#correspond.auth.OPERATOR_COMMANDS) | no agent surface offers them.    |

### Functions

| [`auth_main`](#correspond.auth.auth_main)(argv, \*[, callback, http, run, ...])   | Run `auth <channel>` for a channel of `CONSENT`; the exit status (0 stored, 2 usage or a refusal).   |
|----------------------------------------------------------------------------------------------------|------------------------------------------------------------------------------------------------------|
| [`store_secret`](#correspond.auth.store_secret)(service, secret, \*[, run, ...])     | Keep `secret`: in the Keychain when it takes it (and reads it back), else a 0600 file.               |
| `usage`()                                                                                          |                                                                                                      |

### correspond.auth.AUTH_COMMANDS *= frozenset({'auth'})*

they open a browser or prompt.

* **Type:**
  The commands [`auth_main()`](#correspond.auth.auth_main) runs

### correspond.auth.OPERATOR_COMMANDS *= frozenset({'auth', 'release', 'rewrite-copies'})*

no agent surface offers them. Besides
[`AUTH_COMMANDS`](#correspond.auth.AUTH_COMMANDS), those of [`correspond.tools.OPERATOR_TOOLS`](correspond.tools.html.md#correspond.tools.OPERATOR_TOOLS): `release` (sends
a held write) and `rewrite-copies` (rewrites stored copies).

* **Type:**
  Commands the CLI has that are no tools

### correspond.auth.auth_main(argv, \*, callback=None, http=<function urllib_http>, run=<function run>, data_dir=None, out=<built-in function print>)

Run `auth <channel>` for a channel of `CONSENT`; the exit status (0 stored, 2 usage or a refusal).

* **Return type:**
  [`int`](https://docs.python.org/3/builtins/functions.html#int)

### correspond.auth.store_secret(service, secret, \*, run=<function run>, data_dir=None, token_file='email-oauth/refresh_token', env='CORRESPOND_EMAIL_REFRESH_TOKEN')

Keep `secret`: in the Keychain when it takes it (and reads it back), else a 0600 file. Where, as words.

* **Return type:**
  [`str`](https://docs.python.org/3/builtins/stdtypes.html#str)
