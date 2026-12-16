import asyncio
import gc
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from dxlink_feed import FIELDS
from trading_service import TradingService


class DXLinkTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.addCleanup(gc.collect)
        self.service = TradingService(Path(directory) / "test.db")
        self.service.configure({"symbols": ["ABC"], "interval": "1m"})
        self.feed = self.service.feed

    def test_default_and_environment_isolation(self):
        self.assertEqual(self.service.settings["data_provider"], "DXLink")
        factory = self.feed.client_factory = Mock()
        factory.return_value.quote_stream.return_value = {"data": {"dxlink-url": "wss://example.test", "token": "test"}}
        self.assertEqual(self.feed.credentials()["token"], "test")
        factory.assert_called_once_with("Sandbox")
        self.service.configure({"environment": "Production"})
        self.assertFalse(self.feed.symbols)
        self.assertIs(self.service.feed, self.service.dxlink_feeds["Production"])
        self.service.configure({"data_provider": "yfinance"})
        self.assertFalse(self.service.dxlink_feeds["Production"].symbols)

    def test_stream_handshake_batched_candles_corrections_and_rollup(self):
        socket = Mock()
        socket.send = AsyncMock()
        symbol = "ABC{=m}"
        events = iter([
            dict(type="SETUP"), dict(type="AUTH_STATE", state="UNAUTHORIZED"),
            dict(type="AUTH_STATE", state="AUTHORIZED"), dict(type="CHANNEL_OPENED"),
            dict(type="FEED_CONFIG", eventFields={"Candle": FIELDS}),
            dict(type="FEED_DATA", data=["Candle", ["Candle", symbol, 4, 120000, 12, 13, 11, 13, 30,
                                                   "Candle", symbol, 8, 60000, 10, 12, 9, 12, 20]]),
            dict(type="FEED_DATA", data=["Candle", ["Candle", symbol, 0, 120000, 12, 15, 11, 14, 40]]),
        ])

        async def recv():
            msg = next(events, None)
            if msg is None:
                self.feed.configure([], "1m", 7)
                msg = dict(type="KEEPALIVE")
            return json.dumps(msg)

        socket.recv = recv
        asyncio.run(self.feed._stream(socket, "test", self.feed.config()))
        sent = [json.loads(call.args[0]) for call in socket.send.call_args_list]
        self.assertEqual([m["type"] for m in sent], ["SETUP", "AUTH", "CHANNEL_REQUEST", "FEED_SETUP", "FEED_SUBSCRIPTION"])
        self.assertEqual(sent[-1]["add"][0]["symbol"], symbol)
        self.assertIn("fromTime", sent[-1]["add"][0])
        self.assertEqual(self.feed.frames(["ABC"], 60, 7, 179)["ABC"].Close.tolist(), [12])
        self.assertEqual(self.feed.frames(["ABC"], 300, 7, 300)["ABC"].iloc[0].tolist(), [10, 15, 9, 14, 60])
        self.assertEqual(self.service.dxlink_feeds["Production"].frames(["ABC"], 300, 7, 300), {})
