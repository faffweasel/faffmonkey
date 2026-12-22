#!/usr/bin/env python3
"""Offline unit conversions, with ingredient densities for volume and weight."""

import math
import sys
from dataclasses import dataclass

# Ingredient weights are approximate grams per US cup (236.588 ml);
# product type, preparation and packing affect the result.
INGREDIENT_CATEGORIES = {
    "Flours": {
        "flour": 125,   # all-purpose, spoon & level
        "all-purpose-flour": 125, "ap-flour": 125,
        "bread-flour": 130, "cake-flour": 115,
        "pastry-flour": 115, "whole-wheat-flour": 128,
        "ww-flour": 128, "almond-flour": 96,
        "coconut-flour": 128, "rye-flour": 102,
        "semolina": 167, "cornstarch": 128,
        "cornflour": 128,
    },
    "Sugars": {
        "sugar": 200,   # granulated white
        "granulated-sugar": 200, "caster-sugar": 200,
        "brown-sugar": 220,   # packed
        "powdered-sugar": 120, "icing-sugar": 120,
        "confectioners-sugar": 120, "demerara-sugar": 220,
        "coconut-sugar": 180, "maple-syrup": 312,
        "honey": 340, "molasses": 328,
        "golden-syrup": 340, "corn-syrup": 328,
    },
    "Fats": {
        "butter": 227, "margarine": 227,
        "coconut-oil": 218, "vegetable-oil": 218,
        "olive-oil": 216, "lard": 205,
        "shortening": 191, "ghee": 224,
    },
    "Dairy": {
        "milk": 245, "cream": 238,
        "heavy-cream": 238, "sour-cream": 230,
        "yogurt": 245, "cream-cheese": 232,
        "ricotta": 246,
    },
    "Grains & starches": {
        "rice": 195,   # uncooked white
        "white-rice": 195, "brown-rice": 190,
        "oats": 90,    # rolled/old-fashioned
        "rolled-oats": 90, "quick-oats": 80,
        "quinoa": 170, "couscous": 173,
        "breadcrumbs": 120, "panko": 60,
        "cornmeal": 163, "polenta": 163,
    },
    "Nuts & seeds": {
        "almonds": 143,   # whole
        "walnuts": 120,   # halves
        "pecans": 110,   # halves
        "cashews": 137, "peanuts": 146,
        "pine-nuts": 135, "sunflower-seeds": 140,
        "sesame-seeds": 144, "chia-seeds": 170,
        "flax-seeds": 150, "pumpkin-seeds": 130,
        "peanut-butter": 258, "almond-butter": 256,
    },
    "Cocoa & chocolate": {
        "cocoa": 85, "cocoa-powder": 85,
        "chocolate-chips": 170,
    },
    "Dried fruit": {
        "raisins": 165, "dried-cranberries": 160,
        "dates": 178,   # chopped
    },
    "Misc": {
        "salt": 288, "baking-powder": 230,
        "baking-soda": 230,
        "yeast": 150,   # instant dry
        "gelatin": 150, "protein-powder": 120,
        "matcha": 120, "water": 237,
    },
}
INGREDIENTS = {
    name: grams
    for items in INGREDIENT_CATEGORIES.values()
    for name, grams in items.items()
}

INGREDIENT_ALIASES = {
    "plain-flour": "flour", "self-raising-flour": "flour", "self-rising-flour": "flour",
    "wholemeal-flour": "whole-wheat-flour", "wholewheat-flour": "whole-wheat-flour",
}


@dataclass(frozen=True)
class Unit:
    category: str
    size: float | None = None
    variant: str = ""


# Base units: metres, grams, millilitres, square metres, seconds, bytes
# and metres per second. Temperature uses formulas rather than a size.
UNITS = {
    "c": Unit("temperature"), "f": Unit("temperature"), "k": Unit("temperature"),
    "mm": Unit("length", 0.001), "cm": Unit("length", 0.01),
    "m": Unit("length", 1), "km": Unit("length", 1000),
    "in": Unit("length", 0.0254), "ft": Unit("length", 0.3048),
    "yd": Unit("length", 0.9144), "mi": Unit("length", 1609.344),
    "mg": Unit("weight", 0.001), "g": Unit("weight", 1), "kg": Unit("weight", 1000),
    "oz": Unit("weight", 28.349523125), "lb": Unit("weight", 453.59237),
    "st": Unit("weight", 6350.29318), "ton": Unit("weight", 907184.74, "US"),
    "longton": Unit("weight", 1016046.9088, "Imperial"), "tonne": Unit("weight", 1000000),
    "ml": Unit("volume", 1), "l": Unit("volume", 1000),
    "tsp": Unit("volume", 4.92892159375, "US"), "tbsp": Unit("volume", 14.78676478125, "US"),
    "cups": Unit("volume", 236.5882365, "US"), "floz": Unit("volume", 29.5735295625, "US"),
    "pint": Unit("volume", 473.176473, "US"), "gal": Unit("volume", 3785.411784, "US"),
    "ukfloz": Unit("volume", 28.4130625, "Imperial"),
    "ukpint": Unit("volume", 568.26125, "Imperial"), "ukgal": Unit("volume", 4546.09, "Imperial"),
    "m2": Unit("area", 1), "km2": Unit("area", 1000000), "ha": Unit("area", 10000),
    "ft2": Unit("area", 0.09290304), "acre": Unit("area", 4046.8564224),
    "s": Unit("time", 1), "min": Unit("time", 60), "h": Unit("time", 3600),
    "day": Unit("time", 86400), "week": Unit("time", 604800),
    "b": Unit("data", 1), "kb": Unit("data", 1000, "decimal"),
    "mb": Unit("data", 1000**2, "decimal"), "gb": Unit("data", 1000**3, "decimal"),
    "tb": Unit("data", 1000**4, "decimal"), "pb": Unit("data", 1000**5, "decimal"),
    "kib": Unit("data", 1024, "binary"), "mib": Unit("data", 1024**2, "binary"),
    "gib": Unit("data", 1024**3, "binary"), "tib": Unit("data", 1024**4, "binary"),
    "pib": Unit("data", 1024**5, "binary"),
    "ms": Unit("speed", 1), "kmh": Unit("speed", 1 / 3.6),
    "mph": Unit("speed", 0.44704), "knots": Unit("speed", 1852 / 3600),
}
ALIASES = {
    "celsius": "c", "fahrenheit": "f", "kelvin": "k",
    "kilometers": "km", "kilometres": "km", "miles": "mi",
    "meters": "m", "metres": "m", "feet": "ft", "inches": "in",
    "yards": "yd", "centimeters": "cm", "centimetres": "cm",
    "kilograms": "kg", "pounds": "lb", "grams": "g",
    "ounces": "oz", "stone": "st", "stones": "st", "t": "tonne",
    "lbs": "lb", "tons": "ton", "tonnes": "tonne",
    "hours": "h", "hr": "h", "minutes": "min", "seconds": "s",
    "days": "day", "weeks": "week", "acres": "acre", "hectares": "ha",
    "sqft": "ft2", "squarefeet": "ft2",
    "liters": "l", "litres": "l", "gallons": "gal", "pints": "pint",
    "milliliters": "ml", "millilitres": "ml",
    "cup": "cups", "tablespoon": "tbsp", "tablespoons": "tbsp",
    "teaspoon": "tsp", "teaspoons": "tsp",
    "gigabytes": "gb", "terabytes": "tb", "megabytes": "mb",
    "kilobytes": "kb", "petabytes": "pb",
    "kph": "kmh", "km/h": "kmh", "mi/h": "mph", "m/s": "ms", "knot": "knots",
    "fluidounces": "floz", "fl_oz": "floz", "fluid_oz": "floz",
    "imperialgallon": "ukgal", "imperialgallons": "ukgal",
    "imperialpint": "ukpint", "imperialpints": "ukpint",
    "imperialfluidounce": "ukfloz", "imperialfluidounces": "ukfloz",
}


def normalise(unit: str) -> str:
    unit = unit.lower().strip().replace(" ", "")
    return ALIASES.get(unit, unit)


def normalise_ingredient(name: str) -> str | None:
    name = name.lower().strip().replace("_", " ").replace(" ", "-")
    name = INGREDIENT_ALIASES.get(name, name)
    return name if name in INGREDIENTS else None


def convert(value: float, from_unit: str, to_unit: str, ingredient: str | None = None) -> float:
    source = UNITS.get(from_unit)
    target = UNITS.get(to_unit)
    source_category = source.category if source else "unknown"
    target_category = target.category if target else "unknown"
    refusal = f"Cannot convert {from_unit} ({source_category}) to {to_unit} ({target_category})."
    if source is None or target is None:
        raise ValueError(refusal)
    if ingredient is not None and not {source_category, target_category} <= {"volume", "weight"}:
        raise ValueError(f"{refusal} Ingredient conversions require volume or weight units.")
    if source_category != target_category:
        if {source_category, target_category} != {"volume", "weight"}:
            raise ValueError(refusal)
        if ingredient is None:
            raise ValueError(f"{refusal} Supply an ingredient for its density.")
        grams_per_ml = INGREDIENTS[ingredient] / UNITS["cups"].size
        base_value = value * source.size
        base_value = base_value * grams_per_ml if source_category == "volume" else base_value / grams_per_ml
        return base_value / target.size
    if source_category == "temperature":
        if from_unit == "f":
            celsius = (value - 32) * 5 / 9
        elif from_unit == "k":
            celsius = value - 273.15
        else:
            celsius = value
        if to_unit == "f":
            return celsius * 9 / 5 + 32
        if to_unit == "k":
            return celsius + 273.15
        return celsius
    return value * source.size / target.size


def format_result(result: float) -> str:
    if abs(result) >= 100:
        return f"{result:,.1f}"
    if abs(result) >= 1:
        return f"{result:.2f}"
    if 0 < abs(result) < 0.0001:
        return f"{result:.4g}"
    return f"{result:.4f}"


def unit_label(unit: str) -> str:
    variant = UNITS[unit].variant
    return f"{unit} ({variant})" if variant else unit


def mixed_units(result: float, unit: str) -> str:
    if unit not in {"ft", "st"}:
        return ""
    small_unit = "in" if unit == "ft" else "lb"
    ratio = round(UNITS[unit].size / UNITS[small_unit].size)
    whole, remainder = divmod(round(abs(result) * ratio), ratio)
    sign = "-" if result < 0 else ""
    return f" ({sign}{whole} {unit} {remainder} {small_unit})"


def list_ingredients() -> None:
    for category, items in INGREDIENT_CATEGORIES.items():
        print(f"\n{category}:")
        for name, grams in items.items():
            print(f"  {name:25s} {grams:>4}g per cup")


def main(args: list[str]) -> int:
    if not args:
        print("Usage: convert.py <value> <from> <to> [ingredient] | convert.py ingredients")
        return 1
    if args[0] == "ingredients":
        list_ingredients()
        return 0
    try:
        value = float(args[0])
        if not math.isfinite(value):
            raise ValueError
    except ValueError:
        print(f"Not a number: {args[0]}")
        return 1
    if len(args) < 3:
        print("Need at least: <value> <from_unit> <to_unit>")
        return 1
    source, target = normalise(args[1]), normalise(args[2])
    ingredient = None
    if len(args) >= 4:
        raw = " ".join(args[3:])
        ingredient = normalise_ingredient(raw)
        if ingredient is None:
            print(f"Unknown ingredient: {raw}")
            print("Run 'convert.py ingredients' to see all supported ingredients.")
            return 1
    try:
        result = convert(value, source, target, ingredient)
        if not math.isfinite(result):
            raise ValueError("Conversion result is outside the supported numeric range.")
    except ValueError as error:
        print(error)
        return 1
    source_label = unit_label(source) + (f" {ingredient}" if ingredient else "")
    target_label = unit_label(target)
    print(f"{value:g} {source_label} = {format_result(result)} {target_label}{mixed_units(result, target)}")
    if ingredient and UNITS[source].category != UNITS[target].category:
        print(f"  (density: {INGREDIENTS[ingredient]}g per cup)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
