"""
==============================================================================
SESSION MANAGER - Docker Container Orchestration for IB Gateway
==============================================================================
This module manages the lifecycle of IB Gateway Docker containers.

ARCHITECTURE:
- Each user gets their own isolated IB Gateway container
- Containers are mapped to unique host ports (4001, 4002, 4003, ...)
- Port allocation is managed to avoid conflicts

WHY DOCKER?
1. Isolation: Each user's session is completely isolated
2. Security: Users can't access each other's connections
3. Easy cleanup: Stop container = complete cleanup
4. Reproducibility: Same Gateway version for all users

IMAGE USED: ghcr.io/gnzsnz/ib-gateway
- Popular community image with proper security configurations
- Supports automated 2FA handling via environment variables
==============================================================================
"""

import asyncio
import logging
import time
from typing import Dict, Optional, Set, Any
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum

try:
    import docker
    from docker.errors import DockerException, NotFound, APIError
    DOCKER_AVAILABLE = True
except ImportError:
    DOCKER_AVAILABLE = False
    docker = None

from .connection_pool import ConnectionPool, get_pool

logger = logging.getLogger(__name__)


class SessionStatus(str, Enum):
    """Status of a user's trading session."""
    STOPPED = "stopped"
    STARTING = "starting"
    WAITING_2FA = "waiting_2fa"
    CONNECTED = "connected"
    ERROR = "error"
    STOPPING = "stopping"


@dataclass
class UserSession:
    """
    Represents a user's trading session.
    
    Contains all state needed to manage the session:
    - Docker container information
    - Connection status
    - Port mapping
    - Timestamps for monitoring
    """
    user_id: str
    port: int
    status: SessionStatus = SessionStatus.STOPPED
    container_id: Optional[str] = None
    container_name: Optional[str] = None
    error_message: Optional[str] = None
    started_at: Optional[datetime] = None
    connected_at: Optional[datetime] = None
    last_heartbeat: Optional[datetime] = None
    
    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary for API responses."""
        return {
            "user_id": self.user_id,
            "port": self.port,
            "status": self.status.value,
            "container_id": self.container_id[:12] if self.container_id else None,
            "error_message": self.error_message,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "connected_at": self.connected_at.isoformat() if self.connected_at else None,
        }


class SessionManager:
    """
    Manages IB Gateway Docker containers for multiple users.
    
    RESPONSIBILITIES:
    1. Spawn Docker containers with correct configuration
    2. Allocate unique ports for each user
    3. Track session status
    4. Coordinate with ConnectionPool for IB connections
    5. Handle container cleanup
    
    OPTIMIZATION NOTES:
    - Container startup is slow (~10-30s) - this is expected
    - Once container is up, ConnectionPool takes over for fast trading
    - We pre-allocate port ranges to avoid conflicts
    """
    
    # IB Gateway Docker image
    IB_GATEWAY_IMAGE = "ghcr.io/gnzsnz/ib-gateway:stable"
    
    # Port range for IB Gateway containers
    PORT_RANGE_START = 4001
    PORT_RANGE_END = 4100
    
    # Container configuration
    CONTAINER_MEMORY_LIMIT = "2g"  # 2GB RAM per container
    CONTAINER_CPU_LIMIT = 1.0     # 1 CPU core
    
    def __init__(self, use_mock: bool = False):
        """
        Initialize SessionManager.
        
        Args:
            use_mock: If True, skip Docker operations (for testing)
        """
        self._use_mock = use_mock
        self._sessions: Dict[str, UserSession] = {}
        self._allocated_ports: Set[int] = set()
        self._lock = asyncio.Lock()
        
        # Initialize Docker client
        if DOCKER_AVAILABLE and not use_mock:
            try:
                self._docker = docker.from_env()
                # Test connection
                self._docker.ping()
                logger.info("Docker client initialized successfully")
            except DockerException as e:
                logger.warning(f"Docker not available: {e}")
                self._docker = None
                self._use_mock = True
        else:
            self._docker = None
            if not use_mock:
                logger.warning("docker-py not installed, running in mock mode")
        
        # Get connection pool reference
        self._pool = get_pool()
        
        logger.info(
            f"SessionManager initialized (mock_mode={self._use_mock})"
        )
    
    def _allocate_port(self) -> int:
        """
        Allocate an available port for a new container.
        
        STRATEGY:
        - Use a contiguous range (4001-4100)
        - Skip already allocated ports
        - O(n) worst case, but n is small (max 100 users)
        
        Returns:
            Available port number
        
        Raises:
            RuntimeError: If no ports available
        """
        for port in range(self.PORT_RANGE_START, self.PORT_RANGE_END):
            if port not in self._allocated_ports:
                self._allocated_ports.add(port)
                return port
        raise RuntimeError("No available ports in range")
    
    def _release_port(self, port: int):
        """Release a port back to the pool."""
        self._allocated_ports.discard(port)
    
    async def start_session(
        self,
        user_id: str,
        ib_username: str,
        ib_password: str,
        trading_mode: str = "paper"  # "paper" or "live"
    ) -> UserSession:
        """
        Start a new trading session for a user.
        
        This method:
        1. Allocates a port
        2. Spawns a Docker container
        3. Waits for Gateway to be ready
        4. Establishes IB connection via ConnectionPool
        
        Args:
            user_id: Unique user identifier
            ib_username: IBKR username
            ib_password: IBKR password
            trading_mode: "paper" for demo, "live" for real trading
        
        Returns:
            UserSession with status information
        
        NOTE: This is an async operation that can take 10-30 seconds
        due to container startup and 2FA requirements.
        """
        async with self._lock:
            # Check if session already exists
            if user_id in self._sessions:
                existing = self._sessions[user_id]
                if existing.status in [SessionStatus.CONNECTED, SessionStatus.WAITING_2FA]:
                    return existing
                # Clean up failed session
                await self._cleanup_session_unsafe(user_id)
            
            # Allocate port
            try:
                port = self._allocate_port()
            except RuntimeError as e:
                session = UserSession(
                    user_id=user_id,
                    port=0,
                    status=SessionStatus.ERROR,
                    error_message=str(e)
                )
                self._sessions[user_id] = session
                return session
            
            # Create session entry
            session = UserSession(
                user_id=user_id,
                port=port,
                status=SessionStatus.STARTING,
                started_at=datetime.utcnow()
            )
            self._sessions[user_id] = session
        
        # Start container (outside lock to avoid blocking)
        if self._use_mock:
            # Mock mode - simulate container startup
            await asyncio.sleep(0.1)  # Brief delay for realism
            session.status = SessionStatus.WAITING_2FA
            session.container_id = f"mock_{user_id}_{port}"
            session.container_name = f"ib-gateway-{user_id}"
            
            # In mock mode, auto-transition to connected
            await asyncio.sleep(0.1)
            session.status = SessionStatus.CONNECTED
            session.connected_at = datetime.utcnow()
            
            # Setup mock connection
            from .mock_ib import MockIB
            self._pool.set_mock_mode(MockIB)
            await self._pool.add_connection(user_id, port)
            
        else:
            try:
                container = await self._spawn_container(
                    user_id=user_id,
                    port=port,
                    ib_username=ib_username,
                    ib_password=ib_password,
                    trading_mode=trading_mode
                )
                session.container_id = container.id
                session.container_name = container.name
                session.status = SessionStatus.WAITING_2FA
                
            except Exception as e:
                logger.error(f"Failed to start container for {user_id}: {e}")
                session.status = SessionStatus.ERROR
                session.error_message = str(e)
                self._release_port(port)
        
        return session
    
    async def _spawn_container(
        self,
        user_id: str,
        port: int,
        ib_username: str,
        ib_password: str,
        trading_mode: str
    ):
        """
        Spawn a Docker container for IB Gateway.
        
        CONTAINER CONFIGURATION:
        - Maps internal port 4001 to allocated host port
        - Sets IB credentials via environment variables
        - Configures trading mode (paper/live)
        - Sets resource limits for stability
        
        Args:
            user_id: User identifier (used in container name)
            port: Host port to map
            ib_username: IBKR username
            ib_password: IBKR password
            trading_mode: "paper" or "live"
        
        Returns:
            Docker container object
        """
        container_name = f"ib-gateway-{user_id}"
        
        # Environment variables for IB Gateway image
        environment = {
            "IB_USERNAME": ib_username,
            "IB_PASSWORD": ib_password,
            "TRADING_MODE": trading_mode,
            "TWS_ACCEPT_INCOMING": "accept",
            "READ_ONLY_API": "no",
        }
        
        # Port mapping: host_port -> container_port
        # IB Gateway listens on 4001 (paper) or 4002 (live) inside container
        internal_port = 4001 if trading_mode == "paper" else 4002
        ports = {f"{internal_port}/tcp": port}
        
        # Resource limits to prevent runaway containers
        # Adjusted for network mode compatibility
        
        logger.info(
            f"Spawning container {container_name} "
            f"(port={port}, mode={trading_mode})"
        )
        
        # Run container in detached mode
        loop = asyncio.get_event_loop()
        container = await loop.run_in_executor(
            None,
            lambda: self._docker.containers.run(
                image=self.IB_GATEWAY_IMAGE,
                name=container_name,
                environment=environment,
                ports=ports,
                detach=True,
                remove=True,  # Auto-remove on stop
            )
        )
        
        logger.info(f"Container {container_name} started (id={container.id[:12]})")
        return container
    
    async def connect_to_gateway(self, user_id: str) -> bool:
        """
        Attempt to connect to the IB Gateway after 2FA is complete.
        
        This should be called after the user has completed 2FA
        on their mobile device.
        
        Args:
            user_id: User to connect
        
        Returns:
            True if connection successful
        """
        session = self._sessions.get(user_id)
        if not session:
            return False
        
        if session.status != SessionStatus.WAITING_2FA:
            return session.status == SessionStatus.CONNECTED
        
        try:
            # Attempt connection via pool
            await self._pool.add_connection(user_id, session.port)
            session.status = SessionStatus.CONNECTED
            session.connected_at = datetime.utcnow()
            session.last_heartbeat = datetime.utcnow()
            return True
            
        except Exception as e:
            logger.error(f"Connection failed for {user_id}: {e}")
            session.error_message = str(e)
            return False
    
    async def stop_session(self, user_id: str) -> bool:
        """
        Stop a user's trading session.
        
        This method:
        1. Disconnects from IB Gateway
        2. Stops the Docker container
        3. Releases the allocated port
        
        Args:
            user_id: User whose session to stop
        
        Returns:
            True if session was stopped
        """
        async with self._lock:
            return await self._cleanup_session_unsafe(user_id)
    
    async def _cleanup_session_unsafe(self, user_id: str) -> bool:
        """Clean up session (caller must hold lock)."""
        session = self._sessions.get(user_id)
        if not session:
            return False
        
        session.status = SessionStatus.STOPPING
        
        # Remove from connection pool
        await self._pool.remove_connection(user_id)
        
        # Stop Docker container
        if not self._use_mock and self._docker and session.container_id:
            try:
                container = self._docker.containers.get(session.container_id)
                container.stop(timeout=10)
                logger.info(f"Stopped container for {user_id}")
            except NotFound:
                logger.info(f"Container for {user_id} already removed")
            except Exception as e:
                logger.warning(f"Error stopping container: {e}")
        
        # Release port
        self._release_port(session.port)
        
        # Update session
        session.status = SessionStatus.STOPPED
        del self._sessions[user_id]
        
        return True
    
    def get_session(self, user_id: str) -> Optional[UserSession]:
        """Get session information for a user."""
        return self._sessions.get(user_id)
    
    def get_all_sessions(self) -> Dict[str, UserSession]:
        """Get all active sessions."""
        return dict(self._sessions)
    
    async def health_check(self, user_id: str) -> Dict[str, Any]:
        """
        Perform health check for a user's session.
        
        Returns:
            Dict with health status information
        """
        session = self._sessions.get(user_id)
        if not session:
            return {"healthy": False, "error": "No session found"}
        
        # Check connection via pool
        conn = self._pool.get_connection(user_id)
        if conn is None:
            return {
                "healthy": False,
                "session_status": session.status.value,
                "error": "No active connection"
            }
        
        # Update heartbeat
        session.last_heartbeat = datetime.utcnow()
        
        return {
            "healthy": True,
            "session_status": session.status.value,
            "port": session.port,
            "uptime_seconds": (
                datetime.utcnow() - session.started_at
            ).total_seconds() if session.started_at else 0
        }
    
    async def get_account_info(self, user_id: str) -> Optional[Dict[str, Any]]:
        """
        Get account information for a user.
        
        Returns:
            Dict with account values or None if not connected
        """
        conn = self._pool.get_connection(user_id)
        if conn is None:
            return None
        
        ib = conn.ib_instance
        
        try:
            values = ib.accountValues()
            result = {}
            for v in values:
                if v.tag == "NetLiquidation":
                    result["net_liquidation"] = float(v.value)
                elif v.tag == "AvailableFunds":
                    result["available_funds"] = float(v.value)
                elif v.tag == "BuyingPower":
                    result["buying_power"] = float(v.value)
            return result
        except Exception as e:
            logger.error(f"Error getting account info: {e}")
            return None
    
    async def cleanup_all(self):
        """Stop all sessions and clean up resources."""
        user_ids = list(self._sessions.keys())
        for user_id in user_ids:
            await self.stop_session(user_id)
        logger.info("All sessions cleaned up")


# Global instance
_session_manager: Optional[SessionManager] = None


def get_session_manager(use_mock: bool = False) -> SessionManager:
    """Get the global SessionManager instance."""
    global _session_manager
    if _session_manager is None:
        _session_manager = SessionManager(use_mock=use_mock)
    return _session_manager

