"""Execute committed native presets and publish CI diagnostics without editing them."""

import argparse
import ast
import json
import os
import platform
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
CLANG = re.compile(r'^([^"\r\n<>|]+?):(\d+):(?:(\d+):)?\s*(?:fatal )?(error|warning|note):\s*(.*)$')
MSVC = re.compile(r"^(.*?)\((\d+)(?:,(\d+))?\)\s*:\s*(?:fatal )?(error|warning|note)\s+([A-Z]+\d+):\s*(.*)$")
PROVIDER_ERROR = re.compile(r"\berror\s+((?:A|C|D|LNK)[0-9]{3,5}):", re.IGNORECASE)
PROVIDER_COMMAND = re.compile(r'^(?:"[^"\r\n]*[\\/])?(armasm64|armasm|cl|clang\+\+|clang|gcc|g\+\+)(?:\.exe)?"?(?:\s|$)', re.IGNORECASE)
CACHE_MISMATCH = re.compile(
    r"(?m)^([a-z0-9_][a-z0-9_+.-]{0,100}/[a-zA-Z0-9_.+-]+#[a-f0-9]{32,64}"
    r":[a-f0-9]{40}#[a-f0-9]{32,64}): ERROR:\s*\r?\nManifest mismatch\s*$"
)


def load_presets(source: Path) -> dict[str, dict[str, dict[str, Any]]]:
    """Read literal include files; leave preset inheritance and expansion to CMake."""
    presets = {kind: {} for kind in ("configurePresets", "buildPresets", "testPresets", "workflowPresets")}
    loaded, visiting = set(), set()

    def load(path: Path) -> None:
        path = path.resolve()
        if path in visiting:
            raise ValueError(f"Cyclic preset include: {path}")
        if path in loaded:
            return
        visiting.add(path)
        document = json.loads(path.read_text(encoding="utf-8"))
        for include in document.get("include", []):
            if not isinstance(include, str):
                raise ValueError(f"Invalid preset include: {include!r} in {path}")
            expanded = include.replace("${hostSystemName}", platform.system()).replace("${sourceDir}", str(source))
            if "$" in expanded:
                raise ValueError(f"Unsupported preset include: {include!r} in {path}")
            load(path.parent / expanded)
        for kind, entries in presets.items():
            for preset in document.get(kind, []):
                name = preset["name"]
                if name in entries:
                    raise ValueError(f"Duplicate {kind} name: {name}")
                entries[name] = preset
        visiting.remove(path)
        loaded.add(path)

    load(source / "CMakePresets.json")
    return presets


def save_stage(
    output: Path, stage: str, command: list[str], status: str, *, started: float,
    returncode: int | None = None, reason: str | None = None, reproduction: list[str] | None = None,
) -> dict[str, Any]:
    result = {
        "stage": stage,
        "command": command,
        "reproduction": reproduction or command,
        "status": status,
        "returncode": returncode,
        "started_at": started,
        "duration_seconds": round(time.time() - started, 3),
        "log": f"{stage}.log" if status != "skipped" else None,
    }
    if reason is not None:
        result["reason"] = reason
    (output / f"stage-{stage}.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    return result


def run_stage(
    source: Path, output: Path, stage: str, command: list[str], reproduction: list[str] | None = None,
) -> dict[str, Any]:
    """Stream combined output, retain the log, and preserve a failing exit status."""
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", stage):
        raise ValueError(f"Invalid stage name: {stage!r}")
    output.mkdir(parents=True, exist_ok=True)
    environment = None
    provider_report = output / "provider-failure.log"
    if stage == "prepare":
        provider_report.unlink(missing_ok=True)
        environment = os.environ.copy()
        environment["CPPYTHON_FAILURE_REPORT"] = str(provider_report.resolve())
    started = time.time()
    print(f"::group::{stage}: {shlex.join(command)}", flush=True)
    with (output / f"{stage}.log").open("w", encoding="utf-8") as log:
        try:
            process = subprocess.Popen(
                command, cwd=source, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace", env=environment,
            )
        except OSError as error:
            message = f"Cannot execute {command[0]}: {error}\n"
            log.write(message)
            print(message, end="", file=sys.stderr)
            returncode = 127
        else:
            assert process.stdout is not None
            with process.stdout:
                for line in process.stdout:
                    log.write(line)
                    # Matchers require files in the original checkout, not its Dev Drive copy.
                    displayed = line
                    workspace = os.environ.get("GITHUB_WORKSPACE")
                    if workspace and Path(workspace).resolve() != source:
                        for root in {str(source), source.as_posix()}:
                            displayed = re.sub(
                                re.escape(root), lambda _: workspace, displayed,
                                flags=re.IGNORECASE if os.name == "nt" else 0,
                            )
                    print(displayed, end="", flush=True)
            returncode = process.wait()
    if stage == "prepare":
        if returncode == 0:
            provider_report.unlink(missing_ok=True)
        elif not provider_report.is_file():
            print("::warning::No provider failure report was produced for this preparation failure.")
    print("::endgroup::", flush=True)
    return save_stage(
        output, stage, command, "success" if returncode == 0 else "failure",
        started=started, returncode=returncode, reproduction=reproduction,
    )


def run_cmake(source: Path, output: Path, identity: str, configurations: list[dict[str, str]], cmake: Path) -> int:
    """Execute the project's workflow steps, continuing independent configurations."""
    presets = load_presets(source)
    if not configurations or not all(
        isinstance(item, dict) and set(item) == {"configuration", "preset"}
        and all(isinstance(value, str) and value for value in item.values())
        for item in configurations
    ):
        raise ValueError("Expected configuration and preset pairs")
    def field(name: str, key: str, visited: frozenset[str] = frozenset()) -> Any:
        if name in visited:
            raise ValueError(f"Cyclic configure preset inheritance: {name}")
        preset = presets["configurePresets"].get(name)
        if preset is None:
            raise ValueError(f"No committed configure preset: {name}")
        if key in preset:
            return preset[key]
        parents = preset.get("inherits", [])
        for parent in [parents] if isinstance(parents, str) else parents:
            value = field(parent, key, visited | {name})
            if value is not None:
                return value
        return None

    def cache_value(name: str, key: str, visited: frozenset[str] = frozenset()) -> Any:
        if name in visited:
            raise ValueError(f"Cyclic configure preset inheritance: {name}")
        preset = presets["configurePresets"].get(name)
        if preset is None:
            raise ValueError(f"No committed configure preset: {name}")
        values = preset.get("cacheVariables", {})
        if key in values:
            value = values[key]
            return value.get("value") if isinstance(value, dict) else value
        parents = preset.get("inherits", [])
        for parent in [parents] if isinstance(parents, str) else parents:
            value = cache_value(parent, key, visited | {name})
            if value is not None:
                return value
        return None

    names = []
    directories = set()
    for selection in configurations:
        name, configuration = selection["preset"], selection["configuration"]
        if name in names:
            raise ValueError(f"Duplicate selection: {name}")
        names.append(name)
        workflow = presets["workflowPresets"].get(name)
        expected = [{"type": kind, "name": name} for kind in ("configure", "build", "test")]
        if workflow is None or workflow.get("steps") != expected:
            raise ValueError(f"Workflow {name} must configure, build, and test the mapped preset")
        for kind in ("buildPresets", "testPresets"):
            preset = presets[kind].get(name)
            if preset is None or preset.get("configurePreset") != name:
                raise ValueError(f"Missing or mismatched {kind} preset: {name}")
        if cache_value(name, "SYNODIC_BUILD_IDENTITY") != identity:
            raise ValueError(f"Preset {name} does not select identity {identity}")
        if cache_value(name, "CMAKE_BUILD_TYPE") != configuration:
            raise ValueError(f"Preset {name} does not select configuration {configuration}")
        if field(name, "generator") != "Ninja":
            raise ValueError(f"Preset {name} must use Ninja")
        binary_dir = field(name, "binaryDir")
        if not isinstance(binary_dir, str):
            raise ValueError(f"Preset {name} has no build directory")
        for macro, value in {
            "${sourceDir}": str(source), "${sourceParentDir}": str(source.parent),
            "${sourceDirName}": source.name, "${presetName}": name,
        }.items():
            binary_dir = binary_dir.replace(macro, value)
        if "$" in binary_dir:
            raise ValueError(f"Preset {name} has an unsupported build directory: {binary_dir}")
        directory = (source / binary_dir).resolve()
        if directory in directories:
            raise ValueError(f"Preset {name} shares a build directory with another preset")
        directories.add(directory)
    ctest = cmake.with_name("ctest" + cmake.suffix)
    if not cmake.is_file() or not ctest.is_file():
        raise ValueError(f"The pinned CMake and CTest executables must exist: {cmake}, {ctest}")

    output.mkdir(parents=True, exist_ok=True)
    # CMake 4.4's --presets-file keeps CI policy out of developer and committed presets.
    tests = []
    for name in names:
        tests.append({
                "name": f"{name}-ci",
                "inherits": name,
                "output": {
                    "debug": False, "verbosity": "default",
                    "shortProgress": False, "outputOnFailure": True,
                    "outputJUnitFile": (output / f"junit-{name}.xml").as_posix(),
                },
                "execution": {"stopOnFailure": False, "noTestsAction": "error"},
            })
    overlay = output / "CIPresets.json"
    overlay.write_text(json.dumps({
        "version": 10, "include": [(source / "CMakePresets.json").as_posix()],
        "testPresets": tests,
    }, indent=2) + "\n", encoding="utf-8")

    results = []
    for name in names:
        ready = True
        for kind in ("configure", "build", "test"):
            stage = f"{kind}-{name}"
            if not ready:
                results.append(save_stage(output, stage, [], "skipped", started=time.time(),
                                          reason="The prerequisite configure or build failed."))
                continue
            if kind == "configure":
                command = [str(cmake), "--preset", name]
                reproduction = ["cmake", "--preset", name]
            elif kind == "build":
                command = [str(cmake), "--build", "--preset", name, "--", "-k", "0"]
                reproduction = ["cmake", "--build", "--preset", name, "--", "-k", "0"]
            else:
                command = [str(ctest), "--presets-file", str(overlay), "--preset", f"{name}-ci"]
                reproduction = ["ctest", "--preset", name]
            result = run_stage(source, output, stage, command, reproduction)
            results.append(result)
            ready = result["status"] == "success"
    return 0 if all(result["status"] == "success" for result in results) else 1


def diagnostics_from_log(text: str, source: Path, stage: str) -> list[dict[str, Any]]:
    diagnostics = []
    seen = set()
    for line in ANSI.sub("", text).splitlines():
        match = MSVC.match(line)
        if match:
            file, row, column, severity, code, message = match.groups()
        else:
            match = CLANG.match(line)
            if match is None:
                continue
            file, row, column, severity, message = match.groups()
            code = f"compiler-{severity}"
        if int(row) < 1 or "&&" in file:
            continue
        file = file.strip().replace("\\", "/")
        root = source.as_posix().rstrip("/") + "/"
        if file.casefold().startswith(root.casefold()):
            file = file[len(root):]
        diagnostic = {
            "file": file, "line": int(row), "column": int(column) if column and int(column) > 0 else None,
            "severity": severity, "code": code, "message": message, "stage": stage,
        }
        key = tuple(diagnostic.values())
        if key not in seen:
            diagnostics.append(diagnostic)
            seen.add(key)
    return diagnostics


def provider_failure(text: str) -> dict[str, str] | None:
    """Extract only known diagnostic codes and executable names from provider output."""
    command = None
    failed_command = False
    for line in ANSI.sub("", text).splitlines():
        if line.startswith("FAILED:"):
            failed_command = True
            command = None
            continue
        candidate = PROVIDER_COMMAND.match(line.strip())
        if candidate and failed_command:
            command = candidate.group(1).lower()
        match = PROVIDER_ERROR.search(line)
        if match:
            result = {"code": match.group(1).upper()}
            if command:
                result["executable"] = command
            return result
    return None


def failure_category(stage: str | None, provider: dict[str, str] | None, text: str = "") -> str:
    if stage and stage.startswith("configure-"):
        return "project_configure"
    if stage and stage.startswith("build-"):
        return "project_build"
    if stage and stage.startswith("test-"):
        return "project_test"
    if stage == "prepare" and re.search(r"(?m)^ERROR: Package '[^\r\n]+' not resolved:", text):
        return "dependency_acquisition"
    if stage == "prepare" and provider is not None and "executable" in provider:
        return "dependency_build"
    return "unknown"


def missing_cached_package_file(text: str, home: Path) -> bool:
    marker = "FileNotFoundError: [Errno 2] No such file or directory: "
    cache = Path(os.path.normpath(home / "p" / "b"))
    for line in text.splitlines():
        if marker not in line or len(line) > 4096:
            continue
        try:
            filename = ast.literal_eval(line.split(marker, 1)[1].strip())
            if not isinstance(filename, str) or not Path(filename).is_absolute():
                continue
            relative = Path(os.path.normpath(filename)).relative_to(cache)
        except (SyntaxError, ValueError):
            continue
        if len(relative.parts) >= 3 and relative.parts[1] == "p":
            return True
    return False


def sarif_report(source: Path, identity: str, diagnostics: list[dict[str, Any]]) -> dict[str, Any]:
    results = []
    for diagnostic in diagnostics:
        file = diagnostic["file"]
        absolute = file.startswith("/") or bool(re.match(r"^[A-Za-z]:/", file))
        location = {"uri": quote(("file://" if file.startswith("/") else "file:///") + file, safe="/:")
                    if absolute else quote(file, safe="/"),
                    **({} if absolute else {"uriBaseId": "%SRCROOT%"})}
        region = {"startLine": diagnostic["line"]}
        if diagnostic["column"] is not None:
            region["startColumn"] = diagnostic["column"]
        results.append({
            "ruleId": diagnostic["code"], "level": diagnostic["severity"],
            "message": {"text": diagnostic["message"]},
            "locations": [{"physicalLocation": {"artifactLocation": location, "region": region}}],
            "properties": {"stage": diagnostic["stage"]},
        })
    return {
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json", "version": "2.1.0",
        "runs": [{
            "tool": {"driver": {"name": "Synodic native check"}},
            "automationDetails": {"id": f"native/{identity}/"},
            "originalUriBaseIds": {"%SRCROOT%": {"uri": source.as_uri() + "/"}},
            "results": results,
        }],
    }


def report(
    source: Path, output: Path, identity: str, toolchain: str, job_status: str,
    step_results: dict[str, dict[str, Any]], *, cmake_presets: list[str] | None = None,
) -> dict[str, Any]:
    """Publish diagnostics as artifacts, never as a replacement for job status."""
    output.mkdir(parents=True, exist_ok=True)
    stages = sorted(
        (json.loads(path.read_text(encoding="utf-8")) for path in output.glob("stage-*.json")),
        key=lambda stage: stage["started_at"],
    )
    diagnostics = []
    for stage in stages:
        if stage["log"] and stage["stage"] != "prepare":
            diagnostics.extend(diagnostics_from_log(
                (output / stage["log"]).read_text(encoding="utf-8"), source, stage["stage"],
            ))
    outcomes = {name: result["outcome"] for name, result in step_results.items()}
    failed = next((stage["stage"] for stage in stages if stage["status"] == "failure"), None)
    failed = failed or next((name for name, outcome in outcomes.items() if outcome == "failure"), None)
    provider_report = output / "provider-failure.log"
    prepare_failed = any(stage["stage"] == "prepare" and stage["status"] == "failure" for stage in stages)
    provider = None
    provider_text = ""
    if prepare_failed and outcomes.get("prepare") == "failure" and provider_report.is_file():
        provider_text = provider_report.read_text(encoding="utf-8", errors="replace")
        provider = provider_failure(provider_text)
    home = os.environ.get("CONAN_HOME")
    cache_match = (
        CACHE_MISMATCH.search(provider_text)
        if home and Path(home).is_absolute() and Path(home).is_dir() else None
    )
    cache_reference = cache_match.group(1) if cache_match else None
    cache_integrity = (
        "confirmed_failure" if cache_reference
        else "suspected_missing_file"
        if home and Path(home).is_absolute() and Path(home).is_dir()
        and missing_cached_package_file(provider_text, Path(home))
        else None
    )
    complete = any(stage["stage"] == "native-command" or stage["stage"].startswith("test-") for stage in stages)
    status = "success" if (
        job_status == "success" and complete and not failed
        and all(stage["status"] == "success" for stage in stages)
    ) else "failure"
    if job_status == "cancelled":
        status = "cancelled"
    cmake_lane = cmake_presets is not None or any(stage["stage"].startswith("configure-") for stage in stages)
    if cmake_presets is None:
        cmake_presets = [
            stage["stage"][len("configure-"):] for stage in stages if stage["stage"].startswith("configure-")
        ]
    exported = output / "first-party.json"
    first_party = json.loads(exported.read_text(encoding="utf-8"))["packages"] if exported.is_file() else []
    result = {
        "schema_version": 1, "identity": identity, "toolchain": toolchain,
        "revision": os.environ.get("GITHUB_SHA"), "status": status,
        "job_status_at_report": job_status, "failed_stage": failed,
        "workflow_steps": outcomes, "stages": stages, "diagnostics": diagnostics,
        "failure_details": (
            {
                "category": failure_category(failed, provider, provider_text),
                "provider_diagnostic": provider,
                "cache_integrity": cache_integrity,
            }
            if failed else None
        ),
        "first_party": first_party,
        "reproduction": {
            "environment": {"CPPYTHON_IDENTITY": identity} if cmake_lane else {},
            "commands": (["pdm run prepare"] + [
                f"cmake --workflow --preset {name}" for name in cmake_presets
            ] if cmake_lane else [
                             shlex.join(stage["reproduction"]) for stage in stages
                             if stage["stage"] == "native-command"
                         ]),
        },
    }
    (output / "result.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    (output / "diagnostics.sarif").write_text(
        json.dumps(sarif_report(source, identity, diagnostics), indent=2) + "\n", encoding="utf-8",
    )
    lines = [f"### Native result: {identity}", f"- Status: **{status}**", f"- Toolchain: `{toolchain}`"]
    if failed:
        lines.append(f"- Failed stage: `{failed}`")
        lines.append(f"- Failure category: `{failure_category(failed, provider, provider_text)}`")
    if provider:
        lines.append(f"- First provider error: `{provider['code']}`")
        if "executable" in provider:
            lines.append(f"- Failing subprocess executable: `{provider['executable']}` (arguments omitted)")
    if cache_reference:
        lines.append("- A package integrity check reported a manifest mismatch.")
        lines.append(f"- With the same `CONAN_HOME`, check it: `pdm run conan cache check-integrity '{cache_reference}'`")
    elif cache_integrity == "suspected_missing_file":
        lines.append("- A package file appears to be missing from the Conan cache; integrity has not been verified.")
    lines += ["", "| Stage | Result | Seconds |", "| --- | --- | ---: |"]
    lines += [f"| {stage['stage']} | {stage['status']} | {stage['duration_seconds']} |" for stage in stages]
    if first_party:
        lines += ["", "First-party packages exported from pinned commits:", "",
                  "| Package | Repository | Commit | Recipe |", "| --- | --- | --- | --- |"]
        lines += [
            f"| {item['name']} | {item['repository']} | `{item['commit']}` | `{item['reference']}` |"
            for item in first_party
        ]
    if diagnostics:
        lines += ["", "First source diagnostics:", "", "```text"]
        lines += [
            f"{item['file']}:{item['line']}: {item['severity']}: {item['message']}".replace("```", "'''")
            for item in diagnostics[:10]
        ]
        lines.append("```")
    if not prepare_failed or outcomes.get("prepare") != "failure":
        provider_report.unlink(missing_ok=True)
    elif provider_report.is_file():
        lines += ["", "Sanitized provider failure output is in `provider-failure.log`."]
    failures = [stage for stage in stages if stage["status"] == "failure"]
    if failures:
        lines += ["", "Reproduce failed stages:"]
        if cmake_lane:
            lines.append(f"Set `CPPYTHON_IDENTITY={identity}` in the environment.")
            if any(stage["stage"].startswith(("configure-", "build-", "test-")) for stage in failures):
                lines.append("Prepare dependencies before running CMake stages.")
        lines += ["", "```text"]
        lines += [shlex.join(stage["reproduction"]) for stage in failures]
        lines.append("```")
    lines += ["", "Full logs, JUnit, JSON, and SARIF are in the lane artifact.",
              "The required job result remains authoritative.", ""]
    summary = "\n".join(lines)
    (output / "summary.md").write_text(summary, encoding="utf-8")
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(path).open("a", encoding="utf-8") as handle:
            handle.write(summary)
    print(summary)
    if job_status == "success" and status != "success":
        raise ValueError("Missing or unsuccessful native execution; refusing to report an empty lane as successful")
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="action", required=True)
    command = subcommands.add_parser("run")
    command.add_argument("--stage", required=True)
    command.add_argument("--shell", required=True, help="The invoking Bash executable, not a PATH lookup.")
    cmake = subcommands.add_parser("cmake")
    cmake.add_argument("--configurations", required=True, help="JSON configuration and preset pairs")
    summary = subcommands.add_parser("report")
    summary.add_argument("--job-status", required=True, choices=("success", "failure", "cancelled"))
    args = parser.parse_args()
    source = Path(os.environ["NATIVE_WORKSPACE"]).resolve()
    output = source / "build" / "native-check" / os.environ["NATIVE_IDENTITY"]
    if args.action == "run":
        result = run_stage(
            source, output, args.stage,
            [args.shell, "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", os.environ["NATIVE_CHECK_COMMAND"]],
        )
        return result["returncode"]
    if args.action == "cmake":
        return run_cmake(
            source, output, os.environ["NATIVE_IDENTITY"], json.loads(args.configurations), Path(os.environ["CMAKE_BINARY"]),
        )
    report(
        source, output, os.environ["NATIVE_IDENTITY"], os.environ["NATIVE_TOOLCHAIN"],
        args.job_status, json.loads(os.environ["NATIVE_STEP_RESULTS"]),
        cmake_presets=(
            [item["preset"] for item in json.loads(os.environ["NATIVE_CONFIGURATIONS"])]
            if os.environ.get("NATIVE_MODE") == "cmake" else None
        ),
    )
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError) as error:
        print(f"Native check failed: {error}", file=sys.stderr)
        sys.exit(1)
