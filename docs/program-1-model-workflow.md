# Program 1 model experiment

`model-program1` generates standalone Python for the supplied Program 1 SAS, executes
it in isolated Docker, and compares the five domain outputs with the supplied SAS
binary targets. The model cannot decide whether its translation passed.

## Inputs and scope

Program 1 consumes the standardized measure table from Program 0 and writes five
domain files: `outcome_mortality.csv`, `outcome_safety.csv`,
`outcome_readmission.csv`, `ptexp.csv`, and `process.csv`. The model receives the SAS
programs and macro dependency, the input column names, and an execution contract.
Programs 0 and 2 provide the context needed to resolve macro variables. The requested
translation is Program 1 only.

No hospital rows, trusted Program 1 output values, expected hospital counts, or human
Python implementations are included in the prompt. The container receives one input
CSV and the unchanged candidate. Target references and the validator remain on the host.

Select one input condition explicitly:

* `--upstream-program0` uses a saved, verified Program 0 run: a `program0-candidate-*`
  or `program0-model-*` directory. The existing report reader must confirm all three
  Program 0 outputs and their evidence, as for `run-program01-chain`. The host stages
  that run's `std_data_2025jul_analysis.csv` unchanged and confirms its hash.
* `--reference-inputs` uses the supplied SAS intermediate to evaluate Program 1 in
  isolation. The host stages a full-precision CSV export and records this distinct
  condition.

## Run

Use the host Python environment in [Development setup](development-setup.md), start
Docker, and build `Dockerfile.runner` if needed. Read the API key into the host environment.

PowerShell:

```powershell
$credential = Read-Host 'API key' -AsSecureString
$env:SASGUARD_API_KEY = [System.Net.NetworkCredential]::new('', $credential).Password
python -m sasguard.cli model-program1 --upstream-program0 reports/runs/PROGRAM0-RUN --image sasguard-runner:local
Remove-Item Env:SASGUARD_API_KEY
```

macOS zsh:

```zsh
read -s 'SASGUARD_API_KEY?API key: '
export SASGUARD_API_KEY
python -m sasguard.cli model-program1 --upstream-program0 reports/runs/PROGRAM0-RUN --image sasguard-runner:local
unset SASGUARD_API_KEY
```

Replace `PROGRAM0-RUN` with the verified Program 0 directory. For a standalone control,
replace `--upstream-program0 reports/runs/PROGRAM0-RUN` with `--reference-inputs`.
An exact Docker image ID can replace the tag for reproducibility.

The command uses `gpt-6-luna`, medium reasoning, at most 16,384 output tokens per request,
and at most two automatic repairs. `--repair-attempts 0` records only the direct baseline.
There are no automatic transport retries. Docker execution has a 120-second limit per
attempt, with no network access and read-only source and inputs.

## Fixed acceptance rules

`configs/program1-comparison-policies.json` is fixed before generation. It is the same
policy used by `run-program01-chain` and `validate-pipeline`. Provider keys, measure
indicator flags, and measure counts compare exactly. Missingness must match. Copied
standardized measures, measure weights, scores before standardization, means, standard
deviations, and group scores use absolute and relative tolerances of `1e-12`.

Copied standardized measures must also match the actual staged input exactly. This
separate check prevents a tolerance against SAS from hiding changes made to the input.
Output filenames are matched without regard to case; any other output file fails.

The host retains every computable domain comparison. A malformed domain file does not
erase the other results. Only aggregate schemas, row counts, mismatch counts,
missingness counts, missing and extra key counts, affected column names, maximum
absolute error, and the fixed policies enter automatic repair feedback. Raw row keys,
reference values, logs, and exception messages are excluded. Execution failures can
expose an allowlisted exception class without its message.

## Evidence

Each experiment creates a new ignored `reports/runs/program1-model-*` directory:

```text
program1-workflow.json
summary.md
messages.json
input/
attempt-0/
  attempt.json
  request.json
  response.json
  source/main.py
  execution.json
  validation.json
  diagnostics.json
  output/
```

Only stages that ran have corresponding files. Further attempts have separate
directories and parent hashes. Requests, responses, candidate bytes, execution records,
and validation records have saved hashes. Project, policy, source, input, and prompt
hashes are checked between stages, and an upstream Program 0 run must still be verified
when validation starts. Usage is recorded; dollar cost is not estimated.

`summary.md` separates generation, execution, and SAS comparison and records the
Program 0 code origin. `validation.json` contains the five SAS comparisons and the five
input-copy comparisons. These local records are not signed provider attestations. They
do not establish human review, client release approval, accuracy on other quarters,
or Program 2 and the complete pipeline.

The attempt protocol (request hashing, credential checks, Docker execution, repair
feedback, and stopping rules) is shared with `model-program2` in
`src/sasguard/prototypes/model_attempts.py`.

Exit status zero requires all five domain comparisons and the exact input-copy checks
to pass. Status 1 means the recorded experiment failed or encountered an error; status 2
means it could not start, including a missing `SASGUARD_API_KEY`. Credentials and
generated artifacts are excluded from Git.
