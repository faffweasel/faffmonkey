#!/usr/bin/env python3
"""Currency converter using Frankfurter v2 reference rates, with no API key.

Usage:
  currency.py 100 USD VND [--date YYYY-MM-DD]
  currency.py rates USD [VND,GBP,JPY] [--date YYYY-MM-DD]
"""
import argparse
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, DecimalException, ROUND_HALF_UP

BASE_URL = "https://api.frankfurter.dev/v2/rates"
USER_AGENT = "faffmonkey"

DEFAULT_TARGETS = ["USD", "EUR", "GBP", "JPY", "VND", "THB", "HKD", "SGD", "AUD", "TWD"]
ZERO_MINOR_UNIT = {
    "BIF", "CLP", "DJF", "GNF", "ISK", "JPY", "KMF", "KRW",
    "PYG", "RWF", "UGX", "VND", "VUV", "XAF", "XOF", "XPF",
}


@dataclass(frozen=True)
class Rate:
    date: str
    value: Decimal


def _currency_code(code: str) -> str:
    if re.fullmatch(r"[A-Za-z]{3}", code) is None:
        raise ValueError(f"{code!r} is not a three-letter currency code")
    return code.upper()


def _validate_date(value: str) -> str:
    try:
        if date.fromisoformat(value).isoformat() == value:
            return value
    except ValueError:
        pass
    raise ValueError(f"Invalid date: {value!r}; expected YYYY-MM-DD")


def _format_reverse_rate(rate: Decimal) -> str:
    reverse = 1 / rate
    if reverse <= 1:
        places = 4 - reverse.adjusted()
    elif reverse <= 20:
        places = 4
    elif reverse <= 80:
        places = 3
    elif reverse <= 5000:
        places = 2
    else:
        places = 0
    rounded = reverse.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
    return f"{rounded.normalize():,f}"


def _format_amount(amount: Decimal, code: str) -> str:
    places = 0 if code in ZERO_MINOR_UNIT else 2
    return f"{amount:,.{places}f}"


def _unexpected_reply(reply: str) -> ValueError:
    return ValueError(f"unexpected reply from Frankfurter: {reply[:200]}")


def _fetch_rates(base: str, quotes: list[str], rate_date: str | None) -> dict[str, Rate]:
    params = {"base": base, "quotes": ",".join(quotes)}
    if rate_date is not None:
        params["date"] = rate_date
    req = urllib.request.Request(
        f"{BASE_URL}?{urllib.parse.urlencode(params)}",
        headers={"User-Agent": USER_AGENT},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as error:
        message = f"HTTP {error.code}: {error.reason}"
        with error:
            try:
                body = json.loads(error.read())
                if isinstance(body, dict) and isinstance(body.get("message"), str):
                    message = body["message"]
            except ValueError:
                pass
        raise ValueError(message) from error

    try:
        data = json.loads(body, parse_float=Decimal)
    except (ValueError, DecimalException) as error:
        raise _unexpected_reply(body) from error
    if not isinstance(data, list):
        raise _unexpected_reply(body)
    rates = {}
    for record in data:
        try:
            if not isinstance(record, dict):
                raise ValueError
            quote = record.get("quote")
            value = record.get("rate")
            record_date = record.get("date")
            if (record.get("base") != base or not isinstance(quote, str)
                    or re.fullmatch(r"[A-Z]{3}", quote) is None
                    or type(value) not in (int, Decimal)
                    or not isinstance(record_date, str)):
                raise ValueError
            value = Decimal(value)
            if not value.is_finite() or value <= 0:
                raise ValueError
            rates[quote] = Rate(_validate_date(record_date), value)
        except (ValueError, DecimalException) as error:
            raise _unexpected_reply(json.dumps(record, default=str)) from error
    return rates


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("command", help="amount to convert, or rates")
    parser.add_argument("base", nargs="?", default="USD", help="three-letter base currency code")
    parser.add_argument("quotes", nargs="?", help="target code, or comma-separated codes for rates")
    parser.add_argument("--date", metavar="YYYY-MM-DD", help="historical rate date")
    args = parser.parse_args(argv)

    try:
        base = _currency_code(args.base)
        rate_date = _validate_date(args.date) if args.date is not None else None
        if args.command == "rates":
            targets = args.quotes.split(",") if args.quotes is not None else DEFAULT_TARGETS
            quotes = [_currency_code(code) for code in targets]
            quotes = [code for code in quotes if code != base]
        else:
            try:
                amount = Decimal(args.command)
                if not amount.is_finite():
                    raise ValueError
            except (ValueError, DecimalException) as error:
                raise ValueError(f"{args.command!r} is not a number") from error
            if args.quotes is None:
                raise ValueError("Need: currency.py <amount> <from> <to>")
            quotes = [_currency_code(args.quotes)]

        rates = _fetch_rates(base, quotes, rate_date) if quotes else {}
        date_label = rate_date or "the latest date"
        if args.command == "rates":
            print(f"Rates from {base}:")
            for code, rate in sorted(rates.items()):
                rate_str = f"{rate.value:,f}"
                reverse_str = _format_reverse_rate(rate.value)
                print(f"  {code}: {rate_str}  (1 {code} = {reverse_str} {base})  Date: {rate.date}")
            missing = [code for code in quotes if code not in rates]
            if missing:
                print(f"No rate for {date_label}: {', '.join(missing)}")
        else:
            quote = quotes[0]
            if quote not in rates:
                raise ValueError(f"No {quote} rate for {date_label}")
            rate = rates[quote]
            converted = amount * rate.value
            result_str = _format_amount(converted, quote)
            amount_str = _format_amount(amount, base)
            rate_str = f"{rate.value:,f}"
            print(f"{amount_str} {base} = {result_str} {quote}")
            print(f"  Rate: 1 {base} = {rate_str} {quote}")
            print(f"  Rate: 1 {quote} = {_format_reverse_rate(rate.value)} {base}")
            print(f"  Date: {rate.date}")
    except (ValueError, OSError, DecimalException) as error:
        print(f"Error: {error}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
