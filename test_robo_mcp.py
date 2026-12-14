# /// script
# requires-python = ">=3.10"
# dependencies = ["mcp==1.30.0"]
# ///
"""Offline tests. No live account, hardware or network required."""
import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

import robo_mcp as api


class BridgeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        original = api.HOME
        self.addCleanup(setattr, api, "HOME", original)
        api.HOME = Path(tmp.name)

    def device(self):
        (api.HOME / "robot-id").write_text("47")
        (api.HOME / "server-url").write_text(api.PORTAL)
        (api.HOME / "output").mkdir()
        p = api.HOME / "output/heartbeat-server-response.json"
        p.write_text(json.dumps({"code": 200, "data": {
            "robotId": 47, "signatureVerified": True, "secret": "never-echo-this"}}))
        return p

    def test_stdio(self):
        async def check():
            params = StdioServerParameters(command=sys.executable, args=[str(Path(api.__file__))],
                                           env={"ROC_SDK_HOME": str(api.HOME)})
            async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
                info = await client.initialize()
                tools = await client.list_tools()
                self.assertEqual({t.name for t in tools.tools}, {
                    "sdk_status", "deras_account", "register_robot", "bind_sdk",
                    "request_go2_action", "request_status"})
                print("Negotiated", info.protocolVersion, "tools:", len(tools.tools))
                async def call(tool_name, **params):
                    reply = await client.call_tool(tool_name, params)
                    self.assertFalse(reply.isError)
                    self.assertNotIn("never-echo-this", str(reply))
                    return json.loads(reply.content[0].text)
                self.assertIn("/#/login", (await call("deras_account"))["portal"])
                self.assertEqual((await call("sdk_status"))["binding"], "not_bound")
                self.assertEqual((await call("request_go2_action", robot_id=47, action="STOP"))["status"], "refused")
                pending = await call("register_robot", name="Scout", category="GO2")
                self.assertEqual(pending["status"], "pending")
                rid = pending["request_id"]
                self.assertEqual((await call("request_status", request_id=rid))["status"], "pending")
                self.assertEqual((await call("bind_sdk", robot_id=47))["status"], "busy")
                api.decide(api.lookup(rid), False)
                self.assertEqual((await call("request_status", request_id=rid))["status"], "denied")
                bind = await call("bind_sdk", robot_id=47)
                self.assertEqual(bind["status"], "pending")
                api.decide(api.lookup(bind["request_id"]), False)
                self.device()
                self.assertEqual((await call("sdk_status"))["heartbeat"], "verified_recently")
                self.assertTrue((await client.call_tool("request_go2_action",
                                  {"robot_id": 47, "action": "PATROL"})).isError)
                self.assertEqual((await call("request_go2_action", robot_id=47, action="STAND_UP"))["status"], "pending")
        asyncio.run(check())

    def test_expiry_replay_and_tty(self):
        row = api.lookup(api.bind_sdk(47)["request_id"])
        with patch.object(sys.stdin, "isatty", return_value=False):
            with self.assertRaises(api.Refused):
                api.review(row["id"])
        with patch.object(time, "time", return_value=row["expires"]):
            with self.assertRaises(api.Refused):
                api.decide(row, True)
            self.assertEqual(api.lookup(row["id"])["status"], "expired")
        row = api.lookup(api.bind_sdk(47)["request_id"])
        api.decide(row, True)
        with self.assertRaises(api.Refused):
            api.decide(row, True)

    def test_go2_rechecks_and_local_ack(self):
        p = self.device()
        self.assertEqual(api.request_go2_action(74, "STOP")["status"], "refused")
        with patch.object(api, "http_json") as http:
            ready = {"status": "IDLE", "sdk2_initialized": True, "motion_active": False}
            http.return_value = (200, dict(ready, motion_active=True))
            with self.assertRaises(api.Refused):
                api.go2(47, "STAND_UP", time.time() + 30)
            self.assertEqual(http.call_count, 1)
            http.side_effect = [(200, ready), (200, {"code": 200, "message": "never-echo-this"})]
            result = api.go2(47, "STAND_UP", time.time() + 30)
            self.assertFalse(result["physical_completion_verified"])
            http.assert_called_with("POST", "/api/v1/action", bridge=True, body={"action": "STAND_UP"})
            os.utime(p, (1, 1))
            with self.assertRaises(api.Refused):
                api.go2(47, "STOP", time.time() + 30)
            self.assertEqual(http.call_count, 3)

    def test_registration_scoped_and_redacted(self):
        with patch.object(api, "http_json") as http:
            http.return_value = (200, {})
            with self.assertRaises(api.Refused):
                api.account("test")
            http.side_effect = [(401, {}), (200, {"code": 200, "data": {"id": 42}}),
                                (200, {"code": 200, "data": {"robotId": 47, "sdkBindingToken": "secret"}})]
            owner = api.account("test")
            result = api.create_profile({"name": "Scout", "category": "GO2"}, "test", owner,
                                        "+12345678", api.PORTAL + "/images/scout.png")
            self.assertEqual(http.call_args.kwargs["body"]["ownerUserId"], 42)
            self.assertEqual(result["robot_id"], 47)
            self.assertNotIn("secret", str(result))

    def test_binding_token_not_in_argv(self):
        with patch.object(api.subprocess, "run") as run, patch.object(api, "local_id", side_effect=[None, 47]):
            run.return_value.returncode = 0
            api.bind(47, "private-test-value")
            self.assertNotIn("private-test-value", str(run.call_args.args))
            self.assertEqual(run.call_args.kwargs["input"], "private-test-value\n")
            self.assertEqual(run.call_args.kwargs["env"]["ROC_EXPECTED_ROBOT_ID"], "47")


if __name__ == "__main__":
    unittest.main()
