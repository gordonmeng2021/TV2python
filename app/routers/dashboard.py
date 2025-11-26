"""
==============================================================================
DASHBOARD ROUTER - Bot Control & Monitoring UI
==============================================================================
This module handles the dashboard functionality:
- Session/bot control (start, stop)
- Account information display
- Status polling (HTMX-driven)
- Settings management

FRONTEND APPROACH:
We use HTMX for dynamic updates without full page reloads.
This provides a SPA-like experience with server-side simplicity.
==============================================================================
"""

import json
import logging
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, status, Request, Form
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel
from sqlmodel import Session

from ..database import (
    User, BotSettings,
    get_sync_session, BotSettingsCRUD
)
from ..routers.auth import get_current_user, get_current_user_optional
from ..core import get_pool, get_session_manager

logger = logging.getLogger(__name__)


# =============================================================================
# SCHEMAS
# =============================================================================

class BotSettingsUpdate(BaseModel):
    """Schema for updating bot settings."""
    ib_username: str
    ib_password: str
    trading_mode: str = "paper"
    default_quantity: float = 1.0
    max_position_size: float = 100.0


class StatusResponse(BaseModel):
    """Bot status response for HTMX polling."""
    status: str
    connected: bool
    port: Optional[int] = None
    message: Optional[str] = None


class AccountResponse(BaseModel):
    """Account information response."""
    net_liquidation: float = 0.0
    available_funds: float = 0.0
    buying_power: float = 0.0


# =============================================================================
# ROUTER
# =============================================================================

router = APIRouter(tags=["Dashboard"])


# =============================================================================
# API ENDPOINTS (for HTMX)
# =============================================================================

@router.get("/api/status", response_class=HTMLResponse)
async def get_bot_status(
    request: Request,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_sync_session)
):
    """
    Get current bot status.
    
    Returns HTML fragment for HTMX to inject into the dashboard.
    Polled every 2 seconds to show real-time status.
    """
    session_manager = get_session_manager(use_mock=True)
    user_session = session_manager.get_session(str(current_user.id))
    
    bot_settings = BotSettingsCRUD.get_by_user_id(session, current_user.id)
    
    if user_session and user_session.status.value == "connected":
        return f'''
        <div class="flex items-center space-x-3">
            <span class="relative flex h-4 w-4">
                <span class="animate-ping absolute inline-flex h-full w-full rounded-full bg-emerald-400 opacity-75"></span>
                <span class="relative inline-flex rounded-full h-4 w-4 bg-emerald-500"></span>
            </span>
            <span class="text-emerald-400 font-bold text-lg">CONNECTED</span>
            <span class="text-zinc-500 text-sm">Port {user_session.port}</span>
        </div>
        '''
    elif user_session and user_session.status.value == "waiting_2fa":
        return '''
        <div class="flex items-center space-x-3">
            <span class="relative flex h-4 w-4">
                <span class="animate-ping absolute inline-flex h-full w-full rounded-full bg-amber-400 opacity-75"></span>
                <span class="relative inline-flex rounded-full h-4 w-4 bg-amber-500"></span>
            </span>
            <span class="text-amber-400 font-bold text-lg">WAITING FOR 2FA</span>
        </div>
        '''
    elif user_session and user_session.status.value == "starting":
        return '''
        <div class="flex items-center space-x-3">
            <svg class="animate-spin h-5 w-5 text-sky-400" fill="none" viewBox="0 0 24 24">
                <circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4"></circle>
                <path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"></path>
            </svg>
            <span class="text-sky-400 font-bold text-lg">STARTING...</span>
        </div>
        '''
    else:
        return '''
        <div class="flex items-center space-x-3">
            <span class="relative flex h-4 w-4">
                <span class="relative inline-flex rounded-full h-4 w-4 bg-red-500"></span>
            </span>
            <span class="text-red-400 font-bold text-lg">OFFLINE</span>
        </div>
        '''


@router.get("/api/capital", response_class=HTMLResponse)
async def get_capital(
    request: Request,
    current_user: User = Depends(get_current_user)
):
    """
    Get account capital information.
    
    Returns HTML fragment with formatted capital values.
    Polled every 5 seconds.
    """
    session_manager = get_session_manager(use_mock=True)
    account_info = await session_manager.get_account_info(str(current_user.id))
    
    if account_info:
        nlv = account_info.get("net_liquidation", 0)
        funds = account_info.get("available_funds", 0)
        bp = account_info.get("buying_power", 0)
        
        return f'''
        <div class="space-y-4">
            <div class="flex justify-between items-center py-3 border-b border-zinc-700/50">
                <span class="text-zinc-400">Net Liquidation</span>
                <span class="text-2xl font-bold text-white">${nlv:,.2f}</span>
            </div>
            <div class="flex justify-between items-center py-3 border-b border-zinc-700/50">
                <span class="text-zinc-400">Available Funds</span>
                <span class="text-xl font-semibold text-emerald-400">${funds:,.2f}</span>
            </div>
            <div class="flex justify-between items-center py-3">
                <span class="text-zinc-400">Buying Power</span>
                <span class="text-xl font-semibold text-sky-400">${bp:,.2f}</span>
            </div>
        </div>
        '''
    else:
        return '''
        <div class="text-center py-8">
            <p class="text-zinc-500">Connect to view account info</p>
        </div>
        '''


@router.post("/api/start-bot", response_class=HTMLResponse)
async def start_bot(
    request: Request,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_sync_session)
):
    """
    Start the trading bot.
    
    This:
    1. Spawns a Docker container (or mock in dev mode)
    2. Establishes connection to IB Gateway
    3. Updates bot settings as active
    """
    bot_settings = BotSettingsCRUD.get_by_user_id(session, current_user.id)
    
    if not bot_settings:
        return '''
        <div class="text-red-400">
            Please configure your IBKR credentials first
        </div>
        '''
    
    session_manager = get_session_manager(use_mock=True)
    
    try:
        user_session = await session_manager.start_session(
            user_id=str(current_user.id),
            ib_username=bot_settings.ib_username or "",
            ib_password=bot_settings.ib_password or "",
            trading_mode=bot_settings.trading_mode
        )
        
        # Update database
        BotSettingsCRUD.set_active(
            session,
            current_user.id,
            is_active=True,
            port=user_session.port
        )
        
        return f'''
        <button 
            hx-post="/api/stop-bot" 
            hx-target="#action-area"
            hx-swap="innerHTML"
            class="w-full py-4 px-6 bg-gradient-to-r from-red-600 to-red-700 hover:from-red-500 hover:to-red-600 text-white font-bold rounded-xl transition-all duration-200 transform hover:scale-[1.02] shadow-lg shadow-red-500/20"
        >
            <span class="flex items-center justify-center space-x-2">
                <svg class="w-5 h-5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                    <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M21 12a9 9 0 11-18 0 9 9 0 0118 0z"></path>
                    <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M9 10a1 1 0 011-1h4a1 1 0 011 1v4a1 1 0 01-1 1h-4a1 1 0 01-1-1v-4z"></path>
                </svg>
                <span>STOP BOT</span>
            </span>
        </button>
        '''
        
    except Exception as e:
        logger.error(f"Failed to start bot: {e}")
        return f'''
        <div class="text-red-400 mb-4">Error: {str(e)}</div>
        <button 
            hx-post="/api/start-bot" 
            hx-target="#action-area"
            hx-swap="innerHTML"
            class="w-full py-4 px-6 bg-gradient-to-r from-emerald-600 to-emerald-700 hover:from-emerald-500 hover:to-emerald-600 text-white font-bold rounded-xl"
        >
            Retry
        </button>
        '''


@router.post("/api/stop-bot", response_class=HTMLResponse)
async def stop_bot(
    request: Request,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_sync_session)
):
    """Stop the trading bot."""
    session_manager = get_session_manager(use_mock=True)
    
    await session_manager.stop_session(str(current_user.id))
    
    # Update database
    BotSettingsCRUD.set_active(session, current_user.id, is_active=False)
    
    return '''
    <button 
        hx-post="/api/start-bot" 
        hx-target="#action-area"
        hx-swap="innerHTML"
        hx-indicator="#loading-spinner"
        class="w-full py-4 px-6 bg-gradient-to-r from-emerald-600 to-emerald-700 hover:from-emerald-500 hover:to-emerald-600 text-white font-bold rounded-xl transition-all duration-200 transform hover:scale-[1.02] shadow-lg shadow-emerald-500/20"
    >
        <span class="flex items-center justify-center space-x-2">
            <svg class="w-5 h-5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M14.752 11.168l-3.197-2.132A1 1 0 0010 9.87v4.263a1 1 0 001.555.832l3.197-2.132a1 1 0 000-1.664z"></path>
                <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M21 12a9 9 0 11-18 0 9 9 0 0118 0z"></path>
            </svg>
            <span>START BOT</span>
        </span>
    </button>
    '''


@router.post("/api/settings")
async def update_settings(
    request: Request,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_sync_session)
):
    """Update bot settings."""
    form = await request.form()
    
    ib_username = form.get("ib_username", "")
    ib_password = form.get("ib_password", "")
    trading_mode = form.get("trading_mode", "paper")
    
    BotSettingsCRUD.create_or_update(
        session,
        user_id=current_user.id,
        ib_username=ib_username,
        ib_password=ib_password,
        trading_mode=trading_mode
    )
    
    return RedirectResponse(
        url="/dashboard?saved=true",
        status_code=status.HTTP_303_SEE_OTHER
    )


@router.get("/api/webhook-config", response_class=HTMLResponse)
async def get_webhook_config(
    request: Request,
    current_user: User = Depends(get_current_user)
):
    """
    Get webhook configuration JSON for TradingView.
    
    This generates the exact JSON payload that users should
    copy into their TradingView alert.
    """
    # Get the base URL from request
    base_url = str(request.base_url).rstrip("/")
    
    config = {
        "user_token": current_user.webhook_token,
        "symbol": "{{ticker}}",
        "action": "{{strategy.order.action}}",
        "quantity": "{{strategy.order.contracts}}",
        "order_type": "market",
        "price": "{{close}}"
    }
    
    json_str = json.dumps(config, indent=2)
    
    return f'''
    <div class="space-y-4">
        <div>
            <label class="block text-sm font-medium text-zinc-400 mb-2">Webhook URL</label>
            <div class="flex">
                <input 
                    type="text" 
                    value="{base_url}/webhook" 
                    readonly 
                    class="flex-1 bg-zinc-900 border border-zinc-700 rounded-l-lg px-4 py-3 text-white font-mono text-sm"
                    id="webhook-url"
                >
                <button 
                    onclick="copyToClipboard('webhook-url')"
                    class="px-4 bg-zinc-700 hover:bg-zinc-600 rounded-r-lg transition-colors"
                >
                    <svg class="w-5 h-5 text-white" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                        <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M8 16H6a2 2 0 01-2-2V6a2 2 0 012-2h8a2 2 0 012 2v2m-6 12h8a2 2 0 002-2v-8a2 2 0 00-2-2h-8a2 2 0 00-2 2v8a2 2 0 002 2z"></path>
                    </svg>
                </button>
            </div>
        </div>
        
        <div>
            <label class="block text-sm font-medium text-zinc-400 mb-2">Alert Message (JSON)</label>
            <div class="relative">
                <pre class="bg-zinc-900 border border-zinc-700 rounded-lg p-4 text-emerald-400 font-mono text-sm overflow-x-auto" id="webhook-json">{json_str}</pre>
                <button 
                    onclick="copyToClipboard('webhook-json')"
                    class="absolute top-2 right-2 p-2 bg-zinc-700 hover:bg-zinc-600 rounded transition-colors"
                >
                    <svg class="w-4 h-4 text-white" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                        <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M8 16H6a2 2 0 01-2-2V6a2 2 0 012-2h8a2 2 0 012 2v2m-6 12h8a2 2 0 002-2v-8a2 2 0 00-2-2h-8a2 2 0 00-2 2v8a2 2 0 002 2z"></path>
                    </svg>
                </button>
            </div>
        </div>
        
        <div class="bg-sky-900/20 border border-sky-700/50 rounded-lg p-4">
            <h4 class="font-semibold text-sky-400 mb-2">📌 TradingView Setup Instructions</h4>
            <ol class="text-sm text-zinc-300 space-y-2 list-decimal list-inside">
                <li>Create or edit your alert in TradingView</li>
                <li>Enable "Webhook URL" and paste the URL above</li>
                <li>In the "Message" field, paste the JSON payload above</li>
                <li>Replace placeholder values as needed</li>
                <li>Save the alert and you're done!</li>
            </ol>
        </div>
    </div>
    '''

