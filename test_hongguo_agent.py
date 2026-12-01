from copy import deepcopy
import io
import json
from pathlib import Path
import queue
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import hongguo_agent as agent


def family(key="test-family"):
    return {"family_key": key, "query": "测试修仙第二季", "local_titles": ["测试修仙第一季"],
            "local_max_season": 1, "local_episode_count": 10,
            "selected_content_types": ["comic-drama", "ai-drama"], "known_sources": []}


def candidate():
    return {"series_id": "1234567890123", "title": "测试修仙第二季", "url": "https://hongguoduanju.com/detail?series_id=1234567890123",
            "episode_count": 20, "season": 2, "content_type": "comic-drama", "relation": "new_season",
            "evidence": "源页面标题为第二季，标示全20集。", "source_urls": ["https://hongguoduanju.com/detail?series_id=1234567890123"]}


def result():
    return {"families": [{"family_key": "test-family", "query": "测试修仙", "status": "confirmed",
                           "candidates": [candidate()], "reason": "已查来源。"}],
            "summary": "找到一项有证据的结果。", "coverage_complete": True}


class SchemaTests(unittest.TestCase):
    def test_strict_schema_requires_every_object_key(self):
        schema = agent.research_schema()
        def visit(node):
            if node.get("type") == "object":
                self.assertFalse(node["additionalProperties"])
                self.assertEqual(set(node["required"]), set(node["properties"]))
                for child in node["properties"].values():
                    visit(child)
            elif node.get("type") == "array":
                visit(node["items"])
        visit(schema)

    def test_valid_evidenced_candidate_and_missing_family_becomes_uncertain(self):
        value = agent.validate_research(result(), [family(), family("other")], True)
        self.assertEqual(value["families"][0]["status"], "confirmed")
        self.assertEqual(value["families"][1]["status"], "uncertain")
        self.assertFalse(value["coverage_complete"])

    def test_no_observed_web_search_downgrades_claims(self):
        value = agent.validate_research(result(), [family()], False)
        self.assertEqual(value["families"][0]["status"], "uncertain")
        self.assertEqual(value["families"][0]["candidates"][0]["relation"], "uncertain")
        self.assertFalse(value["coverage_complete"])

    def test_global_search_proof_does_not_prove_empty_second_family(self):
        value = result()
        value["families"].append({"family_key": "other", "query": "另一个修仙故事", "status": "not_found",
                                  "candidates": [], "reason": "没有找到。"})
        validated = agent.validate_research(value, [family(), family("other")], True)
        self.assertEqual(validated["families"][0]["status"], "confirmed")
        self.assertEqual(validated["families"][1]["status"], "uncertain")
        self.assertIn("Chưa đủ bằng chứng", validated["families"][1]["reason"])
        self.assertFalse(validated["coverage_complete"])

    def test_evidence_urls_ids_schema_and_candidate_count_are_validated(self):
        changes = [lambda c: c.update(url="https://evil.example/?series_id=1234567890123"),
                   lambda c: c.update(url="https://hongguoduanju.com/detail?series_id=999"),
                   lambda c: c.update(source_urls=["https://example.com/claim"]),
                   lambda c: c.update(source_urls=[c["url"], "file:///private"]),
                   lambda c: c.update(evidence=""), lambda c: c.update(episode_count=True),
                   lambda c: c.update(series_id="1;delete"), lambda c: c.update(extra="not allowed")]
        for change in changes:
            with self.subTest(change=change):
                value = result(); change(value["families"][0]["candidates"][0])
                with self.assertRaises(agent.AgentError):
                    agent.validate_research(value, [family()], True)
        value = result(); value["families"][0]["candidates"] = [candidate()] * 11
        with self.assertRaises(agent.AgentError):
            agent.validate_research(value, [family()], True)

    def test_unknown_or_duplicate_family_cannot_be_attached(self):
        for value in (result(), result()):
            if value is not None:
                value["families"][0]["family_key"] = "not-requested"
            with self.assertRaises(agent.AgentError):
                agent.validate_research(value, [family()], True)
        value = result(); value["families"] *= 2
        with self.assertRaises(agent.AgentError):
            agent.validate_research(value, [family()], True)

    def test_inputs_send_only_bounded_public_metadata(self):
        value = family()
        value.update(folder_path="C:/private", api_key="secret")
        value["known_sources"] = [{"series_id": "123", "title": "Public", "folder_path": "C:/private", "token": "secret"}]
        prepared = agent._prepare_families([value])
        encoded = json.dumps(prepared)
        self.assertNotIn("private", encoded)
        self.assertNotIn("secret", encoded)
        self.assertEqual(prepared[0]["known_sources"][0], {"series_id": "123", "title": "Public"})
        with self.assertRaises(ValueError):
            agent._prepare_families([family(), family()])


class UsageTests(unittest.TestCase):
    def test_remaining_is_codex_limiting_window_not_unrelated_product(self):
        raw = {"rateLimitsByLimitId": {
            "codex": {"limitId": "codex", "primary": {"usedPercent": 43, "windowDurationMins": 10080, "resetsAt": 1793603833},
                      "secondary": {"usedPercent": 10, "windowDurationMins": 300, "resetsAt": 1793500000}, "accountId": "private"},
            "unrelated": {"limitId": "unrelated", "primary": {"usedPercent": 99, "windowDurationMins": 60}}},
            "email": "private@example.com", "accessToken": "secret"}
        usage = agent.sanitize_usage(raw, "prolite")
        self.assertTrue(usage["available"])
        self.assertEqual(usage["remaining_percent"], 57)
        self.assertEqual(usage["reset_at"], 1793603833)
        self.assertEqual(usage["windows"][0]["window_minutes"], 10080)
        self.assertNotIn("private", json.dumps(usage))
        self.assertNotIn("secret", json.dumps(usage))

    def test_unknown_quota_is_not_zero(self):
        usage = agent.sanitize_usage({"rateLimits": {"limitId": "codex", "primary": None}})
        self.assertFalse(usage["available"])
        self.assertIsNone(usage["remaining_percent"])
        self.assertIsNone(usage["reset_at"])
        usage = agent.sanitize_usage({"rateLimits": {"primary": {"usedPercent": 100, "windowDurationMins": 10080}}})
        self.assertEqual(usage["remaining_percent"], 0)

    def test_rpc_usage_ignores_account_email_and_rejects_apikey_account(self):
        with tempfile.TemporaryDirectory() as folder:
            client = agent.AgentClient(Path(folder))
            connection = {"logged_in": True, "auth_mode": "chatgpt", "cli_path": "codex.exe", "version": "x"}
            rpc = SimpleNamespace(request=lambda method, params=None: {"account": {"type": "chatgpt", "email": "private@example.com", "planType": "prolite"}} if method == "account/read" else {"rateLimits": {"primary": {"usedPercent": 43, "windowDurationMins": 10080}}})
            with patch.object(client, "check_connection", return_value=connection), patch.object(agent, "_AccountRPC") as factory:
                factory.return_value.__enter__.return_value = rpc
                value = client.usage()
            self.assertTrue(value["available"])
            self.assertEqual(value["remaining_percent"], 57)
            self.assertNotIn("private", json.dumps(value))
            rpc.request = lambda method, params=None: {"account": {"type": "apiKey"}}
            with patch.object(client, "check_connection", return_value=connection), patch.object(agent, "_AccountRPC") as factory:
                factory.return_value.__enter__.return_value = rpc
                value = client.usage()
            self.assertFalse(value["available"])
            self.assertIsNone(value["remaining_percent"])


class InvocationTests(unittest.TestCase):
    def test_environment_excludes_api_billing_and_desktop_ipc(self):
        with patch.dict(agent.os.environ, {"PATH": "safe", "CODEX_API_KEY": "secret", "OPENAI_API_KEY": "secret",
                                           "OPENAI_BASE_URL": "https://billing.example", "SKY_CUA_NATIVE_PIPE": "private",
                                           "CODEX_HOME": "C:/account", "USERPROFILE": "C:/user"}, clear=True):
            env = agent._clean_environment()
        self.assertEqual(env, {"PATH": "safe", "CODEX_HOME": "C:/account", "USERPROFILE": "C:/user"})

    def test_command_uses_schema_stdin_live_search_and_read_only_no_model_override(self):
        with tempfile.TemporaryDirectory(prefix="agent space ") as folder:
            client = agent.AgentClient(Path(folder))
            args = client._research_args(Path(folder)/"codex.exe", Path(folder)/"schema.json", Path(folder)/"output.json", Path(folder))
            self.assertEqual(args[-1], "-")
            self.assertIn("--search", args)
            self.assertIn("--ignore-user-config", args)
            self.assertIn("--ephemeral", args)
            self.assertEqual(args[args.index("--sandbox")+1], "read-only")
            self.assertEqual(args[args.index("-a")+1], "never")
            self.assertNotIn("-m", args)
            self.assertNotIn("danger-full-access", args)
            self.assertEqual(args[args.index("-C")+1], folder)
            disabled = [args[index + 1] for index, value in enumerate(args[:-1]) if value == "--disable"]
            self.assertTrue({"shell_tool", "unified_exec", "view_image", "computer_use", "browser_use", "apps"}.issubset(disabled))

    def test_cli_discovery_works_without_process_path_and_persists(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); cli = root/"OpenAI/Codex/bin/version/codex.exe"
            cli.parent.mkdir(parents=True); cli.touch()
            with patch.dict(agent.os.environ, {"LOCALAPPDATA": folder}, clear=True), patch.object(agent.shutil, "which", return_value=None):
                client = agent.AgentClient(root/"app")
                self.assertEqual(client._find_cli(), cli.resolve())
                self.assertEqual(json.loads(client._path_file.read_text())["cli_path"], str(cli.resolve()))

    def test_auth_status_must_be_chatgpt_before_any_inference(self):
        with tempfile.TemporaryDirectory() as folder:
            client = agent.AgentClient(Path(folder))
            with patch.object(client, "check_connection", return_value={"logged_in": False, "auth_mode": "api_key"}), patch.object(client, "_execute_research") as execute:
                with self.assertRaises(agent.AgentAuthError):
                    client.research([family()])
                execute.assert_not_called()

    def test_connection_reads_cli_status_not_auth_files(self):
        with tempfile.TemporaryDirectory() as folder:
            cli = Path(folder)/"codex.exe"; cli.touch()
            client = agent.AgentClient(Path(folder), str(cli))
            outputs = [subprocess.CompletedProcess([], 0, "codex-cli test", ""), subprocess.CompletedProcess([], 0, "", "Logged in using ChatGPT")]
            with patch.object(client, "_run_info", side_effect=outputs) as run:
                status = client.check_connection()
            self.assertTrue(status["logged_in"])
            self.assertEqual(status["auth_mode"], "chatgpt")
            self.assertEqual(run.call_args_list[-1].args[0][-2:], ["login", "status"])

    def test_research_reads_owned_schema_output_and_records_tool_proof(self):
        with tempfile.TemporaryDirectory() as folder:
            client = agent.AgentClient(Path(folder))
            def fake_execute(args, prompt, cwd, progress):
                self.assertIn("web_search", prompt)
                self.assertTrue(Path(args[args.index("--output-schema")+1]).is_file())
                Path(args[args.index("-o")+1]).write_text(json.dumps(result(), ensure_ascii=False), encoding="utf-8")
                return True, {"input_tokens": 12, "output_tokens": 20, "web_searches": 1}
            connection = {"logged_in": True, "auth_mode": "chatgpt", "cli_path": "codex.exe", "version": "x"}
            with patch.object(client, "check_connection", return_value=connection), patch.object(client, "_execute_research", side_effect=fake_execute):
                value = client.research([family()])
            self.assertTrue(value["web_search_used"])
            self.assertEqual(value["backend"], "codex-chatgpt")
            self.assertEqual(value["families"][0]["status"], "confirmed")
            self.assertEqual(list((client.work_root/"runs").iterdir()), [])


class StreamTests(unittest.TestCase):
    def child(self, messages, returncode=0):
        events = queue.Queue()
        for value in messages:
            events.put(("stdout", json.dumps(value)))
        events.put(("closed", "stdout"))
        process = SimpleNamespace(stdin=io.StringIO(), returncode=returncode, poll=lambda: returncode)
        return SimpleNamespace(process=process, events=events, close=lambda: None)

    def test_real_web_search_completion_event_required_and_tokens_sanitized(self):
        with tempfile.TemporaryDirectory() as folder:
            client = agent.AgentClient(Path(folder))
            child = self.child([{"type": "item.completed", "item": {"type": "web_search", "status": "completed"}},
                                {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 4, "accessToken": "secret"}}])
            with patch.object(agent, "_OwnedProcess", return_value=child):
                searched, usage = client._execute_research(["codex"], "prompt", Path(folder), None)
            self.assertTrue(searched)
            self.assertEqual(usage, {"input_tokens": 10, "output_tokens": 4, "web_searches": 1})
        self.assertFalse(agent._completed_web_search({"type": "item.started", "item": {"type": "web_search"}}))
        self.assertFalse(agent._completed_web_search({"type": "item.completed", "item": {"type": "web_search", "status": "failed"}}))

    def test_quota_and_auth_errors_do_not_fallback(self):
        self.assertIsInstance(agent._agent_failure("UsageLimitExceeded"), agent.AgentQuotaError)
        self.assertIsInstance(agent._agent_failure("HTTP 401 unauthorized"), agent.AgentAuthError)
        with tempfile.TemporaryDirectory() as folder:
            client = agent.AgentClient(Path(folder))
            child = self.child([{"type": "turn.failed", "error": {"message": "usage_limit_exceeded"}}], returncode=1)
            with patch.object(agent, "_OwnedProcess", return_value=child):
                with self.assertRaises(agent.AgentQuotaError):
                    client._execute_research(["codex"], "prompt", Path(folder), None)

    def test_timeout_terminates_owned_child(self):
        with tempfile.TemporaryDirectory() as folder:
            client = agent.AgentClient(Path(folder))
            child = self.child([])
            closed = []
            child.close = lambda: closed.append(True)
            with patch.object(agent, "_OwnedProcess", return_value=child), patch.object(agent, "RESEARCH_TIMEOUT", -1):
                with self.assertRaises(agent.AgentTimeoutError):
                    client._execute_research(["codex"], "prompt", Path(folder), None)
            self.assertEqual(closed, [True])

    def test_diagnostics_scrub_keys_tokens_email_and_proxy_credentials(self):
        text = 'api_key=sk-123456789abcdef accessToken="abcdefghijk" private@example.com https://user:password@proxy.example'
        safe = agent._scrub(text)
        self.assertNotIn("123456789abcdef", safe)
        self.assertNotIn("abcdefghijk", safe)
        self.assertNotIn("private@example.com", safe)
        self.assertNotIn("password", safe)


if __name__ == "__main__":
    unittest.main()
