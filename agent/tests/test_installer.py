import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import tomlkit

from agent.cli import _mcp_config, main
from agent.client import AgentError
from agent.installer import _atomic_write, gateway_script, install_agent


SOURCE = Path(__file__).resolve().parents[2]


class InstallerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.home = self.root / "home"
        self.project = self.root / "project"
        self.project.mkdir()
        self.command = str(self.root / "bin" / "audio-use-mcp")
        appdata = self.home / "AppData/Roaming"
        environment = patch.dict(os.environ, {"APPDATA": str(appdata), "CODEX_HOME": str(self.home / ".codex")})
        environment.start()
        self.addCleanup(environment.stop)
        discovery = patch("agent.installer._client_installed", return_value=False)
        discovery.start()
        self.addCleanup(discovery.stop)

    def install(self, client, *, scope="project", dry_run=False, transport="stdio"):
        return install_agent(
            client=client, scope=scope, dry_run=dry_run, transport=transport, mcp_command=self.command,
            config_factory=_mcp_config, home=self.home, project=self.project,
        )

    def write(self, relative, content):
        target = self.project / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        return target

    def test_cli_dry_run_is_read_only_and_previews_targets(self):
        old = b'{"mcpServers":{"other":{"env":{"KEY":"fixture-private-value"}}}}'
        config = self.write(".mcp.json", old)
        output = io.StringIO()
        with patch("agent.installer.Path.home", return_value=self.home), patch(
            "agent.installer.Path.cwd", return_value=self.project,
        ), redirect_stdout(output):
            code = main(["install-agent", "--client", "claude", "--scope", "project", "--command", self.command,
                         "--dry-run", "--json"])
        self.assertEqual(code, 0)
        self.assertNotIn("fixture-private-value", output.getvalue())
        target, = json.loads(output.getvalue())["targets"]
        self.assertEqual(target["config"]["path"], str(config))
        self.assertEqual(target["config"]["backup"], str(config.with_suffix(".json.bak")))
        self.assertEqual(target["config"]["preview"]["mcpServers"]["audio-use"]["command"], self.command)
        self.assertEqual(target["skill"]["preview"], (SOURCE / "SKILL.md").read_bytes().decode("utf-8"))
        self.assertEqual(set(self.project.rglob("*")), {config})
        self.assertEqual(config.read_bytes(), old)
        self.assertFalse(self.home.exists())

    def test_json_merge_backup_skill_and_idempotence(self):
        old = b'{"theme":"dark","mcpServers":{"other":{"command":"other"},"audio-use":{"url":"old"}}}\n'
        config = self.write(".mcp.json", old)
        skill = self.write(".claude/skills/audio-use/SKILL.md", b"old skill")
        backup = config.with_suffix(".json.bak")
        def verify_backup(path, content):
            if path == config:
                self.assertEqual(backup.read_bytes(), old)
                self.assertEqual(config.read_bytes(), old)
            _atomic_write(path, content)

        with patch("agent.installer._atomic_write", side_effect=verify_backup):
            self.install("claude")
        self.assertEqual(json.loads(config.read_bytes()), {
            "theme": "dark", "mcpServers": {
                "other": {"command": "other"},
                "audio-use": {"command": self.command, "args": ["--transport", "stdio"]},
            },
        })
        self.assertEqual(backup.read_bytes(), old)
        self.assertEqual(skill.read_bytes(), (SOURCE / "SKILL.md").read_bytes())
        self.assertEqual(skill.with_suffix(".md.bak").read_bytes(), b"old skill")
        with patch("agent.installer._atomic_write") as write:
            target, = self.install("claude")["targets"]
            write.assert_not_called()
        self.assertEqual(target["config"]["action"], "unchanged")
        self.assertEqual(target["skill"]["action"], "unchanged")

    def test_toml_preserves_other_tables_and_comments(self):
        old = b'# keep this\nmodel = "example"\n[mcp_servers.other]\ncommand = "other"\n[mcp_servers.audio-use]\nurl = "old"\n[mcp_servers.audio-use.env]\nOLD = "fixture"\n'
        config = self.write(".codex/config.toml", old)
        self.command = str(self.root / "语音-🚀" / "audio-use-mcp")
        self.install("codex")
        merged = config.read_text(encoding="utf-8")
        document = tomlkit.parse(merged)
        self.assertIn("# keep this", merged)
        self.assertEqual(document["model"], "example")
        self.assertEqual(document["mcp_servers"]["other"], {"command": "other"})
        self.assertEqual(document["mcp_servers"]["audio-use"], {"command": self.command, "args": ["--transport", "stdio"]})
        self.assertEqual(config.with_suffix(".toml.bak").read_bytes(), old)
        self.assertEqual((self.project / ".agents/skills/audio-use/SKILL.md").read_bytes(), (SOURCE / "SKILL.md").read_bytes())
        self.assertEqual(self.install("codex")["targets"][0]["config"]["action"], "unchanged")

    def test_toml_inline_servers(self):
        config = self.write(".codex/config.toml", b'mcp_servers = { other = { command = "other" } }\n')
        self.install("codex", transport="streamable-http")
        servers = tomlkit.parse(config.read_text(encoding="utf-8"))["mcp_servers"]
        self.assertEqual(servers["other"], {"command": "other"})
        self.assertEqual(servers["audio-use"], {"url": "http://127.0.0.1:8768/mcp"})

    def test_grok_toml_and_skill_install(self):
        old = b'[mcp_servers.other]\ncommand = "other"\n'
        config = self.write(".grok/config.toml", old)
        self.install("grok")
        document = tomlkit.parse(config.read_text(encoding="utf-8"))
        self.assertEqual(document["mcp_servers"]["other"], {"command": "other"})
        self.assertEqual(document["mcp_servers"]["audio-use"], {"command": self.command, "args": ["--transport", "stdio"]})
        self.assertEqual(config.with_suffix(".toml.bak").read_bytes(), old)
        self.assertEqual((self.project / ".grok/skills/audio-use/SKILL.md").read_bytes(), (SOURCE / "SKILL.md").read_bytes())
        self.assertEqual(self.install("grok")["targets"][0]["config"]["action"], "unchanged")

        self.install("grok", scope="user")
        user_config = self.home / ".grok/config.toml"
        self.assertEqual(
            tomlkit.parse(user_config.read_text(encoding="utf-8"))["mcp_servers"]["audio-use"],
            {"command": self.command, "args": ["--transport", "stdio"]},
        )
        self.assertEqual((self.home / ".grok/skills/audio-use/SKILL.md").read_bytes(), (SOURCE / "SKILL.md").read_bytes())

    def test_invalid_config_reports_manual_entry_and_changes_nothing(self):
        for client, relative, original in (
            ("claude", ".mcp.json", b'{"mcpServers":'),
            ("claude", ".mcp.json", b'{"mcpServers":{},"mcpServers":{}}'),
            ("codex", ".codex/config.toml", b'[mcp_servers.other\nsecret-fixture'),
            ("grok", ".grok/config.toml", b'[mcp_servers.other\nsecret-fixture'),
        ):
            with self.subTest(client=client, original=original):
                config = self.write(relative, original)
                with self.assertRaisesRegex(AgentError, "Invalid MCP configuration.*") as error:
                    self.install(client)
                self.assertIn(str(config), str(error.exception))
                self.assertIn("audio-use", str(error.exception))
                self.assertNotIn("secret-fixture", str(error.exception))
                self.assertFalse(config.with_name(config.name + ".bak").exists())
                self.assertEqual(config.read_bytes(), original)
        self.assertEqual(list(self.project.rglob("SKILL.md")), [])

    def test_auto_detects_existing_project_clients_and_handles_empty_scope(self):
        empty = self.install("auto")
        self.assertEqual(empty["targets"], [])
        self.assertIn("No compatible client", empty["notes"][0])
        self.write(".mcp.json", b"{}")
        (self.project / ".grok").mkdir()
        result = self.install("auto", dry_run=True)
        self.assertEqual([target["client"] for target in result["targets"]], ["claude", "grok"])

    def test_user_claude_desktop_and_antigravity(self):
        desktop_dir = self.home / "Library/Application Support/Claude"
        desktop_dir.mkdir(parents=True)
        antigravity_dir = self.home / ".gemini/antigravity"
        antigravity_dir.mkdir(parents=True)
        with patch("agent.installer.sys.platform", "darwin"):
            plans = self.install("auto", scope="user")["targets"]
        self.assertEqual([target["client"] for target in plans], ["antigravity", "claude-desktop"])
        config = desktop_dir / "claude_desktop_config.json"
        self.assertEqual(json.loads(config.read_bytes())["mcpServers"]["audio-use"]["command"], self.command)
        self.install("antigravity", scope="user", transport="streamable-http")
        config = antigravity_dir / "mcp_config.json"
        self.assertEqual(json.loads(config.read_bytes())["mcpServers"]["audio-use"], {"serverUrl": "http://127.0.0.1:8768/mcp"})


class GatewayCommandTests(unittest.TestCase):
    def test_gateway_script_resolution(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            checkout = root / "checkout"
            script = checkout / "gateway/server.py"
            script.parent.mkdir(parents=True)
            script.touch()
            self.assertEqual(gateway_script(checkout), SOURCE / "gateway/server.py")
            (checkout / "agent").mkdir()
            (checkout / "agent/cli.py").touch()
            (checkout / "SKILL.md").touch()
            self.assertEqual(gateway_script(checkout, root), script)
            self.assertEqual(gateway_script(root, checkout), script)
            self.assertEqual(gateway_script(root), SOURCE / "gateway/server.py")
            with self.assertRaisesRegex(AgentError, "Could not find gateway/server.py"):
                gateway_script(root, root)

    def test_gateway_cli_forwards_only_supplied_environment_overrides(self):
        script = SOURCE / "gateway/server.py"
        with patch("agent.installer.gateway_script", return_value=script), patch(
            "agent.installer.subprocess.run", return_value=subprocess.CompletedProcess([], 4),
        ) as launch, patch.dict(os.environ, {"GATEWAY_HOST": "existing", "GATEWAY_PORT": "9999", "AGENT_API_PORT": "9997"}):
            code = main(["gateway", "--host", "127.0.0.1", "--agent-port", "9877"])
        self.assertEqual(code, 4)
        self.assertEqual(launch.call_args.args[0], [sys.executable, str(script)])
        self.assertEqual(launch.call_args.kwargs["cwd"], SOURCE)
        env = launch.call_args.kwargs["env"]
        self.assertEqual((env["GATEWAY_HOST"], env["GATEWAY_PORT"], env["AGENT_API_PORT"]), ("127.0.0.1", "9999", "9877"))


if __name__ == "__main__":
    unittest.main()
