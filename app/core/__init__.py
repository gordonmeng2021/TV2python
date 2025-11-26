"""
==============================================================================
CORE TRADING MODULE
==============================================================================
This module contains the low-latency trading components:
- ConnectionPool: Maintains active IB connections
- SessionManager: Manages Docker containers
- MockIB: Test double for ib_insync
==============================================================================
"""

from .connection_pool import ConnectionPool, get_pool
from .session_manager import SessionManager, get_session_manager
from .mock_ib import MockIB, Stock, MarketOrder, LimitOrder

__all__ = [
    "ConnectionPool",
    "get_pool",
    "SessionManager",
    "get_session_manager",
    "MockIB",
    "Stock",
    "MarketOrder",
    "LimitOrder"
]
