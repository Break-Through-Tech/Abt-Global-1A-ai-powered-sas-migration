# Comparing any SAS output: `sasguard compare`

The CMS pipeline commands know the star-rating programs by name. `sasguard compare` knows
nothing about them. Give it one table SAS produced and one table produced by the
translation (or any other tool), and it reports whether they agree and, if not, the first place
they differ. It uses the same comparator and the same policy format that judge the CMS
pipeline, so the rules are the ones described in [Comparison policy](comparison-policy.md).

No project configuration, release file or Docker is needed.

## Quick use

```text
sasguard compare sas_output/claims_summary.sas7bdat python_output/claims_summary.csv --key CLAIM_ID
```

```text
MATCH: 18,204 rows and 12 columns agree (key CLAIM_ID; numeric tolerance absolute 1e-12, relative 1e-12).
```

When they differ:

```text
DIFFERENT
First difference: column PAID_AMT at CLAIM_ID=000417: SAS has 125.5, the other table has 125
Rows: SAS 18,204, other 18,204; 0 missing, 0 extra.
  PAID_AMT: 37 cells differ
```

Exit codes: `0` the tables match, `1` they differ, `2` they cannot be compared (missing file,
missing key column, repeated key values, bad option). That makes the command usable in a
script or CI job as-is.

## Options

| Option | Meaning |
|---|---|
| `EXPECTED` | The trusted SAS output: `.sas7bdat` or `.csv`. |
| `ACTUAL` | The table to check: `.csv` or `.sas7bdat`. |
| `--key COL`, `-k COL` | A column that identifies a row. Repeat it for a composite key (`-k STATE -k YEAR`). Omit it to compare rows in order, which suits summary tables such as `PROC MEANS` output. |
| `--tolerance X` | Allowed absolute difference in numeric columns. Default `1e-12`. |
| `--relative-tolerance X` | Allowed difference relative to the SAS value. Default `1e-12`. A cell passes if the difference is at most `tolerance + relative-tolerance × |SAS value|`. |
| `--column-tolerance COL=X` | A different absolute tolerance for one column (repeatable). |
| `--exact COL` | Compare this column exactly, with no tolerance (repeatable). Use it for codes, flags and ratings. |
| `--ignore COL` | Leave a column out, such as a run timestamp (repeatable). Ignored columns are listed in the report, so nothing is hidden silently. |
| `--save-policy FILE` | Write the rules used to a JSON file, for review or reuse. |
| `--policy FILE` | Reuse a saved policy instead of `--key`, the tolerances and `--exact`. |
| `--report-directory DIR` | Also write `compare.json` (machine-readable) and `compare.md` (a table of every differing column, with the first differing row and both values). The directory must not exist. |

## What it checks

- **Columns.** Every column on either side must be on the other, matched ignoring case.
  Column order does not matter.
- **Rows.** With a key, every key value must appear exactly once on each side; row order does
  not matter. Without a key, row 1 is compared with row 1, and so on, so the row count must match.
- **Values.** Numbers are compared within the tolerance; text is compared exactly. A missing
  value matches only a missing value: a missing SAS value against `0` is a difference.
- **First difference.** Columns missing or extra come first, then rows missing or extra, then
  the first differing cell in the order the rows appear in the SAS output.

## Things it handles for you

- **Leading zeros.** Key columns are always compared as text, so `010001` and `10001` are
  different hospitals. When one side is a SAS dataset, any column SAS stores as text is read
  from the CSV as text too, so ZIP codes or provider IDs in a CSV are not mangled into numbers.
- **Numeric keys in SAS.** A numeric SAS key such as `YEAR = 2025` is matched to the CSV text
  `2025`.
- **SAS dates.** Dates and datetimes in a SAS dataset are compared as ISO text
  (`2025-07-01`, `2025-07-01 08:30:00`), which is how a CSV usually holds them. If your Python
  writes dates in another format, convert them or use `--ignore` and check them separately.

## Limits

- One pair of tables per run. For several outputs, run it once per table, for example in a
  short script, and check each exit code.
- It compares outputs, not code, and does not run anything. To run untrusted generated code
  first, use the [isolated runner](isolated-runner.md).
- A match means the two tables agree under the stated rules. Choosing a sensible key and
  tolerance is the reviewer's job; `--save-policy` makes that choice reviewable.

## Using it from Python

```python
from pathlib import Path
from sasguard.verification.table_compare import build_policy, compare_tables

result = compare_tables(
    Path("sas_output/claims_summary.sas7bdat"),
    Path("python_output/claims_summary.csv"),
    build_policy(["CLAIM_ID"], exact_columns=["STATUS"]),
)
print(result.passed, result.first_difference)
```
