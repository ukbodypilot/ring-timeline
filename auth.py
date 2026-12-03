#!/usr/bin/env python3
"""One-time Ring login for the Ring timeline. Run in a real terminal:

    ~/ring-timeline/.venv/bin/python -I ~/ring-timeline/auth.py

Prompts for email, password (hidden) and the 2FA code. Only the resulting
OAuth token is saved (token.json, mode 600) -- the password is never stored.
Shows up in the Ring app's Control Center as its own device ("ring-spike": the name is kept so the existing login stays valid).
"""
import asyncio
import getpass
import json
import os
import uuid
from pathlib import Path

from ring_doorbell import Auth, Requires2FAError

HERE = Path(__file__).resolve().parent
TOKEN = HERE / "data" / "token.json"
HWID = HERE / "data" / "hardware_id"
UA = "ring-spike/0.1"


def save_token(tok):
    TOKEN.write_text(json.dumps(tok))
    os.chmod(TOKEN, 0o600)


def hardware_id():
    if not HWID.exists():
        HWID.write_text(str(uuid.uuid4()))
    return HWID.read_text().strip()


async def main():
    auth = Auth(UA, None, save_token, hardware_id=hardware_id())
    user = input("Ring email: ").strip()
    pw = getpass.getpass("Ring password (hidden): ")
    try:
        await auth.async_fetch_token(user, pw)
    except Requires2FAError:
        code = input("2FA code (SMS/email/app): ").strip()
        await auth.async_fetch_token(user, pw, code)
    finally:
        pw = None
    await auth.async_close()
    print(f"OK - token saved to {TOKEN}")


if __name__ == "__main__":
    asyncio.run(main())
