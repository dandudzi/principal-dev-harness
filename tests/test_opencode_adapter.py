import json
import sys
import unittest
from dataclasses import dataclass
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import opencode


@dataclass(frozen=True)
class Agent:
    harness: str = "opencode"
    model: str | None = None
    reasoning_level: str | None = None
    mode: str | None = None
    approval: str | None = None


class OpenCodeAdapterTests(unittest.TestCase):
    def setUp(self):
        self.cwd = Path("/work/project")
        self.responses = {
            "model.list": {
                "data": [
                    {
                        "providerID": "openai",
                        "id": "gpt-5/codex",
                        "variants": [{"id": "low"}, {"id": "high"}],
                    }
                ]
            },
            "model.default": {"data": {"providerID": "openai", "id": "gpt-5/codex"}},
            "config.get": [{"type": "document", "info": {}}],
            "skill.list": {"data": [{"name": "grilling"}]},
            "agent.list": {"data": [{"id": "build", "mode": "primary", "hidden": False, "permissions": []}]},
        }
        self.sequences = {}

    def _run(self, command, **kwargs):
        self.assertEqual(command[:2], ["opencode", "api"])
        self.assertEqual(kwargs["cwd"], self.cwd)
        operation = command[2]
        response = self.sequences[operation].pop(0) if operation in self.sequences else self.responses[operation]
        return CompletedProcess(command, 0, json.dumps(response), "")

    @patch("opencode.subprocess.run")
    def test_checks_selected_model_variant_and_skills_without_creating_a_session(self, run):
        run.side_effect = self._run

        selection = opencode.check_requirements(
            Agent(model="openai/gpt-5/codex#high"), ("grilling",), self.cwd
        )

        self.assertEqual(selection, opencode.EffectiveSelection("openai", "gpt-5/codex", "high", "build"))
        self.assertEqual(
            [call.args[0][2] for call in run.call_args_list],
            ["config.get", "model.list", "agent.list", "skill.list"],
        )

    @patch("opencode.subprocess.run")
    def test_uses_configured_default_model_for_reasoning_level(self, run):
        run.side_effect = self._run

        selection = opencode.check_requirements(Agent(reasoning_level="low"), (), self.cwd)

        self.assertEqual(selection, opencode.EffectiveSelection("openai", "gpt-5/codex", "low", "build"))
        self.assertEqual(
            [call.args[0][2] for call in run.call_args_list],
            ["config.get", "model.list", "model.default", "agent.list"],
        )

    @patch("opencode.subprocess.run")
    def test_uses_v2_configuration_when_model_default_is_null(self, run):
        self.responses["model.default"] = {"data": None}
        self.responses["config.get"] = [{"type": "document", "info": {
            "model": {"providerID": "openai", "model": "gpt-5/codex", "variant": "high"},
            "default_agent": "reviewer",
        }}]
        self.responses["agent.list"] = {"data": [
            {"id": "build", "mode": "primary", "hidden": False, "permissions": []},
            {"id": "reviewer", "mode": "primary", "hidden": False, "permissions": []},
        ]}
        run.side_effect = self._run

        selection = opencode.check_requirements(Agent(), (), self.cwd)

        self.assertEqual(selection, opencode.EffectiveSelection("openai", "gpt-5/codex", "high", "reviewer"))

    @patch("opencode.subprocess.run")
    def test_omits_model_when_opencode_has_no_resolved_default(self, run):
        self.responses["model.default"] = {"data": None}
        self.responses["session.create"] = {"data": {"id": "ses_123"}}
        run.side_effect = self._run

        selection = opencode.check_requirements(Agent(), (), self.cwd)
        opencode.prepare_launch(Agent(), selection, "Write the review.", self.cwd)

        self.assertEqual(selection, opencode.EffectiveSelection(None, None, None, "build"))
        command = run.call_args.args[0]
        self.assertNotIn("model", json.loads(command[command.index("--data") + 1]))

    @patch("opencode.subprocess.run")
    def test_reasoning_level_overrides_a_configured_default_variant(self, run):
        self.responses["model.default"] = {"data": None}
        self.responses["config.get"] = [{"type": "document", "info": {
            "model": {"providerID": "openai", "model": "gpt-5/codex", "variant": "high"},
        }}]
        run.side_effect = self._run

        selection = opencode.check_requirements(Agent(reasoning_level="low"), (), self.cwd)

        self.assertEqual(selection, opencode.EffectiveSelection("openai", "gpt-5/codex", "low", "build"))

    @patch("opencode.subprocess.run")
    def test_rejects_reasoning_level_without_a_default_model(self, run):
        self.responses["model.default"] = {"data": None}
        run.side_effect = self._run

        with self.assertRaisesRegex(ValueError, "reasoning level without a default model"):
            opencode.check_requirements(Agent(reasoning_level="low"), (), self.cwd)

    @patch("opencode.subprocess.run")
    def test_rejects_unknown_variant_with_available_variants(self, run):
        run.side_effect = self._run

        with self.assertRaisesRegex(ValueError, "high, low"):
            opencode.check_requirements(Agent(reasoning_level="maximum"), (), self.cwd)

    @patch("opencode.subprocess.run")
    def test_rejects_missing_or_denied_skill(self, run):
        run.side_effect = self._run
        self.responses["skill.list"] = {"data": [{"name": "other"}]}

        with self.assertRaisesRegex(ValueError, "grilling.*unavailable"):
            opencode.check_requirements(Agent(), ("grilling",), self.cwd)

        self.responses["skill.list"] = {"data": [{"name": "grilling"}]}
        self.responses["agent.list"] = {
            "data": [{
                "id": "build", "mode": "primary", "hidden": False,
                "permissions": [{"action": "skill", "resource": "grilling", "effect": "deny"}],
            }]
        }
        with self.assertRaisesRegex(ValueError, "grilling.*denied"):
            opencode.check_requirements(Agent(), ("grilling",), self.cwd)

    @patch("opencode.subprocess.run")
    def test_uses_the_last_matching_v2_permission_rule(self, run):
        run.side_effect = self._run
        self.responses["agent.list"] = {
            "data": [{
                "id": "build", "mode": "primary", "hidden": False,
                "permissions": [
                    {"action": "skill", "resource": "grill*", "effect": "deny"},
                    {"action": "skill", "resource": "grilling", "effect": "allow"},
                ],
            }]
        }

        opencode.check_requirements(Agent(), ("grilling",), self.cwd)

        self.responses["agent.list"] = {
            "data": [{
                "id": "build", "mode": "primary", "hidden": False,
                "permissions": [
                    {"action": "skill", "resource": "grill?ng", "effect": "deny"},
                ],
            }]
        }
        with self.assertRaisesRegex(ValueError, "grilling.*denied"):
            opencode.check_requirements(Agent(), ("grilling",), self.cwd)

    @patch("opencode.subprocess.run")
    def test_fails_closed_when_selected_agent_omits_effective_permissions(self, run):
        self.responses["agent.list"] = {
            "data": [{"id": "build", "mode": "primary", "hidden": False}]
        }
        run.side_effect = self._run

        with self.assertRaisesRegex(ValueError, "agent.list.*permissions"):
            opencode.check_requirements(Agent(), ("grilling",), self.cwd)

    def test_rejects_unsupported_or_conflicting_agent_options(self):
        for agent, expected in (
            (Agent(mode="fast"), "mode"),
            (Agent(approval="auto_review"), "approval"),
            (Agent(model="openai/gpt-5#high", reasoning_level="low"), "both"),
            (Agent(model="openai/#high"), "model"),
        ):
            with self.subTest(agent=agent):
                with self.assertRaisesRegex(ValueError, expected):
                    opencode.validate_options(agent)

    @patch("opencode.subprocess.run")
    @patch.dict("opencode.os.environ", {
        "OPENCODE_CLI_CONFIG_CONTENT": '{// keep user options\n"theme":"dark","session":{"layout":"wide",},'
        '"plugin":"https://example.test/x/*literal*/",/* trailing */}',
    }, clear=True)
    def test_prepares_a_fresh_session_and_user_approval_override(self, run):
        self.responses["session.create"] = {"data": {"id": "ses_123"}}
        run.side_effect = self._run
        selection = opencode.EffectiveSelection("openai", "gpt-5/codex", "high", "build")

        arguments, environment, session_id = opencode.prepare_launch(
            Agent(approval="user"), selection, "Write the review.", self.cwd
        )

        self.assertEqual(arguments, ["opencode", "--session", "ses_123", "--prompt", "Write the review."])
        self.assertEqual(session_id, "ses_123")
        self.assertEqual(
            json.loads(environment["OPENCODE_CLI_CONFIG_CONTENT"]),
            {"theme": "dark", "session": {"layout": "wide", "permissions": "prompt"},
             "plugin": "https://example.test/x/*literal*/"},
        )
        command = run.call_args.args[0]
        self.assertEqual(command[:3], ["opencode", "api", "session.create"])
        self.assertEqual(
            json.loads(command[command.index("--data") + 1]),
            {
                "location": {"directory": str(self.cwd)},
                "model": {"providerID": "openai", "id": "gpt-5/codex", "variant": "high"},
                "agent": "build",
            },
        )

    @patch("opencode.subprocess.run")
    def test_rejects_an_unsafe_native_session_id(self, run):
        self.responses["session.create"] = {"data": {"id": "--prompt"}}
        run.side_effect = self._run

        with self.assertRaisesRegex(ValueError, "session.create returned invalid"):
            opencode.prepare_launch(
                Agent(), opencode.EffectiveSelection("openai", "gpt-5/codex", agent_id="build"),
                "Write the review.", self.cwd,
            )

    @patch("opencode.subprocess.run")
    def test_sanitizes_cli_failures_and_bounds_metadata_requests(self, run):
        run.return_value = CompletedProcess(["opencode"], 1, "credential=secret", "more secret")

        with self.assertRaisesRegex(ValueError, "OpenCode config.get request failed") as failure:
            opencode.check_requirements(Agent(), (), self.cwd)

        self.assertNotIn("secret", str(failure.exception))
        self.assertEqual(run.call_args.kwargs["timeout"], opencode.REQUEST_TIMEOUT_SECONDS)

    def test_builds_skill_instructions_in_declared_order(self):
        self.assertEqual(
            opencode.skill_instructions(("grilling", "review")),
            (
                "Use the skill tool to load the grilling skill before proceeding.",
                "Use the skill tool to load the review skill before proceeding.",
            ),
        )

    @patch("opencode.time.sleep")
    @patch("opencode.subprocess.run")
    def test_retries_an_empty_model_catalog_until_it_is_ready(self, run, sleep):
        ready = self.responses["model.list"]
        self.sequences["model.list"] = [{"data": []}, ready]
        run.side_effect = self._run

        opencode.check_requirements(Agent(), (), self.cwd)

        self.assertEqual(sleep.call_count, 1)
        self.assertEqual(
            [call.args[0][2] for call in run.call_args_list],
            ["config.get", "model.list", "model.list", "model.default", "agent.list"],
        )

    @patch.dict("opencode.os.environ", {"OPENCODE_CLI_CONFIG_CONTENT": "not-json"}, clear=True)
    def test_rejects_invalid_user_approval_inline_configuration_before_session_creation(self):
        with self.assertRaisesRegex(ValueError, "inline configuration"):
            opencode.check_requirements(Agent(approval="user"), (), self.cwd)
