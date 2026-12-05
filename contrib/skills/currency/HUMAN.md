# currency: setup and notes

Currency conversion and historical rates via [Frankfurter v2](https://frankfurter.dev/), using reference rates from central banks and other official sources.

## Setup

None. No API key, no configuration. Install and it works.

## Notes

- Rates update throughout the day, latest rates roll over at midnight UTC,
  and major currencies usually settle within 1 to 2 business days.
  See [Frankfurter's methodology](https://frankfurter.dev/methodology/).
- Use three-letter currency codes. Both conversion and `rates` accept
  `--date YYYY-MM-DD`; output shows each returned record's date.
- Default rate targets: USD, EUR, GBP, JPY, VND, THB, HKD, SGD, AUD, TWD.
  Edit `DEFAULT_TARGETS` in `scripts/currency.py` to change them.
- Purely on-demand; no cron jobs.
