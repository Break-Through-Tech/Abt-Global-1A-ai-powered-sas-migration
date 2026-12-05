"""Bounded generation, isolated execution, and host verification shared by stage workflows.

A stage supplies its prompt, staged inputs, Docker runner, snapshot check, and host
validator. This loop owns the attempt protocol: request and response hashing, credential
checks, syntax screening, Docker execution, aggregate repair feedback, and stopping rules.
Only aggregate validator feedback and allowlisted exception classes reach the model.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Literal, Protocol

from pydantic import JsonValue

from sasguard.config import load_project_configuration
from sasguard.execution.result import ExecutionResult
from sasguard.execution.runner import DockerExecutionRunner
from sasguard.prototypes.program0_model import (
    ModelAttempt,
    ModelSettings,
    _candidate_code,
    _json_bytes,
    _request,
    _Response,
    _save,
)
from sasguard.provenance.hashing import hash_files, sha256_file
from sasguard.reporting.reader import safe_file
from sasguard.verification.integrity import load_and_verify_integrity

WorkflowStatus = Literal["running", "passed", "failed", "error"]
Submit = Callable[[bytes, str, float], tuple[int, bytes]]
# Returns the validation status, aggregate feedback, and the full host validation record.
Validate = Callable[[Path, ExecutionResult], tuple[str, JsonValue, str]]

EXCEPTION_CLASSES = re.compile(
    r"(?:^|\n)(KeyError|ValueError|TypeError|IndexError|AttributeError|"
    r"NameError|ModuleNotFoundError|ImportError|FileNotFoundError|SyntaxError):"
)
REPAIR_INSTRUCTION = (
    "Repair the complete Python program using the original SAS and these "
    "automatic aggregate diagnostics. Return the same JSON code format. "
    "No raw reference rows are provided. Do not change validation rules.\n"
)


class BoundedWorkflow(Protocol):
    """The mutable parts of a stage record that the attempt loop updates."""

    status: WorkflowStatus
    attempts: list[ModelAttempt]


def sas_source_payload(root: Path) -> list[dict[str, str]]:
    """Return every configured SAS program and macro as prompt data."""
    paths = load_project_configuration(
        root / "configs/cms_2025jul.yaml", project_root=root
    ).resolve_paths(root)
    return [
        {"filename": path.name, "content": path.read_text(encoding="utf-8")}
        for path in (*paths.programs, *paths.macros)
    ]


def check_staged_evidence(
    root: Path,
    run: Path,
    *,
    stage: str,
    project_hashes: dict[str, str],
    input_hashes: dict[str, str],
    messages_sha256_bytes: str,
) -> None:
    """Raise if project files, staged inputs, the prompt, or protected artifacts changed."""
    if hash_files(root, project_hashes) != project_hashes:
        raise ValueError(f"{stage} project snapshot changed")
    if any(
        sha256_file(safe_file(run / "input", name), normalize_text=False) != digest
        for name, digest in input_hashes.items()
    ):
        raise ValueError(f"{stage} staged input changed")
    if sha256_file(run / "messages.json", normalize_text=False) != messages_sha256_bytes:
        raise ValueError(f"{stage} prompt changed")
    if not load_and_verify_integrity(root, root / "configs/protected-artifacts.json").passed:
        raise ValueError("protected artifacts changed")


def run_bounded_attempts(
    *,
    root: Path,
    run: Path,
    record: BoundedWorkflow,
    messages: list[dict[str, str]],
    settings: ModelSettings,
    key: str,
    inputs: Path,
    runner: DockerExecutionRunner,
    submit: Submit,
    unchanged: Callable[[], None],
    validate: Validate,
    save_record: Callable[[], None],
    summary: Callable[[], str],
) -> None:
    """Run at most ``1 + settings.repair_attempts`` generations and record each outcome.

    ``validate`` runs on the host only after a successful Docker execution. Its feedback
    must already be aggregate; the loop adds only execution status and exception class.
    """
    for index in range(settings.repair_attempts + 1):
        directory = run / f"attempt-{index}"
        source, output = directory / "source", directory / "output"
        source.mkdir(parents=True)
        output.mkdir()
        attempt = ModelAttempt(
            index=index,
            condition="direct" if not index else "repair_with_automatic_aggregate_diagnostics",
        )
        if index:
            attempt.parent_attempt_sha256 = sha256_file(
                run / f"attempt-{index - 1}/attempt.json", normalize_text=False
            )
        record.attempts.append(attempt)
        _save(directory / "attempt.json", attempt)
        save_record()
        stage = "generation"
        try:
            unchanged()
            request = _json_bytes(_request(messages, settings))
            if key.encode() in request:
                raise ValueError("credential in payload")
            (directory / "request.json").write_bytes(request)
            attempt.hashes_bytes["request.json"] = sha256_file(
                directory / "request.json", normalize_text=False
            )
            status, body = submit(request, key, settings.api_timeout_seconds)
            attempt.http_status = status
            if key.encode() in body:
                raise ValueError("credential in response")
            (directory / "response.json").write_bytes(body)
            attempt.hashes_bytes["response.json"] = sha256_file(
                directory / "response.json", normalize_text=False
            )
            if status != 200:
                raise ValueError("provider error")
            response = _Response.model_validate_json(body)
            attempt.response_model, attempt.usage = response.model, response.usage
            code = _candidate_code(response, settings.model)
            (source / "main.py").write_bytes(code.encode())
            attempt.hashes_bytes["source/main.py"] = sha256_file(
                source / "main.py", normalize_text=False
            )
            attempt.generation_status = "completed"
            _save(directory / "attempt.json", attempt)
            unchanged()
            stage = "execution"
            try:
                compile(code, "main.py", "exec")
            except SyntaxError:
                feedback: dict[str, JsonValue] = {"execution_status": "syntax_error"}
                attempt.execution_status = "syntax_error"
            else:
                execution = runner.run(
                    source_directory=source,
                    input_directory=inputs,
                    output_directory=output,
                    forbidden_host_paths=(root / "data", root / "reference_python"),
                )
                (directory / "execution.json").write_text(execution.to_json(), encoding="utf-8")
                attempt.execution_status = execution.status.value
                attempt.execution_report = (
                    (directory / "execution.json").relative_to(root).as_posix()
                )
                attempt.execution_report_sha256 = sha256_file(
                    directory / "execution.json", normalize_text=False
                )
                unchanged()
                feedback = {"execution_status": execution.status.value}
                if not execution.passed:
                    classes = EXCEPTION_CLASSES.findall(execution.stderr)
                    if classes:
                        feedback["exception_class"] = classes[-1]
                if execution.passed:
                    stage = "validation"
                    validation_status, artifacts, validation_record = validate(output, execution)
                    (directory / "validation.json").write_text(validation_record, encoding="utf-8")
                    attempt.hashes_bytes["validation.json"] = sha256_file(
                        directory / "validation.json", normalize_text=False
                    )
                    attempt.validation_status = validation_status
                    feedback.update(
                        {"validation_status": validation_status, "artifacts": artifacts}
                    )
            if (
                sha256_file(source / "main.py", normalize_text=False)
                != attempt.hashes_bytes["source/main.py"]
            ):
                raise ValueError("candidate changed")
            unchanged()
            if attempt.validation_status == "passed":
                record.status = "passed"
                break
            record.status = "failed"
            if (
                attempt.execution_status in ("runner_error", "policy_violation")
                or index == settings.repair_attempts
            ):
                break
            diagnostics = _json_bytes(feedback)
            (directory / "diagnostics.json").write_bytes(diagnostics)
            attempt.hashes_bytes["diagnostics.json"] = sha256_file(
                directory / "diagnostics.json", normalize_text=False
            )
            messages.extend(
                [
                    {"role": "assistant", "content": json.dumps({"code": code})},
                    {"role": "user", "content": REPAIR_INSTRUCTION + diagnostics.decode()},
                ]
            )
        except Exception as error:
            # Network and parser errors may echo a credential or source values.
            attempt.error = f"{stage}:{type(error).__name__}"
            if attempt.generation_status != "completed":
                attempt.generation_status = "failed"
            record.status = "error"
            break
        finally:
            _save(directory / "attempt.json", attempt)
            save_record()
            (run / "summary.md").write_text(summary(), encoding="utf-8")
