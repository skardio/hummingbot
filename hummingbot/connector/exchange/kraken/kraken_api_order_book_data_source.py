import asyncio
import time
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from hummingbot.connector.exchange.kraken import kraken_constants as CONSTANTS, kraken_web_utils as web_utils
from hummingbot.connector.exchange.kraken.kraken_order_book import KrakenOrderBook
from hummingbot.connector.exchange.kraken.kraken_utils import (
    convert_from_exchange_trading_pair,
    convert_to_exchange_trading_pair,
)
from hummingbot.core.data_type.order_book import OrderBook
from hummingbot.core.data_type.order_book_message import OrderBookMessage
from hummingbot.core.data_type.order_book_tracker_data_source import OrderBookTrackerDataSource
from hummingbot.core.web_assistant.connections.data_types import RESTMethod, WSJSONRequest
from hummingbot.core.web_assistant.rest_assistant import RESTAssistant
from hummingbot.core.web_assistant.web_assistants_factory import WebAssistantsFactory
from hummingbot.core.web_assistant.ws_assistant import WSAssistant
from hummingbot.logger import HummingbotLogger

if TYPE_CHECKING:
    from hummingbot.connector.exchange.kraken.kraken_exchange import KrakenExchange


class KrakenAPIOrderBookDataSource(OrderBookTrackerDataSource):
    # REST and WebSocket book IDs both come from the newest level's exchange timestamp.
    book_update_id_is_epoch_seconds = True

    # Track pairs that failed WebSocket subscription (class-level to persist across reconnects)
    _ws_failed_pairs: set = set()
    _ws_error_counts: dict = {}  # {pair: count}
    _WS_ERROR_THRESHOLD: int = 3  # Auto-skip after 3 errors

    async def resubscribe_pair(self, trading_pair: str, ws: Optional[WSAssistant] = None):
        """
        Unsubscribes and then re-subscribes to order book and trade channels for a single trading pair.
        If ws is not provided, a new connection will be created and used for the operation.
        """
        symbol = convert_to_exchange_trading_pair(trading_pair, '/')
        ws_to_use = ws
        if ws_to_use is None:
            ws_to_use = await self._connected_websocket_assistant()
        # Unsubscribe payloads
        unsubscribe_trade = {
            "event": "unsubscribe",
            "pair": [symbol],
            "subscription": {"name": "trade"},
        }
        unsubscribe_orderbook = {
            "event": "unsubscribe",
            "pair": [symbol],
            "subscription": {"name": "book"},
        }
        await ws_to_use.send(WSJSONRequest(payload=unsubscribe_trade))
        await ws_to_use.send(WSJSONRequest(payload=unsubscribe_orderbook))
        self.logger().info(f"Unsubscribed from {trading_pair} order book and trade channels.")
        await asyncio.sleep(1.0)  # Give Kraken time to process unsubscribe
        # Subscribe payloads
        subscribe_trade = {
            "event": "subscribe",
            "pair": [symbol],
            "subscription": {"name": "trade"},
        }
        subscribe_orderbook = {
            "event": "subscribe",
            "pair": [symbol],
            "subscription": {"name": "book", "depth": 1000},
        }
        await ws_to_use.send(WSJSONRequest(payload=subscribe_trade))
        await ws_to_use.send(WSJSONRequest(payload=subscribe_orderbook))
        self.logger().info(f"Re-subscribed to {trading_pair} order book and trade channels.")
        # If we created a new ws, disconnect it after use
        if ws is None:
            await ws_to_use.disconnect()
    MESSAGE_TIMEOUT = 30.0

    # PING_TIMEOUT = 10.0

    def __init__(self,
                 trading_pairs: List[str],
                 connector: 'KrakenExchange',
                 api_factory: WebAssistantsFactory,
                 # throttler: Optional[AsyncThrottler] = None
                 ):
        super().__init__(trading_pairs)
        self._connector = connector
        self._api_factory = api_factory
        self._rest_assistant = None
        self._ws_assistant = None
        self._order_book_create_function = lambda: OrderBook()

    _kraobds_logger: Optional[HummingbotLogger] = None

    async def _get_rest_assistant(self) -> RESTAssistant:
        if self._rest_assistant is None:
            self._rest_assistant = await self._api_factory.get_rest_assistant()
        return self._rest_assistant

    async def get_last_traded_prices(self,
                                     trading_pairs: List[str],
                                     domain: Optional[str] = None) -> Dict[str, float]:
        return await self._connector.get_last_traded_prices(trading_pairs=trading_pairs)

    async def _order_book_snapshot(self, trading_pair: str) -> OrderBook:
        snapshot: Dict[str, Any] = await self._request_order_book_snapshot(trading_pair)
        snapshot_timestamp: float = time.time()
        snapshot_msg: OrderBookMessage = KrakenOrderBook.snapshot_message_from_exchange(
            snapshot,
            snapshot_timestamp,
            metadata={"trading_pair": trading_pair}
        )
        return snapshot_msg

    async def _request_order_book_snapshot(self, trading_pair: str, ) -> Dict[str, Any]:
        """
        Retrieves a copy of the full order book from the exchange, for a particular trading pair.

        :param trading_pair: the trading pair for which the order book will be retrieved

        :return: the response from the exchange (JSON dictionary)
        """
        params = {
            "pair": await self._connector.exchange_symbol_associated_to_pair(trading_pair=trading_pair)
        }

        rest_assistant = await self._api_factory.get_rest_assistant()
        response_json = await rest_assistant.execute_request(
            url=web_utils.public_rest_url(path_url=CONSTANTS.SNAPSHOT_PATH_URL),
            params=params,
            method=RESTMethod.GET,
            throttler_limit_id=CONSTANTS.SNAPSHOT_PATH_URL,
        )
        if len(response_json["error"]) > 0:
            raise IOError(f"Error fetching Kraken market snapshot for {trading_pair}. "
                          f"Error is {response_json['error']}.")
        data: Dict[str, Any] = next(iter(response_json["result"].values()))
        data = {"trading_pair": trading_pair, **data}
        data["latest_update"] = max([*map(lambda x: x[2], data["bids"] + data["asks"])], default=0.)
        return data

    async def _subscribe_channels(self, ws: WSAssistant):
        """
        Subscribes to the trade events and diff orders events through the provided websocket connection.

        :param ws: the websocket assistant used to connect to the exchange
        """
        try:
            trading_pairs: List[str] = []
            for tp in self._trading_pairs:
                # trading_pairs.append(convert_to_exchange_trading_pair(tp, '/'))
                symbol = convert_to_exchange_trading_pair(tp, '/')
                trading_pairs.append(symbol)
            trades_payload = {
                "event": "subscribe",
                "pair": trading_pairs,
                "subscription": {"name": 'trade'},
            }
            subscribe_trade_request: WSJSONRequest = WSJSONRequest(payload=trades_payload)

            order_book_payload = {
                "event": "subscribe",
                "pair": trading_pairs,
                "subscription": {"name": 'book', "depth": 1000},
            }
            subscribe_orderbook_request: WSJSONRequest = WSJSONRequest(payload=order_book_payload)

            await ws.send(subscribe_trade_request)
            await ws.send(subscribe_orderbook_request)

            self.logger().info("Subscribed to public order book and trade channels...")
        except asyncio.CancelledError:
            raise
        except Exception:
            self.logger().error("Unexpected error occurred subscribing to order book data streams.")
            raise

    def _channel_originating_message(self, event_message) -> str:
        channel = ""
        if type(event_message) is list:
            channel = self._trade_messages_queue_key if event_message[-2] == CONSTANTS.TRADE_EVENT_TYPE \
                else self._diff_messages_queue_key
        else:
            if event_message.get("errorMessage") is not None:
                err_msg = event_message.get("errorMessage")
                # Check if this is a "pair not supported" error - handle gracefully
                if "pair not supported" in err_msg.lower() or "currency pair not supported" in err_msg.lower():
                    # Extract the pair from error message (e.g., "Currency pair not supported ORA/EUR")
                    import re
                    pair_match = re.search(r'([A-Z0-9]+/[A-Z]+)', err_msg)
                    if pair_match:
                        failed_pair = pair_match.group(1)
                        # Track error count
                        KrakenAPIOrderBookDataSource._ws_error_counts[failed_pair] = \
                            KrakenAPIOrderBookDataSource._ws_error_counts.get(failed_pair, 0) + 1
                        count = KrakenAPIOrderBookDataSource._ws_error_counts[failed_pair]

                        # Only log once when first seen or when hitting threshold
                        if count == 1:
                            self.logger().warning(
                                f"⚠️  WebSocket: {failed_pair} not supported by Kraken WS API - will auto-skip"
                            )

                        # Add to failed pairs after threshold
                        if count >= KrakenAPIOrderBookDataSource._WS_ERROR_THRESHOLD:
                            if failed_pair not in KrakenAPIOrderBookDataSource._ws_failed_pairs:
                                KrakenAPIOrderBookDataSource._ws_failed_pairs.add(failed_pair)
                                self.logger().warning(
                                    f"🚫 WebSocket: {failed_pair} auto-blacklisted after {count} errors"
                                )

                        # Return empty channel instead of raising - this skips the message gracefully
                        return ""

                # For other errors, still raise
                raise IOError(f"Error event received from the server ({err_msg})")
        return channel

    @classmethod
    def get_ws_failed_pairs(cls) -> set:
        """Get set of pairs that failed WebSocket subscription (for external filtering)"""
        return cls._ws_failed_pairs.copy()

    @classmethod
    def clear_ws_failed_pairs(cls):
        """Clear the failed pairs set (e.g., on bot restart)"""
        cls._ws_failed_pairs.clear()
        cls._ws_error_counts.clear()

    async def _connected_websocket_assistant(self) -> WSAssistant:
        ws: WSAssistant = await self._api_factory.get_ws_assistant()
        await ws.connect(ws_url=CONSTANTS.WS_URL,
                         ping_timeout=CONSTANTS.PING_TIMEOUT)
        return ws

    async def _parse_trade_message(self, raw_message: Dict[str, Any], message_queue: asyncio.Queue):

        trades = [
            {"pair": convert_from_exchange_trading_pair(raw_message[-1]), "trade": trade}
            for trade in raw_message[1]
        ]
        for trade in trades:
            trade_msg: OrderBookMessage = KrakenOrderBook.trade_message_from_exchange(trade)
            try:
                message_queue.put_nowait(trade_msg)
            except asyncio.QueueFull:
                # Queue is full, drop oldest message and add new one
                try:
                    message_queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
                try:
                    message_queue.put_nowait(trade_msg)
                except asyncio.QueueFull:
                    pass  # Still full, skip this message

    async def _parse_order_book_diff_message(self, raw_message: Dict[str, Any], message_queue: asyncio.Queue):
        msg_dict = {"trading_pair": convert_from_exchange_trading_pair(raw_message[-1]),
                    "asks": raw_message[1].get("a", []) or raw_message[1].get("as", []) or [],
                    "bids": raw_message[1].get("b", []) or raw_message[1].get("bs", []) or []}
        msg_dict["update_id"] = max(
            [*map(lambda x: float(x[2]), msg_dict["bids"] + msg_dict["asks"])], default=0.
        )
        if "as" in raw_message[1] and "bs" in raw_message[1]:
            order_book_message: OrderBookMessage = (
                KrakenOrderBook.snapshot_ws_message_from_exchange(msg_dict, time.time())
            )
        else:
            order_book_message: OrderBookMessage = KrakenOrderBook.diff_message_from_exchange(
                msg_dict, time.time())
        try:
            message_queue.put_nowait(order_book_message)
        except asyncio.QueueFull:
            # Queue is full, drop oldest message and add new one
            try:
                message_queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
            try:
                message_queue.put_nowait(order_book_message)
            except asyncio.QueueFull:
                pass  # Still full, skip this message
