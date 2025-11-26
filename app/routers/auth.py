"""
==============================================================================
AUTHENTICATION ROUTER - JWT-based Auth System
==============================================================================
This module handles user authentication:
- Signup (registration)
- Login (JWT token generation)
- Token validation
- Password hashing

SECURITY IMPLEMENTATION:
- Passwords hashed with bcrypt (adaptive cost factor)
- JWT tokens with expiration
- HTTP-only cookies option for enhanced security
==============================================================================
"""

import os
from datetime import datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, status, Response, Request
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from fastapi.responses import RedirectResponse, HTMLResponse
from pydantic import BaseModel, EmailStr
import bcrypt
from jose import JWTError, jwt
from sqlmodel import Session

from ..database import (
    User, BotSettings, 
    get_sync_session, UserCRUD, BotSettingsCRUD,
    engine
)

# =============================================================================
# CONFIGURATION
# =============================================================================

# Secret key for JWT signing
# In production, use a strong random key from environment
SECRET_KEY = os.environ.get(
    "JWT_SECRET_KEY",
    "your-super-secret-key-change-in-production-use-256-bits"
)

ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 60 * 24  # 24 hours

# OAuth2 scheme for token extraction
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/auth/login", auto_error=False)


# =============================================================================
# SCHEMAS
# =============================================================================

class UserCreate(BaseModel):
    """Schema for user registration."""
    email: EmailStr
    password: str
    full_name: Optional[str] = None


class UserLogin(BaseModel):
    """Schema for user login."""
    email: EmailStr
    password: str


class Token(BaseModel):
    """JWT token response."""
    access_token: str
    token_type: str = "bearer"


class TokenData(BaseModel):
    """Data extracted from JWT."""
    user_id: Optional[int] = None
    email: Optional[str] = None


class UserResponse(BaseModel):
    """User data returned to frontend."""
    id: int
    email: str
    full_name: Optional[str]
    is_active: bool
    created_at: datetime
    webhook_token: str
    
    class Config:
        from_attributes = True


# =============================================================================
# PASSWORD UTILITIES
# =============================================================================

def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verify a password against its hash."""
    return bcrypt.checkpw(
        plain_password.encode('utf-8'),
        hashed_password.encode('utf-8')
    )


def get_password_hash(password: str) -> str:
    """Generate bcrypt hash of password."""
    salt = bcrypt.gensalt()
    return bcrypt.hashpw(password.encode('utf-8'), salt).decode('utf-8')


# =============================================================================
# JWT UTILITIES
# =============================================================================

def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    """
    Create a JWT access token.
    
    Args:
        data: Payload data to encode
        expires_delta: Token expiration time
    
    Returns:
        Encoded JWT string
    """
    to_encode = data.copy()
    
    if expires_delta:
        expire = datetime.utcnow() + expires_delta
    else:
        expire = datetime.utcnow() + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    
    to_encode.update({"exp": expire})
    encoded_jwt = jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)
    
    return encoded_jwt


def decode_token(token: str) -> Optional[TokenData]:
    """
    Decode and validate a JWT token.
    
    Args:
        token: The JWT string to decode
    
    Returns:
        TokenData if valid, None otherwise
    """
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        user_id: int = payload.get("sub")
        email: str = payload.get("email")
        
        if user_id is None:
            return None
        
        return TokenData(user_id=user_id, email=email)
    
    except JWTError:
        return None


# =============================================================================
# DEPENDENCIES
# =============================================================================

async def get_current_user_optional(
    request: Request,
    token: Optional[str] = Depends(oauth2_scheme),
    session: Session = Depends(get_sync_session)
) -> Optional[User]:
    """
    Get current user if authenticated (optional).
    
    Checks both Authorization header and cookies.
    Returns None if not authenticated.
    """
    # Try Authorization header first
    if not token:
        # Try cookie
        token = request.cookies.get("access_token")
        if token and token.startswith("Bearer "):
            token = token[7:]
    
    if not token:
        return None
    
    token_data = decode_token(token)
    if token_data is None:
        return None
    
    user = UserCRUD.get_by_id(session, token_data.user_id)
    if user is None or not user.is_active:
        return None
    
    return user


async def get_current_user(
    user: Optional[User] = Depends(get_current_user_optional)
) -> User:
    """
    Get current user (required).
    
    Raises 401 if not authenticated.
    """
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


async def require_login_redirect(
    request: Request,
    user: Optional[User] = Depends(get_current_user_optional)
) -> User:
    """
    Dependency that redirects to login if not authenticated.
    
    Use this for HTML pages that require login.
    """
    if user is None:
        # Store the intended destination
        next_url = request.url.path
        raise HTTPException(
            status_code=status.HTTP_303_SEE_OTHER,
            headers={"Location": f"/login?next={next_url}"}
        )
    return user


# =============================================================================
# ROUTER
# =============================================================================

router = APIRouter(prefix="/api/auth", tags=["Authentication"])


@router.post("/signup", response_model=UserResponse)
async def signup(
    user_data: UserCreate,
    session: Session = Depends(get_sync_session)
):
    """
    Register a new user.
    
    Creates user account and initializes default bot settings.
    """
    # Check if email already exists
    existing = UserCRUD.get_by_email(session, user_data.email)
    if existing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Email already registered"
        )
    
    # Create user
    hashed_password = get_password_hash(user_data.password)
    user = UserCRUD.create(
        session,
        email=user_data.email,
        hashed_password=hashed_password,
        full_name=user_data.full_name
    )
    
    # Initialize empty bot settings
    BotSettingsCRUD.create_or_update(
        session,
        user_id=user.id,
        ib_username="",
        ib_password="",
        trading_mode="paper"
    )
    
    return user


@router.post("/login", response_model=Token)
async def login(
    response: Response,
    form_data: OAuth2PasswordRequestForm = Depends(),
    session: Session = Depends(get_sync_session)
):
    """
    Login and receive JWT token.
    
    Token is returned in response body AND set as HTTP-only cookie.
    """
    # Find user
    user = UserCRUD.get_by_email(session, form_data.username)
    
    if not user or not verify_password(form_data.password, user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account is deactivated"
        )
    
    # Update last login
    UserCRUD.update_last_login(session, user)
    
    # Create token
    access_token = create_access_token(
        data={"sub": user.id, "email": user.email}
    )
    
    # Set cookie (for HTML pages)
    response.set_cookie(
        key="access_token",
        value=f"Bearer {access_token}",
        httponly=True,
        max_age=ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        samesite="lax"
    )
    
    return Token(access_token=access_token)


@router.post("/logout")
async def logout(response: Response):
    """
    Logout by clearing the auth cookie.
    """
    response.delete_cookie("access_token")
    return {"message": "Logged out successfully"}


@router.get("/me", response_model=UserResponse)
async def get_me(current_user: User = Depends(get_current_user)):
    """
    Get current user information.
    """
    return current_user


# =============================================================================
# FORM-BASED LOGIN (for HTML pages)
# =============================================================================

@router.post("/login-form")
async def login_form(
    request: Request,
    response: Response,
    session: Session = Depends(get_sync_session)
):
    """
    Form-based login that redirects to dashboard.
    
    Used by the HTML login page.
    """
    form = await request.form()
    email = form.get("email")
    password = form.get("password")
    next_url = form.get("next", "/dashboard")
    
    # Validate
    user = UserCRUD.get_by_email(session, email)
    
    if not user or not verify_password(password, user.hashed_password):
        # Redirect back to login with error
        return RedirectResponse(
            url=f"/login?error=Invalid%20credentials&next={next_url}",
            status_code=status.HTTP_303_SEE_OTHER
        )
    
    if not user.is_active:
        return RedirectResponse(
            url=f"/login?error=Account%20deactivated",
            status_code=status.HTTP_303_SEE_OTHER
        )
    
    # Update last login
    UserCRUD.update_last_login(session, user)
    
    # Create token and set cookie
    access_token = create_access_token(
        data={"sub": user.id, "email": user.email}
    )
    
    redirect = RedirectResponse(
        url=next_url,
        status_code=status.HTTP_303_SEE_OTHER
    )
    redirect.set_cookie(
        key="access_token",
        value=f"Bearer {access_token}",
        httponly=True,
        max_age=ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        samesite="lax"
    )
    
    return redirect


@router.post("/signup-form")
async def signup_form(
    request: Request,
    session: Session = Depends(get_sync_session)
):
    """
    Form-based signup that redirects to login.
    """
    form = await request.form()
    email = form.get("email")
    password = form.get("password")
    full_name = form.get("full_name", "")
    
    # Check if exists
    if UserCRUD.get_by_email(session, email):
        return RedirectResponse(
            url="/login?error=Email%20already%20registered&tab=signup",
            status_code=status.HTTP_303_SEE_OTHER
        )
    
    # Create user
    hashed_password = get_password_hash(password)
    user = UserCRUD.create(
        session,
        email=email,
        hashed_password=hashed_password,
        full_name=full_name if full_name else None
    )
    
    # Initialize bot settings
    BotSettingsCRUD.create_or_update(
        session,
        user_id=user.id,
        ib_username="",
        ib_password="",
        trading_mode="paper"
    )
    
    return RedirectResponse(
        url="/login?message=Account%20created%20successfully",
        status_code=status.HTTP_303_SEE_OTHER
    )

