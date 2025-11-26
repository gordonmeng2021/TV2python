"""
==============================================================================
MOCK IB - Test Double for ib_insync.IB
==============================================================================
This module provides a mock implementation of the Interactive Brokers API
for testing purposes. It simulates the core functionality of ib_insync
without requiring a real IB Gateway connection.

USE CASES:
1. Unit testing without IBKR credentials
2. Latency benchmarking (measuring our code, not network)
3. CI/CD pipelines where IB Gateway is unavailable
4. Development without 2FA interruptions

IMPORTANT: This mock is designed to match ib_insync's interface exactly
so that the same code works with real and mock connections.
==============================================================================
"""

import asyncio
import time
import random
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional, List, Dict, Any, Callable
from enum import Enum
import logging

logger = logging.getLogger(__name__)


class OrderStatus(Enum):
    """Order status values matching IBKR's status codes."""
    PENDING_SUBMIT = "PendingSubmit"
    PENDING_CANCEL = "PendingCancel"
    PRE_SUBMITTED = "PreSubmitted"
    SUBMITTED = "Submitted"
    CANCELLED = "Cancelled"
    FILLED = "Filled"
    INACTIVE = "Inactive"


@dataclass
class MockContract:
    """
    Simulates ib_insync.Contract.
    
    Represents a tradeable instrument (stock, option, future, etc.)
    """
    symbol: str = ""
    secType: str = "STK"  # STK, OPT, FUT, CASH, etc.
    exchange: str = "SMART"
    currency: str = "USD"
    conId: int = 0  # Contract ID
    primaryExchange: str = ""
    localSymbol: str = ""
    
    def __post_init__(self):
        if self.conId == 0:
            # Generate fake contract ID
            self.conId = hash(f"{self.symbol}{self.secType}{self.exchange}") % 1000000


@dataclass
class MockOrder:
    """
    Simulates ib_insync.Order.
    
    Represents a trading order with all parameters.
    """
    orderId: int = 0
    action: str = "BUY"  # BUY or SELL
    orderType: str = "MKT"  # MKT, LMT, STP, etc.
    totalQuantity: float = 0
    lmtPrice: float = 0
    auxPrice: float = 0  # For stop orders
    tif: str = "GTC"  # Time in force: DAY, GTC, IOC, etc.
    transmit: bool = True
    parentId: int = 0
    ocaGroup: str = ""


@dataclass
class MockTrade:
    """
    Simulates ib_insync.Trade.
    
    Represents the result of placing an order.
    """
    contract: MockContract
    order: MockOrder
    orderStatus: 'MockOrderStatus' = None
    fills: List['MockFill'] = field(default_factory=list)
    log: List[Dict] = field(default_factory=list)
    
    def __post_init__(self):
        if self.orderStatus is None:
            self.orderStatus = MockOrderStatus(
                orderId=self.order.orderId,
                status=OrderStatus.SUBMITTED.value
            )


@dataclass
class MockOrderStatus:
    """Simulates ib_insync.OrderStatus."""
    orderId: int = 0
    status: str = "Submitted"
    filled: float = 0
    remaining: float = 0
    avgFillPrice: float = 0
    lastFillPrice: float = 0
    whyHeld: str = ""
    mktCapPrice: float = 0


@dataclass
class MockFill:
    """Simulates ib_insync.Fill."""
    contract: MockContract = None
    execution: 'MockExecution' = None
    commissionReport: 'MockCommissionReport' = None
    time: datetime = field(default_factory=datetime.utcnow)


@dataclass
class MockExecution:
    """Simulates ib_insync.Execution."""
    execId: str = ""
    time: datetime = field(default_factory=datetime.utcnow)
    acctNumber: str = "DU123456"  # Demo account
    exchange: str = "SMART"
    side: str = "BOT"  # BOT or SLD
    shares: float = 0
    price: float = 0
    orderId: int = 0
    cumQty: float = 0
    avgPrice: float = 0


@dataclass
class MockCommissionReport:
    """Simulates ib_insync.CommissionReport."""
    execId: str = ""
    commission: float = 0
    currency: str = "USD"
    realizedPNL: float = 0


@dataclass
class MockAccountValue:
    """Simulates account values returned by IB."""
    tag: str
    value: str
    currency: str = "USD"
    account: str = "DU123456"


class MockIB:
    """
    High-Fidelity Mock of ib_insync.IB
    
    DESIGN GOALS:
    1. Match the ib_insync API exactly
    2. Simulate realistic timing (configurable)
    3. Track all orders for verification in tests
    4. Provide hooks for custom behavior
    
    LATENCY SIMULATION:
    By default, operations complete instantly for benchmarking.
    Set `simulate_latency=True` to add realistic delays.
    """
    
    def __init__(self, simulate_latency: bool = False):
        """
        Initialize MockIB.
        
        Args:
            simulate_latency: If True, add random delays to simulate network
        """
        self._connected = False
        self._simulate_latency = simulate_latency
        self._client_id = 0
        self._host = ""
        self._port = 0
        
        # Order tracking
        self._next_order_id = 1
        self._orders: Dict[int, MockTrade] = {}
        self._pending_orders: List[MockTrade] = []
        
        # Account data
        self._account = "DU123456"
        self._net_liquidation = 100000.0  # $100k starting capital
        self._available_funds = 95000.0
        self._buying_power = 380000.0  # 4:1 margin
        
        # Callbacks (for event-driven code)
        self._order_status_callbacks: List[Callable] = []
        self._error_callbacks: List[Callable] = []
        
        # Latency tracking for benchmarks
        self._connect_timestamp: Optional[float] = None
        self._last_order_timestamp: Optional[float] = None
        self._order_latencies: List[float] = []
        
        logger.info("MockIB initialized (simulate_latency=%s)", simulate_latency)
    
    # =========================================================================
    # CONNECTION METHODS
    # =========================================================================
    
    async def connectAsync(
        self,
        host: str = "127.0.0.1",
        port: int = 4001,
        clientId: int = 1,
        timeout: float = 4.0,
        readonly: bool = False
    ) -> 'MockIB':
        """
        Async connection to IB Gateway (mocked).
        
        In real ib_insync, this performs TCP connection + authentication.
        Our mock just sets state and optionally simulates delay.
        """
        self._host = host
        self._port = port
        self._client_id = clientId
        
        if self._simulate_latency:
            # Simulate connection handshake time (200-500ms)
            await asyncio.sleep(random.uniform(0.2, 0.5))
        
        self._connected = True
        self._connect_timestamp = time.perf_counter()
        
        logger.info(
            f"MockIB connected: host={host}, port={port}, clientId={clientId}"
        )
        
        return self
    
    def connect(
        self,
        host: str = "127.0.0.1",
        port: int = 4001,
        clientId: int = 1,
        timeout: float = 4.0,
        readonly: bool = False
    ) -> 'MockIB':
        """Synchronous connection (blocking)."""
        self._host = host
        self._port = port
        self._client_id = clientId
        self._connected = True
        self._connect_timestamp = time.perf_counter()
        return self
    
    def disconnect(self):
        """Disconnect from Gateway."""
        self._connected = False
        logger.info("MockIB disconnected")
    
    def isConnected(self) -> bool:
        """Check if connected to Gateway."""
        return self._connected
    
    # =========================================================================
    # ORDER METHODS - LATENCY CRITICAL
    # =========================================================================
    
    def placeOrder(
        self,
        contract: MockContract,
        order: MockOrder
    ) -> MockTrade:
        """
        Place an order - THE CRITICAL PATH.
        
        TIMING ANALYSIS:
        - This method must complete as fast as possible
        - In real ib_insync, this sends bytes over socket (µs-ms)
        - Our mock simulates this with minimal overhead
        
        Args:
            contract: The instrument to trade
            order: The order parameters
        
        Returns:
            MockTrade representing the order
        """
        start_time = time.perf_counter()
        
        if not self._connected:
            raise ConnectionError("Not connected to IB Gateway")
        
        # Assign order ID if not set
        if order.orderId == 0:
            order.orderId = self._next_order_id
            self._next_order_id += 1
        
        # Create trade object
        trade = MockTrade(
            contract=contract,
            order=order,
            orderStatus=MockOrderStatus(
                orderId=order.orderId,
                status=OrderStatus.SUBMITTED.value,
                remaining=order.totalQuantity
            )
        )
        
        # Store order
        self._orders[order.orderId] = trade
        self._pending_orders.append(trade)
        
        # Record latency
        latency_ms = (time.perf_counter() - start_time) * 1000
        self._order_latencies.append(latency_ms)
        self._last_order_timestamp = time.perf_counter()
        
        logger.info(
            f"Order placed: {order.action} {order.totalQuantity} "
            f"{contract.symbol} @ {order.orderType} "
            f"(latency: {latency_ms:.3f}ms)"
        )
        
        return trade
    
    def cancelOrder(self, order: MockOrder) -> MockTrade:
        """Cancel an existing order."""
        if order.orderId in self._orders:
            trade = self._orders[order.orderId]
            trade.orderStatus.status = OrderStatus.CANCELLED.value
            return trade
        raise ValueError(f"Order {order.orderId} not found")
    
    def reqAllOpenOrders(self) -> List[MockTrade]:
        """Request all open orders."""
        return [
            t for t in self._orders.values()
            if t.orderStatus.status in [
                OrderStatus.SUBMITTED.value,
                OrderStatus.PRE_SUBMITTED.value
            ]
        ]
    
    # =========================================================================
    # ACCOUNT METHODS
    # =========================================================================
    
    def accountValues(self, account: str = "") -> List[MockAccountValue]:
        """Get account values."""
        return [
            MockAccountValue("NetLiquidation", str(self._net_liquidation)),
            MockAccountValue("AvailableFunds", str(self._available_funds)),
            MockAccountValue("BuyingPower", str(self._buying_power)),
            MockAccountValue("TotalCashValue", str(self._available_funds)),
        ]
    
    def accountSummary(self, account: str = "") -> List[MockAccountValue]:
        """Get account summary."""
        return self.accountValues(account)
    
    # =========================================================================
    # CONTRACT METHODS
    # =========================================================================
    
    async def qualifyContractsAsync(
        self, 
        *contracts: MockContract
    ) -> List[MockContract]:
        """
        Qualify contracts by filling in missing details.
        
        In real IB, this queries the server for contract details.
        Our mock just returns the contracts as-is.
        """
        if self._simulate_latency:
            await asyncio.sleep(random.uniform(0.01, 0.05))
        return list(contracts)
    
    def qualifyContracts(self, *contracts: MockContract) -> List[MockContract]:
        """Synchronous contract qualification."""
        return list(contracts)
    
    # =========================================================================
    # MARKET DATA METHODS
    # =========================================================================
    
    def reqMktData(
        self,
        contract: MockContract,
        genericTickList: str = "",
        snapshot: bool = False,
        regulatorySnapshot: bool = False
    ):
        """Request market data (no-op in mock)."""
        pass
    
    def cancelMktData(self, contract: MockContract):
        """Cancel market data subscription."""
        pass
    
    # =========================================================================
    # UTILITY METHODS
    # =========================================================================
    
    def sleep(self, seconds: float = 0):
        """Non-blocking sleep (for ib_insync compatibility)."""
        pass
    
    async def sleepAsync(self, seconds: float = 0):
        """Async sleep."""
        if seconds > 0:
            await asyncio.sleep(seconds)
    
    def run(self, *awaitables):
        """Run awaitables (for ib_insync compatibility)."""
        pass
    
    def waitOnUpdate(self, timeout: float = 0):
        """Wait for updates (no-op in mock)."""
        pass
    
    # =========================================================================
    # BENCHMARK & TESTING UTILITIES
    # =========================================================================
    
    def get_order_latencies(self) -> List[float]:
        """Return list of order placement latencies in milliseconds."""
        return self._order_latencies.copy()
    
    def get_avg_latency(self) -> float:
        """Calculate average order latency."""
        if not self._order_latencies:
            return 0.0
        return sum(self._order_latencies) / len(self._order_latencies)
    
    def get_max_latency(self) -> float:
        """Get maximum recorded order latency."""
        return max(self._order_latencies) if self._order_latencies else 0.0
    
    def get_order_count(self) -> int:
        """Get total number of orders placed."""
        return len(self._orders)
    
    def reset_stats(self):
        """Reset latency statistics."""
        self._order_latencies.clear()
    
    def simulate_fill(self, order_id: int, fill_price: float = 100.0):
        """
        Simulate an order fill (for testing).
        
        Args:
            order_id: The order to fill
            fill_price: Price at which order was filled
        """
        if order_id not in self._orders:
            raise ValueError(f"Order {order_id} not found")
        
        trade = self._orders[order_id]
        trade.orderStatus.status = OrderStatus.FILLED.value
        trade.orderStatus.filled = trade.order.totalQuantity
        trade.orderStatus.remaining = 0
        trade.orderStatus.avgFillPrice = fill_price
        
        # Create fill record
        fill = MockFill(
            contract=trade.contract,
            execution=MockExecution(
                execId=f"EXEC_{order_id}_{int(time.time())}",
                orderId=order_id,
                shares=trade.order.totalQuantity,
                price=fill_price,
                side="BOT" if trade.order.action == "BUY" else "SLD"
            )
        )
        trade.fills.append(fill)
        
        logger.info(
            f"Order {order_id} filled: "
            f"{trade.order.totalQuantity} @ {fill_price}"
        )


# Factory function matching ib_insync style
def Stock(symbol: str, exchange: str = "SMART", currency: str = "USD") -> MockContract:
    """Create a stock contract."""
    return MockContract(
        symbol=symbol,
        secType="STK",
        exchange=exchange,
        currency=currency
    )


def Option(
    symbol: str,
    lastTradeDateOrContractMonth: str,
    strike: float,
    right: str,
    exchange: str = "SMART",
    currency: str = "USD"
) -> MockContract:
    """Create an option contract."""
    return MockContract(
        symbol=symbol,
        secType="OPT",
        exchange=exchange,
        currency=currency
    )


def MarketOrder(action: str, totalQuantity: float) -> MockOrder:
    """Create a market order."""
    return MockOrder(
        action=action,
        orderType="MKT",
        totalQuantity=totalQuantity
    )


def LimitOrder(action: str, totalQuantity: float, lmtPrice: float) -> MockOrder:
    """Create a limit order."""
    return MockOrder(
        action=action,
        orderType="LMT",
        totalQuantity=totalQuantity,
        lmtPrice=lmtPrice
    )


def StopOrder(action: str, totalQuantity: float, stopPrice: float) -> MockOrder:
    """Create a stop order."""
    return MockOrder(
        action=action,
        orderType="STP",
        totalQuantity=totalQuantity,
        auxPrice=stopPrice
    )

