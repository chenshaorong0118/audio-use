"""Install local agent integrations and locate the gateway checkout."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import tomlkit
from tomlkit.exceptions import TOMLKitError

from .client import AgentError


@dataclass(frozen=True)
class Target:
    client: str
    config: Path
    skill: Path | None = None
    desktop: bool = False


@dataclass(frozen=True)
class Change:
    path: Path
    before: bytes | None
    after: bytes
    preview: str | dict

    @property
    def changed(self) -> bool:
        return self.before != self.after

    @property
    def backup(self) -> Path | None:
        return self.path.with_name(self.path.name + ".bak") if self.before is not None and self.changed else None

    def describe(self, dry_run: bool) -> dict:
        result = {
            "path": str(self.path),
            "backup": str(self.backup) if self.backup else None,
            "action": ("unchanged" if not self.changed else "create" if self.before is None else "update"),
        }
        if dry_run:
            # Only preview the new entry and bundled skill. Existing settings may contain credentials.
            result["preview"] = self.preview
        return result


def _skill(root: Path, directory: str) -> Path:
    return root / directory / "skills" / "audio-use" / "SKILL.md"


def _detected(target: Target, root: Path) -> bool:
    if _client_installed(target.client):
        return True
    if target.client == "claude":
        return target.config.is_file() or (root / ".claude").is_dir()
    return target.config.parent.is_dir()


def _client_installed(client: str) -> bool:
    if shutil.which(client):
        return True
    if sys.platform == "darwin":
        bundles = {"codex": "Codex", "cursor": "Cursor", "antigravity": "Antigravity", "claude-desktop": "Claude"}
        return client in bundles and Path(f"/Applications/{bundles[client]}.app").is_dir()
    if sys.platform == "win32" and (app_data := os.getenv("LOCALAPPDATA")):
        executables = {
            "codex": "Microsoft/WindowsApps/Codex.exe", "cursor": "Programs/cursor/Cursor.exe",
            "antigravity": "Programs/Antigravity/Antigravity.exe", "claude-desktop": "AnthropicClaude/Claude.exe",
        }
        return client in executables and (Path(app_data) / executables[client]).is_file()
    return False


def _targets(client: str, scope: str, home: Path, project: Path, transport: str) -> tuple[list[Target], list[str]]:
    if scope == "project":
        targets = [
            Target("codex", project / ".codex/config.toml", _skill(project, ".agents")),
            Target("claude", project / ".mcp.json", _skill(project, ".claude")),
            Target("cursor", project / ".cursor/mcp.json", _skill(project, ".cursor")),
        ]
        if client == "antigravity":
            raise AgentError("configuration", "Antigravity uses user-level MCP configuration. Use --scope user.")
        if client == "auto":
            user_only = [name for name in ("claude-desktop", "antigravity") if _client_installed(name)]
            notes = [f"Use --scope user to register {', '.join(user_only)}."] if user_only else []
            return [target for target in targets if _detected(target, project)], notes
    else:
        codex_home = Path(os.environ.get("CODEX_HOME") or home / ".codex").expanduser().resolve()
        targets = [
            Target("codex", codex_home / "config.toml", _skill(home, ".agents")),
            Target("claude", home / ".claude.json", _skill(home, ".claude")),
            Target("cursor", home / ".cursor/mcp.json", _skill(home, ".cursor")),
            Target("antigravity", home / ".gemini/antigravity/mcp_config.json",
                   _skill(home, ".gemini/antigravity")),
        ]
        desktop_dir = None
        if sys.platform == "darwin":
            desktop_dir = home / "Library/Application Support/Claude"
        elif sys.platform == "win32":
            desktop_dir = Path(os.environ.get("APPDATA") or home / "AppData/Roaming") / "Claude"
        notes = []
        detected = [target for target in targets if client in ("auto", target.client) and _detected(target, home)]
        if client == "auto":
            targets = detected
        else:
            targets = [target for target in targets if target.client == client]
        if client in ("claude", "auto") and desktop_dir is not None and (
            desktop_dir.is_dir() or _client_installed("claude-desktop")
        ):
            if transport == "stdio":
                targets.append(Target("claude", desktop_dir / "claude_desktop_config.json", desktop=True))
                if client == "claude" and not any(target.client == "claude" for target in detected):
                    targets = [target for target in targets if target.desktop]
            else:
                notes.append("Claude Desktop requires stdio. Rerun with --transport stdio to register it.")
                if client == "claude" and not any(target.client == "claude" for target in detected):
                    raise AgentError("configuration", notes[0])
        return targets, notes
    return [target for target in targets if target.client == client], []


def _read(path: Path) -> bytes | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise AgentError("configuration", f"Expected a regular file at {path}")
    return path.read_bytes()


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON object key")
    return result


def _invalid_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON constant: {value}")


def _merge_config(target: Target, before: bytes | None, snippet: str | dict) -> bytes:
    source = before.decode("utf-8-sig") if before is not None else ""
    if target.client == "codex":
        document = tomlkit.parse(source)
        new_entry = tomlkit.parse(snippet)["mcp_servers"]["audio-use"]
        servers = document.get("mcp_servers")
        if servers is None:
            document.add("mcp_servers", tomlkit.table(is_super_table=True))
            servers = document["mcp_servers"]
        if not isinstance(servers, (tomlkit.items.Table, tomlkit.items.InlineTable)):
            raise ValueError("Expected a TOML table for mcp_servers")
        if servers.get("audio-use") == new_entry:
            return before
        if isinstance(servers, tomlkit.items.InlineTable):
            inline = tomlkit.inline_table()
            inline.update(new_entry)
            new_entry = inline
        servers["audio-use"] = new_entry
        merged = tomlkit.dumps(document)
        # Check serialized dotted keys, inline tables, and table declarations before writing.
        tomlkit.parse(merged)
        return merged.encode("utf-8")

    document = {} if before is None else json.loads(
        source, object_pairs_hook=_unique_object, parse_constant=_invalid_constant,
    )
    if not isinstance(document, dict) or not isinstance(document.setdefault("mcpServers", {}), dict):
        raise ValueError("Expected a JSON object with an mcpServers object")
    servers = document["mcpServers"]
    new_entry = snippet["mcpServers"]["audio-use"]
    if servers.get("audio-use") == new_entry:
        return before
    servers["audio-use"] = new_entry
    return (json.dumps(document, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")


def _atomic_write(path: Path, content: bytes) -> None:
    fd, name = tempfile.mkstemp(prefix=".audio-use-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def _apply(change: Change) -> None:
    if not change.changed:
        return
    path = change.path
    path.parent.mkdir(parents=True, exist_ok=True)
    # Serialize Audio Use writers for this path. Recheck the snapshot before replacing it.
    lock = path.with_name(path.name + ".audio-use.lock")
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        raise AgentError("configuration", f"Installation lock exists at {lock}. Remove it if no installer is running.") from None
    os.close(fd)
    try:
        if _read(path) != change.before:
            raise AgentError("configuration", f"{path} changed during installation. Run install-agent again.")
        if change.backup is not None:
            _atomic_write(change.backup, change.before)
        if _read(path) != change.before:
            raise AgentError("configuration", f"{path} changed during installation. Run install-agent again.")
        _atomic_write(path, change.after)
    finally:
        lock.unlink()


def install_agent(
    *, client: str, scope: str, transport: str, mcp_command: str | None, dry_run: bool,
    config_factory: Callable[..., dict], home: Path | None = None, project: Path | None = None,
) -> dict:
    changes = []
    plans = []
    try:
        project = (project or Path.cwd()).resolve()
        home = home or Path.home()
        if scope == "project":
            home_root = home.resolve()
            settings = (".agents", ".claude", ".codex", ".cursor", ".gemini")
            if project == home_root or any(project.is_relative_to(home_root / name) for name in settings):
                raise AgentError("configuration", "Run project registration from a checkout outside user settings directories.")
        targets, notes = _targets(client, scope, home, project, transport)
        if not targets:
            notes.append("No compatible client detected for this scope. Select a client with --client or use --scope user.")
        if transport == "streamable-http" and targets:
            notes.append("Start audio-use mcp --transport streamable-http separately before connecting.")
        for target in targets:
            if scope == "project":
                for path in (target.config, target.skill):
                    if path is not None and not path.parent.resolve().is_relative_to(project):
                        raise AgentError("configuration", f"Project configuration path escapes the checkout: {path}")
            snippet = config_factory(client=target.client, mcp_command=mcp_command, transport=transport)["config_snippet"]
            before = _read(target.config)
            try:
                after = _merge_config(target, before, snippet)
            except (ValueError, KeyError, RecursionError, TOMLKitError):
                preview = snippet if isinstance(snippet, str) else json.dumps(snippet, indent=2)
                raise AgentError(
                    "configuration", f"Invalid MCP configuration at {target.config}. Repair it, then merge this entry:\n{preview}",
                ) from None
            config = Change(target.config, before, after, snippet)
            changes.append(config)
            plan = {"client": "claude-desktop" if target.desktop else target.client, "config": config.describe(dry_run)}
            if target.skill is not None:
                source = Path(__file__).resolve().parents[1] / "SKILL.md"
                if not source.is_file():
                    raise AgentError("configuration", "Could not find Audio Use SKILL.md. Install from the source checkout with pip install -e .")
                content = source.read_bytes()
                skill = Change(target.skill, _read(target.skill), content, content.decode("utf-8"))
                changes.append(skill)
                plan["skill"] = skill.describe(dry_run)
            plans.append(plan)
        if not dry_run:
            for change in changes:
                _apply(change)
    except OSError as exc:
        raise AgentError("configuration", f"Could not install agent integration: {exc}") from None
    return {"scope": scope, "dry_run": dry_run, "targets": plans, "notes": notes}


def gateway_script(cwd: Path | None = None, source_root: Path | None = None) -> Path:
    current = (cwd or Path.cwd()).resolve()
    source = (source_root or Path(__file__).resolve().parents[1]).resolve()
    if (current / "agent/cli.py").is_file() and (current / "SKILL.md").is_file():
        local_script = current / "gateway/server.py"
        if local_script.is_file():
            return local_script
    candidate = source / "gateway/server.py"
    if candidate.is_file():
        return candidate
    raise AgentError("configuration", "Could not find gateway/server.py. Run from the Audio Use checkout or install it with pip install -e .")


def run_gateway(*, host: str | None, port: int | None, agent_port: int | None) -> int:
    script = gateway_script()
    environment = os.environ.copy()
    for key, value in (("GATEWAY_HOST", host), ("GATEWAY_PORT", port), ("AGENT_API_PORT", agent_port)):
        if value is not None:
            environment[key] = str(value)
    try:
        return subprocess.run([sys.executable, str(script)], cwd=script.parents[1], env=environment).returncode
    except OSError as exc:
        raise AgentError("configuration", f"Could not start the gateway: {exc}") from None
