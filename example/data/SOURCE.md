# Example data: provenance

`files/finance/sales.csv` is **synthetic test data**: an invented two-row demo (two regions, one month) written for
this repository to exercise the harness end to end. It is not a published dataset and its figures describe no real
company.

The seed formula (`formulas.json`) and kernel (`kernels/enterprise/regional_margin.json`) say the same in their
`source` fields. Their test case and worked example are computed from the demo rows, not taken from a publication,
and `example/questions.json` expects figures read or computed from those rows.

A real public dataset (for example the US Census Bureau's Value of Construction Put in Place, the UK ONS
construction output price indices or the ABS building activity series) could not be fetched from the environment
this release was built in: every official host was refused by its network proxy. Replacing the demo with such a
file, kept unchanged with its publisher, URL, retrieval date, licence and sha256 recorded here, is how to make the
example real.
