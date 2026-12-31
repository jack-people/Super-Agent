"""No accounts or network. Protocol fixtures are spawned as real, short-lived child processes."""
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from super_agent import model_library, model_management as models
from super_agent.adapters import cli_registry as registry, cli_process, vendor_cli
from super_agent.config import Config
from super_agent.domain.errors import ModelSettingsConflict, UserError
from super_agent.runtime.model_worker import ModelWorkerError, InvalidToolArguments
from super_agent.web_api import schema

_SCRIPT = r'''
import json, os, sys, time
from pathlib import Path

key, *args = sys.argv[1:]
assert "SUPER_AGENT_PRIVATE_TEST" not in os.environ
assert not Path("config.local.json").exists()
if "--version" in args:
    print("fixture v1.2.3")
elif args[:1] == ["login"]:
    print("do not return this account")
elif args == ["models"]:
    print("Available models:\n  Gemini Sample · gemini-sample\n  claude-sample (high)")
elif key in ("codex", "acp"):
    def send(obj):
        print(json.dumps(obj), flush=True)
    for line in sys.stdin:
        req = json.loads(line)
        method = req["method"]
        params = req["params"]
        if "id" not in req: continue
        result = {}
        if method == "model/list":
            assert not params["includeHidden"]
            if params["cursor"]:
                result = {"data":[{"id":"second"},{"id":"invisible","hidden":True}]}
            else:
                result = {"data":[{"id":"first"}], "nextCursor":"more"}
        if method == "session/new":
            result = {"sessionId":"s","configOptions":[{"category":"model","id":"k","options":[{"value":"demo"}]}]}
        if method == "session/set_config_option":
            assert params["value"] == "demo"
            result = {"configOptions":[{"id":"k","currentValue":"demo"}]}
        if method == "session/prompt":
            if "ask-for-privilege" in str(params):
                send({"method":"session/request_permission","id":92})
            text = json.dumps({"content":"OK","tool_calls":[]})
            send({"method":"session/update","params":{"update":{"sessionUpdate":"agent_message_chunk","content":{"text":text}}}})
            result = {"stopReason":"end_turn"}
        send({"id":req["id"],"result":result})
else:
    assert "sensitive-local-turn" not in " ".join(args)
    data = sys.stdin.buffer.read().decode()
    if key == "agy":
        assert "--sandbox" in args and "--disable-slash-commands" in args and "command(*)" in str(args)
        assert Path("reply.json").exists()
        assert json.loads(data)["event"] == "user"
        data = json.loads(data)["message"]["content"]
    if key == "claude":
        assert args[args.index("--tools")+1] == "" and "--strict-mcp-config" in args
    if key == "kimi":
        assert "tools: []" in Path("role.md").read_text()
    if key == "qwen":
        assert "--core-tools" in args
    if key == "gemini":
        policy = Path("deny.toml").read_text()
        assert 'toolName = "*"' in policy and 'decision = "deny"' in policy
    if key == "copilot":
        assert any(a.startswith("--available-tools=") for a in args)
    model = args[args.index("--model")+1]
    if model == "hang":
        time.sleep(30)
    if model == "bad":
        print("private error text", file=sys.stderr)
        sys.exit(2)
    if model == "verify_plan":
        value = {"plan":"OK"}
    elif model == "verify_tools":
        value = {"content":"","tool_calls":[{"name":"check_status","arguments":"{}"}]}
    elif model == "plan":
        value = {"plan":"A"}
    elif model == "review":
        value = {"content":json.dumps({"op":"report"})}
    else:
        value = dict(content="OK", tool_calls=[])
        if model in ("call", "unknown", "invalid"):
            value["tool_calls"] = [{"name":"other" if model == "unknown" else "read",
                                    "arguments":"[" if model=="invalid" else "{}"}]
    raw = json.dumps(value)
    usage = {"input_tokens":31,"output_tokens":5}
    if key=="agy": out = dict(event="result",result=dict(status="SUCCESS",response=raw,usage=usage))
    elif key=="claude": out = dict(result="",structured_output=value,usage=usage)
    elif key=="kimi": out = dict(role="assistant",content=raw,usage=usage)
    elif key=="copilot": out = dict(type="assistant.message",data={"content":raw},usage=usage)
    elif key=="qwen": out = [{"type":"system"},dict(type="result",result=raw,usage=usage)]
    else: out = dict(response=raw,stats={"models":{model:{"tokens":{"prompt":31,"candidates":5}}}})
    print(json.dumps(out))
'''


class CliIntegration(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.script = self.root / "vendor fixture.py"
        self.script.write_text(_SCRIPT, encoding="utf-8")
        self.config = Config(executor_model="base", evaluator_model="default")
        self.original = registry.command
        self.patcher = patch.object(registry, "command", side_effect=self.cmd)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def cmd(self, key):
        if key not in registry.VENDORS:
            raise UserError("unknown")
        return [sys.executable, "-B", str(self.script), key]

    def manage(self, action, **kw):
        return models.manage(self.root, self.config, action, kw)

    def test_all_vendor_turns_use_stdin_and_disallow_local_tools(self):
        # Restoring all of os.environ drops unrelated empty variables on Windows.
        if "SUPER_AGENT_PRIVATE_TEST" not in os.environ:
            os.environ["SUPER_AGENT_PRIVATE_TEST"] = "must stay local"
            self.addCleanup(os.environ.pop, "SUPER_AGENT_PRIVATE_TEST", None)
        for k in ("agy", "claude", "kimi", "gemini", "qwen", "copilot", "acp"):
            with self.subTest(k=k):
                profile = dict(kind="cli", adapter_id=k, name=k, model="demo")
                self.assertTrue(self.manage("verify", **profile)["ok"])
                settings = self.manage("save", **profile)
                schema.ModelSettings.model_validate(settings)
                item = settings["profiles"][-1]
                self.assertEqual(item["adapter_id"], k)
                self.assertFalse(item["has_key"])
                with models.model_session(self.root, self.config) as session:
                    choice = session.choose("executor", item["id"])
                    client = models.worker_client(self.config, "executor", None, None, choice)
                    self.assertEqual(client.model, "demo")
                    result = client.complete([{"role":"user", "content":"sensitive-local-turn"}])
                    self.assertEqual(result["content"], "OK")
                    if k != "acp":
                        self.assertEqual(result["prompt_tokens"], 31)

    def test_protocols_and_rejected_calls(self):
        def make(model):
            return vendor_cli.VendorClient("agy", model, timeout=8, max_tokens=256)
        tools = [{"function":{"name":"read"}}]
        self.assertTrue(make("call").complete([],tools)["tool_calls"][0]["id"])
        with self.assertRaisesRegex(ModelWorkerError, "未提供"):
            make("unknown").complete([], tools)
        with self.assertRaises(InvalidToolArguments):
            make("invalid").complete([], tools)
        with self.assertRaises(ModelWorkerError) as err:
            make("bad").complete([])
        self.assertNotIn("private error", str(err.exception))
        for action, model in [("verify_plan","verify_plan"), ("verify_review","review"), ("verify_tools","verify_tools")]:
            self.assertTrue(self.manage(action, kind="cli", adapter_id="agy", model=model)["ok"])
        with self.assertRaises(UserError):
            self.manage("verify_tools", kind="cli", adapter_id="agy", model="no_calls")
        report = make("plan").complete([],response_schema={"required":["plan"]})
        self.assertEqual(json.loads(report["content"]), {"plan":"A"})
        self.assertEqual(json.loads(make("review").complete_text("test","ok",verification=True)), {"op":"report"})
        with self.assertRaises(ValueError):
            make("review").complete([],tools,verification=True)
        with self.assertRaisesRegex(UserError,"权限"):
            cli_process.rpc(self.cmd("acp"),model="demo",prompt="ask-for-privilege")
        with self.assertRaisesRegex(UserError,"超时"):
            cli_process.run(self.cmd("agy")+["--model","hang"],timeout=0)
        with self.assertRaisesRegex(UserError,"取消"):
            cli_process.run(self.cmd("qwen")+["--model","hang","--core-tools"],cancelled=lambda: True)
        started = time.monotonic()
        with self.assertRaisesRegex(UserError,"超时"):
            cli_process.run(self.cmd("qwen")+["--model","hang","--core-tools"],timeout=.3)
        self.assertLess(time.monotonic()-started, 12)

    def test_directory_login_cache_and_pagination(self):
        status = self.manage("inspect", adapter_id="codex")
        self.assertEqual(status["login_state"], "yes")
        self.assertNotIn("account", json.dumps(status))
        self.assertEqual(status["version"], "1.2.3")
        for key, expected in (("codex",["first","second"]), ("agy",["gemini-sample","claude-sample"]), ("acp",["demo"])):
            self.assertEqual(self.manage("refresh",adapter_id=key)["models"], expected)
        with patch.object(cli_process,"rpc",side_effect=TimeoutError), patch.object(registry.codex_cli,"catalog",return_value={"old":0}):
            self.assertEqual(self.manage("refresh",adapter_id="codex")["source"],"cache")
        with patch.object(cli_process,"run",return_value=(1,"","Please sign in: private text")):
            with self.assertRaisesRegex(UserError, "登录") as err:
                self.manage("refresh", adapter_id="agy")
            self.assertNotIn("private", str(err.exception))
        with patch.object(cli_process,"run",return_value=(1,"","403 Forbidden: private response")):
            with self.assertRaisesRegex(UserError,"访问权限") as denied:
                self.manage("refresh", adapter_id="agy")
            self.assertNotIn("private", str(denied.exception))
        with patch.object(registry,"command",return_value=[]):
            self.assertFalse(registry.inspect("agy")["installed"])
            with self.assertRaises(UserError):
                registry.discover("agy")

    def test_batch_atomicity_profile_version_and_legacy(self):
        api = self.manage("save",kind="api",model="original",base_url="https://example.invalid")
        f = self.root / "model-library.json"
        legacy = json.loads(f.read_text(encoding="utf8"))
        for item in legacy:
            item.pop("adapter_id")
            item.pop("effort")
        f.write_text(json.dumps(legacy),encoding="utf8")
        self.assertEqual(model_library.read(self.root)[api["profiles"][0]["id"]]["adapter_id"],"")
        profile = dict(kind="cli", adapter_id="agy", model="demo", effort="high")
        saved = self.manage("save", **profile, additional_models=["two","three"])
        self.assertEqual(len(saved["profiles"]),4)
        before = f.read_bytes()
        with self.assertRaises(UserError):
            self.manage("save", **dict(profile, model="four"), additional_models=["six","three"])
        self.assertEqual(f.read_bytes(), before)
        with self.assertRaises(ModelSettingsConflict):
            models.manage(self.root,self.config,"save",profile,revision=api["revision"])
        identifier = saved["profiles"][1]["id"]
        groups = saved["groups"]
        groups["core"]["worker"]["provider"] = identifier
        models.save_settings(self.root,self.config,groups=groups,revision=saved["revision"])
        with models.model_session(self.root,self.config) as session:
            choice = session.choose("executor")
            self.assertEqual(choice["provider"], identifier)
        with self.assertRaises(UserError):
            self.manage("remove",id=identifier)
        self.manage("save", **dict(profile, id=identifier, effort="low"))
        with models.model_session(self.root,self.config) as session:
            with self.assertRaises(UserError):
                session.custom_client(choice)
        self.assertTrue((self.root / "model-settings.pre-cli").exists())

    def test_mixed_role_assignment_gateway_budget_and_isolation(self):
        from dataclasses import replace
        from unittest.mock import Mock
        from super_agent.runtime.context.model_window import resolve_window
        cfg = replace(self.config, executor_mode="direct_model", executor_review_enabled=True,
                      context_management_enabled=True, evaluator_mode="model_gateway",
                      evaluator_endpoint="https://example.invalid", planner_model="separate-pro")
        selected = {}
        for role, key, model in (("planner","claude","plan"), ("worker","agy","demo"), ("verifier","kimi","review")):
            state = models.manage(self.root, cfg, "save",
                                  dict(kind="cli", name=role, adapter_id=key, model=model, window=8192))
            selected[role] = state["profiles"][-1]["id"]
        groups = state["groups"]
        for role, provider in selected.items():
            groups["special" if role == "planner" else "core"][role]["provider"] = provider
        result = models.save_settings(self.root,cfg,groups=groups,revision=state["revision"])
        with models.model_session(self.root,cfg) as ctx:
            worker = models.worker_client(cfg,"executor",None,None)
            self.assertEqual(worker.provider,"agy")
            self.assertIs(models.worker_client(cfg,"context_review",worker,None),worker)
            self.assertEqual(resolve_window(cfg,worker),(8192,"model_profile"))
            budget = Mock()
            self.assertEqual(worker.complete([],budget=budget)["content"],"OK")
            budget.reserve.assert_called_once()
            budget.settle.assert_called_once_with(budget.reserve.return_value,dict(prompt_tokens=31,completion_tokens=5))
            planner = models.worker_client(cfg,"planner",None,None)
            self.assertEqual(planner.provider,"claude")
            self.assertEqual(json.loads(planner.complete([],response_schema={"required":["plan"]})["content"]),{"plan":"A"})
            review = models.gateway(cfg,"step_verifier",None)
            self.assertEqual(review.provider,"kimi")
            self.assertEqual(json.loads(review.complete_text("test","test",verification=True)),{"op":"report"})
            self.assertEqual(ctx.choose("verifier")["provider"],selected["verifier"])
        groups["core"]["worker"]["provider"] = selected["planner"]
        with self.assertRaises(UserError):
            models.save_settings(self.root,cfg,groups=groups,revision=result["revision"])
        self.assertEqual(models.settings(self.root,cfg)["revision"],result["revision"])

    def test_help_detection_and_fail_closed_parsing(self):
        with patch.object(cli_process,"run",side_effect=[(0,"  --list-models    List models",""),
                                                        (0,'["fixture-a","fixture-b"]',"")]):
            self.assertEqual(registry.discover("qwen")["models"],["fixture-a","fixture-b"])
        with patch.object(cli_process,"run",return_value=(0,"  --model <name>","")) as probe:
            self.assertEqual(registry.discover("kimi")["source"],"manual")
            self.assertEqual(probe.call_count,1)
        for key, rows in [("qwen",[dict(type="result",terminal_reason="max_tokens",result="truncated")]),
                          ("agy",dict(event="result",result={"status":"ERROR","response":"ignored"})),
                          ("claude",dict(result="ignored",is_error=True)),
                          ("copilot",dict(type="tool.execution_start")),
                          ("kimi",dict(role="assistant",tool_calls=[{}]))]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                vendor_cli.parse(key,json.dumps(rows))

    def test_malicious_options_rejected(self):
        base = dict(kind="cli",adapter_id="agy",model="demo")
        for override in [dict(adapter_id="other"),dict(effort="--unsafe"),dict(model="--flag"),
                         dict(base_url="https://example.invalid"),dict(key="unused"),dict(command=["example"]),
                         dict(additional_models=["--flag"])]:
            with self.subTest(override=override), self.assertRaises(UserError):
                self.manage("save", **dict(base,**override))
        with self.assertRaises(UserError):
            self.manage("refresh",adapter_id="agy",command="other")
        with self.assertRaises(UserError):
            self.original("other")
