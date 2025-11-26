"""
==============================================================================
CONNECTION POOL - The Heart of Low-Latency Trading
==============================================================================
CRITICAL ARCHITECTURE DECISION:

Traditional approach (SLOW - ~500ms per trade):
    1. Receive webhook
    2. Connect to IB Gateway (TCP handshake + auth = ~200-500ms)
    3. Place order
    4. Disconnect

Our approach (FAST - ~1-5ms per trade):
    1. On session start: Connect once and KEEP the socket open
    2. Receive webhook
    3. O(1) dictionary lookup for active connection
    4. Fire order on existing socket (no handshake overhead)

This module maintains a GLOBAL in-memory pool of active IB connections.
Each connection is associated with a user_id for multi-tenant isolation.
==============================================================================
"""

import asyncio
import time
import logging
from typing import Dict, Optional, Any
from dataclasses import dataclass, field
from datetime import datetime
from contextlib import asynccontextmanager

# Configure logging for latency monitoring
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


@dataclass
class ConnectionEntry:
    """
    Represents a single IB connection entry in the pool.
    
    We track metadata to enable:
    - Connection health monitoring
    - Automatic reconnection
    - Latency statistics
    """
    ib_instance: Any  # IB() instance from ib_insync
    user_id: str
    port: int
    connected_at: datetime = field(default_factory=datetime.utcnow)
    last_heartbeat: datetime = field(default_factory=datetime.utcnow)
    order_count: int = 0
    total_latency_ms: float = 0.0
    
    @property
    def avg_latency_ms(self) -> float:
        """Calculate average order placement latency."""
        if self.order_count == 0:
            return 0.0
        return self.total_latency_ms / self.order_count
    
    def record_order(self, latency_ms: float):
        """Track order latency for performance monitoring."""
        self.order_count += 1
        self.total_latency_ms += latency_ms


class ConnectionPool:
    """
    High-Performance Connection Pool for IB Gateway connections.
    
    DESIGN PRINCIPLES:
    1. O(1) connection lookup via dictionary hash
    2. Non-blocking connection validation
    3. Lazy reconnection (only reconnect when actually needed)
    4. Thread-safe operations using asyncio locks
    
    MEMORY MODEL:
    - All connections live in-memory for instant access
    - No database roundtrip required for order execution
    - Redis can be used for persistence across restarts (optional)
    """
    
    # Singleton pattern - one pool for the entire application
    _instance: Optional['ConnectionPool'] = None
    _lock: asyncio.Lock = asyncio.Lock()
    
    def __new__(cls):
        """Ensure only one ConnectionPool exists globally."""
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialized = False
        return cls._instance
    
    def __init__(self):
        """Initialize the connection pool (only once due to singleton)."""
        if self._initialized:
            return
        
        # Core data structure - O(1) lookup by user_id
        # WHY dict? Hash table provides constant-time access regardless of user count
        self._connections: Dict[str, ConnectionEntry] = {}
        
        # Lock for thread-safe modifications
        self._pool_lock = asyncio.Lock()
        
        # Configuration
        self._heartbeat_interval = 30  # seconds
        self._reconnect_timeout = 5    # seconds
        self._max_connections = 100    # per-instance limit
        
        # Track if we're using mock mode (for testing)
        self._use_mock = False
        self._mock_class = None
        
        self._initialized = True
        logger.info("ConnectionPool initialized - ready for high-frequency operations")
    
    def set_mock_mode(self, mock_class: Any):
        """
        Enable mock mode for testing without real IB Gateway.
        
        Args:
            mock_class: The MockIB class to use instead of real ib_insync.IB
        """
        self._use_mock = True
        self._mock_class = mock_class
        logger.info("ConnectionPool running in MOCK mode")
    
    async def add_connection(
        self, 
        user_id: str, 
        port: int,
        host: str = "127.0.0.1",
        client_id: int = 1
    ) -> ConnectionEntry:
        """
        Add a new IB connection to the pool.
        
        LATENCY CONSIDERATION:
        This is called ONCE when user starts their session.
        The ~200-500ms connection time is acceptable here because
        it happens BEFORE any trading activity begins.
        
        Args:
            user_id: Unique identifier for the user
            port: IB Gateway port (e.g., 4001, 4002)
            host: Gateway host (usually localhost)
            client_id: IB client ID (must be unique per connection)
        
        Returns:
            ConnectionEntry with the active IB instance
        
        Raises:
            ConnectionError: If unable to connect to Gateway
        """
        async with self._pool_lock:
            # Check if connection already exists
            if user_id in self._connections:
                existing = self._connections[user_id]
                if await self._is_connected(existing.ib_instance):
                    logger.info(f"Reusing existing connection for user {user_id}")
                    return existing
                else:
                    # Stale connection - remove it
                    await self._remove_connection_unsafe(user_id)
            
            # Check pool capacity
            if len(self._connections) >= self._max_connections:
                raise ConnectionError(
                    f"Connection pool at capacity ({self._max_connections})"
                )
            
            # Create new IB instance
            if self._use_mock and self._mock_class:
                ib = self._mock_class()
            else:
                try:
                    from ib_insync import IB
                    ib = IB()
                except ImportError:
                    logger.warning("ib_insync not available, using mock")
                    from .mock_ib import MockIB
                    ib = MockIB()
            
            # Connect to Gateway
            # NOTE: This is the ONE place where we accept connection latency
            start_time = time.perf_counter()
            try:
                await ib.connectAsync(host, port, clientId=client_id)
                connect_time_ms = (time.perf_counter() - start_time) * 1000
                logger.info(
                    f"Connected to IB Gateway in {connect_time_ms:.2f}ms "
                    f"(user={user_id}, port={port})"
                )
            except Exception as e:
                raise ConnectionError(f"Failed to connect to IB Gateway: {e}")
            
            # Create and store entry
            entry = ConnectionEntry(
                ib_instance=ib,
                user_id=user_id,
                port=port
            )
            self._connections[user_id] = entry
            
            return entry
    
    def get_connection(self, user_id: str) -> Optional[ConnectionEntry]:
        """
        Get an existing connection from the pool - O(1) lookup.
        
        CRITICAL PATH - This is called on EVERY webhook:
        - No await (synchronous for speed)
        - No locks (read-only, dict access is thread-safe for reads)
        - No validation (we check connection health separately)
        
        Args:
            user_id: The user's unique identifier
        
        Returns:
            ConnectionEntry if exists, None otherwise
        """
        # Direct hash table lookup - O(1) constant time
        # This is the FASTEST possible way to retrieve the connection
        return self._connections.get(user_id)
    
    async def get_or_reconnect(self, user_id: str, port: int) -> Optional[ConnectionEntry]:
        """
        Get connection or attempt reconnection if disconnected.
        
        FALLBACK PATH - Used when primary get_connection returns disconnected:
        - Attempts fast reconnection
        - Times out if Gateway unresponsive
        
        Args:
            user_id: User identifier
            port: Port to reconnect to if needed
        
        Returns:
            Active ConnectionEntry or None if reconnect fails
        """
        entry = self.get_connection(user_id)
        
        if entry is None:
            return None
        
        # Check if connection is still alive
        if await self._is_connected(entry.ib_instance):
            entry.last_heartbeat = datetime.utcnow()
            return entry
        
        # Attempt reconnection with timeout
        logger.warning(f"Connection lost for user {user_id}, attempting reconnect...")
        try:
            async with asyncio.timeout(self._reconnect_timeout):
                return await self.add_connection(user_id, port)
        except asyncio.TimeoutError:
            logger.error(f"Reconnection timeout for user {user_id}")
            return None
        except Exception as e:
            logger.error(f"Reconnection failed for user {user_id}: {e}")
            return None
    
    async def remove_connection(self, user_id: str) -> bool:
        """
        Remove a connection from the pool and disconnect gracefully.
        
        Args:
            user_id: User to disconnect
        
        Returns:
            True if connection was removed, False if not found
        """
        async with self._pool_lock:
            return await self._remove_connection_unsafe(user_id)
    
    async def _remove_connection_unsafe(self, user_id: str) -> bool:
        """Internal removal without lock (caller must hold lock)."""
        if user_id not in self._connections:
            return False
        
        entry = self._connections.pop(user_id)
        
        # Graceful disconnect
        try:
            if hasattr(entry.ib_instance, 'disconnect'):
                entry.ib_instance.disconnect()
            logger.info(f"Disconnected user {user_id} from port {entry.port}")
        except Exception as e:
            logger.warning(f"Error during disconnect for {user_id}: {e}")
        
        return True
    
    async def _is_connected(self, ib: Any) -> bool:
        """
        Check if an IB instance is still connected.
        
        We use isConnected() which is a synchronous, low-overhead call
        that checks the socket state without network roundtrip.
        """
        try:
            if hasattr(ib, 'isConnected'):
                return ib.isConnected()
            return True  # Mock instances are always "connected"
        except Exception:
            return False
    
    def get_all_connections(self) -> Dict[str, ConnectionEntry]:
        """Return all active connections (for admin/monitoring)."""
        return dict(self._connections)
    
    def get_stats(self) -> Dict[str, Any]:
        """
        Return pool statistics for monitoring.
        
        Returns:
            Dict with connection count, latency stats, etc.
        """
        total_orders = sum(e.order_count for e in self._connections.values())
        total_latency = sum(e.total_latency_ms for e in self._connections.values())
        
        return {
            "active_connections": len(self._connections),
            "max_connections": self._max_connections,
            "total_orders_processed": total_orders,
            "avg_latency_ms": total_latency / total_orders if total_orders > 0 else 0,
            "mock_mode": self._use_mock
        }
    
    async def health_check(self) -> Dict[str, bool]:
        """
        Perform health check on all connections.
        
        Returns:
            Dict mapping user_id to connection health status
        """
        results = {}
        for user_id, entry in self._connections.items():
            results[user_id] = await self._is_connected(entry.ib_instance)
        return results
    
    async def cleanup(self):
        """Disconnect all connections and clear the pool."""
        async with self._pool_lock:
            for user_id in list(self._connections.keys()):
                await self._remove_connection_unsafe(user_id)
            logger.info("ConnectionPool cleaned up - all connections closed")


# Global pool instance for application-wide access
# This avoids dependency injection overhead on the hot path
_pool: Optional[ConnectionPool] = None


def get_pool() -> ConnectionPool:
    """
    Get the global ConnectionPool instance.
    
    WHY GLOBAL?
    In a latency-critical application, we want to minimize indirection.
    A global reference allows O(1) access without DI container lookups.
    
    Returns:
        The singleton ConnectionPool instance
    """
    global _pool
    if _pool is None:
        _pool = ConnectionPool()
    return _pool

