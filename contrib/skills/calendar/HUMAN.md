# calendar: setup and configuration

Read-only ICS calendar viewer. No OAuth, no CalDAV, no dependencies.

## After installation

- Add at least one calendar source to calendars.json: an ICS file inside
  the workspace or a subscription URL. No scheduled job is needed.
- Ask your agent: "Help me configure my calendar sources for the calendar skill."
- Or configure the sources yourself using the Config section of HUMAN.md.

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
      "url": "https://example.com/calendar.ics",
      "refresh_minutes": 30
    }
  ]
}
```

Any calendar that offers an ICS file or a subscription (iCal) URL works;
your provider's help says where to find it.

- `type: "file"` reads a workspace-relative path on every query. It shows
  only what was in the calendar when you exported it; to update it, export
  again and replace the file.
- `type: "url"` fetches and caches in `skills-data/calendar/cache/` with the
  given TTL; a failed refresh falls back to the cached copy.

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
  MONTHLY and YEARLY rules with COUNT that need more than 1000 recurrence
  periods, each INTERVAL months or years long, before the requested dates
  are skipped with a warning.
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
- DURATION and RDATE are ignored. Without DTEND, a timed event shows as one
  hour and an all-day event as one day; extra dates added by RDATE do not
  appear.
- Timezones: IANA TZIDs convert properly; proprietary timezone names fall
  back to your local timezone with a warning.
