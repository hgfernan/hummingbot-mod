#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
File: sell_buy.py
Created: 2026-11-27
Purpose: Sell then buy with advantage, adapted from buy_sell.py

@author: Gemini
"""

import csv
import datetime
import os
from decimal import Decimal
from enum import Enum
from typing import Dict, List, Optional, Sequence

from pydantic import BaseModel, Field

from hummingbot import data_path
from hummingbot.client.hummingbot_application import HummingbotApplication
from hummingbot.connector.connector_base import ConnectorBase
from hummingbot.core.data_type.common import MarketDict, OrderType
from hummingbot.core.event.events import BuyOrderCompletedEvent, OrderFilledEvent, SellOrderCompletedEvent
from hummingbot.strategy.strategy_v2_base import StrategyV2Base, StrategyV2ConfigBase


class StrategyState(str, Enum):
    """
    Single source of truth for the sell-buy cycle state machine
    """

    READY_TO_SELL = "READY_TO_SELL"
    SELL_ORDER_OPEN = "SELL_ORDER_OPEN"
    READY_TO_BUY = "READY_TO_BUY"
    BUY_ORDER_OPEN = "BUY_ORDER_OPEN"
    FINISHED = "FINISHED"


class OverallInfo(BaseModel):
    """
    Overall information snapshot (available and locked balances)
    """

    clock_ts: float = 0.0
    state: StrategyState = StrategyState.READY_TO_SELL
    price: Decimal = Decimal("0")
    base_available: Decimal = Decimal("0")
    base_locked: Decimal = Decimal("0")
    quote_available: Decimal = Decimal("0")
    quote_locked: Decimal = Decimal("0")
    desc: str = ""


class TradeEvent(BaseModel):
    """
    All information about a trade event
    """

    clock_ts: float = 0.0
    event_ts: float = 0.0
    event_type: str = ""  # "PLACED", "FILL", or "COMPLETED"
    side: str = ""
    desc: str = ""
    order_id: str = ""
    base_amount: Decimal = Decimal("0")
    quote_amount: Decimal = Decimal("0")
    price: Optional[Decimal] = None


class SellBuyConfig(StrategyV2ConfigBase):
    """
    Configuration parameters for selling and buying.
    """

    script_file_name: str = os.path.basename(__file__)

    connector_name: str = Field(
        "binance_paper_trade",
        json_schema_extra={
            "prompt": lambda mi: "Exchange where this app will place orders",
            "prompt_on_new": True,
        },
    )

    trading_pair: str = Field(
        "ETH-USDT",
        json_schema_extra={
            "prompt": lambda mi: "Trading pair where the bot will place orders",
            "prompt_on_new": True,
        },
    )

    amount_quote: Decimal = Field(
        Decimal("25"),
        json_schema_extra={
            "prompt": lambda mi: "Amount of the starting order to sell (in quote asset)",
            "prompt_on_new": True,
        },
    )

    n_cycles: int = Field(
        10,
        json_schema_extra={
            "prompt": lambda mi: "Number of sell and buy cycles to execute",
            "prompt_on_new": True,
        },
    )

    def update_markets(self, markets: MarketDict) -> MarketDict:
        """
        Update markets information
        """
        markets[self.connector_name] = markets.get(self.connector_name, set()) | {
            self.trading_pair
        }
        return markets


class SellBuy(StrategyV2Base):
    """
    Management of the sell-buy cycles
    """

    def __init__(
        self,
        connectors: Dict[str, ConnectorBase],
        config: SellBuyConfig,
    ):
        super().__init__(connectors, config)
        self.config = config
        self.connector_name = self.config.connector_name
        self.trading_pair = self.config.trading_pair
        self.amount_quote = self.config.amount_quote
        self.n_cycles = self.config.n_cycles

        self.cycle_count: int = 0
        self.sell_price: Decimal = Decimal("0")
        self.buy_price: Decimal = Decimal("0")
        self.last_sold_quote: Decimal = Decimal("0")

        fields: List[str] = self.trading_pair.split("-")
        self.base_name: str = fields[0]
        self.quote_name: str = fields[1]

        self.state: StrategyState = StrategyState.READY_TO_SELL

        self.connector = self.connectors[self.connector_name]

        self.trade_events: List[TradeEvent] = []
        self.overall_infos: List[OverallInfo] = []

        self.logger().info("Started")

    def get_timestamp(self) -> float:
        """
        Get time from Epoch in seconds
        """
        return datetime.datetime.now(tz=datetime.timezone.utc).timestamp()

    def place_sell_order(self, amount_quote: Decimal, desc: str) -> None:
        """
        Place a limit sell order at the current mid price
        """
        self.sell_price = self.connector.get_mid_price(self.trading_pair)
        base_amount: Decimal = amount_quote / self.sell_price

        self.state = StrategyState.SELL_ORDER_OPEN
        order_id: str = self.sell(
            self.connector_name,
            self.trading_pair,
            base_amount,
            OrderType.LIMIT,
            self.sell_price,
        )

        now: float = self.get_timestamp()
        self.trade_events.append(
            TradeEvent(
                clock_ts=now,
                event_ts=now,
                event_type="PLACED",
                side="Sell",
                desc=desc,
                order_id=order_id,
                base_amount=base_amount,
                quote_amount=amount_quote,
                price=self.sell_price,
            )
        )

    def place_buy_order(self, quote_amount: Decimal, desc: str) -> None:
        """
        Place a limit buy order using the exact quote proceeds previously received
        """
        one: Decimal = Decimal("1")
        two: Decimal = Decimal("2")
        fee: Decimal = Decimal("0.001")

        factor: Decimal = one - fee
        factor = (one + fee / two) / (factor * factor)

        self.buy_price = self.sell_price / factor
        base_amount: Decimal = quote_amount / self.buy_price
        self.logger().info("factor %f, buy_price %f", factor, self.buy_price)

        self.state = StrategyState.BUY_ORDER_OPEN
        order_id: str = self.buy(
            self.connector_name,
            self.trading_pair,
            base_amount,
            OrderType.LIMIT,
            self.buy_price,
        )

        now: float = self.get_timestamp()
        self.trade_events.append(
            TradeEvent(
                clock_ts=now,
                event_ts=now,
                event_type="PLACED",
                side="Buy",
                desc=desc,
                order_id=order_id,
                base_amount=base_amount,
                quote_amount=quote_amount,
                price=self.buy_price,
            )
        )

    def get_overall_info(self, desc: str) -> OverallInfo:
        """
        Compute available/locked balances and get current mid price
        """
        base_total: Decimal = self.connector.get_balance(self.base_name)
        base_available: Decimal = self.connector.get_available_balance(self.base_name)
        base_locked: Decimal = base_total - base_available

        quote_total: Decimal = self.connector.get_balance(self.quote_name)
        quote_available: Decimal = self.connector.get_available_balance(self.quote_name)
        quote_locked: Decimal = quote_total - quote_available

        return OverallInfo(
            clock_ts=self.get_timestamp(),
            state=self.state,
            price=self.connector.get_mid_price(self.trading_pair),
            base_available=base_available,
            base_locked=base_locked,
            quote_available=quote_available,
            quote_locked=quote_locked,
            desc=desc,
        )

    def save_csv(self, csv_name: str, data: Sequence[BaseModel]) -> bool:
        """
        Save a BaseModel list as a CSV file
        """
        if len(data) <= 0:
            msg = f"Empty data list. Can't create CSV file '{csv_name}'"
            self.logger().error(msg)
            return False

        field_names: List[str] = list(data[0].model_dump().keys())

        with open(csv_name, "w", encoding="utf-8", newline="") as csv_file:
            writer = csv.DictWriter(csv_file, fieldnames=field_names)
            writer.writeheader()
            for row in data:
                writer.writerow(row.model_dump())

        return True

    def save_all_csv(self) -> bool:
        """
        Save overall info and trade events as CSV files
        """
        result: bool = True
        suffix: str = (
            datetime.datetime.now(tz=datetime.timezone.utc).strftime("%Y%m%d_%H%M%S")
            + ".csv"
        )

        overall_csv = os.path.join(data_path(), "overall_info-" + suffix)
        if not self.save_csv(csv_name=overall_csv, data=self.overall_infos):
            result = False

        events_csv = os.path.join(data_path(), "trade_events-" + suffix)
        if not self.save_csv(csv_name=events_csv, data=self.trade_events):
            result = False

        return result

    def on_tick(self) -> None:
        """
        Main strategy loop
        """
        if self.state == StrategyState.FINISHED:
            return

        if self.cycle_count >= self.n_cycles:
            self.state = StrategyState.FINISHED
            self.save_all_csv()
            HummingbotApplication.main_application().stop()
            return

        next_cycle: int = self.cycle_count + 1

        match self.state:
            case StrategyState.READY_TO_SELL:
                self.logger().info("Will start cycle count #%02d", next_cycle)
                self.overall_infos.append(
                    self.get_overall_info(f"Before cycle #{next_cycle}")
                )
                msg = f"Cycle #{next_cycle} sell placed"
                self.place_sell_order(self.amount_quote, desc=msg)
                self.logger().info(msg)

            case StrategyState.READY_TO_BUY:
                self.logger().info("Second step of cycle count #%02d", next_cycle)
                self.overall_infos.append(
                    self.get_overall_info(f"Before 2nd step of cycle #{next_cycle}")
                )
                msg = f"Cycle #{next_cycle} buy placed"
                self.place_buy_order(self.last_sold_quote, desc=msg)
                self.logger().info(msg)

            case StrategyState.SELL_ORDER_OPEN | StrategyState.BUY_ORDER_OPEN:
                pass

    def did_fill_order(self, event: OrderFilledEvent) -> None:
        """
        Monitor partial and full order fills
        """
        msg = (
            f"{event.trade_type.name} {round(event.amount, 8)} "
            f"{event.trading_pair} at {round(event.price, 2)}"
        )
        self.logger().info(msg)
        self.notify_hb_app_with_timestamp(msg)

        side: str = event.trade_type.name.capitalize()
        desc: str = f"Fill {side} cycle #{self.cycle_count + 1}"
        self.trade_events.append(
            TradeEvent(
                clock_ts=self.get_timestamp(),
                event_ts=event.timestamp,
                event_type="FILL",
                side=side,
                desc=desc,
                order_id=event.order_id,
                base_amount=event.amount,
                quote_amount=event.amount * event.price,
                price=event.price,
            )
        )

        self.overall_infos.append(self.get_overall_info(desc))

    def did_complete_sell_order(self, event: SellOrderCompletedEvent) -> None:
        """
        Monitor the completion of the sell order and log the trade history
        """
        trading_pair: str = f"{event.base_asset}-{event.quote_asset}"
        base_amount: Decimal = event.base_asset_amount
        quote_amount: Decimal = event.quote_asset_amount
        avg_price: Optional[Decimal] = (
            quote_amount / base_amount if base_amount > Decimal("0") else None
        )

        msg = (
            f"Sell completed {event.order_type.name} {trading_pair}: "
            f"base {base_amount} quote {quote_amount}"
        )
        self.logger().info(msg)
        self.notify_hb_app_with_timestamp(msg)

        desc: str = f"Filled Sell cycle #{self.cycle_count + 1}"
        self.trade_events.append(
            TradeEvent(
                clock_ts=self.get_timestamp(),
                event_ts=event.timestamp,
                event_type="COMPLETED",
                side="Sell",
                desc=desc,
                order_id=event.order_id,
                base_amount=base_amount,
                quote_amount=quote_amount,
                price=avg_price,
            )
        )

        self.last_sold_quote = quote_amount
        self.state = StrategyState.READY_TO_BUY
        self.overall_infos.append(self.get_overall_info(desc))

    def did_complete_buy_order(self, event: BuyOrderCompletedEvent) -> None:
        """
        Monitor the completion of the buy order and log the trade history
        """
        trading_pair: str = f"{event.base_asset}-{event.quote_asset}"
        base_amount: Decimal = event.base_asset_amount
        quote_amount: Decimal = event.quote_asset_amount
        avg_price: Optional[Decimal] = (
            quote_amount / base_amount if base_amount > Decimal("0") else None
        )

        next_cycle: int = self.cycle_count + 1

        msg = (
            f"Buy completed {event.order_type.name} {trading_pair}: "
            f"base {base_amount} quote {quote_amount}"
        )
        self.logger().info(msg)
        self.logger().info("Sell buy cycle #%d completed", next_cycle)
        self.notify_hb_app_with_timestamp(msg)

        desc: str = f"Filled Buy cycle #{next_cycle}"
        self.trade_events.append(
            TradeEvent(
                clock_ts=self.get_timestamp(),
                event_ts=event.timestamp,
                event_type="COMPLETED",
                side="Buy",
                desc=desc,
                order_id=event.order_id,
                base_amount=base_amount,
                quote_amount=quote_amount,
                price=avg_price,
            )
        )

        self.cycle_count += 1
        self.state = StrategyState.READY_TO_SELL
        self.overall_infos.append(self.get_overall_info(desc))
