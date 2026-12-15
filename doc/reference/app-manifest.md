# App Manifest — `palmimo.toml`

An app that ships on Palmimo (a `pyproject.toml`-based Python project like the
examples in this repository) declares itself with one static file at its
root, `palmimo.toml`. A host reads only this file to list an app in a
catalog, build its parameter form, and launch it — it never imports or runs
the app's Python to find that out. `schema` declares the manifest's own
version; a future incompatible change to this format raises it.

## Example

`examples/teleop/palmimo.toml`, in full:

```toml
schema = 1
name = "teleop"
description = "Drive Palmimo from a phone or laptop browser over WebSocket, with live MJPEG camera video, on the same LAN."
command = ["palmimo-teleop", "--port", "{port}", "{no_camera}"]
url = "http://{host}:{port}/"
devices = ["camera", "motor_display"]

[params.port]
type = "int"
default = 8000
min = 1024
max = 65535
description = "HTTP/WebSocket port the teleop web app is served on."

[params.no_camera]
type = "bool"
default = false
flag = "--no-camera"
description = "Disable the head camera video feed."
```

## File name

An app directory may ship more than one manifest: a file named `palmimo.toml`
(the default) or `palmimo.<variant>.toml`, where `<variant>` matches
`^[a-z][a-z0-9-]{0,39}$`. Any other name in the directory (`palmimo_backup.toml`,
`palmimo.TOML`, `palmimo..toml`) is not a manifest and is ignored. Each
manifest file is an independent app with its own `name`, unique across the
catalog; a host that launches an app by name with none given reads
`palmimo.toml`. `examples/agents/companion/palmimo.realtime.toml` is an
example: the same directory's `palmimo.toml` is the cascaded pipeline app,
and `palmimo.realtime.toml` is the OpenAI Realtime voice runtime, because the
two need different env vars and devices.

## Display translations

A manifest may have a companion JSON file named `<manifest filename>.i18n.json`:
`palmimo.toml.i18n.json` or `palmimo.realtime.toml.i18n.json`, for example.
It contains display text only. The manifest itself remains schema 1 and older
hosts ignore the companion, retaining the original descriptions.

```json
{
  "schema": 1,
  "translations": {
    "ja": {
      "description": "ブラウザからPalmimoを遠隔操作します。",
      "params.port": "遠隔操作画面に使うポート番号です。"
    }
  }
}
```

Message keys are `description`, `env.<NAME>`, `params.<name>`, or `tags.<tag>` and must
refer to fields declared by that manifest. Two `tags.*` keys that normalize to
the same `tag_key` in one locale are rejected. The `<tag>` suffix follows the
[tag normalization rules](#tags) and is matched by `tag_key`; returned keys
use `tags.<tag_key>`. Undeclared tags are rejected by the reference validator.
Thumbnails are not translated. Each value is a nonblank string
of at most 200 characters. A file is at most 64 KiB, is not a symlink, and
contains 1–32 locale objects. Locale tags use lowercase language codes with
optional hyphenated subtags, such as `ja`, `en`, and `ja-jp`.

The Portal selects each field using its UI language: exact locale first,
then the base language, then the manifest's original text. Switching the UI
language changes neither launch parameters nor the robot's spoken language.
Unknown keys and malformed optional translations are ignored by Portal;
the reference validator rejects them when building a catalog. The catalog
carries the same `translations` map, including through the persisted cache.
Translations are not part of the executable-settings snapshot in the app ledger.

## App identity

On the device, an app is identified by an ID of the form `<namespace>.<name>`.
A host derives the namespace itself from where the app was installed from —
an install from the official catalog gets `palmimo`, a GitHub install gets
the repository owner, a zip upload gets `zip`, and so on — nothing in the
manifest sets it.

`name` is only the default for the ID's name part, and the app's display
name in the catalog. It does not need to be unique across every possible
install source: if installing it would collide with an app already on the
device, a host appends `-2`, `-3`, and so on to the name part, and the
person installing it can rename it before install completes. Because the
namespace already carries the organization or vendor, avoid putting one in
`name` — no `palmimo-` or similar prefix.

The ID is fixed once the app is installed. If a later version changes
`name`, updating the app keeps the same ID; only the name the host shows
next to the ID follows the new manifest. An app registered on
[apps.palmimo.dev](https://apps.palmimo.dev) keeps its app name the same
way: the site takes it from `name` at registration, offers it as the default
name part of the ID to devices that install the app from the site, and does
not change it when a later version changes `name`.

## Fields

| Key | Type | Required | Rule |
|---|---|---|---|
| `schema` | int | yes | Only `1` is accepted today |
| `name` | string | yes | Must match `^[a-z][a-z0-9-]{0,39}$` — see [App identity](#app-identity) for what it is used for |
| `description` | string | yes | 1-200 characters. The catalog's one-line summary |
| `command` | array of strings | yes | The argv to execute. An array, not a shell string, so no shell ever parses it; an element may contain one or more `{param}` placeholders |
| `url` | string | no | A page to open once the app is running. May contain `{host}` and param placeholders. Must start with `http://` or `https://` (`javascript:` and similar are rejected) |
| `thumbnail` | string | no | An emoji or a relative image path — see [Thumbnail](#thumbnail) |
| `tags` | array of strings | no | Up to 8 distinct normalized display tags — see [Tags](#tags) |
| `devices` | array of strings | no | A subset of `camera`, `audio`, `motor_display`. Omitted (or empty) opens no device at all |
| `[env.<NAME>]` | table | no | One table per environment variable the app reads — see [Environment variables](#environment-variables) |
| `[params.<name>]` | table | no | One table per launch-time parameter — see [Parameters](#parameters) |

The reference validator rejects top-level keys not in this table to catch
author typos. Newer Portal releases ignore unknown keys for forward compatibility;
older Portal releases that reject unknown keys cannot install apps declaring
`thumbnail` or `tags`. If installation fails, update Portal.

## Thumbnail

`thumbnail` is optional. If its lowercase value ends in `.png`, `.jpg`, `.jpeg`,
or `.webp`, it is an image path; otherwise it is validated as an emoji.

An image path is a relative POSIX path from the manifest's directory, 1–256
code points long. A leading `/`, empty segments, `.` or `..` segments, `\`,
`:`, Unicode categories Cc, Cf, Zl, Zp, and leading or trailing whitespace
are forbidden. The spelling is preserved.

An emoji is 1–16 code points with no ASCII characters. Every code point is a
symbol (Unicode category So), a skin-tone modifier (Sk), a variation selector or
other combining mark (Mn, Me), U+200D (ZWJ), or any other letter, number,
punctuation or symbol immediately followed by U+FE0F, which asks for emoji
presentation, as in `ℹ️`, `↔️` or `‼️`. The first code point may not be a
modifier, a combining mark or U+200D. This accepts ZWJ sequences such as `🙂‍↔️`,
skin tones, flags and `🕹️`, and rejects `日本語` or `é` without U+FE0F,
private-use characters, keycaps containing ASCII such as `1️⃣`, and subdivision
flags containing Cf tag characters. A character written with U+FE0F, such as
`é️`, is accepted. A host whose Unicode data
predates a newly added emoji rejects it, and the listing falls back to a default
icon. Unsupported image extensions such as `.svg` or `.gif` fail emoji
validation.

The site checks image files on import: PNG, JPEG, or WebP by byte signature,
at most 256 KiB; a 512×512 square is recommended. Symlinks, Git LFS pointers,
and directories are rejected. The reference validator checks only the value's
shape, without checking file existence or contents.

## Tags

`tags` is an optional array of strings, defaulting to empty. Each tag follows
these rules in order:

1. Apply Unicode NFKC normalization.
2. Collapse runs of Unicode Zs characters to one U+0020 space and trim U+0020
   from both ends.
3. Reject empty values, dots (`.`), and Unicode categories Cc, Cf, Zl, Zp,
   Cs, and Co. Tabs are rejected rather than collapsed.
4. Require 1–32 code points, counting astral characters as one each.
5. Derive `tag_key` by lowercasing only ASCII A–Z. Merge identical keys,
   keeping the first normalized spelling and order. Non-ASCII case is preserved.
6. Reject more than 8 tags after merging.

Display uses the retained spelling; comparison, filtering, and translation
keys use `tag_key`.

## Environment variables

`[env.<NAME>]` declares one environment variable the app reads at startup.
`<NAME>` must match `^[A-Z][A-Z0-9_]{0,63}$`; names starting with `PALMIMO_`
are reserved for variables the host injects itself (e.g. `PALMIMO_APP_ID`,
the app's own ID — see [App identity](#app-identity)) and cannot be declared
here.

| Key | Type | Required | Rule |
|---|---|---|---|
| `required` | bool | no (default `true`) | Whether the app must have this variable to run |
| `description` | string | yes | 1-200 characters — what the key is for, shown next to it in the catalog |
| `help_url` | string | no | An `http://` or `https://` page where to obtain a value (an API key signup page, say) |

A `required = false` variable that has no value assigned is left entirely
unset — never an empty string.

## Parameters

`[params.<name>]` declares one launch-time parameter, substituted into
`command` and `url` wherever `{name}` appears. `<name>` must match
`^[a-z][a-z0-9_]{0,31}$`. A parameter with no `default` is required input
before the app can launch.

| `type` | Extra keys | Substituted as |
|---|---|---|
| `string` | `default`, `description` (a string), `pattern` (a restricted regular expression, `re.fullmatch`, at most 256 characters), `max_length` (default 256) | the value itself |
| `int` / `float` | `default`, `description` (a string), `min`, `max` | the value's decimal representation |
| `enum` | `choices` (required, non-empty array of strings), `default`, `description` (a string) | the chosen value |
| `bool` | `default`, `description` (a string), `flag` (required) | see below |

A `bool` parameter does not have a substituted value — when true, the whole
`command`/`url` element equal to `{name}` is replaced with `flag`; when
false, that element is dropped entirely. Because of this, `{name}` for a
`bool` parameter must be the *entire* element it appears in — `"--x={verbose}"`
mixing it into a larger string is a validation error, unlike every other
param type, which may share an element with other text or other placeholders
(`"--addr={host}:{port}"` is fine).

Two placeholder names are reserved and never declared as params: `{host}`
(the device's hostname) and `{app_dir}` (the app's own directory, as an
absolute path). Every other placeholder used in `command` or `url` must name
a declared param — an undefined one is a validation error, the same way an
unrecognized top-level key in the reference validator is: a typo in a placeholder name should not
silently pass the literal `{typo}` through to argv instead of a real value.

## Validation rules

The reference validator rejects a manifest if any of the following holds:

- `schema` is not `1`
- an unrecognized top-level key is present
- `name` does not match its pattern
- `thumbnail` or `tags` violates the rules above
- `command` is empty
- a placeholder in `command` or `url` names neither a reserved placeholder
  nor a declared param — this includes a placeholder whose name doesn't even
  match a param's own pattern (`^[a-z][a-z0-9_]{0,31}$`), such as `{}` or
  `{foo-bar}`: nothing declared could ever have that name, so it is undefined
  the same way a typo'd real name would be
- `devices` contains a value outside `camera`, `audio`, `motor_display`
- an `[env.<NAME>]` table has an unrecognized key (anything other than
  `required`, `description`, `help_url`)
- an `[env.<NAME>]` name collides with the reserved `PALMIMO_` prefix
- an `[env.<NAME>]` table has no `description`
- an `[env.<NAME>]`'s `required` is not a bool, or its `help_url` is not an
  `http://` or `https://` URL
- a `[params.<name>]` table has an unrecognized key for its `type` (e.g.
  `choices` on a `string` param, or `flag` on an `int` one)
- a param's `min`, `max`, or `max_length` is the wrong type (`min`/`max` must
  be numbers; `max_length` must be a positive int), or `choices` is not a
  non-empty array of strings
- a param's `default` does not match its own declared `type` (an `int`
  param's `default` must be an int, not e.g. the string `"8000"`; likewise
  for `float`, `enum`, `bool`, and `string`)
- a param's `default` fails its own constraints: outside `min`/`max` for
  `int`/`float`, not one of `choices` for `enum`, or longer than
  `max_length` / not matching `pattern` for `string`
- a param's `description`, when present, is not a string
- a `string` param's `pattern` is longer than 256 characters or uses anything
  other than anchors (`^`, `$`), literal characters, escapes, character
  classes (`[...]`), and one quantifier (`?`, `*`, `+`, `{m}`, or `{m,n}`)
  applied to one character, escape, or character class. Groups, alternatives,
  backreferences, and lookahead or lookbehind assertions are not supported.
- a `bool` param has no `flag`
- a `bool` param's placeholder is mixed into a larger element instead of
  being the entire element

## Official catalog

An examples release includes a generated catalog for hosts that list official
apps. Each entry's `source` identifies the app's Git repository, `subdir`,
manifest (when it is not `palmimo.toml`), and release tag. It also includes
`commit`, the commit SHA the release tag pointed to when the catalog was
generated. A host must confirm that the tag checkout resolves to that SHA
before installing an official app; this rejects a tag that was moved after
release.

## Files in this repository

| Path | Role |
|---|---|
| [examples/teleop/palmimo.toml](../../examples/teleop/palmimo.toml) | The example above |
| [examples/controller/palmimo.toml](../../examples/controller/palmimo.toml) | Controller manifest: teleop plus AI voice modes, with an optional `OPENAI_API_KEY` |
| [examples/agents/companion/palmimo.toml](../../examples/agents/companion/palmimo.toml) | Companion agent manifest |
| [examples/agents/companion/palmimo.realtime.toml](../../examples/agents/companion/palmimo.realtime.toml) | Companion OpenAI Realtime voice runtime, a separate app in the same directory |
| [examples/agents/wakeword/palmimo.toml](../../examples/agents/wakeword/palmimo.toml) | Wake-word agent manifest |
