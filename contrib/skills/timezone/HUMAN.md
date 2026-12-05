# timezone: setup and notes

Timezone conversion with DST handling. Stdlib zoneinfo; no API, no key.

## Setup

No setup required. Optional configuration, with paths relative to
`workspace/`:

- `config/location.json`: if `current.timezone` is set (IANA name), it becomes the
  default zone for "what time is that for me" style conversions. Without it,
  the agent's configured timezone (TZ) is used.

  ```json
  { "current": { "city": "Hanoi", "timezone": "Asia/Bangkok" } }
  ```

- `skills-data/timezone/aliases.json`: custom aliases merged over the
  built-in ones. Keys starting with `_` are ignored (use `_comment` for
  notes).

  ```json
  { "_comment": "personal shortcuts", "mum": "Europe/London", "office": "Asia/Singapore" }
  ```

## Notes

- Abbreviations are fixed offsets all year: GMT UTC+0, BST UTC+1,
  EST UTC-5, EDT UTC-4, CST UTC-6, PST UTC-8, PDT UTC-7, CET UTC+1,
  AEST UTC+10. City and country names follow clock changes.
- An unreadable, invalid or non-object `aliases.json` stops the script
  with an error naming the file. An entry naming an unknown or invalid zone
  also stops every call, with the file and entry named in the error.
  A missing file uses the built-in aliases.
- Purely on-demand; no cron jobs.
