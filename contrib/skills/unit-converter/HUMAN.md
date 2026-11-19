# unit-converter: setup and notes

Offline unit conversion. No API, no key, no configuration.

## Notes

- Ingredient densities (grams per US cup) live in `INGREDIENT_CATEGORIES`
  in `scripts/convert.py`. Add a name-to-grams entry inside its category's
  dictionary, in the position you want it listed. `ingredients` uses that
  category and order; the flat `INGREDIENTS` conversion lookup is generated
  automatically, with no second list to update.
- Spoon-and-level densities, except brown sugar which assumes packed.
- Purely on-demand; no cron jobs.
