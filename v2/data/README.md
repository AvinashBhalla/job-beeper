# Local location reference data

`geonames_cities5000.json.gz` is a compact, derived extract of the GeoNames cities5000 dataset. It contains populated-place names and ASCII/transliterated alternate names, country identifiers/names, and first-level administrative-region names/codes. `geonames_city_names.txt.gz` is a flat, prebuilt lookup index derived from its city-name fields so resume parsing does not need to JSON-decode the full dataset at runtime. The runtime loads these files locally on demand; it does not send job locations to a third-party geocoding service.

Source: [GeoNames geographic database](https://www.geonames.org/), downloaded 2026-11-25 from [the official data export](https://download.geonames.org/export/dump/). GeoNames data is available under [Creative Commons Attribution 4.0](https://creativecommons.org/licenses/by/4.0/). GeoNames is provided as-is; ambiguous city names are left unresolved unless country/state context is present.
