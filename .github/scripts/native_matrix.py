"""Resolve the shared native CI matrix against the configuration identity table."""

import argparse
import json
import os
import platform
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

REGISTRY = {
    "windows-x64-msvc": {"runner": "windows-2025-vs2026", "toolchain": "msvc"},
    "windows-arm64-msvc": {"runner": "windows-11-vs2026-arm", "toolchain": "msvc"},
    "linux-x64-clang-libcxx": {"runner": "ubuntu-26.04", "toolchain": "llvm-libcxx"},
    "linux-arm64-clang-libcxx": {"runner": "ubuntu-26.04-arm", "toolchain": "llvm-libcxx"},
    "linux-x64-clang-libcxx-sanitize": {"runner": "ubuntu-26.04", "toolchain": "llvm-libcxx"},
    "macos-arm64-clang-libcxx": {"runner": "macos-26", "toolchain": "llvm-libcxx"},
}
_ARCHITECTURES = {
    "amd64": "x64",
    "x64": "x64",
    "x86_64": "x64",
    "arm64": "arm64",
    "aarch64": "arm64",
}


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def load_catalog(path: Path) -> dict[str, Any]:
    """Load and validate the distributed catalog, including its relationships."""
    data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_pairs)
    if not isinstance(data, dict) or set(data) != {"version", "published", "targets", "cross-builds"}:
        raise ValueError(f"{path}: invalid catalog fields")
    published, targets, cross = data["published"], data["targets"], data["cross-builds"]
    if (
        not isinstance(data["version"], int) or isinstance(data["version"], bool) or data["version"] != 1
        or not isinstance(published, dict) or not published or not isinstance(targets, dict) or not targets
    ):
        raise ValueError(f"{path}: expected a nonempty version 1 catalog")
    if not all(isinstance(k, str) and k.strip() and isinstance(v, str) and v.strip() for k, v in published.items()):
        raise ValueError(f"{path}: invalid published mappings")
    names = set()
    for name, row in targets.items():
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name) or not isinstance(row, dict):
            raise ValueError(f"{path}: invalid target {name!r}")
        required = {"os", "arch", "compiler", "standard-library", "configurations"}
        if not required <= set(row) or set(row) - required - {"variant"}:
            raise ValueError(f"{path}: invalid fields for {name}")
        os_name, arch = row["os"], row["arch"]
        if (
            not isinstance(os_name, str) or not isinstance(arch, str)
            or os_name not in {"windows", "linux", "macos"} or arch not in {"x64", "arm64"}
        ):
            raise ValueError(f"{path}: invalid platform for {name}")
        expected = ("msvc", "msvc") if os_name == "windows" else ("clang", "libc++")
        if (row["compiler"], row["standard-library"]) != expected:
            raise ValueError(f"{path}: invalid compiler for {name}")
        if "variant" in row and (row["variant"] != "sanitize" or (os_name, arch) != ("linux", "x64")):
            raise ValueError(f"{path}: invalid variant for {name}")
        configurations = row["configurations"]
        if not isinstance(configurations, dict) or not configurations:
            raise ValueError(f"{path}: invalid configurations for {name}")
        for config, selection in configurations.items():
            if not isinstance(config, str) or not config.strip() or config not in published:
                raise ValueError(f"{path}: no published mapping for {name}/{config}")
            if (
                not isinstance(selection, dict) or set(selection) != {"cmake"}
                or not isinstance(selection["cmake"], str)
                or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", selection["cmake"])
            ):
                raise ValueError(f"{path}: invalid CMake selection for {name}/{config}")
            key = os_name, selection["cmake"]
            if key in names:
                raise ValueError(f"{path}: duplicate CMake selection {key}")
            names.add(key)
    if not isinstance(cross, list):
        raise ValueError(f"{path}: invalid cross-builds")
    seen = set()
    for item in cross:
        if (
            not isinstance(item, dict) or set(item) != {"os", "arch", "target"}
            or not all(isinstance(item[key], str) for key in item)
            or item["os"] not in {"windows", "linux", "macos"} or item["arch"] not in {"x64", "arm64"}
            or item["target"] not in targets
        ):
            raise ValueError(f"{path}: invalid cross-build {item!r}")
        key = item["os"], item["arch"], item["target"]
        if key in seen:
            raise ValueError(f"{path}: duplicate cross-build {key}")
        seen.add(key)
    return data


def load_canonical(configuration: Path) -> dict[str, Any]:
    return load_catalog(configuration / "template" / "tool" / "catalog.json")


def configuration_ref(answers: Path, repository: str, ref: str) -> str:
    """Prefer an explicit ref, then the template revision Copier recorded in the caller."""
    if ref:
        return ref
    recorded: dict[str, str] = {}
    if answers.is_file():
        for line in answers.read_text(encoding="utf-8").splitlines():
            match = re.fullmatch(r"(_commit|_src_path):\s*(['\"]?)([^'\"#\s]+)\2\s*", line)
            if match:
                recorded[match.group(1)] = match.group(3)
    if "_commit" not in recorded:
        raise ValueError(f"No configuration ref was given and {answers} records no template revision")
    source = recorded.get("_src_path", "")
    match = re.fullmatch(r"(?:gh:|https://github\.com/)([^/]+/[^/]+?)(?:\.git)?/?", source)
    if match is None or match.group(1).casefold() != repository.casefold():
        raise ValueError(f"{answers} was rendered from {source!r}, but this workflow reads {repository}")
    return recorded["_commit"]


def checkout_configuration(repository: str, ref: str, destination: Path) -> str:
    """Check out a branch, tag, or full or abbreviated commit, and return the full commit."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+", repository):
        raise ValueError(f"Invalid configuration repository: {repository!r}")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./-]*", ref):
        raise ValueError(f"Invalid configuration ref: {ref!r}")

    def git(*arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["git", *arguments], capture_output=True, text=True, check=False)

    clone = git("clone", "--quiet", "--no-checkout", f"https://github.com/{repository}.git", str(destination))
    if clone.returncode != 0:
        raise ValueError(f"Cannot clone {repository}: {clone.stderr.strip()}")
    for candidate in (ref, f"origin/{ref}"):
        resolved = git("-C", str(destination), "rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}")
        if resolved.returncode == 0:
            commit = resolved.stdout.strip()
            break
    else:
        # A pinned commit may no longer be on any branch; GitHub still serves it by full name.
        fetched = git("-C", str(destination), "fetch", "--quiet", "origin", ref)
        if not re.fullmatch(r"[0-9a-f]{40}", ref) or fetched.returncode != 0:
            raise ValueError(f"{repository} has no revision {ref!r}")
        commit = ref
    checkout = git("-C", str(destination), "-c", "advice.detachedHead=false", "checkout", "--quiet", "--detach", commit)
    if checkout.returncode != 0:
        raise ValueError(f"Cannot check out {repository}@{commit}: {checkout.stderr.strip()}")
    return commit


def resolve_matrix(
    canonical: dict[str, Any],
    selection: Any,
    *,
    target: str = "",
    targeted: bool = False,
    consumer: dict[str, Any] | None = None,
    mode: str = "cmake",
) -> dict[str, list[dict[str, Any]]]:
    """Validate identities and return the matrix GitHub Actions consumes.

    A selection of None means every identity in the canonical table.
    """
    if mode not in {"cmake", "command"}:
        raise ValueError(f"Unknown native mode: {mode!r}")
    targets = canonical["targets"]
    if set(targets) != set(REGISTRY):
        raise ValueError(
            f"Identity registry differs from configuration: "
            f"missing={sorted(set(targets) - set(REGISTRY))}, extra={sorted(set(REGISTRY) - set(targets))}"
        )
    if consumer is None and mode == "cmake":
        raise ValueError("A CMake caller must commit tool/catalog.json")
    if consumer is not None and consumer != canonical:
        raise ValueError("The caller's identity table differs from the canonical configuration table")
    if selection is None:
        selection = list(targets)
    if not isinstance(selection, list) or not selection or not all(isinstance(value, str) for value in selection):
        raise ValueError("Native identities must be a nonempty JSON array of names")
    if len(selection) != len(set(selection)):
        raise ValueError("Native identities must be unique")
    if mode == "cmake" and set(selection) != set(targets):
        raise ValueError("A full CMake check must include every catalog identity")
    unknown = set(selection) - set(REGISTRY)
    if unknown:
        raise ValueError(f"Unknown native identities: {', '.join(sorted(unknown))}")
    if targeted and not target:
        raise ValueError("A targeted development check requires a nonempty target identity")
    if target and not targeted:
        raise ValueError("A full check cannot be restricted to a target identity")
    if targeted:
        if target not in selection:
            raise ValueError(f"Target identity {target!r} is not in the caller's declared identity selection")
        selection = [target]

    lanes = []
    for name in selection:
        facts = targets[name]
        lanes.append(
            {
                "identity": name,
                **REGISTRY[name],
                "os": facts["os"],
                "arch": facts["arch"],
                "compiler": facts["compiler"],
                "configurations": [
                    {"configuration": configuration, "preset": selection["cmake"]}
                    for configuration, selection in facts["configurations"].items()
                ],
            }
        )
    return {"include": lanes}


def verify_runner(identity: str, operating_system: str, architecture: str, compiler: str, llvm_version: str) -> None:
    """Reject a runner or compiler that does not match the selected identity."""
    host_os = {"Windows": "windows", "Linux": "linux", "Darwin": "macos"}.get(platform.system())
    host_arch = _ARCHITECTURES.get(platform.machine().lower())
    if (host_os, host_arch) != (operating_system, architecture):
        raise ValueError(
            f"{identity} requires {operating_system}/{architecture}, "
            f"but the runner is {platform.system()}/{platform.machine()}"
        )
    executable = shutil.which("cl" if compiler == "msvc" else "clang")
    if executable is None:
        raise ValueError(f"Compiler {compiler!r} was not found on PATH for {identity}")
    if compiler == "msvc":
        result = subprocess.run([executable, "/Bv"], capture_output=True, text=True, check=False)
        banner = result.stdout + "\n" + result.stderr
        match = re.search(r"\bVersion\s+\d+\.\d+(?:\.\d+)*\s+for\s+(\S+)", banner, re.IGNORECASE)
        target = _ARCHITECTURES.get(match.group(1).lower()) if match else None
    elif compiler == "clang":
        version = subprocess.run([executable, "-dumpversion"], capture_output=True, text=True, check=False)
        result = subprocess.run([executable, "-dumpmachine"], capture_output=True, text=True, check=False)
        banner = subprocess.run([executable, "--version"], capture_output=True, text=True, check=False)
        if (
            version.returncode != 0
            or banner.returncode != 0
            or not re.search(r"\bclang version \d", banner.stdout, re.IGNORECASE)
            or "Apple clang" in banner.stdout
            or version.stdout.strip().split(".", 1)[0] != llvm_version
        ):
            raise ValueError(f"{identity} requires upstream Clang {llvm_version}: {banner.stdout.strip()}")
        target = _ARCHITECTURES.get(result.stdout.strip().split("-", 1)[0].lower())
    else:
        raise ValueError(f"Unsupported compiler {compiler!r} for {identity}")
    if target != architecture:
        raise ValueError(f"Compiler {executable} targets {target!r}, not {architecture!r}, for {identity}")
    print(f"Verified {identity}: {platform.system()} {platform.machine()}, compiler {executable}")


def main() -> None:
    parser = argparse.ArgumentParser()
    subcommands = parser.add_subparsers(dest="command", required=True)
    resolve = subcommands.add_parser("resolve")
    resolve.add_argument("--configuration", type=Path, required=True)
    resolve.add_argument("--consumer", type=Path)
    resolve.add_argument("--selection", default="", help="JSON array of identities; empty selects every identity.")
    resolve.add_argument("--target", default="")
    resolve.add_argument("--targeted", choices=("true", "false"), default="false")
    resolve.add_argument("--mode", required=True)
    verify = subcommands.add_parser("verify")
    verify.add_argument("--identity", required=True)
    verify.add_argument("--os", required=True)
    verify.add_argument("--arch", required=True)
    verify.add_argument("--compiler", required=True)
    verify.add_argument("--llvm-version", required=True)
    configuration = subcommands.add_parser("configuration")
    configuration.add_argument("--repository", required=True)
    configuration.add_argument("--ref", default="")
    configuration.add_argument("--answers", type=Path, required=True)
    configuration.add_argument("--destination", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "verify":
        verify_runner(args.identity, args.os, args.arch, args.compiler, args.llvm_version)
        return
    if args.command == "configuration":
        ref = configuration_ref(args.answers, args.repository, args.ref.strip())
        commit = checkout_configuration(args.repository, ref, args.destination)
        print(f"Canonical configuration: {args.repository}@{commit} (from {ref})")
        return

    canonical = load_canonical(args.configuration)
    consumer = None
    if args.mode == "cmake" and args.consumer is not None and args.consumer.is_file():
        consumer = load_catalog(args.consumer)
    matrix = resolve_matrix(
        canonical,
        json.loads(args.selection) if args.selection.strip() else None,
        target=args.target,
        targeted=args.targeted == "true",
        consumer=consumer,
        mode=args.mode,
    )
    output = json.dumps(matrix, separators=(",", ":"))
    if output_file := os.environ.get("GITHUB_OUTPUT"):
        with Path(output_file).open("a", encoding="utf-8") as file:
            file.write(f"matrix={output}\n")
    print(output)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError) as error:
        print(f"Native matrix error: {error}", file=sys.stderr)
        raise SystemExit(1) from error
