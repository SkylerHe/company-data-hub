"""Small helpers shared by the scrapers and the IB account tools (one copy each).

load_env()            .env -> os.environ (existing environment variables win)
setup_sec_identity()  SEC EDGAR User-Agent from SEC_IDENTITY
gateway_reachable()   is the IB Gateway API port open? (no data requests)
connect_ib()          ib_insync connection with the repo's conventions
"""
import os
import socket
import sys
from pathlib import Path

ENV_FILE = Path(__file__).parent / ".env"

IB_HOST = "127.0.0.1"
IB_PORT = int(os.environ.get("IB_PORT", "4001"))   # IB Gateway: 4001 live, 4002 paper


def load_env(path=ENV_FILE):
    """Load KEY=VALUE lines from .env; variables already set in the environment win."""
    if not os.path.exists(path):
        return
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            os.environ.setdefault(k.strip(), v.strip().strip("'\""))


def setup_sec_identity():
    """Configure the SEC EDGAR User-Agent (required by the SEC API)."""
    from edgar import set_identity
    identity = os.getenv("SEC_IDENTITY", "CompanyDataHub research@example.com")
    set_identity(identity)
    return identity


def gateway_reachable(port=None, timeout=4):
    """(ok, message). Tells 'Gateway not running' (port closed) apart from a Gateway that
    is up but not answering data requests, which only shows up later as a connect() timeout."""
    port = port or IB_PORT
    try:
        socket.create_connection((IB_HOST, port), timeout=timeout).close()
        return True, f"port {port} is open"
    except OSError as e:
        return False, f"port {port} unreachable ({type(e).__name__})"


def connect_ib(client_id, timeout=10, readonly=True, exit_on_fail=True, port=None):
    """Connect to IB Gateway/TWS, read-only by default (nothing in this repo places orders).
    Returns an IB handle, or None (exit_on_fail=False)."""
    from ib_insync import IB
    port = port or IB_PORT
    ok, why = gateway_reachable(port)
    ib = IB()
    if ok:
        try:
            ib.connect(IB_HOST, port, clientId=client_id, timeout=timeout, readonly=readonly)
            print(f"✓ Connected to IBKR at {IB_HOST}:{port} (clientId {client_id})")
            return ib
        except Exception as e:                  # handshake timeout = Gateway up but stuck
            why = f"connect failed: {type(e).__name__} {e} - restart/log in to IB Gateway"
            ib.disconnect()
    print(f"✗ IB Gateway: {why}")
    if exit_on_fail:
        sys.exit(1)
    return None
