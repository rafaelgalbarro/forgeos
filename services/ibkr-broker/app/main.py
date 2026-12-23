from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
import socket
import subprocess
import sqlite3
import sys
import threading
import time
import uuid
from contextlib import asynccontextmanager
from decimal import Decimal, ROUND_DOWN
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

log = logging.getLogger("ibkr-broker")
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)

from fastapi import Body, Depends, FastAPI, Header, HTTPException

# Prefer official IBKR TWS API pythonclient when available.
# Set IBKR_TWS_API_PYTHONPATH to e.g. C:\\TWS API\\source\\pythonclient
# so ibapi is imported from the official desktop installation.
official_api_path = os.getenv("IBKR_TWS_API_PYTHONPATH", "").strip()
if not official_api_path:
    # Default install location of scripts/install-ibkr-tws-pythonclient.sh
    _default_official = Path(__file__).resolve().parents[1] / "tws-api" / "pythonclient"
    if (_default_official / "ibapi").is_dir():
        official_api_path = str(_default_official)
if official_api_path and Path(official_api_path).exists():
    if official_api_path not in sys.path:
        sys.path.insert(0, official_api_path)

from ibapi.client import EClient
from ibapi.contract import Contract
from ibapi.order import Order
from ibapi.scanner import ScannerSubscription
from ibapi.wrapper import EWrapper

MIN_FRACTIONAL_API_VERSION = 163


def _resolve_ibapi_info() -> dict[str, Any]:
    import ibapi

    path = Path(getattr(ibapi, "__file__", "") or "").resolve()
    server_version = 0
    try:
        from ibapi import client as ibapi_client

        server_version = int(getattr(ibapi_client, "SERVER_VERSION", 0) or 0)
    except Exception:
        pass
    if not server_version:
        # ibapi has no client.SERVER_VERSION; the highest API version it speaks is MAX_CLIENT_VER.
        try:
            from ibapi import server_versions as ibapi_sv

            server_version = int(getattr(ibapi_sv, "MAX_CLIENT_VER", 0) or 0)
        except Exception:
            pass
    official_root = Path(official_api_path).resolve() if official_api_path else None
    from_official = bool(
        official_root
        and official_root.exists()
        and str(path).startswith(str(official_root)),
    )
    return {
        "path": str(path),
        "server_version": server_version,
        "fractional_orders_supported": server_version >= MIN_FRACTIONAL_API_VERSION,
        "from_official_path": from_official,
    }


IBAPI_INFO = _resolve_ibapi_info()
log.info(
    "ibapi path=%s SERVER_VERSION=%s fractional_ok=%s official_path=%s",
    IBAPI_INFO["path"],
    IBAPI_INFO["server_version"],
    IBAPI_INFO["fractional_orders_supported"],
    IBAPI_INFO["from_official_path"],
)

try:
    from .order_ids import allocate_consecutive_order_ids
    from .order_send_brakes import assert_order_send_allowed, record_place_no_ack
    from .price_ticks import normalize_bracket_prices, round_price
except ImportError:  # pragma: no cover — uvicorn without package root
    from order_ids import allocate_consecutive_order_ids
    from order_send_brakes import assert_order_send_allowed, record_place_no_ack
    from price_ticks import normalize_bracket_prices, round_price
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

# ForgeOS supervised live trading universe (Starter IBKR allowlist when live mode is off).
DEFAULT_ALLOWED_SYMBOLS = (
    "SPY,QQQ,IWM,TLT,ARKK,AAPL,MSFT,NVDA,TSLA,AMZN,GOOGL,META,"
    "EZU,VGK,ASML,SAP,SHOP,SHEL,BP,"
    "EWJ,FXI,EWY,BABA,NIO,TSM,"
    "MELI,GRAB,DLO,IBN,"
    "IBIT,FETH"
)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")
    app_env: str = "development"
    internal_api_key: str = Field(min_length=24)
    approval_secret: str = Field(min_length=24)
    ibkr_host: str = "127.0.0.1"
    ibkr_port: int = 7497
    ibkr_client_id: int = 41
    ibkr_account_id: str = ""
    ibkr_account_ids: str = ""
    # EUR local equities (BME/IBIS/AEB/SBF/BVME) must use the EUR cash account.
    ibkr_eur_stocks_account_id: str = ""
    ibkr_connect_timeout_seconds: int = 12
    ibkr_read_only: bool = True
    live_trading_enabled: bool = False
    proposal_ttl_seconds: int = 600
    max_order_notional: float = 250
    max_order_quantity: float = 2
    allowed_symbols: str = DEFAULT_ALLOWED_SYMBOLS
    allowed_currencies: str = "EUR,USD"
    allowed_exchanges: str = "SMART,PAXOS"
    database_path: str = "./forgeos_ibkr.sqlite3"
    allow_outside_rth: bool = False
    forex_enabled: bool = False
    forex_max_spread_pips: float = 3
    forex_max_positions: int = 3
    forex_risk_pct: float = 2
    forex_stop_pips: float = 20
    forex_tp_pips: float = 40
    forex_min_confidence: float = 0.75
    forex_min_units: float = 25_000
    forex_allowed_pairs: str = "EURUSD,GBPUSD,USDJPY,USDCHF,AUDUSD,USDCAD,EURGBP,EURJPY,GBPJPY"
    max_forex_order_units: float = 25_000

    def csv_set(self, value: str) -> set[str]:
        return {item.strip().upper() for item in value.split(",") if item.strip()}

    def configured_account_ids(self) -> list[str]:
        """Primary IBKR_ACCOUNT_ID first, then IBKR_ACCOUNT_IDS extras."""
        ids: list[str] = []
        for raw in (self.ibkr_account_id, *self.ibkr_account_ids.split(",")):
            account = raw.strip()
            if account and account not in ids:
                ids.append(account)
        return ids

    def default_account_id(self, managed: list[str] | None = None) -> str:
        if self.ibkr_account_id.strip():
            return self.ibkr_account_id.strip()
        configured = self.configured_account_ids()
        if configured:
            return configured[0]
        if managed:
            return managed[0]
        return ""


settings = Settings()


def apply_order_legacy_attr_compat(order: Order) -> None:
    """IBKR 10268: empty strings for eTradeOnly/firmQuoteOnly are rejected — use False."""
    order.eTradeOnly = False
    order.firmQuoteOnly = False
    order.nbboPriceCap = ""


# Back-compat alias
apply_whatif_legacy_attr_compat = apply_order_legacy_attr_compat


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def db() -> sqlite3.Connection:
    connection = sqlite3.connect(settings.database_path)
    connection.row_factory = sqlite3.Row
    return connection


def init_db() -> None:
    Path(settings.database_path).parent.mkdir(parents=True, exist_ok=True)
    with db() as connection:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS proposals (
                id TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                payload TEXT NOT NULL,
                risk_checks TEXT NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                approved_at TEXT,
                approval_nonce TEXT,
                executed_at TEXT,
                ibkr_order_id INTEGER
            );
            CREATE TABLE IF NOT EXISTS audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type TEXT NOT NULL,
                entity_id TEXT,
                payload TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS control_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """
        )
        cols = {row[1] for row in connection.execute("PRAGMA table_info(proposals)").fetchall()}
        if "ibkr_status" not in cols:
            connection.execute("ALTER TABLE proposals ADD COLUMN ibkr_status TEXT")
        if "ibkr_perm_id" not in cols:
            connection.execute("ALTER TABLE proposals ADD COLUMN ibkr_perm_id INTEGER")
        if "reject_reason" not in cols:
            connection.execute("ALTER TABLE proposals ADD COLUMN reject_reason TEXT")
        connection.execute(
            "INSERT OR IGNORE INTO control_state(key,value,updated_at) VALUES('emergency_stop','false',?)",
            (utcnow().isoformat(),),
        )


# Max wait for any IBKR callback (account, positions, quotes, contract details).
IBKR_WAIT_TIMEOUT_SEC = 5.0
# Tick-size info (minTick / marketRuleIds / rule increments) cache lifetime.
TICK_CACHE_TTL_SEC = 24 * 3600
# Market-data / subscription errors — unblock waiters immediately (do not spin).
IBKR_FAST_FAIL_CODES = {
    10089, 354, 10167, 10197, 162, 200, 366, 420, 10168,
}
# Hard IBKR reject / no-permission / cancel codes — never treat as EXECUTED.
IBKR_ORDER_REJECT_CODES = {
    103, 107, 109, 110, 201, 202, 203, 321, 322, 387, 388, 460,
    10147, 10148, 10243, 10250, 10268, 10269, 10270,
}
IBKR_ACCEPTED_STATUSES = {"Submitted", "PreSubmitted", "Filled"}
IBKR_REJECTED_STATUSES = {"NO_ACK", "Inactive", "Cancelled", "ApiCancelled", "PendingCancel"}


class OrderRejectedError(RuntimeError):
    """IBKR rejected or never acknowledged the order — must not mark EXECUTED."""

    def __init__(self, code: int | None, message: str, *, ibkr_status: str, order_id: int | None = None, perm_id: int = 0):
        self.code = code
        self.ibkr_message = message
        self.ibkr_status = ibkr_status
        self.order_id = order_id
        self.perm_id = perm_id
        label = f"{code} {message}" if code is not None else message
        super().__init__(f"ORDER_REJECTED: {label}")

    @property
    def reject_reason(self) -> str:
        """Persistable IBKR code + message (e.g. '460 No trading permissions'), never bare NO_ACK."""
        msg = (self.ibkr_message or "").strip() or self.ibkr_status or "rejected"
        if self.code is not None:
            code_prefix = f"{self.code} "
            if msg.startswith(code_prefix):
                return msg
            # Avoid "460 IBKR status=NO_ACK" — prefer real error text when present
            if msg.upper().startswith("IBKR STATUS=") and self.ibkr_status:
                return f"{self.code} {msg}"
            return f"{self.code} {msg}"
        if self.ibkr_status and self.ibkr_status.upper() not in {"", "NO_ACK"}:
            if msg.upper().startswith("IBKR STATUS="):
                return msg
            return f"{self.ibkr_status}: {msg}" if msg else self.ibkr_status
        return msg


def assert_place_ack_accepted(ibkr_client: "IBKRClient", order_id: int) -> dict[str, Any]:
    """Validate placeOrder ack — raises OrderRejectedError unless Submitted/PreSubmitted/Filled + permId>0."""
    errors = ibkr_client.place_ack_errors.get(order_id, [])
    status = ibkr_client.place_ack_status.get(order_id, "NO_ACK")
    try:
        perm_id = int(ibkr_client.place_ack_perm_id.get(order_id, 0) or 0)
    except (TypeError, ValueError):
        perm_id = 0

    reject_err = next(
        (err for err in errors if int(err.get("code", 0)) in IBKR_ORDER_REJECT_CODES),
        None,
    )
    if reject_err is not None:
        raise OrderRejectedError(
            int(reject_err.get("code", 0)),
            str(reject_err.get("message") or "rejected"),
            ibkr_status=status,
            order_id=order_id,
            perm_id=perm_id,
        )

    if status in IBKR_REJECTED_STATUSES or status not in IBKR_ACCEPTED_STATUSES:
        # Prefer real IBKR error code/message over generic "NO_ACK"
        fallback = errors[-1] if errors else None
        if fallback is not None:
            try:
                code_int = int(fallback.get("code", 0))
            except (TypeError, ValueError):
                code_int = 0
            raise OrderRejectedError(
                code_int if code_int > 0 else None,
                str(fallback.get("message") or f"IBKR status={status}"),
                ibkr_status=status,
                order_id=order_id,
                perm_id=perm_id,
            )
        raise OrderRejectedError(
            None,
            f"IBKR status={status} (not Submitted/PreSubmitted/Filled)",
            ibkr_status=status,
            order_id=order_id,
            perm_id=perm_id,
        )

    if perm_id <= 0:
        raise OrderRejectedError(
            None,
            f"IBKR status={status} but permId missing/0 — order not accepted",
            ibkr_status=status,
            order_id=order_id,
            perm_id=0,
        )

    return {"status": status, "permId": perm_id, "orderId": order_id, "errors": errors}


def audit(event_type: str, entity_id: str | None, payload: dict[str, Any]) -> None:
    with db() as connection:
        connection.execute(
            "INSERT INTO audit_log(event_type,entity_id,payload,created_at) VALUES(?,?,?,?)",
            (event_type, entity_id, json.dumps(payload, ensure_ascii=False), utcnow().isoformat()),
        )


def emergency_stop() -> bool:
    with db() as connection:
        row = connection.execute("SELECT value FROM control_state WHERE key='emergency_stop'").fetchone()
        return bool(row and row["value"] == "true")


class ProposalCreate(BaseModel):
    symbol: str = Field(min_length=1, max_length=20)
    side: Literal["BUY", "SELL"]
    quantity: float = Field(gt=0)
    order_type: Literal["LMT", "MKT"] = "LMT"
    limit_price: float = Field(gt=0)
    sec_type: str = Field(default="STK", min_length=1, max_length=10)
    currency: str = Field(default="USD", min_length=3, max_length=3)
    exchange: str = Field(default="SMART", min_length=1, max_length=20)
    primary_exchange: str | None = None
    rationale: str = Field(min_length=10, max_length=4000)
    strategy_id: str = "manual-supervised"
    outside_rth: bool = False
    account: str | None = None
    tif: Literal["DAY", "GTC"] | None = None
    stop_loss: float | None = None
    take_profit: float | None = None
    bracket: bool = False
    fractional: bool = False
    cash_qty_usd: float | None = Field(default=None, gt=0)


class DecisionRequest(BaseModel):
    decision: Literal["APPROVE", "REJECT"]
    confirmation_phrase: str


class ExecuteRequest(BaseModel):
    approval_token: str
    confirmation_phrase: str
    skip_contract_details: bool = False


class IBKRClient(EWrapper, EClient):
    def __init__(self) -> None:
        EWrapper.__init__(self)
        EClient.__init__(self, self)
        self.next_order_id: int | None = None
        self.accounts: list[str] = []
        self.errors: list[dict[str, Any]] = []
        self.account_data: dict[str, dict[str, Any]] = {}
        self.positions_data: list[dict[str, Any]] = []
        self.orders_data: list[dict[str, Any]] = []
        self.ledger_done = threading.Event()
        self.ledger_rows = 0
        self.ledger_tags: list[str] = []
        self.updates_tags: set[str] = set()
        self.account_done = threading.Event()
        self._account_lock = threading.Lock()
        self._acct_update_done: dict[str, threading.Event] = {}
        self.positions_done = threading.Event()
        self.orders_done = threading.Event()
        self.history_done = threading.Event()
        self.history_bars: dict[int, list[dict[str, Any]]] = {}
        self.history_meta: dict[str, Any] = {}
        self.reader_thread: threading.Thread | None = None
        self._history_lock = threading.Lock()
        self.contract_details_data: dict[int, Any] = {}
        self.contract_details_done: dict[int, threading.Event] = {}
        self.market_rules_data: dict[int, list[dict[str, float]]] = {}
        self.market_rules_done: dict[int, threading.Event] = {}
        # conId -> (fetched_at, minTick, marketRuleIds); rule_id -> (fetched_at, increments)
        self._tick_info_cache: dict[int, tuple[float, Any, str]] = {}
        self._market_rule_cache: dict[int, tuple[float, list[dict[str, float]]]] = {}
        # bracket child order id -> parent order id (route child errors to parent ack)
        self._bracket_child_parent: dict[int, int] = {}
        self.place_ack_events: dict[int, threading.Event] = {}
        self.place_ack_status: dict[int, str] = {}
        self.place_ack_errors: dict[int, list[dict[str, Any]]] = {}
        self.place_ack_perm_id: dict[int, int] = {}
        self.order_context: dict[int, dict[str, Any]] = {}
        self.tick_data: dict[int, dict[str, Any]] = {}
        self.tick_done: dict[int, threading.Event] = {}
        self._tick_lock = threading.Lock()
        self._order_id_lock = threading.Lock()
        self._pending_next_id_event: threading.Event | None = None
        self.presubmitted_seen_at: dict[int, float] = {}
        self._forex_req_seq = 9300
        self._quote_req_seq = 9600
        self._scanner_req_seq = 9700
        self.scanner_data: dict[int, list[dict[str, Any]]] = {}
        self.scanner_done: dict[int, threading.Event] = {}
        self._scanner_lock = threading.Lock()

    def nextValidId(self, orderId: int) -> None:
        log.info("nextValidId=%s (connection ready)", orderId)
        self.next_order_id = int(orderId)
        pending = self._pending_next_id_event
        if pending is not None:
            pending.set()

    def _allocate_order_id(self) -> int:
        """Always request a fresh nextValidId from TWS before placeOrder — never reuse."""
        self.ensure_connected()
        event = threading.Event()
        self._pending_next_id_event = event
        try:
            self.reqIds(-1)
            if not event.wait(timeout=15.0):
                raise RuntimeError("Timeout esperando nextValidId() antes de placeOrder")
            if self.next_order_id is None:
                raise RuntimeError("No existe un identificador de orden válido (nextValidId)")
            order_id = int(self.next_order_id)
            # Local bump until the next reqIds; never reuses the just-allocated id.
            self.next_order_id = order_id + 1
            log.info("Allocated fresh orderId=%s via reqIds/nextValidId", order_id)
            return order_id
        finally:
            self._pending_next_id_event = None

    def managedAccounts(self, accountsList: str) -> None:
        from_tws = [account for account in accountsList.split(",") if account]
        configured = settings.configured_account_ids()
        self.accounts = list(dict.fromkeys([*from_tws, *configured]))

    def error(self, reqId, *args) -> None:
        """PyPI ibapi (reqId, code, msg) vs official TWS API (reqId, errorTime, code, msg, advanced)."""
        advancedOrderRejectJson = ""
        errorTime: int | None = None
        if len(args) >= 3 and isinstance(args[0], int) and isinstance(args[1], int) and isinstance(args[2], str):
            errorTime = args[0]
            errorCode = args[1]
            errorString = args[2]
            if len(args) >= 4:
                advancedOrderRejectJson = str(args[3] or "")
        elif len(args) >= 2:
            errorCode = args[0]
            errorString = args[1]
            if len(args) >= 3:
                advancedOrderRejectJson = str(args[2] or "")
        else:
            return
        entry = {
            "reqId": reqId,
            "code": errorCode,
            "message": errorString,
            "advanced": advancedOrderRejectJson,
            "errorTime": errorTime,
        }
        self.errors.append(entry)
        code = int(errorCode) if errorCode is not None else 0
        # Always log order-related errors loudly
        if isinstance(reqId, int) and reqId in self.place_ack_events:
            ctx = self.order_context.get(reqId, {})
            kind = ctx.get("kind", "ORDER")
            log.warning("%s error orderId=%s code=%s: %s %s", kind, reqId, errorCode, errorString, advancedOrderRejectJson or "")
            self.place_ack_errors.setdefault(reqId, []).append(entry)
            self.place_ack_events[reqId].set()
            parent_id = self._bracket_child_parent.get(reqId)
            if parent_id is not None and code in IBKR_ORDER_REJECT_CODES:
                parent_event = self.place_ack_events.get(parent_id)
                if parent_event is not None:
                    parent_event.set()
        elif code not in {2104, 2106, 2158, 2119}:
            # Skip noisy market-data-farm connectivity messages
            log.info("IBKR error reqId=%s code=%s: %s", reqId, errorCode, errorString)
        if isinstance(reqId, int) and reqId in self.contract_details_done:
            event = self.contract_details_done.get(reqId)
            if event:
                event.set()
        if code in {502, 504, 1100, 1101, 1102, 1300, 2110} or code in IBKR_FAST_FAIL_CODES:
            for event in list(self.contract_details_done.values()):
                event.set()
            # Unblock quote / market-data waiters immediately (e.g. 10089 subscription)
            for event in list(getattr(self, "tick_done", {}).values()):
                event.set()
            for event in list(getattr(self, "scanner_done", {}).values()):
                event.set()
            if reqId in getattr(self, "history_bars", {}):
                self.history_done.set()
            log.warning("IBKR fast-fail code=%s reqId=%s: %s", code, reqId, errorString)

    def accountSummary(self, reqId, account, tag, value, currency) -> None:
        if reqId == 9102:
            self.ledger_rows += 1
            if "CashBalance" in str(tag) and len(self.ledger_tags) < 60:
                self.ledger_tags.append(f"{str(account)[-4:]}/{tag}/{currency}")
            # $LEDGER rows repeat NetLiquidation/PnL per currency: keep only the cash balances
            cur = str(currency or "").upper()
            # IB sends "$LEDGER-CashBalance"; an aggregated "All" row must never look like an account
            name = str(tag).split("-", 1)[-1]
            if name == "CashBalance" and cur and cur != "BASE" and account in self._known_accounts():
                self.account_data.setdefault(account, {})[f"CashBalance_{cur}"] = {"value": value, "currency": cur}
            return
        self.account_data.setdefault(account, {})[tag] = {"value": value, "currency": currency}
        # Per-currency cash balances (CashBalance arrives with currency=USD/EUR)
        if tag == "CashBalance" and currency:
            self.account_data.setdefault(account, {})[f"CashBalance_{str(currency).upper()}"] = {
                "value": value,
                "currency": currency,
            }

    def accountSummaryEnd(self, reqId: int) -> None:
        if reqId == 9102:
            self.ledger_done.set()
            return
        self.account_done.set()

    def updateAccountValue(self, key, val, currency, accountName) -> None:
        if "Cash" in str(key):
            self.updates_tags.add(f"{key}/{currency}/{bool(accountName)}")
        wanted = {
            "NetLiquidation",
            "TotalCashValue",
            "AvailableFunds",
            "BuyingPower",
            "GrossPositionValue",
            "MaintMarginReq",
            "UnrealizedPnL",
            "RealizedPnL",
            "CashBalance",
        }
        if key in wanted and accountName:
            self.account_data.setdefault(accountName, {})[key] = {"value": val, "currency": currency}
            if key == "CashBalance" and currency:
                self.account_data.setdefault(accountName, {})[f"CashBalance_{str(currency).upper()}"] = {
                    "value": val,
                    "currency": currency,
                }

    def accountDownloadEnd(self, accountName: str) -> None:
        done = self._acct_update_done.get(accountName)
        if done:
            done.set()

    def position(self, account, contract, position, avgCost) -> None:
        self.positions_data.append({
            "account": account,
            "conId": contract.conId,
            "symbol": contract.symbol,
            "secType": contract.secType,
            "exchange": contract.exchange,
            "currency": contract.currency,
            "position": float(position),
            "avgCost": float(avgCost),
        })

    def positionEnd(self) -> None:
        self.positions_done.set()

    def scannerData(self, reqId, rank, contractDetails, distance, benchmark, projection, legsStr) -> None:
        contract = contractDetails.contract
        row = {
            "rank": int(rank),
            "symbol": str(getattr(contract, "symbol", "") or "").upper(),
            "secType": str(getattr(contract, "secType", "") or ""),
            "exchange": str(getattr(contract, "exchange", "") or ""),
            "currency": str(getattr(contract, "currency", "") or ""),
            "distance": str(distance or ""),
            "benchmark": str(benchmark or ""),
            "projection": str(projection or ""),
        }
        with self._scanner_lock:
            self.scanner_data.setdefault(reqId, []).append(row)

    def scannerDataEnd(self, reqId: int) -> None:
        done = self.scanner_done.get(reqId)
        if done:
            done.set()

    def orderStatus(self, orderId, status, filled, remaining, avgFillPrice, permId, parentId, lastFillPrice, clientId, whyHeld, mktCapPrice=0.0) -> None:
        ctx = self.order_context.get(orderId, {})
        kind = ctx.get("kind", "ORDER")
        level = logging.WARNING if status in ("Inactive", "Cancelled", "ApiCancelled") else logging.INFO
        log.log(
            level,
            "%s STATUS orderId=%s status=%s filled=%s remaining=%s avgFill=%.4f lastFill=%.4f permId=%s clientId=%s whyHeld=%s mktCapPrice=%s",
            kind, orderId, status, filled, remaining, avgFillPrice, lastFillPrice, permId, clientId, whyHeld, mktCapPrice,
        )
        if status == "Inactive":
            log.warning(
                "⚠ ORDER %s INACTIVE — IBKR silently rejected. Common causes: "
                "insufficient buying power, margin violation, outside market hours without outsideRth, "
                "invalid price increment, or account restrictions. Check TWS Messages window.",
                orderId,
            )
        if orderId in self.place_ack_events:
            self.place_ack_status[orderId] = status
            try:
                pid = int(permId) if permId is not None else 0
            except (TypeError, ValueError):
                pid = 0
            if pid > 0:
                self.place_ack_perm_id[orderId] = pid
            self.place_ack_events[orderId].set()
        # Track PreSubmitted age for stale cancel
        try:
            oid = int(orderId)
        except (TypeError, ValueError):
            oid = None
        if oid is not None:
            if status in ("PreSubmitted", "Submitted", "PendingSubmit"):
                self.presubmitted_seen_at.setdefault(oid, time.time())
            elif status in ("Filled", "Cancelled", "ApiCancelled", "Inactive"):
                self.presubmitted_seen_at.pop(oid, None)

    def openOrder(self, orderId, contract, order, orderState) -> None:
        warning_text = getattr(orderState, "warningText", "") or ""
        init_margin = getattr(orderState, "initMarginChange", "") or ""
        maint_margin = getattr(orderState, "maintMarginChange", "") or ""
        log.info(
            "OPEN ORDER orderId=%s %s %s %s qty=%s lmt=%s status=%s acct=%s initMargin=%s maintMargin=%s",
            orderId, order.action, contract.symbol, order.orderType,
            order.totalQuantity, order.lmtPrice, orderState.status,
            getattr(order, "account", "?"), init_margin, maint_margin,
        )
        if warning_text:
            log.warning("OPEN ORDER orderId=%s warningText: %s", orderId, warning_text)
        entry = {
            "orderId": orderId,
            "symbol": contract.symbol,
            "action": order.action,
            "orderType": order.orderType,
            "quantity": float(order.totalQuantity),
            "limitPrice": float(order.lmtPrice) if order.lmtPrice else None,
            "auxPrice": float(order.auxPrice) if getattr(order, "auxPrice", None) and float(order.auxPrice) < 1e300 else None,
            "parentId": int(getattr(order, "parentId", 0) or 0),
            "tif": getattr(order, "tif", None),
            "currency": getattr(contract, "currency", None),
            "status": orderState.status,
            "account": getattr(order, "account", None),
            "warningText": warning_text if warning_text else None,
            "initMarginChange": init_margin if init_margin else None,
            "maintMarginChange": maint_margin if maint_margin else None,
            "presubmittedAgeSec": None,
            "commission": next((c for c in (getattr(orderState, k, None) for k in ("commissionAndFees", "commission", "minCommissionAndFees", "minCommission")) if isinstance(c, (int, float)) and 0 <= c < 1e300), None),
            "commissionCurrency": getattr(orderState, "commissionAndFeesCurrency", None) or getattr(orderState, "commissionCurrency", None),
        }
        try:
            oid = int(orderId)
            if orderState.status == "PreSubmitted":
                self.presubmitted_seen_at.setdefault(oid, time.time())
            seen = self.presubmitted_seen_at.get(oid)
            if seen is not None:
                entry["presubmittedAgeSec"] = round(time.time() - seen, 1)
        except (TypeError, ValueError):
            pass
        self.orders_data.append(entry)
        if orderId in self.place_ack_events:
            self.place_ack_status[orderId] = orderState.status
            self.place_ack_events[orderId].set()

    def openOrderEnd(self) -> None:
        log.info("OPEN ORDER END — %d orders in snapshot", len(self.orders_data))
        self.orders_done.set()

    def historicalData(self, reqId, bar) -> None:
        self.history_bars.setdefault(reqId, []).append({
            "date": bar.date,
            "open": float(bar.open),
            "high": float(bar.high),
            "low": float(bar.low),
            "close": float(bar.close),
            "volume": float(bar.volume) if bar.volume is not None else None,
            "barCount": int(bar.barCount) if getattr(bar, "barCount", None) is not None else None,
            "average": float(bar.average) if getattr(bar, "average", None) is not None else None,
        })

    def historicalDataEnd(self, reqId: int, start: str, end: str) -> None:
        self.history_meta = {"reqId": reqId, "start": start, "end": end}
        self.history_done.set()

    def tickPrice(self, reqId, tickType, price, attrib) -> None:
        with self._tick_lock:
            bucket = self.tick_data.setdefault(
                reqId, {"bid": None, "ask": None, "last": None, "close": None, "volume": None, "lastSize": None}
            )
            if tickType == 1:
                bucket["bid"] = price
            elif tickType == 2:
                bucket["ask"] = price
            elif tickType == 4:
                bucket["last"] = price
            elif tickType == 9:
                bucket["close"] = price
                if bucket.get("last") is None:
                    bucket["last"] = price
            if bucket.get("bid") is not None and bucket.get("ask") is not None:
                done = self.tick_done.get(reqId)
                if done:
                    done.set()
            elif bucket.get("last") is not None:
                done = self.tick_done.get(reqId)
                if done:
                    done.set()

    def tickSize(self, reqId, tickType, size) -> None:
        with self._tick_lock:
            bucket = self.tick_data.setdefault(
                reqId, {"bid": None, "ask": None, "last": None, "close": None, "volume": None, "lastSize": None}
            )
            # 0=bidSize, 3=askSize, 5=lastSize, 8=volume
            if tickType == 5:
                bucket["lastSize"] = size
            elif tickType == 8:
                bucket["volume"] = size

    def contractDetails(self, reqId: int, contractDetails) -> None:
        bucket = self.contract_details_data.setdefault(reqId, [])
        if isinstance(bucket, list):
            bucket.append(contractDetails)
        else:
            # Migrate legacy single-value storage
            self.contract_details_data[reqId] = [bucket, contractDetails]

    def contractDetailsEnd(self, reqId: int) -> None:
        event = self.contract_details_done.get(reqId)
        if event:
            event.set()

    def marketRule(self, marketRuleId: int, priceIncrements) -> None:
        self.market_rules_data[marketRuleId] = [
            {"lowEdge": float(price_increment.lowEdge), "increment": float(price_increment.increment)}
            for price_increment in priceIncrements
        ]
        event = self.market_rules_done.get(marketRuleId)
        if event:
            event.set()

    def _tws_reachable(self, timeout_seconds: float = 0.6) -> bool:
        try:
            with socket.create_connection(
                (settings.ibkr_host, settings.ibkr_port),
                timeout=timeout_seconds,
            ):
                return True
        except OSError:
            return False

    def _reset_socket_state(self) -> None:
        """Clear half-open ibapi sockets so reconnect does not hit settimeout(None)."""
        try:
            if getattr(self, "conn", None) is not None:
                self.disconnect()
        except Exception:
            pass
        try:
            self.conn = None
        except Exception:
            pass
        self.next_order_id = None

    def connect_gateway(self) -> dict[str, Any]:
        if self.isConnected() and self.next_order_id is not None:
            return self.status()

        if not self._tws_reachable():
            self._reset_socket_state()
            raise ConnectionError(
                f"TWS/Gateway offline — nothing listening on {settings.ibkr_host}:{settings.ibkr_port}"
            )

        try:
            if not self.isConnected():
                # Avoid ibapi settimeout on a dead conn from a prior failed attempt.
                if getattr(self, "conn", None) is not None and not self.isConnected():
                    self._reset_socket_state()
                self.connect(settings.ibkr_host, settings.ibkr_port, clientId=settings.ibkr_client_id)
                self.reader_thread = threading.Thread(target=self.run, daemon=True, name="ibkr-reader")
                self.reader_thread.start()
        except Exception as exc:
            self._reset_socket_state()
            raise ConnectionError(f"IBKR connect failed: {exc}") from exc

        deadline = time.time() + settings.ibkr_connect_timeout_seconds
        while time.time() < deadline:
            if self.isConnected() and self.next_order_id is not None:
                return self.status()
            time.sleep(0.1)
        self._reset_socket_state()
        raise TimeoutError("No se recibió nextValidId desde IB Gateway")

    def ensure_connected(self) -> None:
        """Do not auto-connect — that floods TWS. Dashboard button must POST /connect."""
        if not self.isConnected() or self.next_order_id is None:
            raise ConnectionError(
                "IBKR disconnected — use dashboard «Reconectar Broker» (POST /api/ibkr/connect)"
            )

    def status(self) -> dict[str, Any]:
        reachable = self._tws_reachable()
        return {
            "connected": self.isConnected(),
            "twsReachable": reachable,
            "state": "CONNECTED" if self.isConnected() else ("TWS_OFFLINE" if not reachable else "DISCONNECTED"),
            "nextOrderIdReady": self.next_order_id is not None,
            "nextValidId": self.next_order_id,
            "managedAccounts": list(dict.fromkeys([*self.accounts, *settings.configured_account_ids()])),
            "defaultAccountId": settings.default_account_id(self.accounts),
            "configuredAccountIds": settings.configured_account_ids(),
            "recentErrors": self.errors[-10:],
            "ibkrReadOnly": settings.ibkr_read_only,
            "liveTradingEnabled": settings.live_trading_enabled,
            "host": settings.ibkr_host,
            "port": settings.ibkr_port,
        }

    def _known_accounts(self) -> list[str]:
        ids: list[str] = []
        for account in [*settings.configured_account_ids(), *self.accounts]:
            if account and account not in ids:
                ids.append(account)
        return ids

    def _fill_account_via_updates(self, account: str, timeout: float = IBKR_WAIT_TIMEOUT_SEC) -> None:
        """reqAccountUpdates for a specific account when summary 'All' omitted it."""
        done = threading.Event()
        self._acct_update_done[account] = done
        try:
            self.reqAccountUpdates(True, account)
            done.wait(timeout)
        finally:
            try:
                self.reqAccountUpdates(False, account)
            except Exception:
                pass
            self._acct_update_done.pop(account, None)

    def account_summary(self) -> dict[str, Any]:
        self.ensure_connected()
        with self._account_lock:
            self.account_data = {}
            self.account_done.clear()
            tags = "NetLiquidation,TotalCashValue,AvailableFunds,BuyingPower,GrossPositionValue,MaintMarginReq,UnrealizedPnL,RealizedPnL"
            self.reqAccountSummary(9101, "All", tags)
            if not self.account_done.wait(IBKR_WAIT_TIMEOUT_SEC):
                raise TimeoutError("Timeout leyendo cuenta")
            self.cancelAccountSummary(9101)
            # cash per currency (23/12: USD bought in the EUR account were invisible to the sizing)
            self.ledger_done.clear()
            self.ledger_rows, self.ledger_tags = 0, []
            self.reqAccountSummary(9102, "All", "$LEDGER:ALL")
            got = self.ledger_done.wait(5)
            self.cancelAccountSummary(9102)
            for account in self._known_accounts():
                tags_for = self.account_data.get(account) or {}
                if "NetLiquidation" not in tags_for and "TotalCashValue" not in tags_for:
                    self._fill_account_via_updates(account)
                # Always refresh CashBalance_USD/EUR via account updates when missing
                elif "CashBalance_USD" not in tags_for and "CashBalance_EUR" not in tags_for:
                    self._fill_account_via_updates(account)
            if not any("CashBalance_" in k for t in self.account_data.values() for k in t):
                log.warning("CASH BY CURRENCY missing: ledger end=%s rows=%s tags=%s updates=%s errors=%s",
                            got, self.ledger_rows, self.ledger_tags, sorted(self.updates_tags)[:60], self.errors[-3:])
            return self.account_data

    def positions(self) -> list[dict[str, Any]]:
        self.ensure_connected()
        self.positions_data = []
        self.positions_done.clear()
        self.reqPositions()
        if not self.positions_done.wait(IBKR_WAIT_TIMEOUT_SEC):
            raise TimeoutError("Timeout leyendo posiciones")
        self.cancelPositions()
        return self.positions_data

    def market_scanner(self, scan_code: str = "TOP_PERC_GAIN", limit: int = 50) -> list[dict[str, Any]]:
        """
        IBKR market scanner via reqScannerSubscription.
        scan_code: TOP_PERC_GAIN | TOP_PERC_LOSE | MOST_ACTIVE | HIGH_VS_52_WK_HL | HOT_BY_VOLUME
        """
        self.ensure_connected()
        code = (scan_code or "TOP_PERC_GAIN").upper().strip()
        allowed = {
            "TOP_PERC_GAIN",
            "TOP_PERC_LOSE",
            "MOST_ACTIVE",
            "HIGH_VS_52_WK_HL",
            "HOT_BY_VOLUME",
        }
        if code not in allowed:
            code = "TOP_PERC_GAIN"
        rows_n = max(1, min(int(limit or 50), 100))

        with self._scanner_lock:
            self._scanner_req_seq += 1
            req_id = self._scanner_req_seq
            self.scanner_data[req_id] = []
            done = threading.Event()
            self.scanner_done[req_id] = done

        sub = ScannerSubscription()
        sub.instrument = "STK"
        sub.locationCode = "STK.US.MAJOR"
        sub.scanCode = code
        sub.numberOfRows = rows_n

        log.info("SCANNER reqId=%s code=%s limit=%s", req_id, code, rows_n)
        try:
            self.reqScannerSubscription(req_id, sub, [], [])
            if not done.wait(IBKR_WAIT_TIMEOUT_SEC):
                log.warning("SCANNER timeout reqId=%s code=%s", req_id, code)
            with self._scanner_lock:
                rows = list(self.scanner_data.get(req_id, []))
        finally:
            try:
                self.cancelScannerSubscription(req_id)
            except Exception:
                pass
            with self._scanner_lock:
                self.scanner_data.pop(req_id, None)
                self.scanner_done.pop(req_id, None)

        # Prefer unique US stock symbols
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for row in rows:
            sym = str(row.get("symbol") or "").upper()
            if not sym or sym in seen:
                continue
            if row.get("secType") and str(row["secType"]).upper() not in {"STK", ""}:
                continue
            seen.add(sym)
            # distance often encodes % change for TOP_PERC_* scans
            change_pct = None
            distance = str(row.get("distance") or "").replace("%", "").strip()
            try:
                if distance:
                    change_pct = float(distance)
            except ValueError:
                change_pct = None
            out.append({
                "symbol": sym,
                "rank": row.get("rank"),
                "changePct": change_pct,
                "volume": None,
                "scanCode": code,
                "exchange": row.get("exchange"),
            })
            if len(out) >= rows_n:
                break
        log.info("SCANNER ok code=%s symbols=%s", code, len(out))
        return out

    def open_orders(self) -> list[dict[str, Any]]:
        self.ensure_connected()
        self.orders_data = []
        self.orders_done.clear()
        # reqAllOpenOrders reliably ends with openOrderEnd even when empty.
        self.reqAllOpenOrders()
        if not self.orders_done.wait(IBKR_WAIT_TIMEOUT_SEC):
            # Empty book often still returns []; treat soft timeout as empty snapshot.
            return list(self.orders_data)
        return self.orders_data

    def historical_bars(
        self,
        symbol: str,
        *,
        duration: str = "1 M",
        bar_size: str = "1 day",
        what_to_show: str = "TRADES",
        currency: str = "USD",
        exchange: str = "SMART",
        sec_type: str = "STK",
        use_rth: int | None = None,
    ) -> dict[str, Any]:
        """
        READ_ONLY historical bars via reqHistoricalData.
        STK uses SMART/TRADES; CASH uses IDEALPRO/MIDPOINT.
        Never calls placeOrder. Does not flip IBKR_READ_ONLY / LIVE_TRADING_ENABLED.
        Empty bars are returned as-is when TWS lacks market-data permissions — never invented.
        """
        cleaned_sec = (sec_type or "STK").upper().strip()
        if cleaned_sec not in {"STK", "CASH", "CRYPTO"}:
            cleaned_sec = "STK"
        if cleaned_sec == "CASH":
            exchange_value = (exchange or "IDEALPRO").upper().strip() or "IDEALPRO"
            if exchange_value == "SMART":
                exchange_value = "IDEALPRO"
            show = (what_to_show or "MIDPOINT").upper().strip() or "MIDPOINT"
            if show == "TRADES":
                show = "MIDPOINT"
            rth = 0 if use_rth is None else int(use_rth)
        elif cleaned_sec == "CRYPTO":
            exchange_value = (exchange or "PAXOS").upper().strip() or "PAXOS"
            if exchange_value == "SMART":
                exchange_value = "PAXOS"
            show = (what_to_show or "TRADES").upper().strip() or "TRADES"
            rth = 0 if use_rth is None else int(use_rth)
        else:
            exchange_value = (exchange or "SMART").upper().strip() or "SMART"
            show = (what_to_show or "TRADES").upper().strip() or "TRADES"
            # Include premarket/afterhours by default for multi-TF scalping.
            rth = 0 if use_rth is None else int(use_rth)

        with self._history_lock:
            self.ensure_connected()
            req_id = 9201
            self.history_bars = {req_id: []}
            self.history_meta = {}
            self.history_done.clear()
            before_errors = len(self.errors)
            contract = Contract()
            contract.symbol = symbol.upper().strip()
            contract.secType = cleaned_sec
            contract.currency = currency.upper().strip() or "USD"
            contract.exchange = exchange_value
            self.reqHistoricalData(
                req_id,
                contract,
                "",
                duration,
                bar_size,
                show,
                rth,
                1,
                False,
                [],
            )
            finished = self.history_done.wait(IBKR_WAIT_TIMEOUT_SEC)
            bars = list(self.history_bars.get(req_id, []))
            recent_errors = self.errors[before_errors:]
            note = (
                f"READ_ONLY historical bars via reqHistoricalData ({len(bars)} bars). "
                "Flags unchanged: IBKR_READ_ONLY / LIVE_TRADING_ENABLED not flipped. Zero orders."
            )
            if not bars:
                note = (
                    "NO_DATA — empty historical bars (timeout, pacing, or TWS market-data subscription). "
                    "Bars are never invented. Route is read-only."
                )
            if not finished and not bars:
                note = "NO_DATA — historicalDataEnd timeout; bars not invented."
            return {
                "symbol": contract.symbol,
                "duration": duration,
                "barSize": bar_size,
                "whatToShow": show,
                "secType": contract.secType,
                "currency": contract.currency,
                "exchange": contract.exchange,
                "bars": bars,
                "count": len(bars),
                "meta": self.history_meta,
                "recentErrors": recent_errors[-5:],
                "ibkrReadOnly": settings.ibkr_read_only,
                "liveTradingEnabled": settings.live_trading_enabled,
                "orderExecution": "disabled" if settings.ibkr_read_only or not settings.live_trading_enabled else "gated",
                "mode": "READ_ONLY",
                "note": note,
            }

    def place_limit_order(self, proposal: dict[str, Any], *, skip_contract_details: bool = False) -> int:
        if skip_contract_details:
            self.ensure_connected()
            return self._place_limit_order_validated_once(
                proposal, transmit=True, what_if=False, skip_contract_details=True
            )
        return self.place_limit_order_validated(proposal, transmit=True, what_if=False)

    def _next_forex_req_id(self) -> int:
        self._forex_req_seq += 1
        return self._forex_req_seq

    def _next_quote_req_id(self) -> int:
        self._quote_req_seq += 1
        return self._quote_req_seq

    def stock_quote(
        self,
        symbol: str,
        *,
        currency: str = "USD",
        exchange: str = "SMART",
        sec_type: str = "STK",
        timeout: float = 5.0,
    ) -> dict[str, Any]:
        """READ_ONLY bid/ask/last via reqMktData (STK SMART or CASH IDEALPRO)."""
        cleaned = symbol.strip().upper()
        cleaned_sec = (sec_type or "STK").upper().strip()
        if cleaned_sec not in {"STK", "CASH", "CRYPTO"}:
            cleaned_sec = "STK"
        if cleaned_sec == "CASH":
            exchange_value = (exchange or "IDEALPRO").upper().strip() or "IDEALPRO"
            if exchange_value == "SMART":
                exchange_value = "IDEALPRO"
        elif cleaned_sec == "CRYPTO":
            exchange_value = (exchange or "PAXOS").upper().strip() or "PAXOS"
            if exchange_value == "SMART":
                exchange_value = "PAXOS"
        else:
            exchange_value = (exchange or "SMART").upper().strip() or "SMART"
        currency_value = (currency or "USD").upper().strip() or "USD"
        with self._tick_lock:
            self.ensure_connected()
            req_id = self._next_quote_req_id()
            done = threading.Event()
            self.tick_done[req_id] = done
            self.tick_data[req_id] = {
                "bid": None,
                "ask": None,
                "last": None,
                "close": None,
                "volume": None,
                "lastSize": None,
            }
            contract = Contract()
            contract.symbol = cleaned
            contract.secType = cleaned_sec
            contract.currency = currency_value
            contract.exchange = exchange_value
            before_errors = len(self.errors)
            self.reqMktData(req_id, contract, "", False, False, [])
            # Wait for first tick; also allow a short settle window for last/close.
            done.wait(min(timeout, 2.0))
            if not done.is_set():
                done.wait(max(0.0, timeout - 2.0))
            try:
                self.cancelMktData(req_id)
            except Exception:
                pass
            ticks = dict(self.tick_data.get(req_id, {}))
            self.tick_done.pop(req_id, None)
            self.tick_data.pop(req_id, None)
            bid = ticks.get("bid")
            ask = ticks.get("ask")
            last = ticks.get("last")
            close = ticks.get("close")
            volume = ticks.get("volume")
            last_size = ticks.get("lastSize")
            mid = None
            if isinstance(bid, (int, float)) and isinstance(ask, (int, float)) and bid > 0 and ask >= bid:
                mid = (bid + ask) / 2.0
            current = None
            for candidate in (last, mid, close):
                if isinstance(candidate, (int, float)) and candidate > 0:
                    current = float(candidate)
                    break
            return {
                "symbol": cleaned,
                "secType": cleaned_sec,
                "currency": currency_value,
                "exchange": exchange_value,
                "price": current,
                "bid": bid if isinstance(bid, (int, float)) and bid > 0 else None,
                "ask": ask if isinstance(ask, (int, float)) and ask > 0 else None,
                "last": last if isinstance(last, (int, float)) and last > 0 else None,
                "close": close if isinstance(close, (int, float)) and close > 0 else None,
                "mid": mid,
                "volume": int(volume) if isinstance(volume, (int, float)) and volume >= 0 else None,
                "change": last_size if isinstance(last_size, (int, float)) else None,
                "currentPrice": current,
                "recentErrors": self.errors[before_errors:][-3:],
                "mode": "READ_ONLY",
            }

    def forex_quote(self, pair: dict[str, Any], *, timeout: float = IBKR_WAIT_TIMEOUT_SEC) -> dict[str, Any]:
        """READ_ONLY bid/ask for IDEALPRO CASH via reqMktData."""
        try:
            from .forex_pairs import build_cash_contract, pip_size
        except ImportError:
            from forex_pairs import build_cash_contract, pip_size  # type: ignore

        with self._tick_lock:
            self.ensure_connected()
            req_id = self._next_forex_req_id()
            done = threading.Event()
            self.tick_done[req_id] = done
            self.tick_data[req_id] = {"bid": None, "ask": None, "last": None}
            contract = build_cash_contract(pair)
            before_errors = len(self.errors)
            self.reqMktData(req_id, contract, "", False, False, [])
            done.wait(timeout)
            try:
                self.cancelMktData(req_id)
            except Exception:
                pass
            ticks = dict(self.tick_data.get(req_id, {}))
            self.tick_done.pop(req_id, None)
            self.tick_data.pop(req_id, None)
            bid = ticks.get("bid")
            ask = ticks.get("ask")
            last = ticks.get("last")
            mid = None
            spread = None
            spread_pips = None
            size = pip_size(pair)
            if isinstance(bid, (int, float)) and isinstance(ask, (int, float)) and ask >= bid:
                mid = (bid + ask) / 2.0
                spread = ask - bid
                spread_pips = spread / size if size else None
            return {
                "pairId": pair["pair_id"],
                "display": pair["display"],
                "symbol": pair["symbol"],
                "currency": pair["currency"],
                "secType": "CASH",
                "exchange": "IDEALPRO",
                "bid": bid,
                "ask": ask,
                "last": last,
                "mid": mid,
                "spread": spread,
                "spreadPips": spread_pips,
                "pipSize": size,
                "recentErrors": self.errors[before_errors:][-3:],
                "mode": "READ_ONLY",
            }

    def forex_history(
        self,
        pair: dict[str, Any],
        *,
        duration: str = "5 D",
        bar_size: str = "5 mins",
        what_to_show: str = "MIDPOINT",
    ) -> dict[str, Any]:
        """READ_ONLY FX bars — MIDPOINT on IDEALPRO CASH (not equity TRADES)."""
        try:
            from .forex_pairs import build_cash_contract
        except ImportError:
            from forex_pairs import build_cash_contract  # type: ignore

        with self._history_lock:
            self.ensure_connected()
            req_id = self._next_forex_req_id()
            self.history_bars = {req_id: []}
            self.history_meta = {}
            self.history_done.clear()
            before_errors = len(self.errors)
            contract = build_cash_contract(pair)
            self.reqHistoricalData(
                req_id,
                contract,
                "",
                duration,
                bar_size,
                what_to_show,
                0,
                1,
                False,
                [],
            )
            finished = self.history_done.wait(IBKR_WAIT_TIMEOUT_SEC)
            bars = list(self.history_bars.get(req_id, []))
            return {
                "pairId": pair["pair_id"],
                "display": pair["display"],
                "symbol": contract.symbol,
                "currency": contract.currency,
                "secType": "CASH",
                "exchange": "IDEALPRO",
                "duration": duration,
                "barSize": bar_size,
                "whatToShow": what_to_show,
                "bars": bars,
                "count": len(bars),
                "finished": finished,
                "recentErrors": self.errors[before_errors:][-5:],
                "mode": "READ_ONLY",
                "note": (
                    f"{len(bars)} FX bars"
                    if bars
                    else "NO_DATA — empty FX history (subscription/pacing/timeout); never invented"
                ),
            }

    def _is_disconnect_error(self, exc: BaseException) -> bool:
        msg = str(exc).lower()
        return (
            isinstance(exc, (ConnectionError, TimeoutError, BrokenPipeError, OSError))
            or (not self.isConnected())
            or "not connected" in msg
            or "disconnected" in msg
            or "reqcontractdetails" in msg
            or "socket" in msg
            or "broken pipe" in msg
        )

    def _reconnect_and_settle(self, wait_seconds: float = 5.0) -> None:
        log.warning("IBKR reconectando y esperando %.0fs antes de reintentar…", wait_seconds)
        self._reset_socket_state()
        self.connect_gateway()
        time.sleep(wait_seconds)

    def _ensure_connected_for_contract_details(self) -> None:
        self.ensure_connected()

    def _resolve_contract_details(self, contract: Contract, timeout: float = IBKR_WAIT_TIMEOUT_SEC):
        """Returns list[ContractDetails] (may be empty)."""
        self._ensure_connected_for_contract_details()
        req_id = (self.next_order_id or 1000) + 100_000
        done = threading.Event()
        self.contract_details_done[req_id] = done
        self.contract_details_data[req_id] = []
        self.reqContractDetails(req_id, contract)
        if not done.wait(timeout):
            self.contract_details_done.pop(req_id, None)
            log.warning(
                "Timeout %.0fs en reqContractDetails symbol=%s",
                timeout,
                getattr(contract, "symbol", "?"),
            )
            return []
        details = self.contract_details_data.get(req_id) or []
        self.contract_details_done.pop(req_id, None)
        self.contract_details_data.pop(req_id, None)
        if isinstance(details, list):
            return details
        return [details] if details is not None else []

    def _resolve_market_rules(self, market_rule_ids: str) -> dict[int, list[dict[str, float]]]:
        rules: dict[int, list[dict[str, float]]] = {}
        for part in (market_rule_ids or "").split(","):
            value = part.strip()
            if not value:
                continue
            rule_id = int(value)
            hit = self._market_rule_cache.get(rule_id)
            if hit and hit[1] and time.time() - hit[0] < TICK_CACHE_TTL_SEC:
                rules[rule_id] = hit[1]
                continue
            done = threading.Event()
            self.market_rules_done[rule_id] = done
            self.market_rules_data.pop(rule_id, None)
            self.reqMarketRule(rule_id)
            if done.wait(IBKR_WAIT_TIMEOUT_SEC):
                rules[rule_id] = self.market_rules_data.get(rule_id, [])
                if rules[rule_id]:
                    self._market_rule_cache[rule_id] = (time.time(), rules[rule_id])
            self.market_rules_done.pop(rule_id, None)
        return rules

    @staticmethod
    def _basic_contract_from_proposal(proposal: dict[str, Any]) -> Contract:
        """Contrato mínimo sin reqContractDetails (STK/SMART o CRYPTO/PAXOS)."""
        contract = Contract()
        contract.symbol = str(proposal.get("symbol") or "").upper().strip()
        sec_type = str(proposal.get("sec_type") or "STK").upper().strip() or "STK"
        contract.secType = sec_type
        requested_ccy = str(proposal.get("currency") or "USD").upper().strip() or "USD"
        contract.currency = requested_ccy
        exchange = str(proposal.get("exchange") or "").upper().strip()
        if sec_type == "CRYPTO":
            contract.exchange = "PAXOS" if exchange in {"", "SMART"} else exchange
        else:
            contract.secType = "STK"
            contract.exchange = exchange or "SMART"
            # Prefer proposal currency (USD for US listings / ADRs). Do not silently
            # force USD when the caller requested EUR for EU-listed names.
            contract.currency = requested_ccy if requested_ccy in {"USD", "EUR"} else "USD"
        if proposal.get("primary_exchange"):
            contract.primaryExchange = proposal["primary_exchange"]
        return contract

    def _cash_by_currency(self) -> dict[str, float]:
        """Best-effort USD/EUR cash from last account_summary / updates."""
        out = {"USD": 0.0, "EUR": 0.0}
        try:
            data = self.account_summary()
        except Exception as exc:
            log.warning("account_summary for currency check failed: %s", exc)
            return out
        primary = (settings.default_account_id(self.accounts) or "").strip()
        accounts = [primary] if primary and primary in data else list(data.keys())
        for acct in accounts:
            tags = data.get(acct) or {}
            for ccy in ("USD", "EUR"):
                row = tags.get(f"CashBalance_{ccy}")
                if row and row.get("value") is not None:
                    try:
                        out[ccy] = max(out[ccy], float(row["value"]))
                    except (TypeError, ValueError):
                        pass
            # Fallback: TotalCashValue currency
            tc = tags.get("TotalCashValue") or {}
            try:
                val = float(tc.get("value") or 0)
            except (TypeError, ValueError):
                val = 0.0
            ccy = str(tc.get("currency") or "").upper()
            if val > 0 and ccy in out and out[ccy] <= 0:
                out[ccy] = val
        return out

    # US-listed products that typically need settled USD (no EUR listing)
    _USD_REQUIRED = {
        "VXX", "UVXY", "SVXY", "TQQQ", "SQQQ", "SPXU", "UPRO", "SOXL", "SOXS",
        "IBIT", "FETH", "BITO", "ARKB", "GBTC", "ETHA", "BITB", "SPY", "QQQ", "IWM",
    }
    _EU_ADR_USD = {"GSK", "SHEL", "BP", "AZN", "UL", "NVS", "NVO"}

    # Local EUR listings — never rewrite to USD/SMART ADR rules
    _EU_LOCAL_PRIMARY = {
        "SAN": "BM", "BBVA": "BM", "ITX": "BM", "IBE": "BM", "TEF": "BM",
        "REP": "BM", "AENA": "BM", "AMS": "BM", "IAG": "BM", "FER": "BM",
        "SAP": "IBIS", "SIE": "IBIS", "ALV": "IBIS", "DTE": "IBIS",
        "BAS": "IBIS", "BMW": "IBIS", "MBG": "IBIS",
        "ASML": "AEB", "INGA": "AEB", "ADYEN": "AEB", "PHIA": "AEB",
        "MC": "SBF", "OR": "SBF", "TTE": "SBF", "BNP": "SBF", "AIR": "SBF",
        "ENEL": "BVME", "ISP": "BVME", "UCG": "BVME", "ENI": "BVME",
    }
    # longName must match; reject wrong issuers (DTE Energy vs Deutsche Telekom)
    _EU_NAME_HINTS = {
        "DTE": ("TELEKOM", "DEUTSCHE TELEKOM", "DT.TELEKOM"),
        "TEF": ("TELEFONICA", "TELEFÓNICA"),
        "SAN": ("SANTANDER",),
        "ITX": ("INDITEX", "INDUSTRIA DE DIS", "DISENO TEXTIL", "DISEÑO TEXTIL"),
        "IBE": ("IBERDROLA",),
        "AENA": ("AENA",),
        "BBVA": ("BBVA", "BILBAO"),
        "SAP": ("SAP",),
        "ASML": ("ASML",),
    }
    _EU_NAME_REJECT = {
        "DTE": ("DTE ENERGY", "ENERGY CO", "DETROIT"),
        "TEF": ("TELEFONICA SA ADR",),
    }

    def _contract_cache_path(self) -> Path:
        root = Path(os.environ.get("FORGEOS_ROOT") or Path(__file__).resolve().parents[3])
        d = root / ".forgeos" / "cache"
        d.mkdir(parents=True, exist_ok=True)
        return d / "ibkr-eu-contracts.json"

    def _contract_cache_today(self) -> str:
        return time.strftime("%Y-%m-%d", time.gmtime())

    def _contract_entry_fresh(self, entry: dict[str, Any] | None) -> bool:
        if not entry or not entry.get("conId"):
            return False
        day = str(entry.get("day") or (entry.get("cachedAt") or "")[:10])
        return day == self._contract_cache_today()

    def _load_contract_cache(self) -> dict[str, Any]:
        """Load EU contract cache; drop entries not from today (once-per-day resolve)."""
        path = self._contract_cache_path()
        try:
            if path.exists():
                raw = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    return {}
                today = self._contract_cache_today()
                fresh = {
                    k: v
                    for k, v in raw.items()
                    if isinstance(v, dict) and self._contract_entry_fresh(v)
                }
                if len(fresh) != len(raw):
                    log.info(
                        "EU contract cache pruned %d stale → %d fresh (day=%s)",
                        len(raw) - len(fresh),
                        len(fresh),
                        today,
                    )
                    self._save_contract_cache(fresh)
                return fresh
        except Exception:
            pass
        return {}

    def _save_contract_cache(self, cache: dict[str, Any]) -> None:
        try:
            self._contract_cache_path().write_text(
                json.dumps(cache, indent=2), encoding="utf-8"
            )
        except Exception as exc:
            log.warning("contract cache write failed: %s", exc)

    def _eu_contract_name_ok(self, symbol: str, long_name: str) -> bool:
        name = (long_name or "").upper()
        for bad in self._EU_NAME_REJECT.get(symbol, ()):
            if bad.upper() in name:
                return False
        hints = self._EU_NAME_HINTS.get(symbol)
        if not hints:
            return True
        return any(h.upper() in name for h in hints)

    def _pick_eu_contract_details(
        self, details_list: list[Any], symbol: str, currency: str, primary: str
    ):
        """Exactly one matching EUR + primary (+ name) contract, else None."""
        matches: list[Any] = []
        for details in details_list:
            qualified = getattr(details, "contract", None)
            if qualified is None:
                continue
            q_ccy = str(getattr(qualified, "currency", "") or "").upper()
            q_prim = str(getattr(qualified, "primaryExchange", "") or "").upper()
            q_exch = str(getattr(qualified, "exchange", "") or "").upper()
            long_name = str(
                getattr(details, "longName", None)
                or getattr(details, "long_name", None)
                or getattr(qualified, "localSymbol", "")
                or ""
            )
            if q_ccy != currency:
                continue
            if primary and q_prim and q_prim != primary and q_exch != primary:
                # Allow SMART routing if primaryExchange matches
                if q_prim != primary:
                    continue
            if not self._eu_contract_name_ok(symbol, long_name):
                log.warning(
                    "Reject contract %s ccy=%s primary=%s name=%r (name mismatch)",
                    symbol, q_ccy, q_prim, long_name[:80],
                )
                continue
            matches.append(details)
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            log.warning(
                "Ambiguous ContractDetails for %s EUR/%s: %d matches — refuse",
                symbol, primary, len(matches),
            )
            return None
        return None

    def _qualify_stock_contract(self, proposal: dict[str, Any]) -> Contract:
        """
        Resolve STK via reqContractDetails.
        EUR local: must match currency + primaryExchange + company name.
        Never falls back to bare SMART/USD for EU symbols (avoids DTE→DTE Energy).
        """
        symbol = str(proposal.get("symbol") or "").upper().strip()
        currency = str(proposal.get("currency") or "USD").upper().strip() or "USD"
        primary = str(proposal.get("primary_exchange") or "").upper().strip()
        if not primary and currency == "EUR":
            primary = self._EU_LOCAL_PRIMARY.get(symbol, "")
        is_eu = currency == "EUR" and (primary or symbol in self._EU_LOCAL_PRIMARY)
        if is_eu and not primary:
            primary = self._EU_LOCAL_PRIMARY.get(symbol, "")

        cache_key = f"{symbol}|{currency}|{primary or 'SMART'}"
        cache = self._load_contract_cache()
        cached = cache.get(cache_key)
        if cached and cached.get("conId"):
            cached_ccy = str(cached.get("currency") or "").upper()
            cached_prim = str(cached.get("primaryExchange") or "").upper()
            if is_eu and (cached_ccy != "EUR" or (primary and cached_prim and cached_prim != primary)):
                log.warning("Drop stale cache %s (ccy=%s primary=%s)", cache_key, cached_ccy, cached_prim)
            else:
                c = Contract()
                c.conId = int(cached["conId"])
                c.symbol = cached.get("symbol") or symbol
                c.secType = "STK"
                c.currency = cached.get("currency") or currency
                # Always route stocks via SMART (keeps primaryExchange): a direct exchange such as
                # IBIS triggers IB's "direct routed order" precaution (10311) and the order is rejected.
                c.exchange = "SMART"
                if cached.get("primaryExchange"):
                    c.primaryExchange = cached["primaryExchange"]
                log.info(
                    "Contract cache hit %s conId=%s exchange=%s primary=%s ccy=%s",
                    symbol, c.conId, c.exchange, getattr(c, "primaryExchange", ""), c.currency,
                )
                return c

        candidates: list[Contract] = []
        c1 = Contract()
        c1.symbol = symbol
        c1.secType = "STK"
        c1.currency = currency
        c1.exchange = "SMART"
        if primary:
            c1.primaryExchange = primary
        candidates.append(c1)
        if primary:
            c2 = Contract()
            c2.symbol = symbol
            c2.secType = "STK"
            c2.currency = currency
            c2.exchange = primary
            candidates.append(c2)
        if currency == "USD" and not is_eu:
            c3 = Contract()
            c3.symbol = symbol
            c3.secType = "STK"
            c3.currency = "USD"
            c3.exchange = "SMART"
            candidates.append(c3)

        last_err: Exception | None = None
        for cand in candidates:
            try:
                details_list = self._resolve_contract_details(cand)
                if not details_list:
                    continue
                if is_eu:
                    picked = self._pick_eu_contract_details(
                        details_list, symbol, currency, primary
                    )
                    if picked is None:
                        continue
                    details = picked
                else:
                    details = details_list[0]
                qualified = getattr(details, "contract", None)
                if qualified is None:
                    continue
                long_name = str(getattr(details, "longName", "") or "")
                # SMART routing with the qualified primary exchange (never direct-route: IB 10311).
                q_primary = getattr(qualified, "primaryExchange", "") or primary
                if q_primary:
                    qualified.primaryExchange = q_primary
                qualified.exchange = "SMART"
                cache[cache_key] = {
                    "conId": int(getattr(qualified, "conId", 0) or 0),
                    "symbol": getattr(qualified, "symbol", symbol),
                    "currency": getattr(qualified, "currency", currency),
                    "exchange": "SMART",
                    "primaryExchange": getattr(qualified, "primaryExchange", primary) or primary,
                    "longName": long_name[:120],
                    "companyName": long_name[:120],
                    "cachedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "day": self._contract_cache_today(),
                }
                if cache[cache_key]["conId"]:
                    self._save_contract_cache(cache)
                log.info(
                    "Contract qualified %s conId=%s exch=%s primary=%s ccy=%s name=%r",
                    symbol,
                    cache[cache_key]["conId"],
                    cache[cache_key]["exchange"],
                    cache[cache_key]["primaryExchange"],
                    cache[cache_key]["currency"],
                    long_name[:60],
                )
                return qualified
            except Exception as exc:
                last_err = exc
                log.warning(
                    "ContractDetails try failed %s exch=%s primary=%s: %s",
                    symbol,
                    getattr(cand, "exchange", ""),
                    getattr(cand, "primaryExchange", ""),
                    exc,
                )
        if is_eu:
            msg = (
                f"EU contract verify failed for {symbol} EUR/{primary or '?'} "
                f"— refuse SMART/USD fallback"
            )
            log.error(msg)
            raise RuntimeError(msg)
        if last_err:
            log.warning("All ContractDetails attempts failed for %s: %s", symbol, last_err)
        return self._basic_contract_from_proposal(proposal)

    def _resolve_order_currency(self, proposal: dict[str, Any]) -> dict[str, Any]:
        """
        Adjust proposal currency/exchange before placeOrder.
        Explicit EUR + primary_exchange (local EU listing) is never rewritten to USD ADR rules.
        """
        p = dict(proposal)
        symbol = str(p.get("symbol") or "").upper().strip()
        sec = str(p.get("sec_type") or "STK").upper()
        if sec != "STK":
            return p

        requested_ccy = str(p.get("currency") or "").upper().strip()
        primary = str(p.get("primary_exchange") or "").upper().strip()
        if not primary and symbol in self._EU_LOCAL_PRIMARY and requested_ccy == "EUR":
            primary = self._EU_LOCAL_PRIMARY[symbol]
            p["primary_exchange"] = primary

        # Local European listing — keep EUR, never apply ADR→USD
        if requested_ccy == "EUR" and (primary or symbol in self._EU_LOCAL_PRIMARY):
            p["currency"] = "EUR"
            p["exchange"] = p.get("exchange") or "SMART"
            if not p.get("primary_exchange") and symbol in self._EU_LOCAL_PRIMARY:
                p["primary_exchange"] = self._EU_LOCAL_PRIMARY[symbol]
            log.info(
                "Currency keep %s: EUR local primary=%s (skip ADR→USD)",
                symbol, p.get("primary_exchange"),
            )
            return p

        cash = self._cash_by_currency()
        usd = float(cash.get("USD") or 0)
        eur = float(cash.get("EUR") or 0)
        notional = float(p.get("quantity") or 0) * float(p.get("limit_price") or 0)

        # European ADRs on SMART/USD — keep USD even if cash is EUR (IBKR FX)
        if symbol in self._EU_ADR_USD:
            p["currency"] = "USD"
            p["exchange"] = p.get("exchange") or "SMART"
            log.info(
                "Currency fix %s: European ADR → USD/SMART (cash USD=%.2f EUR=%.2f)",
                symbol, usd, eur,
            )
            return p

        # Leveraged / vol / crypto ETFs need USD balance
        if symbol in self._USD_REQUIRED:
            if usd < max(1.0, notional * 0.5) and eur > 0:
                log.warning(
                    "Currency fix %s: requires USD (have USD=%.2f EUR=%.2f notional=%.2f) — "
                    "proceeding USD/SMART; IBKR may FX-convert or reject Inactive",
                    symbol, usd, eur, notional,
                )
            p["currency"] = "USD"
            p["exchange"] = p.get("exchange") or "SMART"
            return p

        # Default US equity: USD/SMART; if only EUR available, still USD (auto FX)
        p["currency"] = "USD"
        p["exchange"] = p.get("exchange") or "SMART"
        if usd < 1 and eur > notional * 0.5:
            log.info(
                "Currency fix %s: no USD cash (EUR=%.2f) — order USD/SMART expecting IBKR FX",
                symbol, eur,
            )
        return p

    @staticmethod
    def _pick_price_increment(price: Decimal, details, rules: dict[int, list[dict[str, float]]]) -> Decimal:
        candidates: list[Decimal] = []
        for entries in rules.values():
            active: Decimal | None = None
            for row in entries:
                low_edge = Decimal(str(row["lowEdge"]))
                increment = Decimal(str(row["increment"]))
                if price >= low_edge:
                    active = increment
            if active is not None and active > 0:
                candidates.append(active)
        min_tick = getattr(details, "minTick", None)
        if min_tick not in (None, ""):
            tick = Decimal(str(min_tick))
            if tick > 0:
                candidates.append(tick)
        if not candidates:
            raise RuntimeError("No se pudo resolver minTick/marketRule increment")
        # Use the strictest increment among active constraints.
        return max(candidates)

    @staticmethod
    def _normalize_price(price: float, details, rules: dict[int, list[dict[str, float]]]) -> float:
        value = Decimal(str(price))
        increment = IBKRClient._pick_price_increment(value, details, rules)
        normalized = (value / increment).to_integral_value(rounding=ROUND_DOWN) * increment
        return float(normalized)

    def _tick_info_for_contract(self, contract: Contract, details=None) -> tuple[Any, dict[int, list[dict[str, float]]]]:
        """(minTick, market rules) for a qualified contract — cached per conId for 24 h.

        Cache-hit contracts carry no ContractDetails, so before this fix their prices
        were only rounded to 2 decimals (and TP/SL not at all) → IBKR error 110 on
        venues with 0.005 ticks (e.g. REP SL 28.574 on BME).
        """
        con_id = int(getattr(contract, "conId", 0) or 0)
        min_tick: Any = None
        rule_ids = ""
        if details is not None:
            min_tick = getattr(details, "minTick", None)
            rule_ids = str(getattr(details, "marketRuleIds", "") or "")
            if con_id:
                self._tick_info_cache[con_id] = (time.time(), min_tick, rule_ids)
        elif con_id:
            hit = self._tick_info_cache.get(con_id)
            if hit and time.time() - hit[0] < TICK_CACHE_TTL_SEC:
                _, min_tick, rule_ids = hit
            else:
                lookup = Contract()
                lookup.conId = con_id
                lookup.exchange = getattr(contract, "exchange", "") or "SMART"
                try:
                    found = self._resolve_contract_details(lookup)
                except Exception as exc:
                    log.warning("tick info reqContractDetails failed conId=%s: %s", con_id, exc)
                    found = []
                if found:
                    min_tick = getattr(found[0], "minTick", None)
                    rule_ids = str(getattr(found[0], "marketRuleIds", "") or "")
                    self._tick_info_cache[con_id] = (time.time(), min_tick, rule_ids)
        rules: dict[int, list[dict[str, float]]] = {}
        if rule_ids:
            try:
                rules = self._resolve_market_rules(rule_ids)
            except Exception as exc:
                log.warning("market rules failed (%s): %s", rule_ids, exc)
        if min_tick in (None, "", 0, 0.0) and not rules:
            log.warning(
                "No tick info for %s conId=%s — falling back to 0.01",
                getattr(contract, "symbol", "?"), con_id,
            )
        return min_tick, rules

    @staticmethod
    def _is_fractional_share_qty(quantity: float) -> bool:
        if quantity <= 0:
            return False
        if quantity < 1:
            return True
        return abs(quantity - round(quantity)) > 1e-6

    @classmethod
    def _assert_fractional_order_allowed(cls, quantity: float) -> None:
        if not cls._is_fractional_share_qty(quantity):
            return
        if IBAPI_INFO.get("fractional_orders_supported"):
            return
        raise RuntimeError(
            "Fractional share orders require the official IBKR TWS API pythonclient "
            f"(SERVER_VERSION>={MIN_FRACTIONAL_API_VERSION}, "
            f"current={IBAPI_INFO.get('server_version')}). "
            "PyPI ibapi 9.81.x returns IBKR 10285. "
            "Set IBKR_TWS_API_PYTHONPATH to the IBKR pythonclient directory "
            "(see docs/ibkr-tws-pythonclient-install.md)."
        )

    @staticmethod
    def _normalize_fractional_quantity(quantity: float, details) -> float:
        IBKRClient._assert_fractional_order_allowed(quantity)
        qty = Decimal(str(quantity))
        step = Decimal("0.0001")
        size_increment = getattr(details, "sizeIncrement", None) if details else None
        if size_increment not in (None, ""):
            inc = Decimal(str(size_increment))
            if inc > 0:
                step = max(step, inc)
        normalized = (qty / step).to_integral_value(rounding=ROUND_DOWN) * step
        if normalized <= 0:
            raise RuntimeError("Cantidad fraccional inválida tras normalización")
        return float(normalized)

    @staticmethod
    def _contract_allows_fractional(details, proposal: dict[str, Any]) -> bool:
        if not bool(proposal.get("fractional")):
            return True
        if details is None:
            return True
        min_size = getattr(details, "minSize", None)
        size_increment = getattr(details, "sizeIncrement", None)
        if min_size not in (None, ""):
            try:
                if float(min_size) < 1:
                    return True
            except (TypeError, ValueError):
                pass
        if size_increment not in (None, ""):
            try:
                if float(size_increment) < 1:
                    return True
            except (TypeError, ValueError):
                pass
        return True

    @staticmethod
    def _apply_us_stock_order_size(
        order: Order,
        proposal: dict[str, Any],
        normalized_qty: float,
        normalized_price: float,
        *,
        leg: str = "parent",
    ) -> dict[str, Any]:
        ccy = str(proposal.get("currency") or "USD").upper()
        if ccy == "EUR":
            order.totalQuantity = float(max(1, int(normalized_qty)))
            order.cashQty = 0.0
            return {"mode": "whole_eur", "totalQuantity": order.totalQuantity, "cashQty": None}

        fractional = bool(proposal.get("fractional"))
        is_frac_qty = IBKRClient._is_fractional_share_qty(normalized_qty)
        if not fractional and not is_frac_qty:
            order.totalQuantity = float(max(1, int(normalized_qty)))
            order.cashQty = 0.0
            return {"mode": "whole", "totalQuantity": order.totalQuantity, "cashQty": None}

        IBKRClient._assert_fractional_order_allowed(normalized_qty)
        cash_raw = proposal.get("cash_qty_usd")
        notional = (
            float(cash_raw)
            if cash_raw is not None and float(cash_raw) >= 25
            else normalized_qty * normalized_price
        )
        if notional < 25:
            raise RuntimeError(f"Fractional mínimo $25 — notional ${notional:.2f}")

        # IBKR rejects cashQty on API stock LMT orders (10244 "Cash Quantity cannot be used for
        # this order"): always send the fractional share quantity instead.
        order.totalQuantity = float(normalized_qty)
        order.cashQty = 0.0
        return {
            "mode": "shareQty",
            "totalQuantity": order.totalQuantity,
            "cashQty": None,
            "shareQty": normalized_qty,
        }

    @staticmethod
    def _normalize_quantity(quantity: float, details) -> float:
        IBKRClient._assert_fractional_order_allowed(quantity)
        qty = Decimal(str(quantity))
        min_size = getattr(details, "minSize", None)
        size_increment = getattr(details, "sizeIncrement", None)

        normalized = qty
        if min_size not in (None, ""):
            min_value = Decimal(str(min_size))
            if min_value > 0 and normalized < min_value:
                normalized = min_value
        if size_increment not in (None, ""):
            step = Decimal(str(size_increment))
            if step > 0:
                base = Decimal("0")
                if min_size not in (None, ""):
                    min_value = Decimal(str(min_size))
                    if min_value > 0:
                        base = min_value
                if normalized < base:
                    normalized = base
                else:
                    steps = ((normalized - base) / step).to_integral_value(rounding=ROUND_DOWN)
                    normalized = base + (steps * step)
        if normalized <= 0:
            raise RuntimeError("Cantidad inválida tras normalización")
        return float(normalized)

    def _eur_stocks_account(self) -> str:
        """IBKR_EUR_STOCKS_ACCOUNT_ID, else the managed account whose base currency is EUR."""
        configured = (settings.ibkr_eur_stocks_account_id or os.getenv("IBKR_EUR_STOCKS_ACCOUNT_ID", "")).strip()
        if configured:
            return configured
        for acct, tags in (self.account_data or {}).items():
            base = str(((tags or {}).get("NetLiquidation") or {}).get("currency") or "").upper()
            if base == "EUR":
                return acct
        return ""

    def _log_buying_power(self, account: str) -> None:
        """Log available buying power before placing an order."""
        try:
            summary = self.account_summary()
            acct_data = summary.get(account, {})
            bp = acct_data.get("BuyingPower", {}).get("value", "?")
            avail = acct_data.get("AvailableFunds", {}).get("value", "?")
            nav = acct_data.get("NetLiquidation", {}).get("value", "?")
            log.info("PRE-ORDER account=%s NAV=%s AvailableFunds=%s BuyingPower=%s", account, nav, avail, bp)
        except Exception as exc:
            log.warning("PRE-ORDER buying power check failed: %s", exc)

    def _is_closing_sell(self, proposal: dict[str, Any]) -> bool:
        """SELL that only reduces an existing long in the same account (an exit, never a short)."""
        try:
            if str(proposal.get("side") or "").upper() != "SELL":
                return False
            sym = str(proposal.get("symbol") or "").upper()
            acct = str(proposal.get("account") or "")
            qty = float(proposal.get("quantity") or 0)
            held = sum(
                float(p.get("position") or 0)
                for p in self.positions()
                if str(p.get("symbol") or "").upper() == sym and (not acct or str(p.get("account") or "") == acct)
            )
            return qty > 0 and held >= qty
        except Exception:
            return False

    def place_limit_order_validated(self, proposal: dict[str, Any], *, transmit: bool, what_if: bool) -> int:
        """Place order without auto-reconnect — disconnected → raise (dashboard must reconnect)."""
        self.ensure_connected()
        try:
            return self._place_limit_order_validated_once(
                proposal,
                transmit=transmit,
                what_if=what_if,
                skip_contract_details=False,
            )
        except Exception as exc:
            dropped = self._is_disconnect_error(exc) or not self.isConnected()
            log.warning(
                "placeOrder failed dropped=%s: %s — no auto-reconnect (use dashboard)",
                dropped,
                exc,
            )
            raise

    def _place_limit_order_validated_once(
        self,
        proposal: dict[str, Any],
        *,
        transmit: bool,
        what_if: bool,
        skip_contract_details: bool = False,
    ) -> int:
        self._ensure_connected_for_contract_details()
        proposal = self._resolve_order_currency(proposal)
        assert_order_send_allowed(
            symbol=str(proposal.get("symbol") or ""),
            transmit=transmit,
            what_if=what_if,
            closing=self._is_closing_sell(proposal),
        )
        sec_type = str(proposal.get("sec_type") or "STK").upper().strip() or "STK"
        req_ccy = str(proposal.get("currency") or "").upper()
        is_eu = req_ccy == "EUR" and (
            proposal.get("primary_exchange")
            or str(proposal.get("symbol") or "").upper() in self._EU_LOCAL_PRIMARY
        )
        if is_eu and skip_contract_details:
            raise RuntimeError(
                f"EU {proposal.get('symbol')}: skip_contract_details forbidden — "
                "must verify local EUR contract"
            )
        if sec_type == "STK" and not skip_contract_details:
            contract = self._qualify_stock_contract(proposal)
        else:
            contract = self._basic_contract_from_proposal(proposal)
        log.info(
            "placeOrder contract %s sec=%s exchange=%s primary=%s currency=%s qty=%s lmt=%s",
            contract.symbol,
            contract.secType,
            contract.exchange,
            getattr(contract, "primaryExchange", ""),
            contract.currency,
            proposal.get("quantity"),
            proposal.get("limit_price"),
        )
        details = None
        if not skip_contract_details and getattr(contract, "conId", 0) in (0, None):
            try:
                details_list = self._resolve_contract_details(contract)
                details = details_list[0] if details_list else None
            except Exception as exc:
                if is_eu:
                    raise
                log.warning("reqContractDetails failed (%s) — contrato básico %s", exc, contract.symbol)
                details = None
                contract = self._basic_contract_from_proposal(proposal)
        elif skip_contract_details:
            log.warning("skip reqContractDetails — contrato básico %s %s %s", contract.symbol, contract.secType, contract.exchange)

        if details is not None:
            qualified = getattr(details, "contract", None)
            if qualified is not None:
                contract = qualified
            if bool(proposal.get("fractional")):
                if not self._contract_allows_fractional(details, proposal):
                    raise RuntimeError(f"{contract.symbol}: contrato no admite fracciones")
                normalized_qty = self._normalize_fractional_quantity(float(proposal["quantity"]), details)
            else:
                normalized_qty = self._normalize_quantity(float(proposal["quantity"]), details)
            normalized_price = float(proposal["limit_price"])
        else:
            # Already qualified via cache/conId or basic contract
            if getattr(contract, "conId", 0) in (0, None):
                if is_eu:
                    raise RuntimeError(
                        f"EU {contract.symbol}: no verified conId — refuse basic SMART/USD"
                    )
                contract = self._basic_contract_from_proposal(proposal)
            qty = float(proposal["quantity"])
            price = float(proposal["limit_price"])
            if sec_type == "CRYPTO":
                normalized_qty = qty
                normalized_price = price
            else:
                if bool(proposal.get("fractional")) or IBKRClient._is_fractional_share_qty(qty):
                    IBKRClient._assert_fractional_order_allowed(qty)
                    normalized_qty = float(qty)
                else:
                    normalized_qty = float(max(1, int(qty)))
                normalized_price = price
        stop_loss = proposal.get("stop_loss")
        take_profit = proposal.get("take_profit")
        tick_meta: dict[str, Any] = {}
        if sec_type != "CRYPTO":
            min_tick, tick_rules = self._tick_info_for_contract(contract, details)
            px = normalize_bracket_prices(
                side=str(proposal.get("side") or "BUY"),
                entry=float(proposal["limit_price"]),
                take_profit=float(take_profit) if take_profit else None,
                stop_loss=float(stop_loss) if stop_loss else None,
                min_tick=min_tick,
                rules=tick_rules,
            )
            tick_meta = {
                "minTick": min_tick,
                "rules": sorted(tick_rules.keys()),
                "raw": {
                    "entry": proposal.get("limit_price"),
                    "tp": take_profit,
                    "sl": stop_loss,
                },
                "normalized": px,
            }
            normalized_price = float(px["entry"])
            if take_profit:
                take_profit = px["take_profit"]
            if stop_loss:
                stop_loss = px["stop_loss"]
            log.info("TICK NORMALIZE %s %s", contract.symbol, tick_meta)
        order = Order()
        order.action = proposal["side"]
        order.orderType = "LMT"
        order.lmtPrice = normalized_price
        size_meta = (
            self._apply_us_stock_order_size(order, proposal, normalized_qty, normalized_price, leg="parent")
            if sec_type == "STK" and req_ccy != "EUR"
            else {
                "mode": "default",
                "totalQuantity": normalized_qty,
                "cashQty": None,
            }
        )
        if sec_type != "STK" or req_ccy == "EUR":
            order.totalQuantity = normalized_qty if sec_type == "CRYPTO" else float(max(1, int(normalized_qty)))
            order.cashQty = 0.0
        order.tif = "DAY"
        crypto = sec_type == "CRYPTO"
        order.outsideRth = True if crypto else (bool(proposal.get("outside_rth")) and settings.allow_outside_rth)
        order.whatIf = what_if
        # IBKR API ≥10.x rejects what-if with transmit=False (321 "What-If order should have
        # transmit flag set to TRUE"). What-if orders are never executed, so transmit=True is safe.
        order.transmit = True if what_if else transmit
        tif = str(proposal.get("tif") or "").upper()
        if tif in {"DAY", "GTC"}:
            order.tif = tif
        elif str(contract.secType or "").upper() == "STK" and str(order.action).upper() == "BUY":
            order.tif = "GTC"
        account = (proposal.get("account") or settings.default_account_id(self.accounts) or "").strip()
        if sec_type == "STK" and str(contract.currency or "").upper() == "EUR":
            eur_account = self._eur_stocks_account()
            if eur_account and eur_account.upper() != account.upper():
                log.warning(
                    "ACCOUNT FIX %s: EUR listing routed to %s (requested %s)",
                    contract.symbol, eur_account, account or "default",
                )
                account = eur_account
        if account:
            order.account = account
        apply_whatif_legacy_attr_compat(order)

        use_bracket = bool(proposal.get("bracket")) and stop_loss and take_profit and str(order.action).upper() == "BUY"
        # Regla dura: ninguna compra de acciones en real sin stop loss y take profit (bracket).
        if (
            sec_type == "STK"
            and str(order.action).upper() == "BUY"
            and transmit
            and not what_if
            and not use_bracket
        ):
            raise OrderRejectedError(
                None,
                "BUY STK sin bracket (stop loss + take profit) — rechazada por regla de seguridad",
                ibkr_status="NO_BRACKET",
            )
        # Parent must not transmit until children attached (live only).
        if use_bracket and transmit and not what_if:
            order.transmit = False
        if use_bracket and what_if:
            # What-if margins only for the parent; children are not sent in what-if mode.
            order.whatIf = True
            order.transmit = True
            use_bracket = False

        notional = (
            float(order.cashQty)
            if getattr(order, "cashQty", 0) and float(getattr(order, "cashQty", 0) or 0) > 0
            else normalized_qty * normalized_price
        )
        # Serialize allocate+placeOrder so two threads never share the same order id (IBKR 103).
        with self._order_id_lock:
            tp_id = sl_id = 0
            if use_bracket:
                parent_id, tp_id, sl_id = allocate_consecutive_order_ids(self, 3)
                order_id = parent_id
            else:
                order_id = self._allocate_order_id()
            log.info(
                "PLACING ORDER id=%s %s %s qty=%s cashQty=%s mode=%s lmt=%s notional=%.2f transmit=%s whatIf=%s acct=%s outsideRth=%s bracket=%s",
                order_id,
                order.action,
                contract.symbol,
                order.totalQuantity,
                getattr(order, "cashQty", None),
                size_meta.get("mode"),
                normalized_price,
                notional,
                order.transmit,
                what_if,
                account,
                order.outsideRth,
                use_bracket,
            )
            self._log_buying_power(account)

            ack = threading.Event()
            self.place_ack_events[order_id] = ack
            self.place_ack_status.pop(order_id, None)
            self.place_ack_errors.pop(order_id, None)
            self.place_ack_perm_id.pop(order_id, None)
            self.order_context[order_id] = {
                "kind": "ORDER",
                "symbol": contract.symbol,
                "currency": contract.currency,
                "account": account,
            }
            if use_bracket:
                for child_id, leg_name in ((tp_id, "BRACKET_TP"), (sl_id, "BRACKET_SL")):
                    self.place_ack_events[child_id] = threading.Event()
                    self.place_ack_status.pop(child_id, None)
                    self.place_ack_errors.pop(child_id, None)
                    self._bracket_child_parent[child_id] = order_id
                    self.order_context[child_id] = {
                        "kind": leg_name,
                        "symbol": contract.symbol,
                        "currency": contract.currency,
                        "account": account,
                    }
            try:
                self.placeOrder(order_id, contract, order)
                if use_bracket:
                    parent_id = order_id
                    tp = Order()
                    tp.action = "SELL"
                    tp.orderType = "LMT"
                    tp_meta = self._apply_us_stock_order_size(
                        tp, proposal, normalized_qty, normalized_price, leg="child",
                    )
                    tp.lmtPrice = float(take_profit)
                    tp.parentId = parent_id
                    tp.tif = "GTC"
                    tp.outsideRth = bool(order.outsideRth)
                    tp.transmit = False
                    tp.whatIf = what_if
                    if account:
                        tp.account = account
                    apply_order_legacy_attr_compat(tp)
                    self.placeOrder(tp_id, contract, tp)
                    sl = Order()
                    sl.action = "SELL"
                    sl.orderType = "STP"
                    sl_meta = self._apply_us_stock_order_size(
                        sl, proposal, normalized_qty, normalized_price, leg="child",
                    )
                    sl.auxPrice = float(stop_loss)
                    sl.parentId = parent_id
                    sl.tif = "GTC"
                    sl.outsideRth = bool(order.outsideRth)
                    sl.transmit = bool(transmit) and not what_if
                    sl.whatIf = what_if
                    if account:
                        sl.account = account
                    apply_order_legacy_attr_compat(sl)
                    self.placeOrder(sl_id, contract, sl)
                    self._last_bracket_ids = {
                        "parent": parent_id,
                        "takeProfit": tp_id,
                        "stopLoss": sl_id,
                    }
                    log.info(
                        "BRACKET attached parent=%s TP=%s@%.4f SL=%s@%.4f transmit_last=%s",
                        parent_id,
                        tp_id,
                        float(take_profit),
                        sl_id,
                        float(stop_loss),
                        sl.transmit,
                    )
            except Exception as exc:
                raise ConnectionError(f"placeOrder failed (socket): {exc}") from exc
        if not self.isConnected():
            raise ConnectionError("IBKR disconnected during placeOrder")
        ack.wait(IBKR_WAIT_TIMEOUT_SEC)
        if use_bracket:
            # Child legs (TP/SL) can be rejected (e.g. 110 tick) while the parent never
            # transmits → parent shows NO_ACK. Surface the child's real IBKR error.
            for child_id in (tp_id, sl_id):
                child_errs = self.place_ack_errors.pop(child_id, [])
                for err in child_errs:
                    tagged = dict(err)
                    leg = self.order_context.get(child_id, {}).get("kind", "BRACKET_CHILD")
                    tagged["message"] = f"{err.get('message')} [{leg} id={child_id}]"
                    self.place_ack_errors.setdefault(order_id, []).append(tagged)
                self.place_ack_events.pop(child_id, None)
                self.place_ack_status.pop(child_id, None)
                self._bracket_child_parent.pop(child_id, None)
                self.order_context.pop(child_id, None)
        errors = self.place_ack_errors.get(order_id, [])
        status = self.place_ack_status.get(order_id, "NO_ACK")
        log.info("PLACE RESULT id=%s status=%s errors=%d", order_id, status, len(errors))
        for err in errors:
            log.warning("  err code=%s: %s", err.get("code"), err.get("message"))

        disconnect_codes = {502, 504, 1100, 1101, 1102, 1300, 2110}
        if any(int(err["code"]) in disconnect_codes for err in errors):
            raise ConnectionError(
                f"IBKR disconnected during placeOrder: {errors[-1]['code']} {errors[-1]['message']}"
            )

        if (
            not what_if
            and transmit
            and status in IBKR_REJECTED_STATUSES
            and str(status).upper() == "NO_ACK"
        ):
            record_place_no_ack(str(proposal.get("symbol") or contract.symbol))

        if what_if:
            self.order_context.pop(order_id, None)
            return order_id

        # Reject codes + NO_ACK / Inactive / Cancelled — never return as success
        assert_place_ack_accepted(self, order_id)

        # Post-place verification
        try:
            time.sleep(2)
            verify_orders = self.open_orders()
            matched = [o for o in verify_orders if o.get("orderId") == order_id]
            if matched:
                v = matched[0]
                log.info(
                    "POST-PLACE VERIFY id=%s status=%s warningText=%s",
                    order_id, v.get("status"), v.get("warningText") or "none",
                )
            else:
                log.warning(
                    "ORDER id=%s NOT FOUND in open orders after 2s — "
                    "instantly filled, auto-cancelled, or silently rejected",
                    order_id,
                )
        except Exception as exc:
            log.warning("POST-PLACE VERIFY failed: %s", exc)
        self.order_context.pop(order_id, None)

        return order_id

    def probe_crypto_permission(
        self,
        *,
        account: str,
        symbol: str = "BTC",
        quantity: float = 0.001,
        limit_price: float = 1.0,
    ) -> dict[str, Any]:
        """whatIf CRYPTO/PAXOS order (no transmit) — detect error 460 trading permissions."""
        self.ensure_connected()
        proposal = {
            "symbol": (symbol or "BTC").upper().strip(),
            "side": "BUY",
            "quantity": float(quantity),
            "limit_price": float(limit_price),
            "sec_type": "CRYPTO",
            "exchange": "PAXOS",
            "currency": "USD",
            "account": (account or "").strip(),
            "outside_rth": True,
            "tif": "DAY",
        }
        contract = self._basic_contract_from_proposal(proposal)
        order = Order()
        order.action = "BUY"
        order.orderType = "LMT"
        order.totalQuantity = float(quantity)
        order.lmtPrice = float(limit_price)
        order.tif = "DAY"
        order.outsideRth = True
        order.whatIf = True
        order.transmit = True  # what-if only; API ≥10.x requires transmit=True (error 321)
        if proposal["account"]:
            order.account = proposal["account"]
        apply_whatif_legacy_attr_compat(order)

        with self._order_id_lock:
            order_id = self._allocate_order_id()
            ack = threading.Event()
            self.place_ack_events[order_id] = ack
            self.place_ack_status.pop(order_id, None)
            self.place_ack_errors.pop(order_id, None)
            self.place_ack_perm_id.pop(order_id, None)
            self.order_context[order_id] = {
                "kind": "WHATIF_CRYPTO",
                "symbol": contract.symbol,
                "currency": contract.currency,
                "account": proposal["account"],
            }
            log.info(
                "CRYPTO PERMISSION PROBE whatIf id=%s %s CRYPTO/PAXOS acct=%s qty=%s lmt=%s",
                order_id,
                contract.symbol,
                proposal["account"],
                quantity,
                limit_price,
            )
            try:
                self.placeOrder(order_id, contract, order)
            except Exception as exc:
                self.order_context.pop(order_id, None)
                raise ConnectionError(f"placeOrder whatIf failed: {exc}") from exc

        ack.wait(IBKR_WAIT_TIMEOUT_SEC)
        errors = list(self.place_ack_errors.get(order_id, []))
        status = self.place_ack_status.get(order_id, "NO_ACK")
        self.order_context.pop(order_id, None)

        err_460 = next((e for e in errors if int(e.get("code", 0)) == 460), None)
        other_reject = next(
            (e for e in errors if int(e.get("code", 0)) in IBKR_ORDER_REJECT_CODES),
            None,
        )
        if err_460 is not None:
            msg = str(err_460.get("message") or "No trading permissions")
            return {
                "allowed": False,
                "permissionGranted": False,
                "code": 460,
                "message": msg,
                "reject_reason": f"460 {msg}",
                "ibkrStatus": status,
                "account": proposal["account"],
                "orderId": order_id,
                "whatIf": True,
                "errors": errors,
            }
        if other_reject is not None:
            code = int(other_reject.get("code", 0))
            msg = str(other_reject.get("message") or "rejected")
            # Non-460 reject — permission may still be missing vs other issue
            granted = code != 460 and "no trading permissions" not in msg.lower()
            return {
                "allowed": False,
                "permissionGranted": granted,
                "code": code,
                "message": msg,
                "reject_reason": f"{code} {msg}",
                "ibkrStatus": status,
                "account": proposal["account"],
                "orderId": order_id,
                "whatIf": True,
                "errors": errors,
            }

        # No 460 → crypto trading permission is present (whatIf may still be NO_ACK)
        return {
            "allowed": True,
            "permissionGranted": True,
            "code": None,
            "message": status if status != "NO_ACK" else "ok",
            "reject_reason": None,
            "ibkrStatus": status,
            "account": proposal["account"],
            "orderId": order_id,
            "whatIf": True,
            "errors": errors,
        }

    def probe_fractional_whatif(
        self,
        *,
        account: str,
        symbol: str = "AAPL",
        quantity: float = 0.1,
        limit_price: float | None = None,
    ) -> dict[str, Any]:
        """Fractional share what-if (transmit=False, whatIf=True) — never a live order."""
        sym = (symbol or "AAPL").upper().strip()
        qty = float(quantity)
        self._assert_fractional_order_allowed(qty)
        lmt = float(limit_price) if limit_price is not None and limit_price > 0 else 200.0
        notional = max(25.0, round(qty * lmt, 2))
        proposal = {
            "symbol": sym,
            "side": "BUY",
            "quantity": qty,
            "limit_price": lmt,
            "sec_type": "STK",
            "exchange": "SMART",
            "currency": "USD",
            "account": (account or "").strip(),
            "fractional": True,
            "cash_qty_usd": notional,
            "bracket": False,
        }
        try:
            order_id = self.place_limit_order_validated(proposal, transmit=False, what_if=True)
        except Exception as exc:
            return {
                "ok": False,
                "whatIf": True,
                "transmit": False,
                "connected": self.isConnected(),
                "error": str(exc),
                "symbol": sym,
                "account": proposal["account"],
                "quantity": qty,
                "ibapi": IBAPI_INFO,
            }
        errors = self.place_ack_errors.get(order_id, [])
        status = self.place_ack_status.get(order_id, "NO_ACK")
        blocked_10285 = any(int(e.get("code") or 0) == 10285 for e in errors)
        return {
            "ok": status not in IBKR_REJECTED_STATUSES and not blocked_10285,
            "whatIf": True,
            "transmit": False,
            "symbol": sym,
            "account": proposal["account"],
            "quantity": qty,
            "limitPrice": lmt,
            "orderId": order_id,
            "ibkrStatus": status,
            "errors": errors,
            "ibapi": IBAPI_INFO,
            "blocked10285": blocked_10285,
        }

    def probe_bracket_whatif(
        self,
        *,
        account: str,
        symbol: str,
        quantity: float = 1.0,
        limit_price: float | None = None,
        stop_loss: float | None = None,
        take_profit: float | None = None,
    ) -> dict[str, Any]:
        """Bracket what-if (no transmit) — validates three distinct order ids + IBKR response."""
        sym = (symbol or "BAC").upper().strip()
        lmt = float(limit_price) if limit_price is not None else 40.0
        sl = float(stop_loss) if stop_loss is not None else round(lmt * 0.98, 2)
        tp = float(take_profit) if take_profit is not None else round(lmt * 1.06, 2)
        proposal = {
            "symbol": sym,
            "side": "BUY",
            "quantity": float(quantity),
            "limit_price": lmt,
            "sec_type": "STK",
            "exchange": "SMART",
            "currency": "USD",
            "account": (account or "").strip(),
            "bracket": True,
            "stop_loss": sl,
            "take_profit": tp,
        }
        try:
            parent_id = self.place_limit_order_validated(proposal, transmit=False, what_if=True)
        except Exception as exc:
            return {
                "ok": False,
                "connected": self.isConnected(),
                "error": str(exc),
                "symbol": sym,
                "account": proposal["account"],
                "whatIf": True,
            }
        errors = self.place_ack_errors.get(parent_id, [])
        status = self.place_ack_status.get(parent_id, "NO_ACK")
        order_ids = getattr(self, "_last_bracket_ids", None) or {
            "parent": parent_id,
            "takeProfit": parent_id + 1,
            "stopLoss": parent_id + 2,
        }
        id_vals = list(order_ids.values())
        return {
            "ok": True,
            "whatIf": True,
            "symbol": sym,
            "account": proposal["account"],
            "orderIds": order_ids,
            "distinctIds": len(set(id_vals)) == 3,
            "ibkrStatus": status,
            "errors": errors,
            "parentOrderId": parent_id,
        }

    def place_forex_limit_order(
        self,
        pair: dict[str, Any],
        *,
        side: str,
        quantity: float,
        limit_price: float,
        transmit: bool,
        account: str,
    ) -> int:
        """Place FOREX LMT with secType=CASH and exchange=IDEALPRO (avoids IBKR 321)."""
        try:
            from .forex_pairs import build_cash_contract
        except ImportError:
            from forex_pairs import build_cash_contract  # type: ignore

        self.ensure_connected()
        assert_order_send_allowed(symbol=str(pair.get("symbol") or ""), transmit=transmit, what_if=False)

        contract = build_cash_contract(pair)
        details = None
        try:
            details_list = self._resolve_contract_details(contract)
            details = details_list[0] if details_list else None
            qualified = getattr(details, "contract", None) if details else None
            if qualified is not None:
                contract = qualified
        except Exception:
            contract = build_cash_contract(pair)
            details = None

        contract.symbol = str(pair["symbol"])
        contract.secType = "CASH"
        contract.currency = str(pair["currency"])
        contract.exchange = "IDEALPRO"

        qty = float(quantity)
        if details is not None:
            try:
                qty = self._normalize_quantity(qty, details)
            except Exception:
                pass
        cap = min(float(settings.max_forex_order_units), 25_000.0)
        floor = float(settings.forex_min_units)
        if floor > cap:
            floor = cap
        qty = max(floor, min(cap, qty))

        price = float(limit_price)
        if details is not None:
            try:
                rules = self._resolve_market_rules(getattr(details, "marketRuleIds", "") or "")
                price = self._normalize_price(price, details, rules)
            except Exception:
                tick = 0.01 if pair.get("jpy_quoted") else 0.00005
                price = float(int(price / tick) * tick) if tick > 0 else price
        else:
            tick = 0.01 if pair.get("jpy_quoted") else 0.00005
            price = float(int(price / tick) * tick) if tick > 0 else price

        order = Order()
        order.action = side
        order.orderType = "LMT"
        order.totalQuantity = qty
        order.lmtPrice = price
        order.tif = "DAY"
        order.outsideRth = False
        order.whatIf = False
        order.transmit = transmit
        if account:
            order.account = account
        apply_whatif_legacy_attr_compat(order)
        notional = qty * price

        with self._order_id_lock:
            order_id = self._allocate_order_id()
            log.info(
                "PLACING FOREX ORDER id=%s %s %s/%s qty=%s lmt=%s notional=%.2f transmit=%s acct=%s",
                order_id, side, contract.symbol, contract.currency, qty, price, notional, transmit, account,
            )
            self._log_buying_power(account)

            ack = threading.Event()
            self.place_ack_events[order_id] = ack
            self.place_ack_status.pop(order_id, None)
            self.place_ack_errors.pop(order_id, None)
            self.place_ack_perm_id.pop(order_id, None)
            self.order_context[order_id] = {
                "kind": "FOREX",
                "pair": f"{contract.symbol}/{contract.currency}",
                "account": account,
            }
            self.placeOrder(order_id, contract, order)
        ack.wait(IBKR_WAIT_TIMEOUT_SEC)
        errors = self.place_ack_errors.get(order_id, [])
        status = self.place_ack_status.get(order_id, "NO_ACK")
        log.info("FOREX PLACE RESULT id=%s status=%s errors=%d", order_id, status, len(errors))
        for err in errors:
            log.warning("  err code=%s: %s", err.get("code"), err.get("message"))

        if transmit and status in IBKR_REJECTED_STATUSES and str(status).upper() == "NO_ACK":
            record_place_no_ack(str(pair.get("symbol") or contract.symbol))

        assert_place_ack_accepted(self, order_id)

        # Post-place verification
        try:
            time.sleep(2)
            verify_orders = self.open_orders()
            matched = [o for o in verify_orders if o.get("orderId") == order_id]
            if matched:
                v = matched[0]
                log.info(
                    "FOREX POST-PLACE VERIFY id=%s status=%s warningText=%s",
                    order_id, v.get("status"), v.get("warningText") or "none",
                )
            else:
                log.warning(
                    "FOREX ORDER id=%s NOT FOUND in open orders after 2s",
                    order_id,
                )
        except Exception as exc:
            log.warning("FOREX POST-PLACE VERIFY failed: %s", exc)
        self.order_context.pop(order_id, None)

        return order_id


    def cancel_order(self, order_id: int) -> None:
        self.ensure_connected()
        oid = int(order_id)
        try:
            from ibapi.order_cancel import OrderCancel

            self.cancelOrder(oid, OrderCancel())
        except (ImportError, TypeError):
            self.cancelOrder(oid)  # type: ignore[call-arg]
        self.presubmitted_seen_at.pop(oid, None)

    def cancel_all_orders(self) -> dict[str, Any]:
        """Cancel every working order via IBKR reqGlobalCancel()."""
        self.ensure_connected()
        log.warning("GLOBAL CANCEL — reqGlobalCancel() for all open orders")
        self.reqGlobalCancel()
        self.presubmitted_seen_at.clear()
        return {"ok": True, "cancelled": "all", "method": "reqGlobalCancel"}

    def protect_position(
        self,
        *,
        symbol: str,
        currency: str,
        account: str,
        quantity: float,
        stop_price: float,
        take_profit: float,
    ) -> dict[str, Any]:
        """Stop loss + take profit (OCA, GTC, reduce via SELL) for an existing LONG position."""
        self.ensure_connected()
        proposal = {
            "symbol": symbol.upper(),
            "currency": currency.upper(),
            "sec_type": "STK",
            "exchange": "SMART",
            "side": "SELL",
        }
        if currency.upper() == "EUR" and symbol.upper() in self._EU_LOCAL_PRIMARY:
            proposal["primary_exchange"] = self._EU_LOCAL_PRIMARY[symbol.upper()]
        contract = self._qualify_stock_contract(proposal)
        min_tick, rules = self._tick_info_for_contract(contract, None)
        sl = round_price(stop_price, "up", min_tick, rules)
        tp = round_price(take_profit, "down", min_tick, rules)
        if not (sl < tp):
            raise RuntimeError(f"precios incoherentes SL={sl} TP={tp}")
        oca = f"PROTECT-{symbol.upper()}-{int(time.time())}"
        placed: list[dict[str, Any]] = []
        with self._order_id_lock:
            tp_id, sl_id = allocate_consecutive_order_ids(self, 2)
            for oid, otype, price in ((tp_id, "LMT", tp), (sl_id, "STP", sl)):
                o = Order()
                o.action = "SELL"
                o.orderType = otype
                o.totalQuantity = float(quantity)
                if otype == "LMT":
                    o.lmtPrice = float(price)
                else:
                    o.auxPrice = float(price)
                o.tif = "GTC"
                o.ocaGroup = oca
                o.ocaType = 1
                o.transmit = True
                o.account = account
                apply_order_legacy_attr_compat(o)
                self.place_ack_events[oid] = threading.Event()
                self.order_context[oid] = {"kind": "PROTECT", "symbol": symbol, "account": account}
                self.placeOrder(oid, contract, o)
                placed.append({"orderId": oid, "type": otype, "price": price})
        time.sleep(3)
        result = []
        for p in placed:
            oid = p["orderId"]
            result.append({**p, "status": self.place_ack_status.get(oid, "NO_ACK"),
                           "errors": [f"{e.get('code')} {e.get('message')}" for e in self.place_ack_errors.get(oid, [])]})
            self.place_ack_events.pop(oid, None)
        log.info("PROTECT %s %s qty=%s SL=%s TP=%s → %s", account, symbol, quantity, sl, tp, result)
        return {"ok": all(r["status"] in IBKR_ACCEPTED_STATUSES for r in result), "oca": oca, "orders": result}

    def convert_eur_to_usd(self, *, account: str, eur: float, what_if: bool = True, ref_bid: float | None = None) -> dict[str, Any]:
        """
        SELL EUR.USD on IDEALPRO (owner request 23/12). Limit 10 pips under the bid, cancelled if it has
        not filled in 45 s, so nothing stays resting. what_if=True only asks IB for margin/commission.
        """
        from .forex_pairs import build_cash_contract, get_pair

        self.ensure_connected()
        pair = get_pair("EURUSD")
        if not pair:
            raise RuntimeError("par EURUSD no definido")
        # ref_bid: live price from another venue when IB serves no EUR.USD quote through the API
        quote = {"bid": ref_bid} if ref_bid else self.forex_quote(pair)
        bid = float(quote.get("bid") or 0)
        if not 0.8 < bid < 1.6:
            raise RuntimeError(f"sin cotización EUR/USD válida: {quote}")
        o = Order()
        o.action = "SELL"
        o.orderType = "LMT"
        o.totalQuantity = float(int(eur))
        o.lmtPrice = round(bid - 0.0010, 4)
        o.tif = "DAY"
        o.account = account
        o.whatIf = bool(what_if)
        o.transmit = True
        apply_order_legacy_attr_compat(o)
        with self._order_id_lock:
            oid = allocate_consecutive_order_ids(self, 1)[0]
            self.place_ack_events[oid] = threading.Event()
            self.order_context[oid] = {"kind": "FXCONV", "symbol": "EURUSD", "account": account}
            self.placeOrder(oid, build_cash_contract(pair), o)
        deadline = time.time() + (15 if what_if else 45)
        status = "NO_ACK"
        while time.time() < deadline:
            time.sleep(0.5)
            status = self.place_ack_status.get(oid, "NO_ACK")
            if status in ("Filled", "Cancelled", "ApiCancelled", "Inactive") or (what_if and status != "NO_ACK"):
                break
        if not what_if and status not in ("Filled", "Cancelled", "ApiCancelled", "Inactive"):
            try:
                from ibapi.order_cancel import OrderCancel

                self.cancelOrder(oid, OrderCancel())
            except (ImportError, TypeError):
                self.cancelOrder(oid)  # type: ignore[call-arg]
            time.sleep(3)
            status = self.place_ack_status.get(oid, status)
        row = next((r for r in reversed(self.orders_data) if r.get("orderId") == oid), {})
        errors = [f"{e.get('code')} {e.get('message')}" for e in self.place_ack_errors.get(oid, [])]
        self.place_ack_events.pop(oid, None)
        out = {"ok": status == "Filled" or (what_if and status not in ("Inactive", "Cancelled", "NO_ACK")), "whatIf": bool(what_if),
               "orderId": oid, "status": status, "eur": o.totalQuantity, "bid": bid, "limit": o.lmtPrice,
               "commission": row.get("commission"), "commissionCurrency": row.get("commissionCurrency"), "errors": errors}
        log.info("FXCONV %s → %s", account, out)
        return out

    def cancel_stale_presubmitted(self, max_age_seconds: float = 300.0) -> dict[str, Any]:
        """Cancel PreSubmitted orders older than max_age_seconds."""
        self.ensure_connected()
        now = time.time()
        open_rows = self.open_orders()
        cancelled: list[dict[str, Any]] = []
        open_ids: set[int] = set()
        for row in open_rows:
            try:
                oid = int(row.get("orderId"))
            except (TypeError, ValueError):
                continue
            open_ids.add(oid)
            status = str(row.get("status") or "")
            # Only stuck *entries* may be cancelled. NEVER bracket children (stop loss / take
            # profit, parentId>0), OCA protection orders or any SELL: those protect open
            # positions and are meant to rest (GTC) — cancelling them left TEF unprotected.
            action = str(row.get("action") or "").upper()
            parent_id = int(row.get("parentId") or 0)
            order_type = str(row.get("orderType") or "").upper()
            if action != "BUY" or parent_id > 0 or order_type in {"STP", "STP LMT", "TRAIL"}:
                self.presubmitted_seen_at.pop(oid, None)
                continue
            if status not in {"PreSubmitted", "Submitted", "PendingSubmit"}:
                self.presubmitted_seen_at.pop(oid, None)
                continue
            first = self.presubmitted_seen_at.setdefault(oid, now)
            age = now - first
            if age < max_age_seconds:
                continue
            try:
                self.cancel_order(oid)
                cancelled.append(
                    {
                        "orderId": oid,
                        "symbol": row.get("symbol"),
                        "status": status,
                        "ageSec": round(age, 1),
                    }
                )
                log.warning(
                    "Cancelled stale %s orderId=%s symbol=%s age=%.0fs",
                    status,
                    oid,
                    row.get("symbol"),
                    age,
                )
            except Exception as exc:
                log.warning("Failed cancelling stale %s %s: %s", status, oid, exc)
        for oid in list(self.presubmitted_seen_at):
            if oid not in open_ids:
                self.presubmitted_seen_at.pop(oid, None)
        return {"ok": True, "cancelled": cancelled, "count": len(cancelled)}


ibkr = IBKRClient()


def require_key(x_internal_api_key: str = Header(default="")) -> None:
    if not x_internal_api_key or not hmac.compare_digest(settings.internal_api_key, x_internal_api_key):
        raise HTTPException(401, "Clave interna no válida")


def evaluate_risk(p: ProposalCreate) -> list[dict[str, Any]]:
    # Live supervised mode: symbol allowlist disabled — risk gates are nominal/qty/currency/exchange.
    symbols = set() if settings.live_trading_enabled else settings.csv_set(settings.allowed_symbols)
    currencies = settings.csv_set(settings.allowed_currencies)
    exchanges = settings.csv_set(settings.allowed_exchanges)
    notional = (
        float(p.cash_qty_usd)
        if p.fractional and p.cash_qty_usd is not None and p.cash_qty_usd > 0
        else p.quantity * p.limit_price
    )
    qty_ok = p.fractional or p.quantity <= settings.max_order_quantity
    symbol_detail: Any = "disabled (live_trading_enabled)" if settings.live_trading_enabled else sorted(symbols)
    checks = [
        {"name": "quantity_limit", "passed": qty_ok, "detail": f"máximo {settings.max_order_quantity}" + (" (fractional)" if p.fractional else "")},
        {"name": "notional_limit", "passed": notional <= settings.max_order_notional, "detail": f"nominal {notional:.2f}; máximo {settings.max_order_notional:.2f}"},
        {
            "name": "fractional_minimum",
            "passed": (not p.fractional) or notional >= 25,
            "detail": "fractional min $25" if p.fractional else "n/a",
        },
        {"name": "symbol_allowlist", "passed": not symbols or p.symbol.upper() in symbols, "detail": symbol_detail},
        {"name": "currency_allowlist", "passed": p.currency.upper() in currencies, "detail": sorted(currencies)},
        {"name": "exchange_allowlist", "passed": p.exchange.upper() in exchanges or (
            p.sec_type.upper() == "CRYPTO" and p.exchange.upper() == "PAXOS"
        ), "detail": sorted(exchanges) + (["PAXOS"] if "PAXOS" not in exchanges else [])},
        {"name": "limit_order_only", "passed": p.order_type == "LMT", "detail": "solo LMT"},
    ]
    return checks


def proposal_from_row(row: sqlite3.Row) -> dict[str, Any]:
    payload = json.loads(row["payload"])
    keys = row.keys()
    return {
        "id": row["id"], "status": row["status"], **payload,
        "risk_checks": json.loads(row["risk_checks"]),
        "created_at": row["created_at"], "expires_at": row["expires_at"],
        "approved_at": row["approved_at"], "executed_at": row["executed_at"],
        "ibkr_order_id": row["ibkr_order_id"], "approval_nonce": row["approval_nonce"],
        "ibkr_status": row["ibkr_status"] if "ibkr_status" in keys else None,
        "ibkr_perm_id": row["ibkr_perm_id"] if "ibkr_perm_id" in keys else None,
        "reject_reason": row["reject_reason"] if "reject_reason" in keys else None,
    }


def mark_proposal_rejected(
    proposal_id: str,
    *,
    reason: str,
    ibkr_status: str | None = None,
    ibkr_order_id: int | None = None,
    ibkr_perm_id: int | None = None,
) -> dict[str, Any]:
    with db() as connection:
        connection.execute(
            """
            UPDATE proposals
            SET status='REJECTED',
                reject_reason=?,
                ibkr_status=?,
                ibkr_order_id=COALESCE(?, ibkr_order_id),
                ibkr_perm_id=COALESCE(?, ibkr_perm_id)
            WHERE id=?
            """,
            (reason, ibkr_status, ibkr_order_id, ibkr_perm_id, proposal_id),
        )
    audit(
        "ORDER_REJECTED",
        proposal_id,
        {
            "reason": reason,
            "ibkrStatus": ibkr_status,
            "ibkrOrderId": ibkr_order_id,
            "ibkrPermId": ibkr_perm_id,
        },
    )
    return get_proposal(proposal_id)


def get_proposal(proposal_id: str) -> dict[str, Any]:
    with db() as connection:
        row = connection.execute("SELECT * FROM proposals WHERE id=?", (proposal_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Propuesta no encontrada")
    return proposal_from_row(row)


def approval_token(proposal_id: str, nonce: str, expiry: int) -> str:
    body = json.dumps({"id": proposal_id, "nonce": nonce, "exp": expiry}, separators=(",", ":"), sort_keys=True).encode()
    signature = hmac.new(settings.approval_secret.encode(), body, hashlib.sha256).hexdigest()
    return f"{body.hex()}.{signature}"


def verify_token(token: str, proposal_id: str, nonce: str) -> None:
    try:
        raw_hex, signature = token.split(".", 1)
        raw = bytes.fromhex(raw_hex)
        expected = hmac.new(settings.approval_secret.encode(), raw, hashlib.sha256).hexdigest()
        body = json.loads(raw.decode())
        valid = hmac.compare_digest(expected, signature) and body["id"] == proposal_id and body["nonce"] == nonce and int(body["exp"]) >= int(time.time())
        if not valid:
            raise ValueError
    except Exception as exc:
        raise HTTPException(403, "Token de aprobación no válido o caducado") from exc


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    yield
    if ibkr.isConnected():
        ibkr.disconnect()


app = FastAPI(title="ForgeOS IBKR Broker", version="1.0.0", lifespan=lifespan)
auth = [Depends(require_key)]


@app.get("/health", dependencies=auth)
def health():
    return {"ok": True, "liveTradingEnabled": settings.live_trading_enabled, "ibkrReadOnly": settings.ibkr_read_only, "emergencyStop": emergency_stop()}


@app.post("/api/ibkr/connect", dependencies=auth)
def connect():
    try:
        result = ibkr.connect_gateway()
        audit("IBKR_CONNECTED", None, result)
        return result
    except Exception as exc:
        audit("IBKR_CONNECT_FAILED", None, {"error": str(exc)})
        raise HTTPException(503, str(exc)) from exc


@app.post("/api/ibkr/reconnect", dependencies=auth)
def reconnect():
    """Reset socket state and reconnect to TWS/Gateway."""
    try:
        ibkr._reset_socket_state()
        result = ibkr.connect_gateway()
        audit("IBKR_RECONNECTED", None, result)
        return {**result, "reconnected": True}
    except Exception as exc:
        audit("IBKR_RECONNECT_FAILED", None, {"error": str(exc)})
        raise HTTPException(503, str(exc)) from exc


def _login_state_from_logs(text: str, now: datetime, max_wait_s: float) -> tuple[bool, str]:
    """
    Is the phone approval (2FA) still pending, judging by IBC's own lines? socat writes two
    "Connection refused" lines every few seconds, so everything that is not IBC is dropped first.
    A request older than max_wait_s has expired: False lets the caller restart and send a new one.
    """
    lines = [ln for ln in text.splitlines() if " IBC: " in ln]
    pending = -1
    for i, ln in enumerate(lines):
        if "Second Factor Authentication initiated" in ln:
            pending = i
        elif "Login has completed" in ln or "IBC closing" in ln:
            pending = -1
    if pending < 0:
        return False, ""
    try:
        # "2026-12-20 17:29:27:677 IBC: ..." (container clock = UTC)
        asked = datetime.strptime(lines[pending][:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        age = (now - asked).total_seconds()
    except ValueError:
        return True, "esperando aprobación 2FA en el móvil"
    if age > max_wait_s:
        return False, f"aprobación 2FA caducada ({int(age // 60)} min)"
    return True, f"esperando aprobación 2FA en el móvil ({int(age // 60)} min)"


def _gateway_login_in_progress(container: str) -> tuple[bool, str]:
    """True while the gateway container is young or waiting for the phone approval (2FA)."""
    min_up = float(os.getenv("IB_GATEWAY_MIN_UPTIME_S") or 600)
    max_wait = float(os.getenv("IB_2FA_WAIT_MAX_S") or 6 * 3600)
    now = datetime.now(timezone.utc)
    try:
        started = subprocess.run(["docker", "inspect", container, "--format", "{{.State.StartedAt}}"], capture_output=True, text=True, timeout=15).stdout.strip()
        if started:
            t = datetime.strptime(started[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
            age = (now - t).total_seconds()
            if age < min_up:
                return True, f"arrancado hace {int(age)} s"
        logs = subprocess.run(["docker", "logs", "--since", "48h", container], capture_output=True, text=True, errors="replace", timeout=60)
        return _login_state_from_logs((logs.stdout or "") + "\n" + (logs.stderr or ""), now, max_wait)
    except Exception as exc:  # noqa: BLE001
        return False, f"no se pudo comprobar: {exc}"


@app.post("/api/ibkr/auto-reconnect", dependencies=auth)
def auto_reconnect():
    """
    Autonomous reconnect: soft reconnect → docker restart ib-gateway → wait 45s → retry (max 3).
    Container name from IB_GATEWAY_CONTAINER (default: ib-gateway).
    """
    container = (os.getenv("IB_GATEWAY_CONTAINER") or "ib-gateway").strip() or "ib-gateway"
    attempts: list[dict[str, Any]] = []
    max_attempts = 3

    def _try_connect(label: str) -> dict[str, Any]:
        try:
            if ibkr.isConnected():
                return {"ok": True, "label": label, **ibkr.status()}
            ibkr._reset_socket_state()
            result = ibkr.connect_gateway()
            return {"ok": bool(result.get("connected")), "label": label, **result}
        except Exception as exc:
            return {"ok": False, "label": label, "error": str(exc), "connected": False}

    for attempt in range(1, max_attempts + 1):
        log.warning("[AutoReconnect] Intento %s/%s reconectando IBKR...", attempt, max_attempts)
        soft = _try_connect(f"soft-{attempt}")
        attempts.append(soft)
        if soft.get("ok") and soft.get("connected"):
            audit("IBKR_AUTO_RECONNECT_OK", None, {"attempt": attempt, "mode": "soft", "attempts": attempts})
            return {
                "ok": True,
                "connected": True,
                "attempt": attempt,
                "mode": "soft",
                "attempts": attempts,
                **ibkr.status(),
            }

        # Hard path: restart gateway container then wait.
        # 20/12: never restart a gateway that is still logging in — each restart killed the pending
        # 2FA approval and sent a new phone notification (owner approved several and none took).
        waiting, why = _gateway_login_in_progress(container)
        if waiting:
            log.warning("[AutoReconnect] gateway %s en inicio de sesión (%s) — no se reinicia", container, why)
            audit("IBKR_AUTO_RECONNECT_WAIT_LOGIN", None, {"attempt": attempt, "reason": why})
            return {"ok": False, "waitingForLogin": True, "reason": why, "attempts": attempts, **ibkr.status()}
        restart_info: dict[str, Any] = {"container": container}
        try:
            proc = subprocess.run(
                ["docker", "restart", container],
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            restart_info["returncode"] = proc.returncode
            restart_info["stdout"] = (proc.stdout or "").strip()[-400:]
            restart_info["stderr"] = (proc.stderr or "").strip()[-400:]
            log.warning(
                "[AutoReconnect] docker restart %s rc=%s",
                container,
                proc.returncode,
            )
        except FileNotFoundError:
            restart_info["error"] = "docker CLI not found"
            log.warning("[AutoReconnect] docker CLI not found — skip container restart")
        except Exception as exc:
            restart_info["error"] = str(exc)
            log.warning("[AutoReconnect] docker restart failed: %s", exc)

        log.info("[AutoReconnect] Esperando 45s tras restart...")
        time.sleep(45)
        hard = _try_connect(f"hard-{attempt}")
        hard["dockerRestart"] = restart_info
        attempts.append(hard)
        if hard.get("ok") and hard.get("connected"):
            audit(
                "IBKR_AUTO_RECONNECT_OK",
                None,
                {"attempt": attempt, "mode": "docker-restart", "attempts": attempts},
            )
            return {
                "ok": True,
                "connected": True,
                "attempt": attempt,
                "mode": "docker-restart",
                "attempts": attempts,
                **ibkr.status(),
            }

    audit("IBKR_AUTO_RECONNECT_FAILED", None, {"attempts": attempts})
    return {
        "ok": False,
        "connected": False,
        "attempt": max_attempts,
        "mode": "exhausted",
        "attempts": attempts,
        "message": "Requires manual 2FA / IBC login",
        **ibkr.status(),
    }


@app.delete("/api/ibkr/orders/cancel-all", dependencies=auth)
def cancel_all_ibkr_orders():
    """Cancel all open IBKR orders via reqGlobalCancel()."""
    if emergency_stop():
        raise HTTPException(423, "Parada de emergencia activada")
    if not settings.live_trading_enabled:
        raise HTTPException(423, "LIVE_TRADING_ENABLED está desactivado")
    if settings.ibkr_read_only:
        raise HTTPException(423, "IBKR_READ_ONLY sigue activado")
    try:
        result = ibkr.cancel_all_orders()
        audit("ORDERS_CANCEL_ALL", None, result)
        return result
    except Exception as exc:
        audit("ORDERS_CANCEL_ALL_FAILED", None, {"error": str(exc)})
        raise HTTPException(503, str(exc)) from exc


class ConvertEurUsdRequest(BaseModel):
    account: str = Field(min_length=1, max_length=32)
    eur: float = Field(ge=50, le=1000)
    what_if: bool = True
    ref_bid: float | None = Field(default=None, gt=0.8, lt=1.6)


@app.post("/api/ibkr/convert-eur-usd", dependencies=auth)
def convert_eur_usd(body: ConvertEurUsdRequest):
    """EUR → USD in one account; what_if (default) never sends a real order."""
    if emergency_stop():
        raise HTTPException(423, "Parada de emergencia activada")
    if not settings.live_trading_enabled or settings.ibkr_read_only:
        raise HTTPException(423, "Live trading desactivado o IBKR_READ_ONLY")
    try:
        out = ibkr.convert_eur_to_usd(account=body.account.strip(), eur=body.eur, what_if=body.what_if, ref_bid=body.ref_bid)
        if not body.what_if:
            audit("FX_CONVERT_EUR_USD", "EURUSD", out)
        return out
    except Exception as exc:
        raise HTTPException(503, str(exc)) from exc


class ProtectPositionRequest(BaseModel):
    symbol: str = Field(min_length=1, max_length=12)
    currency: Literal["USD", "EUR"] = "EUR"
    account: str = Field(min_length=1, max_length=32)
    quantity: float = Field(gt=0)
    stop_price: float = Field(gt=0)
    take_profit: float = Field(gt=0)


@app.post("/api/ibkr/protect-position", dependencies=auth)
def protect_position(body: ProtectPositionRequest):
    """Re-attach stop loss + take profit (OCA GTC) to an existing long position."""
    if emergency_stop():
        raise HTTPException(423, "Parada de emergencia activada")
    if not settings.live_trading_enabled or settings.ibkr_read_only:
        raise HTTPException(423, "Live trading desactivado o IBKR_READ_ONLY")
    try:
        out = ibkr.protect_position(
            symbol=body.symbol, currency=body.currency, account=body.account.strip(),
            quantity=body.quantity, stop_price=body.stop_price, take_profit=body.take_profit,
        )
        audit("POSITION_PROTECTED", body.symbol, out)
        return out
    except Exception as exc:
        raise HTTPException(503, str(exc)) from exc


@app.post("/api/ibkr/orders/cancel-stale-presubmitted", dependencies=auth)
def cancel_stale_presubmitted(maxAgeSec: float = 300.0):
    """Cancel PreSubmitted/Submitted orders older than maxAgeSec (default 5 min)."""
    if emergency_stop():
        raise HTTPException(423, "Parada de emergencia activada")
    if not settings.live_trading_enabled:
        raise HTTPException(423, "LIVE_TRADING_ENABLED está desactivado")
    if settings.ibkr_read_only:
        raise HTTPException(423, "IBKR_READ_ONLY sigue activado")
    try:
        age = max(30.0, float(maxAgeSec or 300.0))
        result = ibkr.cancel_stale_presubmitted(age)
        audit("ORDERS_CANCEL_STALE", None, result)
        return result
    except Exception as exc:
        audit("ORDERS_CANCEL_STALE_FAILED", None, {"error": str(exc)})
        raise HTTPException(503, str(exc)) from exc


@app.get("/api/ibkr/status", dependencies=auth)
def status():
    return ibkr.status()


class CryptoPermissionProbeRequest(BaseModel):
    account: str = Field(min_length=1, max_length=32)
    symbol: str = Field(default="BTC", min_length=2, max_length=12)
    quantity: float = Field(default=0.001, gt=0)
    limit_price: float = Field(default=1.0, gt=0)


@app.post("/api/ibkr/crypto/permission-probe", dependencies=auth)
def crypto_permission_probe(body: CryptoPermissionProbeRequest):
    """Daily whatIf BTC CRYPTO/PAXOS — detect whether error 460 (no trading permissions) is gone."""
    try:
        result = ibkr.probe_crypto_permission(
            account=body.account.strip().upper(),
            symbol=(body.symbol or "BTC").strip().upper(),
            quantity=float(body.quantity),
            limit_price=float(body.limit_price),
        )
        audit(
            "CRYPTO_PERMISSION_PROBE",
            body.account.strip().upper(),
            {
                "permissionGranted": result.get("permissionGranted"),
                "code": result.get("code"),
                "message": result.get("message"),
            },
        )
        return result
    except Exception as exc:
        audit("CRYPTO_PERMISSION_PROBE_FAILED", body.account, {"error": str(exc)})
        raise HTTPException(503, str(exc)) from exc


class BracketWhatIfProbeRequest(BaseModel):
    account: str = Field(default="U24225949", min_length=1, max_length=32)
    symbol: str = Field(default="BAC", min_length=1, max_length=12)
    quantity: float = Field(default=1.0, gt=0)
    limit_price: float | None = Field(default=None, gt=0)
    stop_loss: float | None = Field(default=None, gt=0)
    take_profit: float | None = Field(default=None, gt=0)


class FractionalWhatIfProbeRequest(BaseModel):
    account: str = Field(default="U24225949", min_length=1, max_length=32)
    symbol: str = Field(default="AAPL", min_length=1, max_length=12)
    quantity: float = Field(default=0.1, gt=0)
    limit_price: float | None = Field(default=None, gt=0)


@app.post("/api/ibkr/fractional-whatif-probe", dependencies=auth)
def fractional_whatif_probe(body: FractionalWhatIfProbeRequest):
    """What-if fractional BUY (default 0.1 AAPL) — transmit=False; skips if TWS offline."""
    if not ibkr.isConnected():
        return {
            "ok": False,
            "skipped": True,
            "reason": "TWS not connected",
            "whatIf": True,
            "transmit": False,
        }
    try:
        return ibkr.probe_fractional_whatif(
            account=body.account.strip(),
            symbol=body.symbol.strip().upper(),
            quantity=float(body.quantity),
            limit_price=body.limit_price,
        )
    except Exception as exc:
        raise HTTPException(503, str(exc)) from exc


@app.post("/api/ibkr/bracket-whatif-probe", dependencies=auth)
def bracket_whatif_probe(body: BracketWhatIfProbeRequest):
    """What-if bracket (BAC default) — never transmits; skips if TWS offline."""
    if not ibkr.isConnected():
        return {
            "ok": False,
            "skipped": True,
            "reason": "TWS not connected",
            "whatIf": True,
        }
    try:
        return ibkr.probe_bracket_whatif(
            account=body.account.strip(),
            symbol=body.symbol.strip().upper(),
            quantity=float(body.quantity),
            limit_price=body.limit_price,
            stop_loss=body.stop_loss,
            take_profit=body.take_profit,
        )
    except Exception as exc:
        raise HTTPException(503, str(exc)) from exc


def _offline_read_error(exc: Exception) -> dict[str, Any]:
    """Structured offline-safe payload when TWS is down — never invents account data."""
    message = str(exc)
    state = "TWS_OFFLINE" if "offline" in message.lower() or "nothing listening" in message.lower() else "UNAVAILABLE"
    return {
        "connected": False,
        "state": state,
        "error": message,
        "twsReachable": ibkr._tws_reachable(),
        "ibkrReadOnly": settings.ibkr_read_only,
        "liveTradingEnabled": settings.live_trading_enabled,
    }


@app.get("/api/ibkr/account", dependencies=auth)
def account():
    try:
        return ibkr.account_summary()
    except Exception as exc:
        # Offline-safe JSON (not empty 503) so UIs can show TWS_OFFLINE honestly.
        raise HTTPException(status_code=503, detail=_offline_read_error(exc)) from exc


@app.get("/api/ibkr/positions", dependencies=auth)
def positions():
    try:
        return ibkr.positions()
    except Exception as exc:
        raise HTTPException(status_code=503, detail=_offline_read_error(exc)) from exc


@app.get("/api/ibkr/scanner", dependencies=auth)
def ibkr_scanner(type: str = "TOP_PERC_GAIN", limit: int = 50, scanCode: str | None = None):
    """Market scanner: TOP_PERC_GAIN|TOP_PERC_LOSE|MOST_ACTIVE|HIGH_VS_52_WK_HL|HOT_BY_VOLUME."""
    code = (scanCode or type or "TOP_PERC_GAIN").upper()
    try:
        rows = ibkr.market_scanner(scan_code=code, limit=limit)
        return {
            "ok": True,
            "type": code,
            "scanCode": code,
            "limit": limit,
            "count": len(rows),
            "symbols": [r["symbol"] for r in rows],
            "rows": rows,
        }
    except Exception as exc:
        log.warning("scanner failed type=%s: %s", code, exc)
        raise HTTPException(status_code=503, detail=_offline_read_error(exc)) from exc


@app.post("/api/ibkr/scanner", dependencies=auth)
def ibkr_scanner_post(payload: dict[str, Any] = Body(default_factory=dict)):
    """POST alias — body: { scanCode|type, limit }."""
    body = payload or {}
    code = str(body.get("scanCode") or body.get("type") or "TOP_PERC_GAIN")
    limit = int(body.get("limit") or 50)
    return ibkr_scanner(type=code, limit=limit, scanCode=code)


@app.get("/api/ibkr/orders", dependencies=auth)
def orders():
    try:
        return ibkr.open_orders()
    except Exception as exc:
        raise HTTPException(status_code=503, detail=_offline_read_error(exc)) from exc


@app.get("/api/ibkr/history", dependencies=auth)
@app.get("/api/ibkr/historical", dependencies=auth)
def history(
    symbol: str = "AAPL",
    duration: str = "5 D",
    barSize: str = "5 mins",
    bar: str | None = None,
    whatToShow: str = "TRADES",
    currency: str = "USD",
    exchange: str = "SMART",
    secType: str = "STK",
    useRTH: int = 0,
):
    """
    READ_ONLY historical bars (reqHistoricalData).
    Multi-TF: 1 min / 5 mins / 1 day. useRTH=0 includes premarket/afterhours.
    """
    cleaned = symbol.strip().upper()
    if not cleaned or len(cleaned) > 20:
        raise HTTPException(400, "symbol inválido")
    allowed_durations = {"1 D", "2 D", "5 D", "10 D", "1 W", "2 W", "1 M", "2 M", "3 M", "6 M", "60 D", "1 Y"}
    allowed_bars = {"1 min", "5 mins", "15 mins", "1 hour", "4 hours", "1 day"}
    allowed_sec = {"STK", "CASH", "CRYPTO"}
    cleaned_sec = (secType or "STK").strip().upper()
    bar_size = (bar or barSize or "5 mins").strip()
    if cleaned_sec not in allowed_sec:
        raise HTTPException(400, f"secType no permitida; use una de {sorted(allowed_sec)}")
    if duration not in allowed_durations:
        raise HTTPException(400, f"duration no permitida; use una de {sorted(allowed_durations)}")
    if bar_size not in allowed_bars:
        raise HTTPException(400, f"barSize no permitida; use una de {sorted(allowed_bars)}")
    try:
        result = ibkr.historical_bars(
            cleaned,
            duration=duration,
            bar_size=bar_size,
            what_to_show=whatToShow,
            currency=currency,
            exchange=exchange,
            sec_type=cleaned_sec,
            use_rth=int(useRTH),
        )
        audit(
            "IBKR_HISTORY_READ",
            cleaned,
            {"count": result.get("count", 0), "duration": duration, "barSize": bar_size, "useRTH": useRTH},
        )
        # Flat array alias for /api/ibkr/historical consumers
        bars = result.get("bars") or []
        if isinstance(bars, list):
            result = {
                **result,
                "data": [
                    {
                        "date": str(b.get("date")),
                        "open": b.get("open"),
                        "high": b.get("high"),
                        "low": b.get("low"),
                        "close": b.get("close"),
                        "volume": b.get("volume"),
                    }
                    for b in bars
                    if isinstance(b, dict)
                ],
            }
        return result
    except Exception as exc:
        audit("IBKR_HISTORY_FAILED", cleaned, {"error": str(exc)})
        raise HTTPException(503, str(exc)) from exc


@app.get("/api/ibkr/contract/{symbol}", dependencies=auth)
def qualify_stock_contract(
    symbol: str,
    currency: str = "EUR",
    primaryExchange: str = "",
):
    """
    Resolve STK via reqContractDetails and cache once per calendar day.
    Used for EU pre-trade verify (conId / primary / currency / name) — not for quotes.
    """
    cleaned = symbol.strip().upper()
    if not cleaned or len(cleaned) > 20:
        raise HTTPException(400, "symbol inválido")
    ccy = (currency or "EUR").strip().upper() or "EUR"
    primary = (primaryExchange or "").strip().upper()
    if not primary and ccy == "EUR":
        primary = ibkr._EU_LOCAL_PRIMARY.get(cleaned, "")
    try:
        contract = ibkr._qualify_stock_contract(
            {
                "symbol": cleaned,
                "currency": ccy,
                "primary_exchange": primary,
                "exchange": "SMART",
                "sec_type": "STK",
            }
        )
        con_id = int(getattr(contract, "conId", 0) or 0)
        if con_id <= 0:
            raise RuntimeError(f"sin conId para {cleaned}")
        # Prefer cached longName
        cache = ibkr._load_contract_cache()
        key = f"{cleaned}|{ccy}|{primary or 'SMART'}"
        cached = cache.get(key) or {}
        long_name = str(cached.get("longName") or cached.get("companyName") or "")
        payload = {
            "ok": True,
            "symbol": cleaned,
            "conId": con_id,
            "exchange": getattr(contract, "exchange", "SMART") or "SMART",
            "primaryExchange": getattr(contract, "primaryExchange", primary) or primary,
            "currency": getattr(contract, "currency", ccy) or ccy,
            "longName": long_name,
            "companyName": long_name,
            "cachedAt": cached.get("cachedAt")
            or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "day": cached.get("day") or ibkr._contract_cache_today(),
        }
        audit("IBKR_CONTRACT_QUALIFY", cleaned, {"conId": con_id, "primary": payload["primaryExchange"]})
        return payload
    except Exception as exc:
        audit("IBKR_CONTRACT_FAILED", cleaned, {"error": str(exc)})
        raise HTTPException(503, str(exc)) from exc


@app.get("/api/ibkr/quote", dependencies=auth)
@app.get("/api/ibkr/market-data", dependencies=auth)
def stock_quote(
    symbol: str,
    currency: str = "USD",
    exchange: str = "SMART",
    secType: str = "STK",
):
    """READ_ONLY bid/ask/last (reqMktData). STK default; CRYPTO uses PAXOS."""
    cleaned = symbol.strip().upper()
    if not cleaned or len(cleaned) > 20:
        raise HTTPException(400, "symbol inválido")
    cleaned_sec = (secType or "STK").strip().upper()
    if cleaned_sec not in {"STK", "CASH", "CRYPTO"}:
        raise HTTPException(400, "secType inválido; use STK, CASH o CRYPTO")
    try:
        result = ibkr.stock_quote(
            cleaned,
            currency=currency.strip().upper() or "USD",
            exchange=exchange.strip().upper() or "SMART",
            sec_type=cleaned_sec,
            timeout=5.0,
        )
        audit("IBKR_QUOTE_READ", cleaned, {"bid": result.get("bid"), "ask": result.get("ask"), "last": result.get("last")})
        return result
    except Exception as exc:
        audit("IBKR_QUOTE_FAILED", cleaned, {"error": str(exc)})
        raise HTTPException(503, str(exc)) from exc


@app.get("/api/ibkr/price/{symbol}", dependencies=auth)
def realtime_price(
    symbol: str,
    currency: str = "USD",
    exchange: str = "SMART",
    secType: str = "STK",
):
    """Realtime price via reqMktData — last|bid|close. Crypto: secType=CRYPTO&exchange=PAXOS."""
    return stock_quote(symbol=symbol, currency=currency, exchange=exchange, secType=secType)


@app.get("/api/proposals", dependencies=auth)
def list_proposals():
    with db() as connection:
        rows = connection.execute("SELECT * FROM proposals ORDER BY created_at DESC LIMIT 200").fetchall()
    return [proposal_from_row(row) for row in rows]


@app.post("/api/proposals/expire-stale-approved", dependencies=auth)
def expire_stale_approved(maxAgeMin: int = 10):
    """
    APPROVED without ibkr_order_id after maxAgeMin → ERROR (GSK 11:30/11:54 case).
    """
    age = max(1, min(int(maxAgeMin or 10), 120))
    cutoff = (utcnow() - timedelta(minutes=age)).isoformat()
    expired: list[dict[str, Any]] = []
    with db() as connection:
        rows = connection.execute(
            """
            SELECT id, payload, approved_at, created_at, ibkr_order_id, status
            FROM proposals
            WHERE status='APPROVED'
              AND (ibkr_order_id IS NULL OR ibkr_order_id = '')
            """
        ).fetchall()
        for row in rows:
            approved_at = row["approved_at"] or row["created_at"]
            if not approved_at or str(approved_at) > cutoff:
                continue
            reason = (
                f"APPROVED sin estado IBKR tras {age} min "
                f"(approved_at={approved_at})"
            )
            connection.execute(
                """
                UPDATE proposals
                SET status='ERROR', reject_reason=?, ibkr_status='STALE_APPROVED'
                WHERE id=?
                """,
                (reason, row["id"]),
            )
            try:
                payload = json.loads(row["payload"] or "{}")
            except Exception:
                payload = {}
            expired.append(
                {
                    "id": row["id"],
                    "symbol": payload.get("symbol"),
                    "reason": reason,
                }
            )
            audit("PROPOSAL_STALE_APPROVED", row["id"], {"reason": reason})
    return {"count": len(expired), "expired": expired}


@app.post("/api/proposals", dependencies=auth)
def create_proposal(payload: ProposalCreate):
    normalized = payload.model_copy(
        update={
            "symbol": payload.symbol.upper(),
            "sec_type": payload.sec_type.upper(),
            "currency": payload.currency.upper(),
            "exchange": (
                "PAXOS"
                if payload.sec_type.upper() == "CRYPTO" and payload.exchange.upper() in {"", "SMART"}
                else payload.exchange.upper()
            ),
            "outside_rth": True if payload.sec_type.upper() == "CRYPTO" else payload.outside_rth,
            "account": (payload.account or settings.default_account_id(ibkr.accounts) or None),
        }
    )
    checks = evaluate_risk(normalized)
    status_value = "PENDING" if all(check["passed"] for check in checks) else "BLOCKED"
    proposal_id = str(uuid.uuid4())
    now = utcnow()
    expires = now + timedelta(seconds=settings.proposal_ttl_seconds)
    with db() as connection:
        connection.execute(
            "INSERT INTO proposals(id,status,payload,risk_checks,created_at,expires_at) VALUES(?,?,?,?,?,?)",
            (proposal_id, status_value, normalized.model_dump_json(), json.dumps(checks), now.isoformat(), expires.isoformat()),
        )
    audit("PROPOSAL_CREATED", proposal_id, {"status": status_value, "riskChecks": checks})
    return get_proposal(proposal_id)


@app.post("/api/proposals/{proposal_id}/decision", dependencies=auth)
def decide(proposal_id: str, request: DecisionRequest):
    proposal = get_proposal(proposal_id)
    expected = f"{request.decision} {proposal_id}"
    if request.confirmation_phrase.strip() != expected:
        raise HTTPException(400, f"Escribe exactamente: {expected}")
    if proposal["status"] != "PENDING":
        raise HTTPException(409, f"Estado no decidible: {proposal['status']}")
    if datetime.fromisoformat(proposal["expires_at"]) < utcnow():
        with db() as connection:
            connection.execute("UPDATE proposals SET status='EXPIRED' WHERE id=?", (proposal_id,))
        raise HTTPException(409, "La propuesta ha caducado")
    if request.decision == "REJECT":
        with db() as connection:
            connection.execute("UPDATE proposals SET status='REJECTED' WHERE id=?", (proposal_id,))
        audit("PROPOSAL_REJECTED", proposal_id, {})
        return {"proposal": get_proposal(proposal_id)}
    nonce = secrets.token_urlsafe(24)
    with db() as connection:
        connection.execute("UPDATE proposals SET status='APPROVED',approved_at=?,approval_nonce=? WHERE id=?", (utcnow().isoformat(), nonce, proposal_id))
    audit("PROPOSAL_APPROVED", proposal_id, {})
    return {
        "proposal": get_proposal(proposal_id),
        "approvalToken": approval_token(proposal_id, nonce, int(time.time()) + 300),
        "executionConfirmationPhrase": f"EXECUTE LIVE {proposal_id}",
        "tokenExpiresInSeconds": 300,
    }


@app.post("/api/proposals/{proposal_id}/execute", dependencies=auth)
def execute(proposal_id: str, request: ExecuteRequest):
    if emergency_stop():
        raise HTTPException(423, "Parada de emergencia activada")
    if not settings.live_trading_enabled:
        raise HTTPException(423, "LIVE_TRADING_ENABLED está desactivado")
    if settings.ibkr_read_only:
        raise HTTPException(423, "IBKR_READ_ONLY sigue activado")
    proposal = get_proposal(proposal_id)
    if proposal["status"] != "APPROVED":
        raise HTTPException(409, f"Estado no ejecutable: {proposal['status']}")
    expected = f"EXECUTE LIVE {proposal_id}"
    if request.confirmation_phrase.strip() != expected:
        raise HTTPException(400, f"Escribe exactamente: {expected}")
    verify_token(request.approval_token, proposal_id, proposal["approval_nonce"])
    try:
        skip_details = bool(getattr(request, "skip_contract_details", False))
        order_id = ibkr.place_limit_order(proposal, skip_contract_details=skip_details)
        ack = assert_place_ack_accepted(ibkr, order_id)
        ack_status = str(ack["status"])
        perm_id = int(ack["permId"])
        with db() as connection:
            current = connection.execute("SELECT status FROM proposals WHERE id=?", (proposal_id,)).fetchone()
            if not current or current["status"] != "APPROVED":
                raise HTTPException(409, "La propuesta ya fue consumida")
            connection.execute(
                """
                UPDATE proposals
                SET status='EXECUTED',
                    executed_at=?,
                    ibkr_order_id=?,
                    ibkr_status=?,
                    ibkr_perm_id=?
                WHERE id=?
                """,
                (utcnow().isoformat(), order_id, ack_status, perm_id, proposal_id),
            )
        audit(
            "ORDER_SUBMITTED",
            proposal_id,
            {"ibkrOrderId": order_id, "ibkrStatus": ack_status, "ibkrPermId": perm_id},
        )
        result = get_proposal(proposal_id)
        result["ibkrStatus"] = ack_status
        result["ibkrPermId"] = perm_id
        return result
    except HTTPException:
        raise
    except OrderRejectedError as exc:
        reason = exc.reject_reason
        rejected = mark_proposal_rejected(
            proposal_id,
            reason=reason,
            ibkr_status=exc.ibkr_status,
            ibkr_order_id=exc.order_id,
            ibkr_perm_id=exc.perm_id or None,
        )
        rejected["ibkrStatus"] = exc.ibkr_status
        rejected["ibkrError"] = str(exc)
        rejected["ibkrRejectCode"] = exc.code
        rejected["ibkrRejectMessage"] = exc.ibkr_message
        rejected["reject_reason"] = reason
        # 422 — client must NOT treat as EXECUTED
        raise HTTPException(status_code=422, detail=rejected) from exc
    except Exception as exc:
        msg = str(exc)
        if msg.startswith("ORDER_REJECTED") or "INACTIVE" in msg.upper() or "NO_ACK" in msg.upper():
            # Prefer "460 No trading permissions" over bare NO_ACK when parseable
            reason = msg
            if msg.startswith("ORDER_REJECTED:"):
                reason = msg.split(":", 1)[1].strip() or msg
            rejected = mark_proposal_rejected(
                proposal_id,
                reason=reason,
                ibkr_status="REJECTED",
            )
            raise HTTPException(status_code=422, detail=rejected) from exc
        audit("ORDER_SUBMIT_FAILED", proposal_id, {"error": msg})
        raise HTTPException(503, msg) from exc


@app.delete("/api/orders/{order_id}", dependencies=auth)
def cancel_broker_order(order_id: int):
    if emergency_stop():
        raise HTTPException(423, "Parada de emergencia activada")
    if not settings.live_trading_enabled:
        raise HTTPException(423, "LIVE_TRADING_ENABLED está desactivado")
    if settings.ibkr_read_only:
        raise HTTPException(423, "IBKR_READ_ONLY sigue activado")
    try:
        ibkr.cancel_order(order_id)
        audit("ORDER_CANCELLED", str(order_id), {"ibkrOrderId": order_id})
        return {"ok": True, "orderId": order_id, "cancelled": True}
    except HTTPException:
        raise
    except Exception as exc:
        audit("ORDER_CANCEL_FAILED", str(order_id), {"error": str(exc)})
        raise HTTPException(503, str(exc)) from exc


@app.post("/api/control/emergency-stop", dependencies=auth)
def set_emergency_stop(enabled: bool):
    with db() as connection:
        connection.execute("UPDATE control_state SET value=?,updated_at=? WHERE key='emergency_stop'", ("true" if enabled else "false", utcnow().isoformat()))
    audit("EMERGENCY_STOP_CHANGED", None, {"enabled": enabled})
    return {"enabled": enabled}


class ForexOrderRequest(BaseModel):
    pair_id: str = Field(min_length=6, max_length=12)
    side: Literal["BUY", "SELL"]
    quantity: float = Field(gt=0)
    limit_price: float = Field(gt=0)
    rationale: str = Field(default="FOREX LMT supervised", min_length=5, max_length=4000)
    transmit: bool = False
    outside_rth: bool = False
    account: str = ""
    sec_type: Literal["CASH"] = "CASH"
    exchange: Literal["IDEALPRO"] = "IDEALPRO"


def _forex_pair_or_404(pair_id: str) -> dict[str, Any]:
    try:
        from .forex_pairs import get_pair
    except ImportError:
        from forex_pairs import get_pair  # type: ignore
    pair = get_pair(pair_id)
    if not pair:
        raise HTTPException(404, f"Par FOREX desconocido: {pair_id}")
    allowed = settings.csv_set(settings.forex_allowed_pairs)
    if allowed and pair["pair_id"] not in allowed:
        raise HTTPException(403, f"Par no permitido: {pair['pair_id']}")
    return pair


@app.get("/api/forex/quotes", dependencies=auth)
def forex_quotes(pair: str | None = None):
    """READ_ONLY bid/ask for configured FOREX pairs (IDEALPRO CASH)."""
    try:
        from .forex_pairs import FOREX_PAIRS
    except ImportError:
        from forex_pairs import FOREX_PAIRS  # type: ignore

    allowed = settings.csv_set(settings.forex_allowed_pairs)
    universe = [p for p in FOREX_PAIRS if not allowed or p["pair_id"] in allowed]
    if pair:
        selected = _forex_pair_or_404(pair)
        universe = [selected]
    quotes: list[dict[str, Any]] = []
    errors: list[str] = []
    for item in universe:
        try:
            quotes.append(ibkr.forex_quote(item))
        except Exception as exc:
            errors.append(f"{item['pair_id']}: {exc}")
            quotes.append(
                {
                    "pairId": item["pair_id"],
                    "display": item["display"],
                    "symbol": item["symbol"],
                    "currency": item["currency"],
                    "secType": "CASH",
                    "exchange": "IDEALPRO",
                    "bid": None,
                    "ask": None,
                    "mid": None,
                    "spreadPips": None,
                    "error": str(exc),
                    "mode": "READ_ONLY",
                }
            )
    return {
        "generatedAt": utcnow().isoformat(),
        "forexEnabled": settings.forex_enabled,
        "count": len(quotes),
        "quotes": quotes,
        "errors": errors,
        "ibkrReadOnly": settings.ibkr_read_only,
        "liveTradingEnabled": settings.live_trading_enabled,
        "mode": "READ_ONLY",
    }


@app.get("/api/forex/positions", dependencies=auth)
def forex_positions():
    """Open IDEALPRO/CASH positions only."""
    try:
        rows = ibkr.positions()
    except Exception as exc:
        raise HTTPException(status_code=503, detail=_offline_read_error(exc)) from exc
    fx = [
        row
        for row in rows
        if str(row.get("secType", "")).upper() == "CASH"
        or str(row.get("exchange", "")).upper() == "IDEALPRO"
    ]
    return {
        "generatedAt": utcnow().isoformat(),
        "count": len(fx),
        "positions": fx,
        "maxPositions": settings.forex_max_positions,
        "mode": "READ_ONLY",
    }


@app.get("/api/forex/history", dependencies=auth)
def forex_history(
    pair: str = "EURUSD",
    duration: str = "5 D",
    barSize: str = "5 mins",
    whatToShow: str = "MIDPOINT",
):
    selected = _forex_pair_or_404(pair)
    try:
        return ibkr.forex_history(selected, duration=duration, bar_size=barSize, what_to_show=whatToShow)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=_offline_read_error(exc)) from exc


@app.post("/api/forex/order", dependencies=auth)
def forex_order(payload: ForexOrderRequest):
    """
    Transmit FOREX LMT on IDEALPRO CASH after Telegram approval.
    Quantity is clamped to 25_000 (never the 500k broker ceiling).
    Live transmit requires FOREX_ENABLED + LIVE_TRADING + not READ_ONLY.
    """
    if emergency_stop():
        raise HTTPException(423, "Emergency stop activo")
    selected = _forex_pair_or_404(payload.pair_id)
    log.info(
        "FOREX API REQUEST pair=%s side=%s qty=%s lmt=%s transmit=%s requestedAccount=%s",
        selected["pair_id"],
        payload.side,
        payload.quantity,
        payload.limit_price,
        payload.transmit,
        payload.account or "default",
    )

    cap = min(float(settings.max_forex_order_units), 25_000.0)
    floor = float(settings.forex_min_units)
    if floor > cap:
        floor = cap
    quantity = float(payload.quantity)
    if quantity < floor:
        quantity = floor
    if quantity > cap:
        quantity = cap

    transmit = bool(payload.transmit)
    if transmit:
        if not settings.forex_enabled:
            raise HTTPException(423, "FOREX_ENABLED=false — solo stage permitido")
        if not settings.live_trading_enabled:
            raise HTTPException(423, "LIVE_TRADING_ENABLED=false")
        if settings.ibkr_read_only:
            raise HTTPException(423, "IBKR_READ_ONLY=true — no transmit")

    try:
        open_fx = [
            row
            for row in ibkr.positions()
            if str(row.get("secType", "")).upper() == "CASH"
        ]
    except Exception:
        open_fx = []
    if len(open_fx) >= settings.forex_max_positions and transmit:
        raise HTTPException(409, f"Máximo {settings.forex_max_positions} posiciones FOREX")

    account = (payload.account or settings.default_account_id(ibkr.accounts) or "").strip()
    proposal = {
        "symbol": selected["symbol"],
        "sec_type": "CASH",
        "currency": selected["currency"],
        "exchange": "IDEALPRO",
        "side": payload.side,
        "quantity": quantity,
        "limit_price": float(payload.limit_price),
        "outside_rth": False,
        "account": account,
        "rationale": payload.rationale,
    }
    try:
        log.info(
            "FOREX DISPATCH pair=%s side=%s qty=%s lmt=%s account=%s transmit=%s",
            selected["pair_id"],
            payload.side,
            quantity,
            payload.limit_price,
            account or "default",
            transmit,
        )
        order_id = ibkr.place_forex_limit_order(
            selected,
            side=payload.side,
            quantity=quantity,
            limit_price=float(payload.limit_price),
            transmit=transmit,
            account=account,
        )
        ack_status = ibkr.place_ack_status.get(order_id, "UNKNOWN")
        audit(
            "FOREX_ORDER_STAGED" if not transmit else "FOREX_ORDER_SUBMITTED",
            selected["pair_id"],
            {"orderId": order_id, "transmit": transmit, "ibkrStatus": ack_status, **proposal},
        )
        result = {
            "ok": True,
            "pairId": selected["pair_id"],
            "ibkrOrderId": order_id,
            "ibkrStatus": ack_status,
            "transmit": transmit,
            "staged": not transmit,
            "proposal": proposal,
            "mode": "STAGED" if not transmit else "LIVE_GATED",
        }
        if ack_status == "Inactive":
            result["ibkrWarning"] = "Order went Inactive — IBKR silently rejected. Check TWS Messages."
        log.info(
            "FOREX API RESULT pair=%s orderId=%s ibkrStatus=%s staged=%s",
            selected["pair_id"],
            order_id,
            ack_status,
            not transmit,
        )
        return result
    except Exception as exc:
        audit("FOREX_ORDER_FAILED", selected["pair_id"], {"error": str(exc), **proposal})
        raise HTTPException(503, str(exc)) from exc
