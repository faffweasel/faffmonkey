---
name: currency
description: Convert between three-letter currency codes using Frankfurter v2 reference rates, including historical dates. No API key needed. Use for any currency conversion or exchange rate question.
metadata: '{"faffmonkey":{"requires":{"bins":["python3"]}}}'
actions: currency
---

## When to use

- "Convert 100 USD to VND" → `currency 100 USD VND`
- "How much is 5 million dong in pounds?" → `currency 5000000 VND GBP`
- "USD to VND rate on 2026-11-29" → `currency rates USD VND --date 2026-11-29`
- "What's the exchange rate for GBP?" → `currency rates GBP`

## Commands

```
currency <amount> <from> <to> [--date YYYY-MM-DD]       convert
currency rates <base> [--date YYYY-MM-DD]              default target set
currency rates <base> VND,GBP,JPY [--date YYYY-MM-DD]  specific currencies
```

The script accepts only three-letter currency codes, case-insensitively. Turn currency names into codes before calling it. Use the conversation and `config/location.json` to resolve names; ask the user when they do not settle which currency is meant, for example "dollar".

## Interpreting output

Conversions show the rate in both directions and the record's date. Each line from `rates` shows its own record's date. Quote these dates, which may differ from the requested date. Missing rates mean no data for that date, not an unknown currency. Quote the converted amount plainly, and include the rate when the user asked about rates rather than an amount.

Accuracy caveat to pass on when it matters: [Frankfurter](https://frankfurter.dev/methodology/) blends reference rates from central banks and other official sources. Rates update throughout the day, latest rates roll over at midnight UTC, and major currencies usually settle within 1 to 2 business days. These are reference rates rather than live trading quotes.
