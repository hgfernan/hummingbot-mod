"""
#!/usr/bin/env python3
# -*- coding: utf-8 -*-
File: buy_sell_rev.py
Purpose: Buy then sell with advantage, reviewed by ChatGPT

@author: @hgfernan
"""

import csv
import datetime
import os
from decimal import Decimal
from enum import Enum, auto
from typing import Dict, List, Optional, Sequence

from pydantic import BaseModel, Field

from hummingbot import data_path
from hummingbot.client.hummingbot_application import HummingbotApplication
from hummingbot.connector.connector_base import ConnectorBase
from hummingbot.core.data_type.common import MarketDict, OrderType
from hummingbot.core.event.events import BuyOrderCompletedEvent, OrderFilledEvent, SellOrderCompletedEvent
from hummingbot.strategy.strategy_v2_base import StrategyV2Base, StrategyV2ConfigBase


class TradeStatus(Enum):
    """
    Trading status
    """

    INACTIVE = 0
    BUYING = auto()
    SELLING = auto()


class OverallInfo(BaseModel):
    """
    Overall information
    """

    clock_ts: float = 0.0
    status: TradeStatus = TradeStatus.INACTIVE
    price: Decimal = Decimal(0.0)
    base_balance: Decimal = Decimal(0.0)
    quote_balance: Decimal = Decimal(0.0)
    desc: str = ""

    def __init__(
        self,
        clock_ts: float = 0.0,
        status: TradeStatus = TradeStatus.INACTIVE,
        price: Decimal = Decimal(0.0),
        base_balance: Decimal = Decimal(0.0),
        quote_balance: Decimal = Decimal(0.0),
        desc: str = "",
    ):

        super().__init__(
            clock_ts=clock_ts,
            status=status,
            price=price,
            base_balance=base_balance,
            quote_balance=quote_balance,
            desc=desc,
        )


class TradeEvent(BaseModel):
    """
    All information about a trade event
    """

    clock_ts: float = 0.0
    event_ts: float = 0.0
    side: str = ""
    desc: str = ""
    order_id: str = ""
    base_amount: Decimal = Decimal(0.0)
    quote_amount: Decimal = Decimal(0.0)
    price: Optional[Decimal] = None

    def __init__(
        self,
        clock_ts: float,
        event_ts: float,
        side: str,
        desc: str,
        order_id: str,
        base_amount: Decimal,
        quote_amount: Decimal,
        price: Optional[Decimal] = None,
    ):
        super().__init__(
            clock_ts=clock_ts,
            event_ts=event_ts,
            side=side,
            desc=desc,
            order_id=order_id,
            base_amount=base_amount,
            quote_amount=quote_amount,
            price=price,
        )


class BuySellConfig(StrategyV2ConfigBase):
    """
    Configuration parameters for the buying and selling.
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
        25,
        json_schema_extra={
            "prompt": lambda mi:
                "Amount of the starting order to buy (in quote asset)",
            "prompt_on_new": True,
        },
    )

    n_cycles: int = Field(
        10,
        json_schema_extra={
            "prompt": lambda mi:
                "Number of buy and sell cycles to execute",
            "prompt_on_new": True,
        },
    )

    def update_markets(self, markets: MarketDict) -> MarketDict:
        """
        Update markets information
        """

        markets[self.connector_name] = (
            markets.get(self.connector_name, set())
            | {self.trading_pair}
        )

        return markets


class BuySell(StrategyV2Base):
    """
    Management of the buy-sell cycles.
    """

    def __init__(
        self,
        connectors: Dict[str, ConnectorBase],
        config: BuySellConfig,
    ):

        super().__init__(connectors, config)

        self.config = config
        self.connector_name = self.config.connector_name
        self.trading_pair = self.config.trading_pair

        self.amount_quote = self.config.amount_quote
        self.n_cycles = self.config.n_cycles

        self.cycle_count: int = 0

        self.buy_price: Decimal = Decimal(0.0)
        self.sell_price: Decimal = Decimal(0.0)

        # Actual amount of base asset acquired by the buy order.
        self.base_amount_bought: Decimal = Decimal(0.0)

        fields: List[str] = self.trading_pair.split("-")
        self.base_name: str = fields[0]
        self.quote_name: str = fields[1]

        self.should_buy: bool = True
        self.should_sell: bool = False

        self.status: TradeStatus = TradeStatus.INACTIVE

        self.connector = self.connectors[self.connector_name]

        self.trade_events: List[TradeEvent] = []
        self.overall_infos: List[OverallInfo] = []

        self.logger().info("Started")

    def get_timestamp(self) -> float:
        """
        Get time from Epoch in seconds.
        """

        return datetime.datetime.now(
            tz=datetime.timezone.utc
        ).timestamp()

    def place_buy_order(
        self,
        amount: Decimal,
        desc: str,
    ) -> None:
        """
        Place a limit buy order.
        """

        self.status = TradeStatus.BUYING

        self.buy_price = self.connector.get_mid_price(
            self.trading_pair
        )

        base_amount = amount / self.buy_price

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
                side="Buy",
                desc=desc,
                order_id=order_id,
                base_amount=base_amount,
                quote_amount=amount,
                price=self.buy_price,
            )
        )

        self.should_buy = False

    def place_sell_order(
        self,
        base_amount: Decimal,
        desc: str,
    ) -> None:
        """
        Place a limit sell order for the actual amount acquired.
        """

        self.status = TradeStatus.SELLING

        one = Decimal("1.0")
        two = Decimal("2.0")
        fee = Decimal("0.001")

        # Required price increase:
        #
        #     (1 - fee)^2 * sell_price / buy_price
        #         = 1 + fee / 2
        #
        # Therefore:
        #
        #     sell_price / buy_price
        #         = (1 + fee / 2) / (1 - fee)^2
        #
        factor = (one + fee / two) / ((one - fee) ** two)

        self.sell_price = self.buy_price * factor

        self.logger().info(
            "factor %f, sell_price %f",
            factor,
            self.sell_price,
        )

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
                side="Sell",
                desc=desc,
                order_id=order_id,
                base_amount=base_amount,
                quote_amount=base_amount * self.sell_price,
                price=self.sell_price,
            )
        )

        self.should_sell = False

    def get_overall_info(
        self,
        desc: str,
    ) -> OverallInfo:
        """
        Compute balance and get current price.
        """

        result = OverallInfo()

        result.clock_ts = self.get_timestamp()
        result.status = self.status

        result.price = self.connector.get_mid_price(
            self.trading_pair
        )

        result.base_balance = (
            self.connector.get_available_balance(self.base_name)
        )

        result.quote_balance = (
            self.connector.get_available_balance(self.quote_name)
        )

        result.desc = desc

        return result

    def save_csv(
        self,
        csv_name: str,
        data: Sequence[BaseModel],
    ) -> bool:
        """
        Save a BaseModel list as a CSV file.
        """

        if len(data) <= 0:
            msg = (
                f"Empty data list. Can't create CSV file "
                f"'{csv_name}'"
            )
            self.logger().error(msg)
            return False

        field_names = list(
            data[0].model_dump().keys()
        )

        with open(
            csv_name,
            "w",
            encoding="utf-8",
        ) as csv_file:

            writer = csv.DictWriter(
                csv_file,
                fieldnames=field_names,
            )

            writer.writeheader()

            for row in data:
                writer.writerow(row.model_dump())

        return True

    def save_all_csv(self) -> bool:
        """
        Save overall info and trade events as CSV files.
        """

        result = True

        suffix = (
            datetime.datetime.now(
                tz=datetime.timezone.utc
            ).strftime("%Y%m%d_%H%M%S")
            + ".csv"
        )

        csv_name = os.path.join(
            data_path(),
            "overall_info-" + suffix,
        )

        if not self.save_csv(
            csv_name=csv_name,
            data=self.overall_infos,
        ):
            result = False

        csv_name = os.path.join(
            data_path(),
            "trade_events-" + suffix,
        )

        if not self.save_csv(
            csv_name=csv_name,
            data=self.trade_events,
        ):
            result = False

        return result

    def on_tick(self) -> None:
        """
        Almost like a main program.
        """

        if self.cycle_count >= self.n_cycles:

            self.save_all_csv()

            HummingbotApplication.main_application().stop()

            return

        next_cycle = self.cycle_count + 1

        if self.should_buy:

            self.logger().info(
                "Will start cycle count #%02d",
                next_cycle,
            )

            msg = f"Before cycle #{next_cycle}"

            self.overall_infos.append(
                self.get_overall_info(msg)
            )

            msg = f"Cycle #{next_cycle} buy placed"

            self.place_buy_order(
                self.amount_quote,
                desc=msg,
            )

            self.logger().info(msg)

        if self.should_sell:

            self.logger().info(
                "Second step of cycle count #%02d",
                next_cycle,
            )

            msg = f"Before 2nd step of cycle #{next_cycle}"

            self.overall_infos.append(
                self.get_overall_info(msg)
            )

            msg = f"Cycle #{next_cycle} sell placed"

            self.place_sell_order(
                self.base_amount_bought,
                desc=msg,
            )

            self.logger().info(msg)

    def did_fill_order(
        self,
        event: OrderFilledEvent,
    ) -> None:
        """
        Monitor partial order fills.
        """

        msg = (
            f"{event.trade_type.name} "
            f"{round(event.amount, 8)} "
            f"{event.trading_pair} at "
            f"{round(event.price, 2)}"
        )

        self.logger().info(msg)

        self.notify_hb_app_with_timestamp(msg)

        side = self.status.name.capitalize()

        desc = (
            f"Partial {side} cycle "
            f"{self.cycle_count + 1}"
        )

        self.trade_events.append(
            TradeEvent(
                clock_ts=self.get_timestamp(),
                event_ts=event.timestamp,
                side=side,
                desc=desc,
                order_id=event.order_id,
                base_amount=event.amount,
                quote_amount=event.amount * event.price,
                price=event.price,
            )
        )

        self.overall_infos.append(
            self.get_overall_info(desc)
        )

    def did_complete_buy_order(
        self,
        event: BuyOrderCompletedEvent,
    ):
        """
        Monitor completion of the buy order.
        """

        trading_pair = (
            event.base_asset
            + "-"
            + event.quote_asset
        )

        base_amount = event.base_asset_amount
        quote_amount = event.quote_asset_amount

        msg = (
            f"Buy completed "
            f"{event.order_type.name} "
            f"{trading_pair}: "
            f"base {base_amount} "
            f"quote {quote_amount}"
        )

        self.logger().info(msg)
        self.notify_hb_app_with_timestamp(msg)

        self.status = TradeStatus.SELLING

        desc = (
            f"Filled Buy cycle "
            f"{self.cycle_count + 1}"
        )

        self.trade_events.append(
            TradeEvent(
                clock_ts=self.get_timestamp(),
                event_ts=event.timestamp,
                side="Buy",
                desc=desc,
                order_id=event.order_id,
                base_amount=base_amount,
                quote_amount=quote_amount,
                price=(
                    quote_amount / base_amount
                    if base_amount != 0
                    else None
                ),
            )
        )

        self.overall_infos.append(
            self.get_overall_info(desc)
        )

        # This is the important part:
        #
        # The sell order must use the amount actually acquired
        # by the completed buy order.
        self.base_amount_bought = base_amount

        self.should_sell = True

    def did_complete_sell_order(
        self,
        event: SellOrderCompletedEvent,
    ):
        """
        Monitor completion of the sell order.
        """

        trading_pair = (
            event.base_asset
            + "-"
            + event.quote_asset
        )

        base_amount = event.base_asset_amount
        quote_amount = event.quote_asset_amount

        next_cycle = self.cycle_count + 1

        msg = (
            f"Sell completed "
            f"{event.order_type.name} "
            f"{trading_pair}: "
            f"base {base_amount} "
            f"quote {quote_amount}"
        )

        self.logger().info(msg)

        self.logger().info(
            f"Buy sell cycle #{next_cycle} completed"
        )

        self.notify_hb_app_with_timestamp(msg)

        self.status = TradeStatus.INACTIVE

        desc = (
            f"Filled Sell cycle #{next_cycle}"
        )

        self.trade_events.append(
            TradeEvent(
                clock_ts=self.get_timestamp(),
                event_ts=event.timestamp,
                side="Sell",
                desc=desc,
                order_id=event.order_id,
                base_amount=base_amount,
                quote_amount=quote_amount,
                price=(
                    quote_amount / base_amount
                    if base_amount != 0
                    else None
                ),
            )
        )

        self.overall_infos.append(
            self.get_overall_info(desc)
        )

        self.cycle_count += 1

        self.should_buy = True
        self.base_amount_bought = Decimal(0.0)
