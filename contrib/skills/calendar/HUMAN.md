# calendar: setup and configuration

Read-only ICS calendar viewer. No OAuth, no CalDAV, no dependencies.

## After installation

- Add at least one calendar source to calendars.json: an ICS file inside
  the workspace or a subscription URL. No scheduled job is needed.
- Ask your agent: "Help me configure my calendar sources for the calendar skill."
- Or configure the sources yourself using the instructions in HUMAN.md.

## Config

`workspace/skills-data/calendar/calendars.json` (the agent can write it):

```json
{
  "calendars": [
    {
      "name": "Personal",
      "type": "file",
      "path": "shared/inbox/personal.ics"
    },
    {
      "name": "Work",
      "type": "url",
      "url": "https://calendar.google.com/calendar/ical/.../basic.ics",
      "refresh_minutes": 30
    }
  ]
}
```

- `type: "file"` reads a workspace-relative path fresh on every query.
- `type: "url"` fetches and caches in `skills-data/calendar/cache/` with the
  given TTL; a failed refresh falls back to the cached copy.

## Proton Calendar (manual export)

Proton has no live ICS feed; export by hand:

1. Log in to calendar.proton.me
2. Settings → All settings → Import/export
3. Select the calendar, click Download ICS
4. Save to `workspace/shared/inbox/personal.ics`
5. Re-export periodically or after significant changes

## Google Calendar (subscription URL)

Settings → Settings for my calendar → Integrate calendar → "Secret address
in iCal format". Use that URL with `type: "url"`. Outlook and Fastmail have
equivalent published-ICS URLs.

## Limits

- Recurring events: DAILY without BY parts; WEEKLY without BY parts or with
  plain BYDAY weekdays; MONTHLY without BY parts, with ordinal BYDAY entries
  (such as `2TU,-1FR`), with plain BYDAY weekdays plus BYSETPOS, or with
  BYMONTHDAY (positive or negative days). YEARLY supports no BY parts;
  BYMONTH alone on DTSTART's day in each listed month (skipping months
  without that day); or BYMONTH plus one of those three monthly BY forms.
  On YEARLY, ordinal BYDAY and BYMONTHDAY apply in each listed month;
  BYSETPOS selects from the matching days of the whole year. All forms
  support INTERVAL, COUNT and UNTIL. WKST is accepted and has no effect.
  Any other rule part or combination skips the event with a stderr warning.
  MONTHLY and YEARLY rules with COUNT that need more than 1000 months or years
  of counting from DTSTART's period before the requested dates are skipped
  with a warning.
- EXDATE excludes the named occurrences, including values on repeated lines
  and comma-separated lists. Excluded occurrences still count towards COUNT.
- Moved occurrences: a VEVENT with RECURRENCE-ID suppresses the original
  occurrence of the repeating event with the same UID in that calendar.
  The replacement appears once at its own start and end, with its own summary
  and location. Replaced occurrences still count towards COUNT. Without a
  matching repeating event, the replacement is listed as an ordinary event.
- Cancelled events: an event with `STATUS:CANCELLED` is left out. A
  cancelled VEVENT with RECURRENCE-ID removes that occurrence of its
  repeating event.
- EXDATE and RECURRENCE-ID match timed starts by instant and all-day starts
  by date. Values without a timezone use your local timezone. RECURRENCE-ID's
  RANGE parameter is unsupported; only the named occurrence is replaced.
- Timezones: IANA TZIDs convert properly; proprietary timezone names fall
  back to your local timezone with a warning.
