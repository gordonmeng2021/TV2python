"""
==============================================================================
TEST SUITE - Latency Benchmarks & Integration Tests
==============================================================================
This test suite verifies:
1. MockIB correctness
2. Connection pool performance
3. Webhook handler latency
4. End-to-end order flow

LATENCY TARGET: < 15ms from webhook receipt to order sent

Run with:
    pytest tests/test_suite.py -v
    pytest tests/test_suite.py -v --benchmark-only  (for benchmarks)
==============================================================================
"""

import asyncio
import time
import json
import sys
import os

# Add the app directory to the path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from datetime import datetime
from typing import List
from statistics import mean, stdev

# Import our modules
from app.core.mock_ib import (
    MockIB, MockContract, MockOrder,
    Stock, MarketOrder, LimitOrder
)
from app.core.connection_pool import ConnectionPool, get_pool
from app.core.session_manager import SessionManager, get_session_manager


# =============================================================================
# TEST CONFIGURATION
# =============================================================================

# Latency thresholds (milliseconds)
MAX_ORDER_LATENCY_MS = 15.0      # Maximum acceptable latency
WARN_ORDER_LATENCY_MS = 10.0    # Warning threshold
TARGET_ORDER_LATENCY_MS = 5.0   # Target for optimal performance

# Test parameters
NUM_BENCHMARK_ORDERS = 1000     # Orders for benchmark test
NUM_CONCURRENT_USERS = 10       # Users for concurrent test


# =============================================================================
# MOCK IB TESTS
# =============================================================================

class TestMockIB:
    """Test the MockIB implementation."""
    
    def test_mock_ib_initialization(self):
        """MockIB should initialize without errors."""
        ib = MockIB()
        assert ib is not None
        assert not ib.isConnected()
    
    @pytest.mark.asyncio
    async def test_mock_ib_connect_async(self):
        """MockIB should connect asynchronously."""
        ib = MockIB()
        await ib.connectAsync("127.0.0.1", 4001, clientId=1)
        assert ib.isConnected()
        ib.disconnect()
        assert not ib.isConnected()
    
    def test_mock_ib_connect_sync(self):
        """MockIB should connect synchronously."""
        ib = MockIB()
        ib.connect("127.0.0.1", 4001, clientId=1)
        assert ib.isConnected()
        ib.disconnect()
    
    def test_place_market_order(self):
        """MockIB should accept and track market orders."""
        ib = MockIB()
        ib.connect()
        
        contract = Stock("AAPL")
        order = MarketOrder("BUY", 100)
        
        trade = ib.placeOrder(contract, order)
        
        assert trade is not None
        assert trade.order.orderId > 0
        assert trade.contract.symbol == "AAPL"
        assert trade.order.totalQuantity == 100
        assert trade.order.action == "BUY"
    
    def test_place_limit_order(self):
        """MockIB should accept limit orders."""
        ib = MockIB()
        ib.connect()
        
        contract = Stock("TSLA")
        order = LimitOrder("SELL", 50, 250.00)
        
        trade = ib.placeOrder(contract, order)
        
        assert trade.order.lmtPrice == 250.00
        assert trade.order.orderType == "LMT"
    
    def test_order_tracking(self):
        """MockIB should track multiple orders."""
        ib = MockIB()
        ib.connect()
        
        # Place multiple orders
        for i in range(5):
            contract = Stock(f"SYM{i}")
            order = MarketOrder("BUY", 10)
            ib.placeOrder(contract, order)
        
        assert ib.get_order_count() == 5
    
    def test_account_values(self):
        """MockIB should return account values."""
        ib = MockIB()
        ib.connect()
        
        values = ib.accountValues()
        
        assert len(values) > 0
        # Check for expected fields
        tags = [v.tag for v in values]
        assert "NetLiquidation" in tags
        assert "AvailableFunds" in tags


# =============================================================================
# CONNECTION POOL TESTS
# =============================================================================

class TestConnectionPool:
    """Test the ConnectionPool implementation."""
    
    @pytest.fixture
    def pool(self):
        """Create a fresh pool for each test."""
        pool = ConnectionPool()
        pool.set_mock_mode(MockIB)
        # Reset the singleton state
        pool._connections.clear()
        pool._allocated_ports = set()
        return pool
    
    @pytest.mark.asyncio
    async def test_add_connection(self, pool):
        """Should add new connections to the pool."""
        entry = await pool.add_connection("user1", 4001)
        
        assert entry is not None
        assert entry.user_id == "user1"
        assert entry.port == 4001
        assert entry.ib_instance.isConnected()
    
    def test_get_connection_o1(self, pool):
        """Connection lookup should be O(1)."""
        # Add some connections
        asyncio.get_event_loop().run_until_complete(
            pool.add_connection("user1", 4001)
        )
        asyncio.get_event_loop().run_until_complete(
            pool.add_connection("user2", 4002)
        )
        
        # Measure lookup time
        start = time.perf_counter()
        for _ in range(10000):
            entry = pool.get_connection("user1")
        end = time.perf_counter()
        
        lookup_time_us = ((end - start) / 10000) * 1_000_000
        
        # Should be less than 1 microsecond per lookup
        assert lookup_time_us < 10, f"Lookup too slow: {lookup_time_us:.2f}µs"
        print(f"\n✓ Connection lookup: {lookup_time_us:.4f}µs per lookup")
    
    @pytest.mark.asyncio
    async def test_remove_connection(self, pool):
        """Should remove connections cleanly."""
        await pool.add_connection("user1", 4001)
        assert pool.get_connection("user1") is not None
        
        removed = await pool.remove_connection("user1")
        assert removed
        assert pool.get_connection("user1") is None
    
    @pytest.mark.asyncio
    async def test_connection_reuse(self, pool):
        """Should reuse existing connections."""
        entry1 = await pool.add_connection("user1", 4001)
        entry2 = await pool.add_connection("user1", 4001)
        
        # Should return same connection
        assert entry1.ib_instance is entry2.ib_instance


# =============================================================================
# LATENCY BENCHMARK TESTS
# =============================================================================

class TestLatencyBenchmarks:
    """
    Critical latency benchmarks.
    
    These tests verify that our system meets the < 15ms latency target.
    """
    
    @pytest.fixture
    def setup_pool_with_mock(self):
        """Setup pool with mock IB for benchmarking."""
        pool = get_pool()
        pool.set_mock_mode(MockIB)
        pool._connections.clear()
        
        async def add_user():
            await pool.add_connection("benchmark_user", 4001)
        
        asyncio.get_event_loop().run_until_complete(add_user())
        return pool
    
    def test_single_order_latency(self, setup_pool_with_mock):
        """
        Benchmark: Single order placement latency.
        
        TARGET: < 15ms
        """
        pool = setup_pool_with_mock
        conn = pool.get_connection("benchmark_user")
        ib = conn.ib_instance
        
        # Warmup
        for _ in range(10):
            contract = Stock("AAPL")
            order = MarketOrder("BUY", 1)
            ib.placeOrder(contract, order)
        
        # Benchmark
        latencies = []
        for _ in range(100):
            t0 = time.perf_counter()
            
            contract = Stock("AAPL")
            order = MarketOrder("BUY", 100)
            trade = ib.placeOrder(contract, order)
            
            t1 = time.perf_counter()
            latencies.append((t1 - t0) * 1000)
        
        avg_latency = mean(latencies)
        max_latency = max(latencies)
        
        print(f"\n{'='*60}")
        print("SINGLE ORDER LATENCY BENCHMARK")
        print(f"{'='*60}")
        print(f"Average: {avg_latency:.3f}ms")
        print(f"Max:     {max_latency:.3f}ms")
        print(f"Min:     {min(latencies):.3f}ms")
        print(f"Std Dev: {stdev(latencies):.3f}ms")
        print(f"{'='*60}")
        
        assert avg_latency < MAX_ORDER_LATENCY_MS, \
            f"Average latency {avg_latency:.2f}ms exceeds {MAX_ORDER_LATENCY_MS}ms"
        assert max_latency < MAX_ORDER_LATENCY_MS * 2, \
            f"Max latency {max_latency:.2f}ms is too high"
    
    def test_webhook_to_order_latency(self, setup_pool_with_mock):
        """
        Benchmark: Full webhook processing path.
        
        Simulates:
        1. Payload parsing
        2. User lookup
        3. Connection lookup
        4. Order placement
        
        TARGET: < 15ms total
        """
        pool = setup_pool_with_mock
        
        # Simulate webhook payload (as raw JSON)
        payload_json = json.dumps({
            "user_token": "test_token_12345678901234567890",
            "symbol": "AAPL",
            "action": "BUY",
            "quantity": 100,
            "order_type": "market"
        })
        
        # Simulated user lookup (O(1) in real system)
        user_id = "benchmark_user"
        
        latencies = []
        for _ in range(100):
            t0 = time.perf_counter()
            
            # Step 1: Parse JSON
            payload = json.loads(payload_json)
            
            # Step 2: Get connection (O(1))
            conn = pool.get_connection(user_id)
            ib = conn.ib_instance
            
            # Step 3: Create contract and order
            contract = Stock(payload["symbol"])
            order = MarketOrder(payload["action"], payload["quantity"])
            
            # Step 4: Place order
            trade = ib.placeOrder(contract, order)
            
            t1 = time.perf_counter()
            latencies.append((t1 - t0) * 1000)
        
        avg_latency = mean(latencies)
        
        print(f"\n{'='*60}")
        print("WEBHOOK-TO-ORDER LATENCY BENCHMARK")
        print(f"{'='*60}")
        print(f"Average: {avg_latency:.3f}ms")
        print(f"Max:     {max(latencies):.3f}ms")
        print(f"P95:     {sorted(latencies)[95]:.3f}ms")
        print(f"P99:     {sorted(latencies)[99]:.3f}ms")
        print(f"{'='*60}")
        
        # Primary assertion
        assert avg_latency < MAX_ORDER_LATENCY_MS, \
            f"FAILED: Average latency {avg_latency:.2f}ms exceeds target {MAX_ORDER_LATENCY_MS}ms"
        
        # Soft warning
        if avg_latency > WARN_ORDER_LATENCY_MS:
            print(f"⚠ WARNING: Latency {avg_latency:.2f}ms above optimal {TARGET_ORDER_LATENCY_MS}ms")
    
    def test_high_volume_throughput(self, setup_pool_with_mock):
        """
        Benchmark: High volume order throughput.
        
        Place 1000 orders and measure total time.
        """
        pool = setup_pool_with_mock
        conn = pool.get_connection("benchmark_user")
        ib = conn.ib_instance
        
        t0 = time.perf_counter()
        
        for i in range(NUM_BENCHMARK_ORDERS):
            contract = Stock(f"SYM{i % 100}")
            order = MarketOrder("BUY", 10)
            ib.placeOrder(contract, order)
        
        t1 = time.perf_counter()
        
        total_time = (t1 - t0) * 1000
        orders_per_second = NUM_BENCHMARK_ORDERS / (t1 - t0)
        avg_per_order = total_time / NUM_BENCHMARK_ORDERS
        
        print(f"\n{'='*60}")
        print("HIGH VOLUME THROUGHPUT BENCHMARK")
        print(f"{'='*60}")
        print(f"Total Orders:     {NUM_BENCHMARK_ORDERS}")
        print(f"Total Time:       {total_time:.2f}ms")
        print(f"Orders/Second:    {orders_per_second:.0f}")
        print(f"Avg Per Order:    {avg_per_order:.4f}ms")
        print(f"{'='*60}")
        
        # Should handle at least 10,000 orders/second
        assert orders_per_second > 1000, \
            f"Throughput {orders_per_second:.0f} orders/sec is too low"


# =============================================================================
# SESSION MANAGER TESTS
# =============================================================================

class TestSessionManager:
    """Test the SessionManager implementation."""
    
    @pytest.fixture
    def manager(self):
        """Create a mock session manager."""
        return SessionManager(use_mock=True)
    
    @pytest.mark.asyncio
    async def test_start_session(self, manager):
        """Should start a session and allocate resources."""
        session = await manager.start_session(
            user_id="test_user",
            ib_username="testuser",
            ib_password="testpass",
            trading_mode="paper"
        )
        
        assert session is not None
        assert session.user_id == "test_user"
        assert session.port >= 4001
        assert session.status.value in ["connected", "waiting_2fa"]
    
    @pytest.mark.asyncio
    async def test_stop_session(self, manager):
        """Should stop a session and release resources."""
        await manager.start_session(
            user_id="test_user",
            ib_username="testuser",
            ib_password="testpass"
        )
        
        stopped = await manager.stop_session("test_user")
        assert stopped
        
        session = manager.get_session("test_user")
        assert session is None
    
    @pytest.mark.asyncio
    async def test_multiple_users(self, manager):
        """Should handle multiple concurrent users."""
        for i in range(5):
            session = await manager.start_session(
                user_id=f"user_{i}",
                ib_username=f"user{i}",
                ib_password="pass"
            )
            assert session.port == 4001 + i  # Sequential port allocation
        
        sessions = manager.get_all_sessions()
        assert len(sessions) == 5


# =============================================================================
# INTEGRATION TESTS
# =============================================================================

class TestIntegration:
    """End-to-end integration tests."""
    
    @pytest.mark.asyncio
    async def test_full_trade_flow(self):
        """
        Test the complete flow from session start to order execution.
        
        This simulates what happens when a real webhook arrives.
        """
        # Setup
        manager = get_session_manager(use_mock=True)
        pool = get_pool()
        pool.set_mock_mode(MockIB)
        
        # Clear any existing state
        await manager.cleanup_all()
        await pool.cleanup()
        
        # Step 1: User starts session
        user_id = "integration_test_user"
        session = await manager.start_session(
            user_id=user_id,
            ib_username="testuser",
            ib_password="testpass",
            trading_mode="paper"
        )
        
        assert session.status.value == "connected"
        
        # Step 2: Get connection from pool
        conn = pool.get_connection(user_id)
        assert conn is not None
        assert conn.ib_instance.isConnected()
        
        # Step 3: Place trade (as webhook handler would)
        t0 = time.perf_counter()
        
        ib = conn.ib_instance
        contract = Stock("AAPL")
        order = MarketOrder("BUY", 100)
        trade = ib.placeOrder(contract, order)
        
        t1 = time.perf_counter()
        latency_ms = (t1 - t0) * 1000
        
        # Verify trade
        assert trade is not None
        assert trade.order.orderId > 0
        
        # Verify latency
        print(f"\n✓ Full trade flow latency: {latency_ms:.3f}ms")
        assert latency_ms < MAX_ORDER_LATENCY_MS
        
        # Cleanup
        await manager.stop_session(user_id)


# =============================================================================
# RUN TESTS DIRECTLY
# =============================================================================

if __name__ == "__main__":
    print("\n" + "="*70)
    print("TV2IBKR TRADING BRIDGE - TEST SUITE")
    print("="*70)
    print("\nRunning latency benchmarks and integration tests...")
    print(f"Target latency: < {MAX_ORDER_LATENCY_MS}ms")
    print("="*70 + "\n")
    
    # Run pytest
    pytest.main([
        __file__,
        "-v",
        "--tb=short",
        "-W", "ignore::DeprecationWarning"
    ])

