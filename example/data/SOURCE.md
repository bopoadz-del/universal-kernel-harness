# Example data: provenance

`files/finance/sales.csv` is **synthetic test data**: an invented two-row demo (two regions, one month) written for
this repository to exercise the harness end to end. It is not a published dataset and its figures describe no real
company.

The seed formula (`formulas.json`) and kernel (`kernels/enterprise/regional_margin.json`) say the same in their
`source` fields. Their test case and worked example are computed from the demo rows, not taken from a publication,
and `example/questions.json` expects figures read or computed from those rows.

A real public dataset could not be fetched from the environment this release was built in. On 2026-12-11 each
official source below was tried once, in this order, and each host was refused by that environment's network proxy
(HTTP 403 on CONNECT) before any data was read:

- US Census Bureau, Value of Construction Put in Place (www.census.gov/construction/c30/): refused
- UK Office for National Statistics, construction output price indices (www.ons.gov.uk): refused
- Australian Bureau of Statistics, building activity (www.abs.gov.au): refused
- Eurostat, construction production index API (ec.europa.eu/eurostat): refused
- data.gov and data.gov.uk catalogues (catalog.data.gov, www.data.gov.uk): refused

So the demo stays, labelled as synthetic everywhere it is used. Replacing it with one of those files, stored unchanged
under `files/<publisher>/` with its publisher, URL, retrieval date, licence and sha256 recorded here, formulas and
kernels citing the publisher's definitions, worked examples and `questions.json` answers taken from figures the
publisher states in the same release, is how to make the example real.
