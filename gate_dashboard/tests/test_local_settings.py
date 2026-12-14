"""Exercise local credential isolation and Gate testnet WebSocket subscription signing."""

import hashlib
import hmac
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gate_dashboard.gate import Credentials, testnet_notifications
from gate_dashboard.settings import credentials_for, read_settings


class TestLocalSettings(unittest.TestCase):
    def test_credentials_allowlist_and_environment_precedence(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            path.write_text(
                "GATE_FEE_KEY='local key'\nGATE_FEE_SECRET=local-secret\nUNRELATED=ignored\n"
            )
            path.chmod(0o600)
            with patch.dict(os.environ, {"GATE_FEE_KEY": "process key"}, clear=True):
                settings = read_settings(path)
            self.assertNotIn("UNRELATED", settings)
            self.assertEqual(
                credentials_for(settings, "GATE_FEE"),
                Credentials("process key", "local-secret"),
            )
            self.assertIsNone(credentials_for(settings, "GATE_TEST"))
            self.assertNotIn("secret", repr(credentials_for(settings, "GATE_FEE")))


class TestPrivateNotifications(unittest.IsolatedAsyncioTestCase):
    async def test_testnet_subscriptions_sign_account_and_channel(self):
        sent = []
        request = {}

        class Socket:
            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def send(self, data):
                sent.append(json.loads(data))

            async def recv(self):
                if sent:
                    update = sent.pop(0)
                    request[update["channel"]] = update
                    return json.dumps(
                        {
                            "event": "subscribe",
                            "channel": update["channel"],
                            "result": {"status": "success"},
                        }
                    )
                return json.dumps(
                    {"event": "update", "channel": "futures.orders", "result": []}
                )

        with patch(
            "gate_dashboard.gate.websockets.connect", return_value=Socket()
        ) as connect:
            stream = testnet_notifications(
                Credentials("fixture-key", "fixture-secret"), "123"
            )
            try:
                self.assertEqual(await anext(stream), "ready")
                self.assertEqual(await anext(stream), "futures.orders")
            finally:
                await stream.aclose()
            self.assertEqual(
                connect.call_args.args[0],
                "wss://ws-testnet.gate.com/v4/ws/futures/usdt",
            )
        self.assertEqual(request["futures.positions"]["payload"], ["123", "!all"])
        self.assertEqual(request["futures.balances"]["payload"], ["123"])
        order = request["futures.orders"]
        expected = hmac.new(
            b"fixture-secret",
            f"channel=futures.orders&event=subscribe&time={order['time']}".encode(),
            hashlib.sha512,
        )
        self.assertEqual(order["auth"]["SIGN"], expected.hexdigest())


class TestTestnetArming(unittest.IsolatedAsyncioTestCase):
    async def test_testnet_run_rejects_cross_origin_or_unarmed_requests(self):
        from decimal import Decimal
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, Mock

        import httpx
        from starlette.applications import Starlette
        from starlette.routing import Route

        from gate_dashboard.service import input_error, run_testnet_smoke

        app = Starlette(
            routes=[Route("/smoke", run_testnet_smoke, methods=["POST"])],
            exception_handlers={ValueError: input_error},
        )
        node = SimpleNamespace(
            start=AsyncMock(),
            status=Mock(return_value={"state": "starting", "armed": True}),
        )
        app.state.dashboard = SimpleNamespace(reload_credentials=Mock(), test_node=node)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as http:
            challenge = {"X-Arm-Testnet": "confirm-testnet"}
            self.assertEqual(
                (
                    await http.post(
                        "/smoke?max_notional=10",
                        headers={**challenge, "origin": "http://another.example"},
                    )
                ).status_code,
                403,
            )
            self.assertEqual(
                (await http.post("/smoke?max_notional=10")).status_code, 400
            )
            self.assertEqual(
                (
                    await http.post("/smoke?max_notional=101", headers=challenge)
                ).status_code,
                400,
            )
            self.assertEqual(node.start.await_count, 0)
            accepted = await http.post("/smoke?max_notional=10", headers=challenge)
            self.assertEqual(accepted.status_code, 200)
            node.start.assert_awaited_once_with(smoke_cap=Decimal(10))
