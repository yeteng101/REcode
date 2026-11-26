from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
from contextlib import nullcontext
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from .clang_ast import read_json, utc_now, write_json
from .execution import (
    CancellationToken,
    RepositoryCheckoutError,
    RepositoryNotFoundError,
    RepositoryTooLargeError,
)
from .nl_repo import discover_compile_commands, slugify_repository
from .pipeline import run_pipeline
from .tool_trace import ToolTraceRecorder
from .security import normalize_commit_sha
from .visualization import write_visualization


def repository_label(url: str) -> str:
    parsed = urlparse(url)
    path = Path(unquote(parsed.path)).name
    name = re.sub(r"\.git$", "", path)
    return slugify_repository(Path(name)) or "repository"


def repository_identity(url: str) -> str:
    parsed = urlparse(url)
    raw_path = parsed.path
    if parsed.scheme == "":
        if ":" not in raw_path:
            return repository_label(url)
        raw_path = raw_path.split(":", 1)[1]
    path = unquote(raw_path).strip("/")
    if parsed.scheme in {"http", "https", "ssh", "git", ""} and path:
        path = re.sub(r"\.git$", "", path)
        parts = [part for part in path.split("/") if part]
        if len(parts) >= 2:
            return "/".join(parts[-2:])
        if len(parts) == 1:
            return parts[0]
    return repository_label(url)


def _git(args: list[str], cwd: Path) -> str:
    completed = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError(completed.stderr.strip() or completed.stdout.strip())
    return completed.stdout.strip()


def _remove_failed_checkout(target: Path) -> None:
    def retry_readonly_file(remove, path, error):
        if os.name == "nt" and remove is os.unlink and isinstance(error[1], PermissionError):
            try:
                os.chmod(path, stat.S_IWRITE)
                remove(path)
            except OSError:
                pass

    shutil.rmtree(target, onerror=retry_readonly_file)


def checkout_repository(
    repository_url: str,
    *,
    branch: str | None = None,
    commit: str | None = None,
    work_root: str | Path | None = None,
) -> tuple[Path, str, str]:
    commit = normalize_commit_sha(commit)
    parsed = urlparse(repository_url)
    root = Path(work_root or Path(tempfile.gettempdir()) / "code-reverse-subagent").resolve()
    root.mkdir(parents=True, exist_ok=True)
    target = root / f"{repository_label(repository_url)}_{int(time.time())}"
    target.mkdir(parents=True, exist_ok=False)

    if parsed.scheme in {"", "file"}:
        raw_path = unquote(parsed.path or repository_url)
        # pathlib on Windows keeps the leading slash of a file:///D:/... URI,
        # which turns the drive into a relative directory name. Strip it.
        if os.name == "nt" and re.match(r"^/[A-Za-z]:", raw_path):
            raw_path = raw_path[1:]
        source = Path(raw_path).expanduser().resolve()
        if not source.exists():
            raise RepositoryNotFoundError(
                f"仓库路径不存在: {source}",
                stage="checkout",
                details={"path": str(source)},
            )
        if source.is_dir():
            shutil.copytree(
                source,
                target,
                dirs_exist_ok=True,
                ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc", "build"),
            )
        else:
            raise RepositoryNotFoundError(
                f"仓库 URL 不是目录: {repository_url}",
                stage="checkout",
                details={"url": repository_url},
            )
        resolved_commit = "local"
    else:
        pinned = commit is not None and re.fullmatch(r"[0-9a-f]{40}", commit) is not None
        clone_args = ["clone", "--depth", "1"]
        if pinned:
            clone_args.append("--no-checkout")
        if branch:
            clone_args += ["--branch", branch]
        clone_args += [repository_url, str(target)]
        try:
            _git(clone_args, root)
            if pinned:
                if _git(["rev-parse", "--revs-only", "HEAD"], target) != commit:
                    _git(["fetch", "--depth", "1", "--no-tags", "origin", commit], target)
                _git(["checkout", "--detach", commit], target)
            elif commit:
                _git(["checkout", commit], target)
            resolved_commit = _git(["rev-parse", "HEAD"], target)
            if pinned and resolved_commit != commit:
                raise RuntimeError(f"requested commit {commit} resolved to {resolved_commit}")
        except (RuntimeError, subprocess.TimeoutExpired) as exc:
            _remove_failed_checkout(target)
            raise RepositoryCheckoutError(
                f"仓库检出失败: {exc}",
                stage="checkout",
                retryable=True,
                details={"url": repository_url, "commit": commit},
            ) from exc

    return target, resolved_commit, repository_label(repository_url)


_EXCLUDED_INCLUDE_PARTS = {"test", "tests", "testing", "example", "examples", "benchmark", "benchmarks"}


def _generic_include_dirs(repo: Path) -> list[Path]:
    """Collect plausible header roots for repositories without a build database.

    Generic single-command builds otherwise cannot even parse a changed file
    that includes a header from ``src/`` or a vendored ``deps/*/include``.
    Excluding test/example trees keeps the option list bounded and avoids
    test-only headers shadowing production ones.
    """
    candidates: set[Path] = {repo}
    for name in ("src", "include", "inc"):
        path = repo / name
        if path.is_dir():
            candidates.add(path)
    for pattern in ("deps/*/src", "deps/*/include", "deps/*/include/*", "third_party/*/include",
                    "third_party/*/src", "vendor/*/include", "vendor/*/src"):
        for path in repo.glob(pattern):
            if path.is_dir():
                candidates.add(path)
    for path in repo.rglob("*.h"):
        try:
            parts = path.relative_to(repo).parts[:-1]
        except ValueError:
            continue
        if len(parts) > 4 or _EXCLUDED_INCLUDE_PARTS.intersection(part.lower() for part in parts):
            continue
        candidates.add(path.parent)
    return sorted(candidates, key=lambda item: (len(item.relative_to(repo).parts), str(item)))


_VENDORED_SOURCE_PARTS = {"deps", "third_party", "third-party", "vendor", "external",
                          "test", "tests", "testing", "example", "examples", "benchmark",
                          "benchmarks", "fuzzing"}


def generic_source_files(repo: Path) -> list[Path]:
    """Prefer first-party sources; fall back to the whole tree for library repos."""
    suffixes = (".c", ".cc", ".cpp", ".cxx")
    all_sources = [path for path in repo.rglob("*") if path.suffix in suffixes]
    first_party = []
    for path in all_sources:
        try:
            parts = {part.lower() for part in path.relative_to(repo).parts[:-1]}
        except ValueError:
            continue
        if not parts.intersection(_VENDORED_SOURCE_PARTS):
            first_party.append(path)
    return sorted(first_party or all_sources)


def generic_compile_commands(repo: Path, changed_files: list[str] | None = None) -> list[dict[str, Any]]:
    commands: list[dict[str, Any]] = []
    include_dirs = _generic_include_dirs(repo)
    paths = generic_source_files(repo)
    if changed_files:
        wanted = {str(item).replace("\\", "/").lstrip("./") for item in changed_files if isinstance(item, str)}
        selected = [path for path in paths if path.relative_to(repo).as_posix() in wanted]
        if selected:
            # Target-scoped analysis: parse the changed translation units first.
            # Whole-repository call graphs are still available in the archive
            # runs; this mode keeps a large PR inside the job timeout.
            paths = selected
    for path in paths:
        compiler = "clang++" if path.suffix != ".c" else "clang"
        standard = "-std=c11" if path.suffix == ".c" else "-std=c++17"
        arguments = [compiler, standard, "-D_GNU_SOURCE", "-D_FILE_OFFSET_BITS=64",
                     "-D_LARGEFILE_SOURCE", "-pthread"]
        for directory in include_dirs:
            arguments.extend(["-I", str(directory)])
        if path.parent not in include_dirs:
            arguments.extend(["-I", str(path.parent)])
        arguments.append(str(path))
        commands.append(
            {
                "directory": str(repo),
                "file": str(path),
                "arguments": arguments,
                "compiler": compiler,
                "defines": [],
            }
        )
    return commands


def trusted_compile_commands(repo: Path, database_path: Path, *, repository_url: str,
                             commit: str, build_profile: str) -> list[dict[str, Any]]:
    """Load a host-provided build capture for one immutable checkout in development mode."""
    database = read_json(database_path)
    if not isinstance(database, dict) or database.get("schema_version") != "recode-build-capture/1":
        raise ValueError("invalid trusted compilation database")
    if (database.get("repository_url") != repository_url or database.get("commit") != commit
            or database.get("build_profile") != build_profile):
        raise ValueError("trusted compilation database identity mismatch")
    original_root = Path(database.get("source_root", ""))
    entries = database.get("commands")
    if not original_root.is_absolute() or not isinstance(entries, list) or not entries:
        raise ValueError("trusted compilation database requires an absolute source root and commands")
    root = repo.resolve()

    def remap(value: str) -> str:
        # Include paths can be joined to their option (e.g. -I/work/tree/inc).
        for prefix in ("-isystem", "-iquote", "-idirafter", "-I"):
            if value.startswith(prefix) and len(value) > len(prefix):
                return prefix + remap(value[len(prefix):])
        path = Path(value)
        if not path.is_absolute():
            return value
        try:
            return str(root / path.relative_to(original_root))
        except ValueError:
            return value

    commands = []
    for entry in entries:
        if (not isinstance(entry, dict) or not isinstance(entry.get("directory"), str)
                or not isinstance(entry.get("file"), str) or not isinstance(entry.get("arguments"), list)
                or not entry["arguments"] or any(not isinstance(arg, str) for arg in entry["arguments"])):
            raise ValueError("invalid trusted compilation command")
        directory = Path(remap(entry["directory"])).resolve()
        source = Path(remap(entry["file"])).resolve()
        if (not directory.is_relative_to(root) or not directory.is_dir()
                or not source.is_relative_to(root) or not source.is_file()):
            raise ValueError("trusted compilation command is outside the checkout")
        arguments = [remap(arg) for arg in entry["arguments"]]
        commands.append({"directory": str(directory), "file": str(source), "arguments": arguments})
    return commands


def inspect_repository_limits(
    repo: Path,
    *,
    max_files: int,
    max_bytes: int,
) -> dict[str, int]:
    file_count = 0
    total_bytes = 0
    for path in repo.rglob("*"):
        if not path.is_file():
            continue
        parts = set(path.relative_to(repo).parts)
        if parts & {".git", "build", "__pycache__"}:
            continue
        file_count += 1
        try:
            total_bytes += path.stat().st_size
        except OSError:
            continue
    summary = {"files": file_count, "bytes": total_bytes}
    if file_count > max_files or total_bytes > max_bytes:
        raise RepositoryTooLargeError(
            "仓库超过分析限制",
            stage="repository-limit",
            details={
                **summary,
                "max_files": max_files,
                "max_bytes": max_bytes,
            },
        )
    return summary


def _write_call_chains(
    workspace: Path,
    output_dir: Path,
) -> Path:
    graph = read_json(workspace / "07-report" / "graph.json")
    nodes = {node["id"]: node for node in graph.get("nodes", [])}
    evidence = {item["id"]: item for item in graph.get("evidence", [])}
    items = []
    warnings = []
    for edge in graph.get("edges", []):
        if not edge.get("evidence_ids") or any(
            item not in evidence for item in edge["evidence_ids"]
        ):
            warnings.append(f"{edge.get('id', 'unknown')}: evidence 不完整")
            continue
        exported = dict(edge)
        exported["status"] = "unconfirmed"
        items.append(
            {
                "id": str(edge.get("id", "")),
                "entry": str(edge.get("source", "")),
                "direction": "caller_to_callee",
                "nodes": [
                    nodes[edge["source"]],
                    nodes[edge["target"]],
                ],
                "edges": [exported],
                "confidence": edge.get("confidence", 0.0),
                "evidence_ids": list(edge.get("evidence_ids", [])),
                "status": "unconfirmed",
            }
        )
    doc = {
        "schema_version": "1.0",
        "run_id": str(graph.get("run_id", "")),
        "result_type": "call_chain",
        "status": "partial",
        "source": graph.get("meta", {}),
        "origin": "analyzer",
        "items": items,
        "evidence": graph.get("evidence", []),
        "warnings": warnings,
    }
    target = output_dir / "external" / "call-chains.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    write_json(target, doc)
    return target


def _run_cmake_command(
    command: list[str],
    *,
    cancel_token: CancellationToken | None,
    timeout_seconds: float = 300,
) -> subprocess.CompletedProcess[str]:
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    started = time.monotonic()
    while True:
        if cancel_token is not None and cancel_token.is_cancelled:
            try:
                process.terminate()
                process.communicate(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
            cancel_token.check("cmake-configure")
        remaining = timeout_seconds - (time.monotonic() - started)
        if remaining <= 0:
            try:
                process.terminate()
                stdout, stderr = process.communicate(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                stdout, stderr = process.communicate()
            return subprocess.CompletedProcess(
                command,
                124,
                stdout,
                stderr + "\ncmake timeout",
            )
        try:
            stdout, stderr = process.communicate(timeout=min(0.5, remaining))
            return subprocess.CompletedProcess(
                command,
                process.returncode,
                stdout,
                stderr,
            )
        except subprocess.TimeoutExpired:
            continue


def filter_compile_units(commands: list[dict[str, Any]], repo: Path,
                         changed_files: list[str] | None) -> list[dict[str, Any]]:
    if not changed_files:
        return commands
    wanted = {str(item).replace("\\", "/").lstrip("./") for item in changed_files if isinstance(item, str)}
    if not wanted:
        return commands
    selected = []
    for unit in commands:
        try:
            relative = Path(str(unit.get("file", ""))).resolve().relative_to(repo.resolve()).as_posix()
        except (OSError, ValueError):
            selected.append(unit)
            continue
        if relative in wanted:
            selected.append(unit)
    return selected or commands


def build_compile_commands(
    repo: Path,
    *,
    configure: bool = True,
    log_path: Path | None = None,
    cancel_token: CancellationToken | None = None,
    trace: ToolTraceRecorder | None = None,
    safe_mode: bool = False,
    trusted_database: Path | None = None,
    repository_url: str = "",
    commit: str = "",
    build_profile: str = "",
    changed_files: list[str] | None = None,
) -> list[dict[str, Any]]:
    if changed_files and os.environ.get("CRA_TARGETED_ANALYSIS") == "1":
        return generic_compile_commands(repo, changed_files)
    if trusted_database is not None:
        if safe_mode:
            raise ValueError("trusted compilation databases are unavailable in safe mode")
        return trusted_compile_commands(repo, trusted_database, repository_url=repository_url,
                                        commit=commit, build_profile=build_profile)
    if safe_mode:
        # Never trust repository-provided command lines, plugins or build files.
        return generic_compile_commands(repo, changed_files)

    def write_log(text: str) -> None:
        if log_path is None:
            return
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("w", encoding="utf-8", newline="\n") as stream:
            stream.write(text.rstrip() + "\n")

    discovery_span = (
        trace.span("discover_compile_commands", {"repo": str(repo)})
        if trace is not None
        else nullcontext()
    )
    with discovery_span as current_span:
        existing = discover_compile_commands(repo)
        if current_span is not None and hasattr(current_span, "set_result"):
            current_span.set_result({"compile_commands": str(existing) if existing else ""})
    if existing:
        write_log(f"using existing compile commands: {existing}")
        return filter_compile_units(list(read_json(existing)), repo, changed_files)

    cmake_failure_log = ""
    if configure and (repo / "CMakeLists.txt").exists():
        if cancel_token is not None:
            cancel_token.check("cmake-configure")
        build_dir = repo / "build"
        build_dir.mkdir(exist_ok=True)
        command = [
            "cmake",
            "-S",
            str(repo),
            "-B",
            str(build_dir),
            "-DCMAKE_EXPORT_COMPILE_COMMANDS=ON",
            "-DBUILD_TESTING=OFF",
            "-DCMAKE_BUILD_TYPE=Debug",
        ]
        cmake_span = (
            trace.span("cmake_configure", {"command": command})
            if trace is not None
            else nullcontext()
        )
        with cmake_span as current_span:
            completed = _run_cmake_command(
                command,
                cancel_token=cancel_token,
            )
            if current_span is not None and hasattr(current_span, "set_result"):
                current_span.set_result(
                    {
                        "returncode": completed.returncode,
                        "fallback": not (
                            completed.returncode == 0
                            and (build_dir / "compile_commands.json").exists()
                        ),
                    }
                )
                if completed.returncode != 0:
                    current_span.set_status("degraded")
        if cancel_token is not None:
            cancel_token.check("cmake-configure")
        if completed.returncode == 0 and (build_dir / "compile_commands.json").exists():
            write_log("\n".join(
                part for part in (completed.stdout, completed.stderr) if part
            ))
            return filter_compile_units(list(read_json(build_dir / "compile_commands.json")), repo, changed_files)
        cmake_failure_log = (
            "cmake configure failed; falling back to generic compile commands\n"
            + completed.stdout
            + completed.stderr
        )
        write_log(cmake_failure_log)

    if cmake_failure_log:
        write_log(cmake_failure_log)
    else:
        write_log("no compile_commands.json found; generated generic compile commands")
    generic_span = (
        trace.span("generate_compile_commands", {"repo": str(repo)})
        if trace is not None
        else nullcontext()
    )
    with generic_span as current_span:
        if cancel_token is not None:
            cancel_token.check("generate-compile-commands")
        commands = generic_compile_commands(repo)
        if cancel_token is not None:
            cancel_token.check("generate-compile-commands")
        if current_span is not None and hasattr(current_span, "set_result"):
            current_span.set_result({"units": len(commands)})
    return commands


def _relativize_json_paths(value: Any, source_root: Path) -> Any:
    from functools import lru_cache

    root = source_root.resolve()
    cwd = Path.cwd().resolve()
    cwd_inside_root = cwd.is_relative_to(root)

    @lru_cache(maxsize=8192)
    def first_component_exists(name: str) -> bool:
        return os.path.lexists(cwd / name)

    @lru_cache(maxsize=65536)
    def transform_string(value: str) -> str:
        root_text = str(root)
        if root_text in value:
            value = value.replace(root_text + "/", "").replace(root_text, "")
        path = Path(value)
        # A relative path with a nonexistent first component cannot resolve
        # into a checkout outside cwd, unless a later '..' escapes that path.
        if (not path.is_absolute() and not cwd_inside_root and path.parts
                and ".." not in path.parts and not first_component_exists(path.parts[0])):
            return value
        candidates = [path] if path.is_absolute() else [path, cwd / path]
        for candidate in candidates:
            try:
                resolved = candidate.resolve()
            except OSError:
                continue
            if resolved.is_relative_to(root):
                return resolved.relative_to(root).as_posix()
        return value

    def visit(item: Any) -> Any:
        if isinstance(item, dict):
            return {key: visit(child) for key, child in item.items()}
        if isinstance(item, list):
            return [visit(child) for child in item]
        if isinstance(item, str) and item:
            return transform_string(item)
        return item

    return visit(value)


def relativize_artifact_paths(output_dir: Path, source_root: Path) -> None:
    paths = [output_dir / name for name in (
        "graph.json",
        "architecture.json",
        "key-chains.json",
        "run-result.json",
    )]
    paths.extend((output_dir / "external").glob("*.json"))
    paths.extend((output_dir / "knowledge").glob("*.json"))
    for path in paths:
        if not path.is_file():
            continue
        write_json(path, _relativize_json_paths(read_json(path), source_root))
    root_text = str(source_root.resolve())
    for name in ("report.md", "analysis.md"):
        path = output_dir / name
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        path.write_text(
            text.replace(root_text + "/", "").replace(root_text, ""),
            encoding="utf-8",
        )


def bundle_artifacts(
    workspace: Path,
    output_dir: Path,
    *,
    repository_url: str,
    commit: str,
    run_id: str,
    build_profile: str,
) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    external_dir = output_dir / "external"
    external_dir.mkdir(parents=True, exist_ok=True)

    for name in (
        "report.md",
        "graph.json",
        "graph.mmd",
        "run-result.json",
        "architecture.json",
        "key-chains.json",
        "analysis.md",
        "visualization.html",
    ):
        source = workspace / "07-report" / name
        if source.exists():
            shutil.copyfile(source, output_dir / name)

    for name in ("resource-flow.json", "sync-relations.json", "race-analysis.json"):
        source = workspace / "external" / name
        if source.exists():
            shutil.copyfile(source, external_dir / name)
    knowledge_source = workspace / "external" / "knowledge-graph.json"
    if knowledge_source.exists():
        shutil.copyfile(knowledge_source, external_dir / "knowledge-graph.json")
    knowledge_dir = output_dir / "knowledge"
    knowledge_dir.mkdir(parents=True, exist_ok=True)
    for name in ("build-profile.json", "log-facts.json", "knowledge-graph.json"):
        source = workspace / "10-knowledge" / name
        if source.exists():
            shutil.copyfile(source, knowledge_dir / name)
    logs_dir = output_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    log_sources = (
        sorted((workspace / "logs").glob("*"))
        if (workspace / "logs").exists()
        else []
    )
    for source in log_sources:
        if source.is_file():
            shutil.copyfile(source, logs_dir / source.name)
    _write_call_chains(workspace, output_dir)

    graph = read_json(workspace / "07-report" / "graph.json")
    resource_flow = read_json(external_dir / "resource-flow.json")
    sync_relations = read_json(external_dir / "sync-relations.json")
    race_analysis = (
        read_json(external_dir / "race-analysis.json")
        if (external_dir / "race-analysis.json").exists()
        else {"label": "unknown", "items": []}
    )
    call_chains = read_json(external_dir / "call-chains.json")
    knowledge_graph = (
        read_json(external_dir / "knowledge-graph.json")
        if (external_dir / "knowledge-graph.json").exists()
        else {}
    )
    manifest = {
        "schema_version": "1.0",
        "run_id": run_id,
        "repository": graph.get("meta", {}).get("repository", repository_label(repository_url)),
        "repository_url": repository_url,
        "commit": commit,
        "build_profile": build_profile,
        "generated_at": utc_now(),
        "status": "succeeded",
        "summary": {
            "nodes": len(graph.get("nodes", [])),
            "edges": len(graph.get("edges", [])),
            "evidence": len(graph.get("evidence", [])),
            "resource_items": len(resource_flow.get("items", [])),
            "sync_items": len(sync_relations.get("items", [])),
            "race_items": len(race_analysis.get("items", [])),
            "race_label": race_analysis.get("label", "unknown"),
            "call_items": len(call_chains.get("items", [])),
            "knowledge_entities": len(knowledge_graph.get("entities", [])),
            "knowledge_relations": len(knowledge_graph.get("relations", [])),
        },
        "outputs": {
            "visualization": "visualization.html",
            "call_chains": "external/call-chains.json",
            "resource_flow": "external/resource-flow.json",
            "sync_relations": "external/sync-relations.json",
            "race_analysis": "external/race-analysis.json",
            "knowledge_graph": "external/knowledge-graph.json",
            "logs": "logs",
            "graph": "graph.json",
            "report": "report.md",
        },
    }
    write_json(output_dir / "manifest.json", manifest)
    return output_dir


def _attach_trace_outputs(output_dir: Path, trace_summary: dict[str, Any]) -> None:
    manifest_path = output_dir / "manifest.json"
    if not manifest_path.is_file():
        return
    manifest = read_json(manifest_path)
    outputs = manifest.setdefault("outputs", {})
    outputs["tool_trace"] = "trace/tool-trace.jsonl"
    outputs["tool_trace_summary"] = "trace/tool-trace-summary.json"
    manifest["tool_trace"] = trace_summary
    write_json(manifest_path, manifest)


def _write_analysis_error(
    output_dir: Path,
    *,
    repository_url: str,
    error: Exception,
) -> None:
    from .execution import AnalysisError

    payload = (
        error.to_dict()
        if isinstance(error, AnalysisError)
        else {
            "type": type(error).__name__,
            "code": "internal_error",
            "message": str(error),
            "retryable": False,
        }
    )
    write_json(
        output_dir / "error.json",
        {
            "schema_version": "analysis-error-v1",
            "status": "failed",
            "repository_url": repository_url,
            "generated_at": utc_now(),
            "error": payload,
        },
    )


def run_repo_analysis(
    repository_url: str,
    *,
    output_dir: str | Path,
    branch: str | None = None,
    commit: str | None = None,
    work_root: str | Path | None = None,
    entry_symbols: list[str] | None = None,
    memory_entry_symbols: list[str] | None = None,
    changed_files: list[str] | None = None,
    build_profile: str | None = None,
    archive: bool = True,
    log_paths: list[str | Path] | None = None,
    optimized_ir: bool = False,
    cancel_token: CancellationToken | None = None,
    trace: ToolTraceRecorder | None = None,
    tool_trace_path: str | Path | None = None,
    max_repository_files: int = 20000,
    max_repository_bytes: int = 1024 * 1024 * 1024,
    stage_timeout: float = 1200,
    safe_mode: bool = False,
    snapshot_identity: dict[str, str] | None = None,
) -> dict[str, Any]:
    commit = normalize_commit_sha(commit)
    identity_url = repository_url
    if snapshot_identity is not None:
        from .security import github_archive_url
        if not safe_mode or set(snapshot_identity) != {"repository_url", "commit"}:
            raise ValueError("archive snapshot identity requires safe_mode and repository_url/commit")
        identity_url = snapshot_identity["repository_url"]
        pinned_commit = normalize_commit_sha(snapshot_identity["commit"])
        if not isinstance(pinned_commit, str) or not re.fullmatch(r"[0-9a-f]{40}", pinned_commit):
            raise ValueError("archive snapshot identity requires a full commit SHA")
        snapshot_identity = dict(snapshot_identity, commit=pinned_commit)
        github_archive_url(identity_url, commit=pinned_commit)
    target_output = Path(output_dir).expanduser().resolve()
    target_output.mkdir(parents=True, exist_ok=True)
    label = repository_label(repository_url)
    run_id = f"run_{label}_{int(time.time())}"
    if cancel_token is None:
        cancel_token = CancellationToken()
    if trace is None:
        trace = ToolTraceRecorder(
            tool_trace_path or target_output / "trace" / "tool-trace.jsonl",
            run_id=run_id,
            metadata={
                "repository_url": repository_url,
                "branch": branch,
                "commit": commit,
                "build_profile": build_profile,
            },
        )
    target_workspace = target_output / "workspace"
    try:
        with trace.span(
            "analyze_repo",
            {
                "repository_url": repository_url,
                "branch": branch,
                "commit": commit,
                "output_dir": str(target_output),
                "build_profile": build_profile,
                "entry_symbols": entry_symbols or [],
                "memory_entry_symbols": memory_entry_symbols,
                "optimized_ir": optimized_ir,
            },
        ) as root_span:
            cancel_token.check("checkout")
            with trace.span(
                "checkout_repository",
                {
                    "repository_url": repository_url,
                    "branch": branch,
                    "commit": commit,
                },
            ) as checkout_span:
                repo, resolved_commit, label = checkout_repository(
                    repository_url,
                    branch=branch,
                    commit=commit,
                    work_root=work_root,
                )
                if snapshot_identity is not None:
                    resolved_commit = snapshot_identity["commit"]
                checkout_span.set_result(
                    {
                        "source_dir": str(repo),
                        "commit": resolved_commit,
                        "label": label,
                    }
                )
            with trace.span(
                "inspect_repository_limits",
                {
                    "max_files": max_repository_files,
                    "max_bytes": max_repository_bytes,
                },
            ) as limit_span:
                limit_summary = inspect_repository_limits(
                    repo,
                    max_files=max_repository_files,
                    max_bytes=max_repository_bytes,
                )
                limit_span.set_result(limit_summary)

            repository = repository_identity(identity_url)
            profile = build_profile or "repository-auto"
            logs_dir = target_workspace / "logs"
            logs_dir.mkdir(parents=True, exist_ok=True)
            if safe_mode and os.environ.get("CRA_ALLOW_PARTIAL_TRANSLATION_UNITS") == "1":
                raise ValueError("partial translation unit analysis is unavailable in safe mode")
            for index, value in enumerate(log_paths or []):
                path = Path(value).expanduser().resolve()
                if path.is_file():
                    shutil.copyfile(path, logs_dir / f"{index:02d}_{path.name}")
            cancel_token.check("compile-commands")
            compile_units = build_compile_commands(
                repo,
                log_path=logs_dir / "build.log",
                safe_mode=safe_mode,
                cancel_token=cancel_token,
                trace=trace,
                trusted_database=Path(os.environ["CRA_TRUSTED_COMPILATION_DATABASE"])
                    if os.environ.get("CRA_TRUSTED_COMPILATION_DATABASE") else None,
                repository_url=identity_url,
                commit=resolved_commit,
                build_profile=profile,
                changed_files=changed_files,
            )

            outcome = run_pipeline(
                source_root=repo,
                workspace=target_workspace,
                run_id=run_id,
                build_profile=profile,
                compile_commands=compile_units,
                publish_dir=target_output,
                commit=resolved_commit,
                entry_symbols=entry_symbols,
                memory_entry_symbols=memory_entry_symbols,
                repository=repository,
                optimized_ir=optimized_ir,
                cancel_token=cancel_token,
                trace=trace,
                stage_timeout=stage_timeout,
            )
            with trace.span(
                "bundle_artifacts",
                {
                    "workspace": str(target_workspace),
                    "output_dir": str(target_output),
                },
            ) as bundle_span:
                bundle = bundle_artifacts(
                    target_workspace,
                    target_output,
                    repository_url=identity_url,
                    commit=resolved_commit,
                    run_id=run_id,
                    build_profile=profile,
                )
                bundle_span.set_result({"output_dir": str(bundle)})
            with trace.span("relativize_artifact_paths", {}) as path_span:
                relativize_artifact_paths(target_output, repo)
                path_span.set_result({"status": "ok"})
            with trace.span(
                "write_visualization",
                {"output": str(target_output / "visualization.html")},
            ) as visualization_span:
                visualization_path = write_visualization(
                    target_output,
                    graph=read_json(target_output / "graph.json"),
                    resource_flow=read_json(target_output / "external" / "resource-flow.json"),
                    sync_relations=read_json(target_output / "external" / "sync-relations.json"),
                    race_analysis=read_json(target_output / "external" / "race-analysis.json"),
                    output=target_output / "visualization.html",
                )
                visualization_span.set_result({"path": str(visualization_path)})
            cancel_token.check("finalize")
            result = {
                "status": "succeeded",
                "repository_url": identity_url,
                "repository": repository,
                "repository_label": label,
                "commit": resolved_commit,
                "run_id": run_id,
                "build_profile": profile,
                "source_dir": str(repo),
                "workspace": str(target_workspace),
                "output_dir": str(bundle),
                "archive": "",
                "outputs": read_json(bundle / "manifest.json")["outputs"],
                "pipeline_status": {
                    item["stage"]: item.get("status")
                    for item in outcome.get("results", [])
                },
                "tool_trace_path": str(trace.path),
                "tool_trace_summary_path": str(trace.summary_path),
            }
            root_span.set_result(result)
        trace_summary = trace.finish("succeeded")
        _attach_trace_outputs(target_output, trace_summary)
        result["tool_trace"] = trace_summary
        result["outputs"] = read_json(bundle / "manifest.json")["outputs"]
        archive_path = ""
        if archive:
            archive_path = str(target_output) + ".zip"
            shutil.make_archive(str(target_output), "zip", target_output)
        result["archive"] = archive_path
        return result
    except Exception as exc:
        from .execution import AnalysisCancelled, AnalysisTimedOut

        cancelled = isinstance(exc, (AnalysisCancelled, AnalysisTimedOut))
        trace.finish("cancelled" if cancelled else "failed")
        _write_analysis_error(
            target_output,
            repository_url=repository_url,
            error=exc,
        )
        raise
