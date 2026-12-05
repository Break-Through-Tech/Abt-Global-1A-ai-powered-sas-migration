# Issue 68: Program 1 Luna experiment

One recorded `model-program1` run on CMS July 2025 Program 1, using the workflow added
in #80. Run by keiraw777.

## Result

**Passed after one automatic repair.** The direct attempt (attempt 0) failed.

| Attempt | Generation | Docker execution | SAS comparison | Why |
|---|---|---|---|---|
| 0 (direct) | completed | succeeded | **failed** | Each domain file had one extra column, `N` |
| 1 (repair 1) | completed | succeeded | **passed** | All five domains matched SAS |

### Attempt 0 per domain

| Domain file | Rows (expected 4,566) | Mismatched cells | Max abs error | Extra columns | Input copy check |
|---|---|---|---|---|---|
| `outcome_mortality.csv` | 4,566 | 0 | 3.0e-14 | `N` | passed |
| `outcome_safety.csv` | 4,566 | 0 | 5.3e-14 | `N` | passed |
| `outcome_readmission.csv` | 4,566 | 0 | 1.9e-13 | `N` | passed |
| `ptexp.csv` | 4,566 | 0 | 7.1e-15 | `N` | passed |
| `process.csv` | 4,566 | 0 | 3.0e-14 | `N` | passed |

All values were within the fixed `1e-12` tolerance and no hospital keys or expected
columns were missing. Attempt 0 failed only on structure: the comparison policy sets
`extra_columns: fail`. In the SAS `%grp_score` macro, `PROC MEANS` computes `N`, but
only `MEAN` and `STDDEV` are kept in the final domain file. The model carried `N`
through. The repair feedback reported the extra column, and attempt 1 removed it.

## Setup

| Item | Value |
|---|---|
| Command | `python -m sasguard.cli model-program1 --upstream-program0 reports/runs/program0-candidate-83af8a69-67a6-4b19-8511-e773d25ea2c6 --image sasguard-runner:local` |
| Input condition | `verified_python_program0` |
| Upstream Program 0 run | `program0-candidate-83af8a69-67a6-4b19-8511-e773d25ea2c6`, all three outputs passed SAS comparison |
| Program 0 code | Human reference Program 0 Python (`main.py` from an earlier `program0-candidate` run), re-executed on 2026-12-05 with `run-program0-candidate --input-format sas7bdat --validate`. The run summary records the origin as `not_recorded`. |
| Model | `gpt-6-luna`, reasoning `medium` |
| Limits | 16,384 output tokens per request, at most 2 automatic repairs, 120 s Docker limit |
| Comparison policy | `configs/program1-comparison-policies.json` (unchanged) |
| Evidence | `reports/runs/program1-model-626e6da2-7e53-4780-8053-af12f12558fd/` (local, ignored by Git) |

## Usage and cost

| Attempt | Input tokens | Output tokens |
|---|---|---|
| 0 | 12,222 | 3,982 |
| 1 | 21,329 | 2,397 |
| **Total** | **33,551** | **6,379** |

Actual cost from the OpenAI usage page: **$0.01**. Paid from keiraw777's personal OpenAI
credits, under a project spend limit of $5.

## Limits

- One run on one release (July 2025). This is not a general accuracy result.
- Attempt 1 needed repair feedback, so the passing translation is repaired, not direct.
- No human review of the generated code is recorded.
- Program 2 and the full model-generated pipeline are not verified here.
