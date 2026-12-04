---
name: unit-converter
description: Convert between units offline: temperature, length, weight, volume (including cooking measures), area, time, data storage and speed, any unit to any other in the same category. Ingredient-aware for baking (cups of flour to grams). Not for pressure, energy or fuel economy.
metadata: '{"faffmonkey":{"requires":{"bins":["python3"]}}}'
actions: convert
---

## When to use

- "Convert 100 kg to lb" → `convert 100 kg lb`
- "How many miles is 10km?" → `convert 10 km mi`
- "What's 72°F in Celsius?" → `convert 72 f c`
- "How many grams is 2 cups of flour?" → `convert 2 cups g flour`
- "250g of sugar in cups?" → `convert 250 g cups sugar`

## Commands

```
convert <amount> <from> <to>               standard conversion
convert <amount> <from> <to> <ingredient>  volume <-> weight for cooking
convert ingredients                        list all known ingredients
```

Units, by category:
- temperature: c, f, k
- length: mm, cm, m, km, in, ft, yd, mi
- weight: mg, g, kg, oz, lb, st, ton, longton, tonne (t)
- volume: ml, l, tsp, tbsp, cups, floz, pint, gal, ukfloz, ukpint, ukgal
- area: m2, km2, ha, ft2, acre
- time: s, min, h, day, week
- data: b, kb, mb, gb, tb, pb, kib, mib, gib, tib, pib
- speed: ms, kmh, mph, knots

Bare gal, pint, floz, cups, tbsp, tsp and ton are US measures; the `uk` units and longton are Imperial; tonne is metric. kb to pb step by 1,000; kib to pib by 1,024. The output names the variant it used. If the user might mean the other one (a British pint, a Windows "GB"), say which you used.

Converting to ft or st also gives feet and inches, or stone and pounds.

## Rules

- Volume to weight (or back) for food is meaningless without the ingredient: a cup of flour is 125g, a cup of sugar 200g, a cup of butter 227g. If the user asks for such a conversion without naming the ingredient, ask which ingredient; do not guess.
- If an ingredient is not recognised, run `convert ingredients` and offer the closest matches.
- Densities are spoon-and-level (brown sugar assumes packed); US cup (236.588 ml) throughout. Mention this only when the user cares about precision.
