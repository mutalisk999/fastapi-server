#!/usr/bin/env python
# encoding: utf-8
from typing import Optional
from fastapi import APIRouter, HTTPException, Request, Depends
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from services.auth_service import auth_service
from utils.rate_limit import rate_limit
from utils.schemas import LoginRequest, RefreshTokenRequest

auth_router = APIRouter()
security = HTTPBearer(auto_error=False)


@auth_router.post("/login")
@rate_limit(max_requests=5, window_seconds=60)
async def login(request: Request, login_data: LoginRequest):
    """User login"""
    try:
        token_info = auth_service.login(login_data.username, login_data.password)
        return token_info
    except ValueError as e:
        raise HTTPException(status_code=401, detail=str(e))
    except RuntimeError:
        raise HTTPException(status_code=500, detail="Service configuration error")
    except Exception:
        raise HTTPException(status_code=500, detail="Internal server error")


@auth_router.post("/refresh")
@rate_limit(max_requests=10, window_seconds=60)
async def refresh_token(request: Request, token_data: RefreshTokenRequest):
    """Refresh token"""
    try:
        new_token_info = auth_service.refresh_token(token_data.token)
        return new_token_info
    except ValueError as e:
        raise HTTPException(status_code=401, detail=str(e))
    except RuntimeError:
        raise HTTPException(status_code=500, detail="Service configuration error")
    except Exception:
        raise HTTPException(status_code=500, detail="Internal server error")


@auth_router.post("/logout")
@rate_limit(max_requests=10, window_seconds=60)
async def logout(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
):
    """Logout - revoke token"""
    if credentials is None:
        raise HTTPException(status_code=401, detail="Not authenticated")
    try:
        token = credentials.credentials
        auth_service.logout(token)
        return {"message": "Successfully logged out"}
    except Exception:
        raise HTTPException(status_code=500, detail="Internal server error")
