# Fault-injection scorecard

A full-pipeline PASS shows that correct outputs pass. The scorecard shows the other half:
**wrong outputs fail**. It plants one realistic translation bug at a time in a copy of
verified outputs and runs the same full-pipeline validation used for real runs.

Three controls change no values (row order, column order, and floating-point noise far below
the 1e-12 tolerance). They must pass, which shows the checker is not just rejecting anything
that differs byte for byte.

## Result (CMS July 2025)

**16 of 16 planted faults caught. 3 of 3 controls passed.**

| Program | Planted bug | Caught by |
|---|---|---|
| 0 | Low-volume cutoff written as `<= 100` instead of `< 100` (extra measure listed) | LESS100_MEASURE keys |
| 0 | Measure standard deviations use the population formula (pandas `ddof=0`) instead of SAS's sample formula | MEASURE_AVERAGE_STDDEV values (46 cells) |
| 0 | A lower-is-better measure (AMI mortality) not sign-flipped | STD_DATA values (2,002 cells), and the Program 1 handoff |
| 0 | Provider IDs read as numbers, leading zeros lost (`010001` → `10001`) | STD_DATA keys, and the Program 1 handoffs |
| 1 | One hospital silently dropped | OUTCOME_MORTALITY keys, and the Program 2 handoff |
| 1 | Missing measure scores filled with 0 | OUTCOME_READMISSION missingness (23,249 cells) |
| 1 | One hospital duplicated by a bad merge | OUTCOME_SAFETY rejected as malformed (duplicate key) |
| 1 | Off-by-one in the measure count | PROCESS `TOTAL_CNT` (54 cells) |
| 1 | Group scores computed in 32-bit floats (errors about 1e-8) | PTEXP `GRP_SCORE` (3,179 cells) |
| 1 | Group score standardized with the population standard deviation | OUTCOME_MORTALITY `STDDEV` |
| 2 | One hospital pushed across a star boundary (the error class a model made on 2 of 2,891 rated hospitals) | STAR_2025JUL `STAR` (1 cell) |
| 2 | Two hospitals' stars swapped | STAR_2025JUL `STAR` (2 cells) |
| 2 | An unrated hospital given a star | STAR_2025JUL `STAR` (missingness) |
| 2 | Peer-group national average computed over the wrong peer group | NATIONAL_AVERAGE `SUMMARY_SCORE_NAT_PEER3` |
| 2 | Summary scores rounded to 6 decimals before export | STAR_2025JUL `SUMMARY_SCORE` (4,566 cells) |
| 2 | An output column left out | STAR_2025JUL schema (`CNT_GRP`) |

A single changed star out of 4,566 hospitals is enough to fail the run. Several faults are
caught twice: once at the artifact and again at the next program's handoff check, which
compares each stage's input exactly with the previous stage's actual output.

## Run it

```bash
sasguard demo
sasguard fault-scorecard --baseline reports/runs/pipeline-<id-from-demo>
```

The command copies the baseline's outputs, applies each fault, validates, and writes
`fault-scorecard.md`, `fault-scorecard.json` and one evidence directory per fault under a new
`reports/runs/fault-scorecard-<id>` directory. `--fault <name>` (repeatable) runs a subset.
It exits 0 only when every planted fault is caught and every control passes. The full run
takes about two minutes.

The baseline must be a passing full-pipeline run. It is never modified, and neither are the
supplied SAS artifacts.

## Scope

Faults imitate the visible effect of translation bugs on output files. They do not change any
translation code, so the scorecard measures the validator, not a model. The fault list lives
in `src/sasguard/verification/fault_injection.py`; adding a fault is one mutation function
and one entry.
