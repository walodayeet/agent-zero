# Secrets masking and placeholders

Agent Zero masks secret values in streamed output, tool results and logs so a key
never reaches the model or the chat history. Two rules matter in practice.

## What gets masked

A stored value becomes `§§secret(KEY)` wherever it appears (stdout, tool result,
log item). `§§secret(KEY)` is restored to the real value by
`SecretsManager.replace_placeholders()` when a prompt is sent, so aliases stay
usable inside prompts and scripts.

## What is deliberately NOT masked

Masking a non-secret produces enormous output bloat and confuses the model — for
example registering `HERMES_VPS_USER=walos` replaced every `/home/walos` path and
every `walos@host` shell prompt with `§§secret(HERMES_VPS_USER)`.

`helpers/secrets.py::should_mask(key, value)` skips:

1. empty values;
2. values equal to the current OS username (`getpass.getuser()`);
3. keys listed in `A0_SECRETS_NOMASK` (comma separated, case-insensitive),
   e.g. `A0_SECRETS_NOMASK=BUILD_HOST,PROJECT_SLUG`.

Everything else (tokens, passwords, IPs) is still masked. Values shorter than the
`min_length` argument of `mask_values` (default 4) are skipped by the plain-text
path as before.

Streaming tool output uses the same rule: `create_streaming_filter()` filters the
map first, so a username never becomes a placeholder mid-stream.

## If you still see `§§secret(...)` in output

- That key's value is a genuine secret: expected.
- You registered a non-secret (hostname, username, project name): add it to
  `A0_SECRETS_NOMASK` or remove it from `usr/secrets.env`.
- Data written before the fix (old chat logs) keeps its placeholders; new output
  is clean. Old chats can be scrubbed separately.

## Related

[Plugin capabilities](plugin-capabilities.md) · [Prompt latency](prompt-latency.md)
