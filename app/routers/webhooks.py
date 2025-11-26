"""
==============================================================================
WEBHOOK ROUTER - TradingView Signal Handler (LATENCY CRITICAL)
==============================================================================
This is the MOST LATENCY-SENSITIVE part of the entire system.

When a TradingView alert fires, this endpoint receives the webhook and
must execute the trade as fast as possible.

OPTIMIZATION STRATEGIES EMPLOYED:
1. Pre-validated Pydantic models (validation happens in C, not Python)
2. O(1) connection lookup from memory pool
3. Fire-and-forget HTTP response (don't wait for IB confirmation)
4. Minimal database writes (async, non-blocking)
5. No unnecessary string operations or object allocations

TARGET LATENCY: < 15ms from webhook receipt to order sent
==============================================================================
"""

import time
import json
import logging
from datetime import datetime
from typing import Optional, Literal

from fastapi import APIRouter, Depends, HTTPException, status, BackgroundTasks
from pydantic import BaseModel, Field, validator
from sqlmodel import Session

from ..database import (
    User, BotSettings, TradeLog,
    get_sync_session, UserCRUD, BotSettingsCRUD, TradeLogCRUD
)
from ..core import get_pool, get_session_manager
from ..core.mock_ib import MockContract, MockOrder, MarketOrder, LimitOrder, Stock

logger = logging.getLogger(__name__)


# =============================================================================
# WEBHOOK PAYLOAD SCHEMAS
# =============================================================================

class WebhookPayload(BaseModel):
    """
    TradingView webhook payload schema.
    
    This matches the JSON format that TradingView sends when an alert fires.
    
    EXAMPLE PAYLOAD:
    {
        "user_token": "abc123...",
        "symbol": "AAPL",
        "action": "buy",
        "quantity": 10,
        "order_type": "market",
        "price": null
    }
    
    PERFORMANCE NOTE:
    Pydantic validation is highly optimized and runs in microseconds.
    The schema is kept minimal to reduce parsing overhead.
    """
    
    # User identification (REQUIRED - must match webhook_token in database)
    user_token: str = Field(..., min_length=20, max_length=100)
    
    # Trade parameters
    symbol: str = Field(..., min_length=1, max_length=20)
    action: Literal["buy", "sell", "BUY", "SELL"] = Field(...)
    quantity: float = Field(..., gt=0, le=100000)
    
    # Order type and price
    order_type: Literal["market", "limit", "MARKET", "LIMIT"] = Field(default="market")
    price: Optional[float] = Field(default=None, ge=0)
    
    # Optional parameters
    time_in_force: Literal["day", "gtc", "DAY", "GTC"] = Field(default="day")
    
    @validator('action', pre=True)
    def normalize_action(cls, v):
        """Normalize action to uppercase."""
        return v.upper() if isinstance(v, str) else v
    
    @validator('order_type', pre=True)
    def normalize_order_type(cls, v):
        """Normalize order type to lowercase."""
        return v.lower() if isinstance(v, str) else v


class WebhookResponse(BaseModel):
    """Response returned by webhook endpoint."""
    success: bool
    message: str
    order_id: Optional[int] = None
    latency_ms: Optional[float] = None


# =============================================================================
# ROUTER
# =============================================================================

router = APIRouter(prefix="/webhook", tags=["Webhooks"])


@router.post("", response_model=WebhookResponse)
async def handle_webhook(
    payload: WebhookPayload,
    background_tasks: BackgroundTasks,
    session: Session = Depends(get_sync_session)
):
    """
    Handle incoming TradingView webhook.
    
    CRITICAL PATH - Every millisecond counts!
    
    Flow:
    1. Validate payload (done by Pydantic, ~0.1ms)
    2. Lookup user by token (database query, ~1-5ms with SQLite)
    3. Get IB connection from pool (O(1) dict lookup, ~0.01ms)
    4. Construct and send order (~0.5-2ms)
    5. Return response (fire-and-forget)
    6. Log to database (async background task, doesn't block response)
    """
    # Start timing
    t0 = time.perf_counter()
    
    # =========================================================================
    # STEP 1: Authenticate user by webhook token
    # =========================================================================
    user = UserCRUD.get_by_webhook_token(session, payload.user_token)
    
    if not user:
        logger.warning(f"Invalid webhook token: {payload.user_token[:8]}...")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid webhook token"
        )
    
    # Check if user has active bot
    bot_settings = BotSettingsCRUD.get_by_user_id(session, user.id)
    if not bot_settings or not bot_settings.is_active:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Bot is not active"
        )
    
    # =========================================================================
    # STEP 2: Get connection from pool (O(1) lookup - THE KEY OPTIMIZATION)
    # =========================================================================
    pool = get_pool()
    conn_entry = pool.get_connection(str(user.id))
    
    if conn_entry is None:
        logger.error(f"No active connection for user {user.id}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="No active connection to broker"
        )
    
    ib = conn_entry.ib_instance
    
    # =========================================================================
    # STEP 3: Construct contract and order (minimal allocations)
    # =========================================================================
    contract = Stock(
        symbol=payload.symbol.upper(),
        exchange="SMART",
        currency="USD"
    )
    
    action = payload.action.upper()
    
    if payload.order_type == "market":
        order = MarketOrder(action, payload.quantity)
    else:
        if payload.price is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Limit orders require a price"
            )
        order = LimitOrder(action, payload.quantity, payload.price)
    
    # =========================================================================
    # STEP 4: SEND THE ORDER - THE MOMENT OF TRUTH
    # =========================================================================
    t_order_start = time.perf_counter()
    
    try:
        trade = ib.placeOrder(contract, order)
        order_id = trade.order.orderId
    except Exception as e:
        logger.error(f"Order placement failed: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Order placement failed: {str(e)}"
        )
    
    t_order_end = time.perf_counter()
    
    # =========================================================================
    # STEP 5: Calculate latency and return IMMEDIATELY
    # =========================================================================
    total_latency_ms = (t_order_end - t0) * 1000
    order_latency_ms = (t_order_end - t_order_start) * 1000
    
    # Record latency in connection entry
    conn_entry.record_order(total_latency_ms)
    
    # Log performance
    logger.info(
        f"WEBHOOK PROCESSED: user={user.id}, symbol={payload.symbol}, "
        f"action={action}, qty={payload.quantity}, "
        f"latency={total_latency_ms:.2f}ms (order={order_latency_ms:.2f}ms)"
    )
    
    # =========================================================================
    # STEP 6: Async logging (doesn't block response)
    # =========================================================================
    background_tasks.add_task(
        log_trade_async,
        session=session,
        user_id=user.id,
        payload=payload,
        order_id=order_id,
        latency_ms=total_latency_ms
    )
    
    return WebhookResponse(
        success=True,
        message=f"Order placed: {action} {payload.quantity} {payload.symbol}",
        order_id=order_id,
        latency_ms=round(total_latency_ms, 2)
    )


async def log_trade_async(
    session: Session,
    user_id: int,
    payload: WebhookPayload,
    order_id: int,
    latency_ms: float
):
    """
    Log trade to database asynchronously.
    
    This runs in a background task so it doesn't delay the webhook response.
    Trade logging is important for audit but NOT on the critical path.
    """
    try:
        TradeLogCRUD.create(
            session,
            user_id=user_id,
            symbol=payload.symbol.upper(),
            action=payload.action.upper(),
            quantity=payload.quantity,
            order_type=payload.order_type,
            limit_price=payload.price,
            order_id=order_id,
            status="submitted",
            webhook_payload=json.dumps(payload.dict()),
            latency_ms=latency_ms,
            order_sent_at=datetime.utcnow()
        )
    except Exception as e:
        logger.error(f"Failed to log trade: {e}")


# =============================================================================
# ADDITIONAL WEBHOOK ENDPOINTS
# =============================================================================

@router.get("/test/{user_token}")
async def test_webhook_setup(
    user_token: str,
    session: Session = Depends(get_sync_session)
):
    """
    Test endpoint to verify webhook configuration.
    
    Call this from TradingView's "Test" button to confirm connectivity.
    """
    user = UserCRUD.get_by_webhook_token(session, user_token)
    
    if not user:
        return {
            "success": False,
            "message": "Invalid webhook token"
        }
    
    bot_settings = BotSettingsCRUD.get_by_user_id(session, user.id)
    
    return {
        "success": True,
        "message": "Webhook configuration is valid",
        "user_email": user.email,
        "bot_active": bot_settings.is_active if bot_settings else False
    }

