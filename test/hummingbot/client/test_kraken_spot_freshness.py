"""Pin valuation to the specific Kraken order book, never to the last trade."""
import asyncio
from decimal import Decimal
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from hummingbot.client.performance import PerformanceMetrics
from hummingbot.connector.exchange.kraken.kraken_api_order_book_data_source import KrakenAPIOrderBookDataSource

NOW = 1798363946
PAIR = "BTC-USD"


class KrakenSpotFreshnessTest(IsolatedAsyncioTestCase):
    def setUp(self):
        self.source = object.__new__(KrakenAPIOrderBookDataSource)
        self.book = SimpleNamespace(snapshot_uid=0, last_diff_uid=0, last_applied_trade=NOW)
        self.tracker = SimpleNamespace(
            data_source=self.source, order_books={PAIR: self.book}, is_order_book_valid=lambda _: True,
        )
        self.connector = SimpleNamespace(
            name="kraken", order_book_tracker=self.tracker, get_order_book=lambda _: self.book,
            get_price_by_type=Mock(return_value=Decimal("101")),
        )

    def check_price(self, available):
        with patch("hummingbot.client.performance.time.time", return_value=NOW):
            actual = PerformanceMetrics.get_connector_spot_price(self.connector, PAIR)
        self.assertEqual(actual, (Decimal("101"), "AVAILABLE") if available else (None, "PRICE_UNAVAILABLE"))

    async def test_real_ws_book_ids_use_level_seconds(self):
        q = asyncio.Queue()
        for ask, bid in (("as", "bs"), ("a", "b")):
            levels = {ask: [["102", "1", str(NOW - 90)]], bid: [["100", "3", str(NOW - 1) + ".25"]]}
            await self.source._parse_order_book_diff_message([12, levels, "book-10", "XBT/USD"], q)
            msg = q.get_nowait()
            self.assertEqual(msg.update_id, NOW - 0.75)
            self.book.snapshot_uid = int(msg.update_id) if ask == "as" else 0
            self.book.last_diff_uid = int(msg.update_id) if ask == "a" else 0
            self.check_price(True)

    async def test_real_rest_snapshot_uses_level_seconds(self):
        self.source._connector = AsyncMock()
        self.source._connector.exchange_symbol_associated_to_pair.return_value = "XBTUSD"
        self.source._api_factory = AsyncMock()
        rest = self.source._api_factory.get_rest_assistant.return_value
        rest.execute_request.return_value = {"error": [], "result": {"XXBTZUSD": {
            "asks": [["102", "1", NOW - 60]], "bids": [["100", "3", NOW - 3]],
        }}}
        msg = await self.source._order_book_snapshot(PAIR)
        self.assertEqual(msg.update_id, NOW - 3)
        self.book.snapshot_uid = msg.update_id
        self.check_price(True)

    async def test_trade_message_does_not_refresh_stale_book(self):
        self.book.last_diff_uid = NOW - 31
        queue = asyncio.Queue()
        await self.source._parse_trade_message(
            [1, [["101", "0.5", str(NOW), "b", "market", "", 123]], "trade", "XBT/USD"],
            queue,
        )
        self.assertFalse(queue.empty())
        self.check_price(False)

    def test_reject_stale_future_missing_and_sequence_ids(self):
        for uid in (0, 123999, NOW - 31, NOW + 6, NOW * 1000, "bad"):
            self.book.last_diff_uid = uid
            self.check_price(False)
        self.connector.get_price_by_type.assert_not_called()
        self.book.last_diff_uid = NOW - 30
        self.check_price(True)

    def test_reject_invalid_or_unrelated_tracker(self):
        self.book.snapshot_uid = NOW
        self.tracker.is_order_book_valid = lambda _: False
        self.check_price(False)
        del self.tracker.is_order_book_valid
        self.check_price(False)
        self.tracker.is_order_book_valid = lambda _: True
        self.tracker.order_books[PAIR] = SimpleNamespace(snapshot_uid=NOW)
        self.check_price(False)
        self.tracker.order_books[PAIR] = self.book
        self.tracker.data_source = SimpleNamespace()
        self.check_price(False)
        self.connector.order_book_tracker = None
        self.check_price(False)
        self.connector.get_price_by_type.assert_not_called()
