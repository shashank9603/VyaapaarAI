# auth.py - JWT Authentication for VyaapaarAI
"""
Simple JWT authentication helpers for token generation and verification
UPDATED: Using bcrypt for secure password hashing.
"""

import os
import logging
import bcrypt  # Use bcrypt for secure hashing
from datetime import datetime, timedelta, timezone
from typing import Dict, Any, Optional

import jwt
from fastapi import HTTPException, status, Depends
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from dotenv import load_dotenv

# Load environment variables
load_dotenv()

logger = logging.getLogger(__name__)

# JWT Configuration
JWT_SECRET = os.getenv("JWT_SECRET")
if not JWT_SECRET:
    logger.critical("JWT_SECRET not set! Using insecure default.")
    JWT_SECRET = "your-secret-key-change-this-in-production"
    
JWT_ALGORITHM = "HS256"
JWT_EXPIRY_HOURS = int(os.getenv("JWT_EXPIRY_HOURS", "12"))

# Security
security = HTTPBearer()

def create_token(payload: Dict[str, Any], expiry_hours: int = JWT_EXPIRY_HOURS) -> str:
    """
    Create a JWT token with the given payload
    
    Args:
        payload: Dictionary to encode in the token
        expiry_hours: Token expiry time in hours
        
    Returns:
        JWT token string
    """
    try:
        # Add standard claims
        now = datetime.now(timezone.utc)
        payload.update({
            "iat": now,  # Issued at
            "exp": now + timedelta(hours=expiry_hours),  # Expiry
            "iss": "vyaapaarai"  # Issuer
        })
        
        token = jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)
        logger.info(f"Created JWT token for user: {payload.get('username', 'unknown')}")
        return token
        
    except Exception as e:
        logger.error(f"Error creating JWT token: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Error creating authentication token"
        )

def decode_token(token: str) -> Dict[str, Any]:
    """
    Decode and validate a JWT token
    
    Args:
        token: JWT token string to decode
        
    Returns:
        Decoded payload dictionary
        
    Raises:
        HTTPException: If token is invalid or expired
    """
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
        
        # Validate token hasn't expired
        exp_timestamp = payload.get("exp")
        if exp_timestamp:
            exp_datetime = datetime.fromtimestamp(exp_timestamp, timezone.utc)
            if datetime.now(timezone.utc) > exp_datetime:
                logger.warning(f"Expired token for user: {payload.get('username', 'unknown')}")
                raise jwt.ExpiredSignatureError("Token has expired")
        
        # Check if token is blacklisted
        if is_token_blacklisted(token):
             logger.warning(f"Blacklisted token used by: {payload.get('username', 'unknown')}")
             raise jwt.InvalidTokenError("Token has been blacklisted")
            
        logger.info(f"Successfully decoded token for user: {payload.get('username', 'unknown')}")
        return payload
        
    except jwt.ExpiredSignatureError:
        logger.warning("JWT token expired")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token has expired",
            headers={"WWW-Authenticate": "Bearer"}
        )
    except jwt.InvalidTokenError as e:
        logger.warning(f"Invalid JWT token: {e}")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Invalid authentication token: {e}",
            headers={"WWW-Authenticate": "Bearer"}
        )
    except Exception as e:
        logger.error(f"Unexpected error decoding token: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication failed",
            headers={"WWW-Authenticate": "Bearer"}
        )

def verify_token(credentials: HTTPAuthorizationCredentials = Depends(security)) -> Dict[str, Any]:
    """
    FastAPI dependency to verify JWT token from Authorization header
    
    Args:
        credentials: HTTP Authorization credentials
        
    Returns:
        Decoded token payload
        
    Raises:
        HTTPException: If token is missing or invalid
    """
    if not credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Bearer"}
        )
    
    token = credentials.credentials
    return decode_token(token)

def get_current_user(payload: Dict[str, Any] = Depends(verify_token)) -> Dict[str, Any]:
    """
    FastAPI dependency to get current user info from token
    
    Args:
        payload: Decoded token payload
        
    Returns:
        User information dictionary
    """
    username = payload.get("username")
    if not username:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token: no username found"
        )
    
    return {
        "username": username,
        "role": payload.get("role"),
        "issued_at": payload.get("iat"),
        "expires_at": payload.get("exp")
    }

# Token blacklist (in production, use Redis or database)
_token_blacklist = set()
# WARNING: This in-memory blacklist will NOT work correctly with multiple
# Uvicorn workers. Each worker will have its own separate blacklist.
# For production, this MUST be moved to a shared store like Redis or MongoDB.

def blacklist_token(token: str) -> None:
    """
    Add token to blacklist (for logout functionality)
    
    Args:
        token: Token to blacklist
    """
    _token_blacklist.add(token)
    logger.info("Token added to in-memory blacklist")

def is_token_blacklisted(token: str) -> bool:
    """
    Check if token is blacklisted
    
    Args:
        token: Token to check
        
    Returns:
        True if token is blacklisted, False otherwise
    """
    return token in _token_blacklist

# --- Secure Password Hashing ---

def hash_password(password: str) -> str:
    """
    Hash a password using bcrypt.
    
    Args:
        password: Plain text password
        
    Returns:
        Hashed password as a string
    """
    try:
        # Encode password to bytes
        password_bytes = password.encode('utf-8')
        # Generate salt and hash
        salt = bcrypt.gensalt()
        hashed_bytes = bcrypt.hashpw(password_bytes, salt)
        # Decode back to string for storage
        return hashed_bytes.decode('utf-8')
    except Exception as e:
        logger.error(f"Error hashing password: {e}")
        raise

def verify_password(password: str, hashed_password: str) -> bool:
    """
    Verify a password against its bcrypt hash
    
    Args:
        password: Plain text password
        hashed_password: Hashed password to verify against
        
    Returns:
        True if password matches, False otherwise
    """
    try:
        password_bytes = password.encode('utf-8')
        hashed_password_bytes = hashed_password.encode('utf-8')
        
        # bcrypt.checkpw handles salt extraction and comparison
        return bcrypt.checkpw(password_bytes, hashed_password_bytes)
    except Exception as e:
        logger.warning(f"Error verifying password: {e}")
        return False

# Example usage and testing functions
if __name__ == "__main__":
    # Example usage
    print("VyaapaarAI Authentication Module")
    print("================================")
    
    # Test password hashing
    plain_pass = "admin123"
    hashed_pass = hash_password(plain_pass)
    print(f"Plain text: {plain_pass}")
    print(f"Hashed: {hashed_pass}")
    print(f"Verification (correct): {verify_password(plain_pass, hashed_pass)}")
    print(f"Verification (wrong):   {verify_password('wrongpass', hashed_pass)}")
    
    # Create a test token
    test_payload = {"username": "testuser", "role": "merchant"}
    token = create_token(test_payload)
    print(f"\nCreated token: {token[:50]}...")
    
    # Decode the token
    decoded = decode_token(token)
    print(f"Decoded payload: {decoded}")

