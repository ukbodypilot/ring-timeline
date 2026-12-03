#!/usr/bin/env python3
"""One-time Ring login for ring-timeline. Run it in a real terminal (it asks for input):

    .venv/bin/python -I auth.py [--data DIR]

Asks for your Ring email, password (hidden) and the 2FA code. Only the resulting OAuth token is saved
(DATA/token.json, mode 600); the password is never stored. In the Ring app this login appears under
Control Center -> Authorized Client Devices, named after `user_agent` in config.json.
"""
import argparse
import asyncio
import getpass
import json
import os
import sys
import uuid
from pathlib import Path

from ring_doorbell import Auth, Requires2FAError

HERE = Path(__file__).resolve().parent
DEFAULT_UA = "ring-timeline/1.0"


async def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--data", default=str(HERE / "data"))
    a = ap.parse_args()
    data = Path(a.data).expanduser()
    data.mkdir(parents=True, exist_ok=True)
    os.chmod(data, 0o700)
    token, hwid_file, cfg_file = data / "token.json", data / "hardware_id", data / "config.json"
    ua = DEFAULT_UA
    if cfg_file.exists():
        ua = json.loads(cfg_file.read_text()).get("user_agent") or DEFAULT_UA
    if not hwid_file.exists():
        hwid_file.write_text(str(uuid.uuid4()))
    hwid = hwid_file.read_text().strip()

    def save(tok):
        tmp = token.with_suffix(".tmp")
        tmp.write_text(json.dumps(tok))
        os.chmod(tmp, 0o600)
        os.replace(tmp, token)

    auth = Auth(ua, None, save, hardware_id=hwid)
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
    print(f"OK: token saved to {token} (login name in the Ring app: {ua})")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        sys.exit(1)
