#!/usr/bin/env python3
"""Offline, dependency-free validator for this Agent Plugins package.

The published Agent Plugins schemas are intentionally not fetched here.  This
check enforces their closed manifest/MCP shapes plus the package's stricter
read-only and path-containment requirements.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

PLUGIN_SCHEMA = "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
MCP_SCHEMA = "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json"
PLUGIN_NAME_RE = re.compile(r"^(?!.*(?:--|\.\.))[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?$")
SKILL_NAME_RE = re.compile(r"^(?!.*--)[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$")
SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$")
MAX_PLUGIN_BYTES = 64 * 1024
MAX_MCP_BYTES = 16 * 1024
MAX_SKILL_BYTES = 64 * 1024


def _load_secret_finder():
    path = Path(__file__).with_name("pi-llm-verifier.py")
    spec = importlib.util.spec_from_file_location("_package_validator_runner", path)
    if spec is None or spec.loader is None:
        return lambda _text: []
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module.find_secrets


find_secrets = _load_secret_finder()


def _json(path: Path, problems: list[str]) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"), parse_constant=lambda x: (_ for _ in ()).throw(ValueError(f"non-finite JSON constant {x}")))
    except (OSError, ValueError) as exc:
        problems.append(f"{path.name}: invalid JSON or unreadable file: {exc}")
        return None


def _contained(root: Path, candidate: Path) -> bool:
    try:
        return os.path.commonpath((str(root), str(candidate))) == str(root)
    except ValueError:
        return False


def _package_path(root: Path, raw: Any, where: str, problems: list[str]) -> Path | None:
    if not isinstance(raw, str) or not raw.startswith("./") or "\x00" in raw:
        problems.append(f"{where}: path must begin with './'")
        return None
    candidate = (root / raw[2:]).resolve()
    if not _contained(root, candidate):
        problems.append(f"{where}: path escapes PLUGIN_ROOT")
        return None
    return candidate


def _scan(path: Path, problems: list[str]) -> None:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        problems.append(f"{path}: unreadable: {exc}")
        return
    hits = find_secrets(text)
    if hits:
        problems.append(f"{path.name}: secret-like value ({', '.join(hits)})")


def _public_https(value: Any) -> bool:
    if not isinstance(value, str) or len(value) > 2_000:
        return False
    try:
        parsed = urlparse(value)
        return parsed.scheme == "https" and bool(parsed.hostname) and parsed.username is None and parsed.password is None
    except ValueError:
        return False


def _validate_plugin(root: Path, problems: list[str]) -> None:
    path = root / "plugin.json"
    if not path.is_file() or path.is_symlink() and not path.resolve().is_file():
        problems.append("plugin.json: required regular file is missing")
        return
    if path.stat().st_size > MAX_PLUGIN_BYTES:
        problems.append("plugin.json: exceeds size bound")
    data = _json(path, problems)
    _scan(path, problems)
    if not isinstance(data, dict):
        problems.append("plugin.json: top-level object required")
        return
    allowed = {"$schema", "name", "version", "description", "author", "homepage", "repository", "license", "keywords", "extensions"}
    extra = sorted(set(data) - allowed)
    if extra:
        problems.append(f"plugin.json: unknown top-level fields {extra}")
    if data.get("$schema") != PLUGIN_SCHEMA:
        problems.append("plugin.json: canonical Agent Plugins 1.0.0 schema URL required")
    name = data.get("name")
    if not isinstance(name, str) or not (1 <= len(name) <= 64) or not PLUGIN_NAME_RE.fullmatch(name):
        problems.append("plugin.json.name: invalid lowercase Agent Plugins name")
    if not isinstance(data.get("version"), str) or not SEMVER_RE.fullmatch(data["version"]):
        problems.append("plugin.json.version: semantic version required")
    if not isinstance(data.get("description"), str) or not (1 <= len(data["description"]) <= 1_024):
        problems.append("plugin.json.description: non-empty description of at most 1024 chars required")
    author = data.get("author")
    if not isinstance(author, dict) or set(author) - {"name", "email", "url"} or any(not isinstance(v, str) for v in author.values()) or not isinstance(author.get("name"), str) or not author["name"]:
        problems.append("plugin.json.author: public object with non-empty name required")
    if not _public_https(data.get("repository")):
        problems.append("plugin.json.repository: public HTTPS URL without credentials required")
    if "homepage" in data and not _public_https(data["homepage"]):
        problems.append("plugin.json.homepage: HTTPS URL without credentials required")
    if data.get("license") != "MIT":
        problems.append("plugin.json.license: MIT is required")
    if "keywords" in data and (not isinstance(data["keywords"], list) or any(not isinstance(item, str) for item in data["keywords"])):
        problems.append("plugin.json.keywords: string array required")
    if "extensions" in data and (not isinstance(data["extensions"], dict) or any(not isinstance(value, dict) for value in data["extensions"].values())):
        problems.append("plugin.json.extensions: object map required")


def _validate_mcp(root: Path, problems: list[str]) -> None:
    path = root / "mcp.json"
    if not path.is_file():
        problems.append("mcp.json: required regular file is missing")
        return
    if path.stat().st_size > MAX_MCP_BYTES:
        problems.append("mcp.json: exceeds size bound")
    data = _json(path, problems)
    _scan(path, problems)
    if not isinstance(data, dict):
        problems.append("mcp.json: top-level object required")
        return
    if set(data) - {"$schema", "mcpServers"}:
        problems.append("mcp.json: unknown top-level fields")
    if data.get("$schema") != MCP_SCHEMA:
        problems.append("mcp.json: canonical Agent Plugins 1.0.0 schema URL required")
    servers = data.get("mcpServers")
    if not isinstance(servers, dict) or not servers:
        problems.append("mcp.json.mcpServers: non-empty object required")
        return
    for name, server in servers.items():
        where = f"mcp.json.mcpServers[{name!r}]"
        if not isinstance(name, str) or not name or not isinstance(server, dict):
            problems.append(f"{where}: named server object required")
            continue
        if server.get("type") != "stdio":
            problems.append(f"{where}: this package requires type=stdio")
            continue
        if set(server) - {"type", "command", "args", "env", "cwd"}:
            problems.append(f"{where}: unknown server fields")
        command = server.get("command")
        if not isinstance(command, str) or not command or any(ch.isspace() for ch in command):
            problems.append(f"{where}.command: one executable token required")
        elif not command.startswith("./"):
            problems.append(f"{where}.command: plugin-relative './' command required")
        else:
            target = _package_path(root, command, f"{where}.command", problems)
            if target is not None:
                if not target.is_file():
                    problems.append(f"{where}.command: target does not exist inside PLUGIN_ROOT")
                elif not os.access(target, os.X_OK):
                    problems.append(f"{where}.command: target is not executable")
        args = server.get("args", [])
        if not isinstance(args, list) or len(args) > 32 or any(not isinstance(item, str) for item in args):
            problems.append(f"{where}.args: bounded string array required")
        env = server.get("env", {})
        if not isinstance(env, dict) or len(env) > 16 or any(not isinstance(key, str) or not isinstance(value, str) for key, value in env.items()):
            problems.append(f"{where}.env: bounded string map required")
        else:
            if set(env) & {"PLUGIN_ROOT", "PLUGIN_DATA"}:
                problems.append(f"{where}.env: PLUGIN_ROOT and PLUGIN_DATA keys are reserved")
            if any(re.search(r"(?i)(api[_-]?key|token|password|secret|credential|authorization)", key) for key in env):
                problems.append(f"{where}.env: credential-shaped keys are not allowed in package config")
        cwd = server.get("cwd")
        if cwd is None:
            problems.append(f"{where}.cwd: safe cwd is required")
        elif not isinstance(cwd, str):
            problems.append(f"{where}.cwd: string required")
        elif cwd == "${PLUGIN_ROOT}" or cwd.startswith("${PLUGIN_ROOT}/"):
            suffix = cwd[len("${PLUGIN_ROOT}") :]
            raw = "./" if not suffix else "." + suffix
            _package_path(root, raw, f"{where}.cwd", problems)
        elif cwd.startswith("./"):
            _package_path(root, cwd, f"{where}.cwd", problems)
        elif cwd == "${PLUGIN_DATA}" or cwd.startswith("${PLUGIN_DATA}/"):
            pass
        else:
            problems.append(f"{where}.cwd: must be ./-, PLUGIN_ROOT-, or PLUGIN_DATA-rooted")


def _validate_skill(root: Path, path: Path, problems: list[str]) -> None:
    if path.stat().st_size > MAX_SKILL_BYTES:
        problems.append(f"{path}: exceeds size bound")
    _scan(path, problems)
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        problems.append(f"{path}: unreadable: {exc}")
        return
    if not lines or lines[0] != "---":
        problems.append(f"{path}: YAML frontmatter required")
        return
    try:
        end = lines.index("---", 1)
    except ValueError:
        problems.append(f"{path}: unterminated frontmatter")
        return
    fields: dict[str, str] = {}
    for line in lines[1:end]:
        if not line.strip():
            continue
        if line.startswith((" ", "\t")) or ":" not in line:
            problems.append(f"{path}: flat portable frontmatter fields required")
            continue
        key, value = line.split(":", 1)
        fields[key.strip()] = value.strip().strip("'\"")
    allowed = {"name", "description", "license", "compatibility", "metadata", "allowed-tools"}
    extra = sorted(set(fields) - allowed)
    if extra:
        problems.append(f"{path}: non-portable frontmatter fields {extra}")
    directory_name = path.parent.name
    name = fields.get("name")
    if not isinstance(name, str) or not (1 <= len(name) <= 64) or not SKILL_NAME_RE.fullmatch(name) or name != directory_name:
        problems.append(f"{path}: name must be lowercase hyphen form matching {directory_name!r}")
    description = fields.get("description")
    if not isinstance(description, str) or not (1 <= len(description) <= 1_024):
        problems.append(f"{path}: description must be 1..1024 chars")
    if fields.get("license") not in (None, "MIT"):
        problems.append(f"{path}: license must be MIT when present")
    body = "\n".join(lines[end + 1 :])
    for marker in ("SELECTED", "OK", "INPUT_OK", "BLOCKED", "pi-discrete-judge", "llm-verifier", "read-only"):
        if marker not in body:
            problems.append(f"{path}: portable contract missing {marker}")


def validate(root: Path) -> list[str]:
    root = root.resolve()
    if not root.is_dir():
        return [f"package root is not a directory: {root}"]
    problems: list[str] = []
    _validate_plugin(root, problems)
    _validate_mcp(root, problems)
    skills = root / "skills"
    skill_dir = skills / "pi-llm-verifier"
    if not skill_dir.is_dir():
        problems.append("skills/pi-llm-verifier: required directory is missing")
    else:
        skill = skill_dir / "SKILL.md"
        if not skill.is_file() or not _contained(root, skill.resolve()):
            problems.append("skills/pi-llm-verifier/SKILL.md: required contained file is missing")
        else:
            _validate_skill(root, skill, problems)
    return problems


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) > 1:
        print("usage: validate_plugin_package.py [PLUGIN_ROOT]", file=sys.stderr)
        return 2
    root = Path(args[0]) if args else Path(__file__).resolve().parents[1]
    problems = validate(root)
    if problems:
        for problem in problems:
            print(f"FAIL: {problem}")
        return 1
    print(f"OK: {root.resolve()} is a valid Agent Plugins 1.0.0 package")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
