"""
==============================================================================
DATABASE - SQLModel Setup with User and Bot Settings
==============================================================================
This module defines the database schema and provides utilities for
database operations.

SCHEMA DESIGN:
- User: Core user account information
- BotSettings: IBKR credentials and bot configuration (encrypted)

SECURITY NOTES:
- IB passwords are encrypted at rest using Fernet symmetric encryption
- Passwords are NEVER sent to the frontend
- Encryption key should be stored in environment variable
==============================================================================
"""

import os
import secrets
from datetime import datetime
from typing import Optional, List
from contextlib import asynccontextmanager

from sqlmodel import Field, SQLModel, Session, create_engine, select
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
from sqlalchemy.orm import sessionmaker

# For password encryption
from cryptography.fernet import Fernet
import base64
import hashlib


# =============================================================================
# ENCRYPTION UTILITIES
# =============================================================================

def get_encryption_key() -> bytes:
    """
    Get the encryption key for sensitive data.
    
    In production, this should come from an environment variable
    or a secrets manager (AWS Secrets Manager, HashiCorp Vault, etc.)
    """
    key = os.environ.get("ENCRYPTION_KEY")
    if key:
        # Ensure key is properly formatted for Fernet
        return base64.urlsafe_b64encode(
            hashlib.sha256(key.encode()).digest()
        )
    
    # Development fallback - generate consistent key from a seed
    # WARNING: In production, always use a proper secret key!
    dev_seed = "tv2python-dev-key-do-not-use-in-production"
    return base64.urlsafe_b64encode(
        hashlib.sha256(dev_seed.encode()).digest()
    )


def encrypt_value(value: str) -> str:
    """Encrypt a string value."""
    if not value:
        return ""
    f = Fernet(get_encryption_key())
    return f.encrypt(value.encode()).decode()


def decrypt_value(encrypted: str) -> str:
    """Decrypt an encrypted string value."""
    if not encrypted:
        return ""
    f = Fernet(get_encryption_key())
    return f.decrypt(encrypted.encode()).decode()


# =============================================================================
# DATABASE MODELS
# =============================================================================

class User(SQLModel, table=True):
    """
    User account model.
    
    Stores authentication information and basic profile data.
    """
    __tablename__ = "users"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    email: str = Field(unique=True, index=True, max_length=255)
    hashed_password: str = Field(max_length=255)
    
    # Profile
    full_name: Optional[str] = Field(default=None, max_length=255)
    
    # Status
    is_active: bool = Field(default=True)
    is_superuser: bool = Field(default=False)
    
    # Timestamps
    created_at: datetime = Field(default_factory=datetime.utcnow)
    updated_at: datetime = Field(default_factory=datetime.utcnow)
    last_login: Optional[datetime] = Field(default=None)
    
    # Unique webhook token for this user
    webhook_token: str = Field(
        default_factory=lambda: secrets.token_urlsafe(32),
        max_length=64
    )


class BotSettings(SQLModel, table=True):
    """
    Bot configuration and IBKR credentials.
    
    SECURITY: ib_password is encrypted at rest.
    The decrypted password is only used when starting the Docker container.
    """
    __tablename__ = "bot_settings"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="users.id", unique=True)
    
    # IBKR Credentials (ib_password is encrypted!)
    ib_username: Optional[str] = Field(default=None, max_length=255)
    ib_password_encrypted: Optional[str] = Field(default=None, max_length=512)
    
    # Trading configuration
    trading_mode: str = Field(default="paper")  # "paper" or "live"
    
    # Bot status
    is_active: bool = Field(default=False)
    last_known_port: Optional[int] = Field(default=None)
    
    # Risk management defaults
    default_quantity: float = Field(default=1.0)
    max_position_size: float = Field(default=100.0)
    max_daily_trades: int = Field(default=50)
    
    # Timestamps
    created_at: datetime = Field(default_factory=datetime.utcnow)
    updated_at: datetime = Field(default_factory=datetime.utcnow)
    
    # Properties for encryption/decryption
    @property
    def ib_password(self) -> str:
        """Decrypt and return the IB password."""
        if self.ib_password_encrypted:
            return decrypt_value(self.ib_password_encrypted)
        return ""
    
    @ib_password.setter
    def ib_password(self, value: str):
        """Encrypt and store the IB password."""
        self.ib_password_encrypted = encrypt_value(value)


class TradeLog(SQLModel, table=True):
    """
    Log of all trades executed through the system.
    
    Used for:
    - Audit trail
    - Performance analysis
    - Debugging issues
    """
    __tablename__ = "trade_logs"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="users.id", index=True)
    
    # Order details
    symbol: str = Field(max_length=20)
    action: str = Field(max_length=10)  # BUY, SELL
    quantity: float
    order_type: str = Field(max_length=20)  # MKT, LMT, STP
    limit_price: Optional[float] = Field(default=None)
    
    # Execution details
    order_id: Optional[int] = Field(default=None)
    status: str = Field(default="pending", max_length=20)
    fill_price: Optional[float] = Field(default=None)
    commission: Optional[float] = Field(default=None)
    
    # Webhook source
    webhook_payload: Optional[str] = Field(default=None)  # JSON string
    
    # Timing (for latency analysis)
    webhook_received_at: datetime = Field(default_factory=datetime.utcnow)
    order_sent_at: Optional[datetime] = Field(default=None)
    order_filled_at: Optional[datetime] = Field(default=None)
    latency_ms: Optional[float] = Field(default=None)
    
    class Config:
        arbitrary_types_allowed = True


# =============================================================================
# DATABASE ENGINE SETUP
# =============================================================================

# Database URL - SQLite for development, PostgreSQL for production
DATABASE_URL = os.environ.get(
    "DATABASE_URL",
    "sqlite:///./tv2python.db"
)

# Async database URL
ASYNC_DATABASE_URL = DATABASE_URL.replace(
    "sqlite:///",
    "sqlite+aiosqlite:///"
)

# Sync engine (for migrations and simple operations)
engine = create_engine(
    DATABASE_URL,
    echo=False,  # Set to True for SQL debugging
    connect_args={"check_same_thread": False} if "sqlite" in DATABASE_URL else {}
)

# Async engine (for FastAPI endpoints)
async_engine = create_async_engine(
    ASYNC_DATABASE_URL,
    echo=False,
    connect_args={"check_same_thread": False} if "sqlite" in ASYNC_DATABASE_URL else {}
)

# Session factory
AsyncSessionLocal = sessionmaker(
    async_engine,
    class_=AsyncSession,
    expire_on_commit=False
)


# =============================================================================
# DATABASE UTILITIES
# =============================================================================

def create_db_and_tables():
    """
    Create all database tables.
    
    Call this on application startup to ensure tables exist.
    This is idempotent - safe to call multiple times.
    """
    SQLModel.metadata.create_all(engine)


async def get_async_session():
    """
    Dependency for FastAPI endpoints.
    
    Yields an async database session that automatically
    closes when the request completes.
    """
    async with AsyncSessionLocal() as session:
        yield session


def get_sync_session():
    """Get a synchronous database session."""
    with Session(engine) as session:
        yield session


# =============================================================================
# CRUD OPERATIONS
# =============================================================================

class UserCRUD:
    """Database operations for User model."""
    
    @staticmethod
    def create(session: Session, email: str, hashed_password: str, **kwargs) -> User:
        """Create a new user."""
        user = User(
            email=email,
            hashed_password=hashed_password,
            **kwargs
        )
        session.add(user)
        session.commit()
        session.refresh(user)
        return user
    
    @staticmethod
    def get_by_email(session: Session, email: str) -> Optional[User]:
        """Get user by email."""
        statement = select(User).where(User.email == email)
        return session.exec(statement).first()
    
    @staticmethod
    def get_by_id(session: Session, user_id: int) -> Optional[User]:
        """Get user by ID."""
        return session.get(User, user_id)
    
    @staticmethod
    def get_by_webhook_token(session: Session, token: str) -> Optional[User]:
        """Get user by webhook token."""
        statement = select(User).where(User.webhook_token == token)
        return session.exec(statement).first()
    
    @staticmethod
    def update_last_login(session: Session, user: User):
        """Update user's last login timestamp."""
        user.last_login = datetime.utcnow()
        session.add(user)
        session.commit()


class BotSettingsCRUD:
    """Database operations for BotSettings model."""
    
    @staticmethod
    def create_or_update(
        session: Session,
        user_id: int,
        ib_username: str,
        ib_password: str,
        trading_mode: str = "paper"
    ) -> BotSettings:
        """Create or update bot settings for a user."""
        # Check if settings exist
        statement = select(BotSettings).where(BotSettings.user_id == user_id)
        existing = session.exec(statement).first()
        
        if existing:
            existing.ib_username = ib_username
            existing.ib_password = ib_password
            existing.trading_mode = trading_mode
            existing.updated_at = datetime.utcnow()
            session.add(existing)
            session.commit()
            session.refresh(existing)
            return existing
        
        # Create new
        settings = BotSettings(
            user_id=user_id,
            ib_username=ib_username,
            trading_mode=trading_mode
        )
        settings.ib_password = ib_password  # Uses the setter for encryption
        
        session.add(settings)
        session.commit()
        session.refresh(settings)
        return settings
    
    @staticmethod
    def get_by_user_id(session: Session, user_id: int) -> Optional[BotSettings]:
        """Get bot settings for a user."""
        statement = select(BotSettings).where(BotSettings.user_id == user_id)
        return session.exec(statement).first()
    
    @staticmethod
    def set_active(session: Session, user_id: int, is_active: bool, port: Optional[int] = None):
        """Set bot active status."""
        settings = BotSettingsCRUD.get_by_user_id(session, user_id)
        if settings:
            settings.is_active = is_active
            settings.last_known_port = port
            settings.updated_at = datetime.utcnow()
            session.add(settings)
            session.commit()


class TradeLogCRUD:
    """Database operations for TradeLog model."""
    
    @staticmethod
    def create(session: Session, **kwargs) -> TradeLog:
        """Create a new trade log entry."""
        log = TradeLog(**kwargs)
        session.add(log)
        session.commit()
        session.refresh(log)
        return log
    
    @staticmethod
    def get_recent(session: Session, user_id: int, limit: int = 20) -> List[TradeLog]:
        """Get recent trades for a user."""
        statement = (
            select(TradeLog)
            .where(TradeLog.user_id == user_id)
            .order_by(TradeLog.webhook_received_at.desc())
            .limit(limit)
        )
        return session.exec(statement).all()
    
    @staticmethod
    def update_status(
        session: Session,
        log_id: int,
        status: str,
        fill_price: Optional[float] = None,
        latency_ms: Optional[float] = None
    ):
        """Update trade log status after execution."""
        log = session.get(TradeLog, log_id)
        if log:
            log.status = status
            if fill_price:
                log.fill_price = fill_price
            if latency_ms:
                log.latency_ms = latency_ms
            log.order_filled_at = datetime.utcnow()
            session.add(log)
            session.commit()

