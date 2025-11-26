#!/usr/bin/env python3
"""
==============================================================================
TV2IBKR Trading Bridge - Run Script
==============================================================================
Start the application with: python run.py

For production, use:
    uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 4

For development with auto-reload:
    uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
==============================================================================
"""

import uvicorn

# Configuration
HOST = "127.0.0.1"
PORT = 8000
RELOAD = True  # Set to False in production
LOG_LEVEL = "info"

if __name__ == "__main__":
    print("\n" + "=" * 60)
    print("🚀 TV2IBKR Trading Bridge")
    print("=" * 60)
    print(f"Starting server at http://{HOST}:{PORT}")
    print("Press Ctrl+C to stop")
    print("=" * 60 + "\n")
    
    uvicorn.run(
        "app.main:app",
        host=HOST,
        port=PORT,
        reload=RELOAD,
        log_level=LOG_LEVEL
    )

