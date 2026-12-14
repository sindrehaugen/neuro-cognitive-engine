"""Zero-Trust Streamable HTTP /mcp Gateway & Progressive Tool Router.

Implements the MCP Streamable HTTP transport:
  - POST /mcp: JSON-RPC requests/batches, returning application/json or text/event-stream
  - GET /mcp: text/event-stream SSE stream supporting Last-Event-ID replay from bounded queue
  - DELETE /mcp: revokes active Mcp-Session-Id
  - GET /healthz: liveness and readiness probe

Features:
  - DNS-rebinding defense via strict Origin allowlist (NCE_MCP_ALLOWED_ORIGINS)
  - Scoped client bearer token verification against mcp_client_tokens (SHA-256)
  - Issuer-pinned RS256/ES256 OIDC JWT verification (HS256 strictly rejected)
  - Progressive tool discovery (compact exposure mode with discover_tools meta-tool)
  - Cross-tenant spoofing prevention (binding authenticated namespace_id into arguments)
  - Sliding-window rate limiting per token/session
  - Fail-closed Redis runtime toggles (nce:tools:disabled & nce:engines:disabled)
"""

from __future__ import annotations

import asyncio
import collections
import hashlib
import json
import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import pydantic_core
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from nce import __version__
from nce.connectors.vault import TenantConnectionVault
from nce.health_probe import (
    SingleflightReadinessCache,
    build_liveness_payload,
    probe_engine_readiness,
)
from nce.http_body_limit import BoundedBodyMiddleware

_DEFAULT_TENANT_CONNECTION_VAULT = TenantConnectionVault
_COMPACT_DISCOVER_LIMIT = 12
_CONNECTED_APP_BOOST = 15.0

logger = logging.getLogger("nce.mcp_http_gateway")

# Default allowed origins for DNS-rebinding defense
DEFAULT_ALLOWED_ORIGINS: frozenset[str] = frozenset(
    {
        "http://localhost",
        "https://localhost",
        "http://127.0.0.1",
        "https://127.0.0.1",
        "http://localhost:8003",
        "http://localhost:8004",
        "http://localhost:8005",
        "http://localhost:8080",
        "http://localhost:8082",
        "https://localhost:8443",
    }
)

# In-memory test registry for mcp client tokens (when database pool is mocked/absent)
_IN_MEMORY_MCP_CLIENT_TOKENS: dict[str, dict[str, Any]] = {}

# Active gateway sessions keyed by session_id
_GATEWAY_SESSIONS: dict[str, MCPGatewaySession] = {}

# Shared Redis hash key for multi-worker session synchronization
_REDIS_MCP_SESSIONS_KEY = "nce:mcp:sessions"

# Bound in-memory gateway sessions globally and per token_sha256
_MAX_GATEWAY_SESSIONS = 4096
_MAX_SESSIONS_PER_TOKEN = 64

# Cached tools/list definition fragments keyed by (exposure_mode, allowed_engines, expanded_tools, count)
_TOOLS_LIST_CACHE: dict[
    tuple[str, tuple[str, ...], tuple[str, ...], int],
    list[dict[str, Any]],
] = {}

# Cached canonical gateway tool list + pre-tokenized search index keyed by (plugins_id, tool_registry_len, stdio_tools_len)
_ALL_GATEWAY_TOOLS_CACHE: dict[tuple[int, int, int], list[dict[str, Any]]] = {}
_GATEWAY_TOOLS_TOKEN_INDEX: dict[tuple[int, int, int], dict[str, set[str]]] = {}

# Bounded 30-second TTL cache for verified DB token lookups (keyed by token_sha256 -> (expires_monotonic, token_dict))
_VERIFIED_TOKEN_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_VERIFIED_TOKEN_CACHE_TTL_S = 30.0


def invalidate_verified_token_cache(token_sha256: str | None = None) -> None:
    """Invalidate cached DB token verification state (on revocation or rotation)."""
    if token_sha256 is None:
        _VERIFIED_TOKEN_CACHE.clear()
    else:
        _VERIFIED_TOKEN_CACHE.pop(token_sha256, None)


def _normalize_gateway_principal_kind(raw_kind: Any) -> str:
    """Normalize principal_kind claim/record to allowed tier or 'unverified'."""
    if raw_kind is None or not str(raw_kind).strip():
        return "employee"
    val = str(raw_kind).strip().lower()
    if val == "external_customer":
        val = "external-customer"
    if val in ("employee", "contractor", "external-customer"):
        return val
    return "unverified"


def _parse_external_scope_id(raw_scope: Any, principal_kind: str) -> str | None:
    """Validate optional external_scope_id UUID for external tiers (nil UUID excluded)."""
    if principal_kind not in ("contractor", "external-customer") or not raw_scope:
        return None
    try:
        parsed = uuid.UUID(str(raw_scope).strip())
        if parsed.int != 0:
            return str(parsed)
    except (ValueError, AttributeError):
        pass
    return None


@dataclass
class MCPGatewaySession:
    """Session state bound to an authenticated Mcp-Session-Id."""

    session_id: str
    namespace_id: str
    principal_id: str
    scopes: list[str]
    allowed_engines: list[str]
    tool_exposure_mode: str
    expanded_tools: set[str]
    rate_limit_rpm: int
    event_queue: asyncio.Queue[Any]
    last_event_id: int = 0
    event_history: collections.deque[tuple[int, dict[str, Any]]] = field(
        default_factory=lambda: collections.deque(maxlen=256)
    )
    request_timestamps: list[float] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    token_sha256: str = ""
    expires_at: float = 0.0
    is_oidc: bool = False
    principal_kind: str = "employee"
    external_scope_id: str | None = None
    last_redis_sync_mono: float = 0.0


def _parse_expires_at_epoch(val: Any) -> float | None:
    """Convert an epoch float/int, datetime, or ISO-8601 string into UTC epoch seconds."""
    if val is None:
        return None
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return float(val)
    if isinstance(val, datetime):
        dt = val if val.tzinfo is not None else val.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            return float(s)
        except ValueError:
            pass
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            return None
    return None


def _store_gateway_session(session: MCPGatewaySession) -> None:
    """Evict expired/excess sessions and store *session* in ``_GATEWAY_SESSIONS``."""
    now = time.time()
    expired_ids = [
        sid
        for sid, existing in _GATEWAY_SESSIONS.items()
        if existing.expires_at > 0 and now >= existing.expires_at
    ]
    for sid in expired_ids:
        _GATEWAY_SESSIONS.pop(sid, None)

    if session.token_sha256:
        same_token = [
            (sid, existing.created_at)
            for sid, existing in _GATEWAY_SESSIONS.items()
            if existing.token_sha256 == session.token_sha256 and sid != session.session_id
        ]
        if len(same_token) >= _MAX_SESSIONS_PER_TOKEN:
            same_token.sort(key=lambda item: item[1])
            excess = len(same_token) - _MAX_SESSIONS_PER_TOKEN + 1
            for sid, _ in same_token[:excess]:
                _GATEWAY_SESSIONS.pop(sid, None)

    while (
        len(_GATEWAY_SESSIONS) >= _MAX_GATEWAY_SESSIONS
        and session.session_id not in _GATEWAY_SESSIONS
    ):
        oldest_sid = next(iter(_GATEWAY_SESSIONS))
        _GATEWAY_SESSIONS.pop(oldest_sid, None)

    _GATEWAY_SESSIONS[session.session_id] = session


async def _is_session_revoked_or_expired(session: MCPGatewaySession, pg_pool: Any) -> bool:
    """Re-verify session expiration and underlying token revocation on lookup."""
    now = time.time()
    if session.expires_at > 0 and now >= session.expires_at:
        return True

    if not session.token_sha256:
        return False

    record = _IN_MEMORY_MCP_CLIENT_TOKENS.get(session.token_sha256)
    if record is None and pg_pool is None:
        try:
            from nce.admin_plugins import MINTED_MCP_TOKENS

            record = MINTED_MCP_TOKENS.get(session.token_sha256)
        except Exception:
            record = None

    if record is not None:
        if record.get("revoked_at") is not None:
            return True
        exp_epoch = _parse_expires_at_epoch(record.get("expires_at"))
        if exp_epoch is not None and exp_epoch <= now:
            return True
        return False

    if pg_pool is not None and not session.is_oidc:
        now_mono = time.monotonic()
        cached_tok = _VERIFIED_TOKEN_CACHE.get(session.token_sha256)
        if cached_tok is not None and now_mono < cached_tok[0]:
            return False
        try:
            async with pg_pool.acquire() as conn:
                row = await conn.fetchrow(
                    "SELECT * FROM lookup_mcp_client_token($1)",
                    session.token_sha256,
                )
                if row is None:
                    _VERIFIED_TOKEN_CACHE.pop(session.token_sha256, None)
                    return True
                if len(_VERIFIED_TOKEN_CACHE) >= 512:
                    _VERIFIED_TOKEN_CACHE.pop(next(iter(_VERIFIED_TOKEN_CACHE)), None)
                _VERIFIED_TOKEN_CACHE[session.token_sha256] = (
                    now_mono + _VERIFIED_TOKEN_CACHE_TTL_S,
                    {"token_sha256": session.token_sha256},
                )
        except Exception as exc:
            logger.warning("Session token re-verification failed: %s", exc)

    return False


def register_test_mcp_client_token(
    token: str,
    *,
    namespace_id: str = "00000000-0000-4000-8000-000000000001",
    principal_id: str = "test-client",
    scopes: list[str] | None = None,
    allowed_engines: list[str] | None = None,
    tool_exposure_mode: str = "compact",
    rate_limit_rpm: int = 120,
    expires_at: Any = None,
    revoked_at: Any = None,
) -> str:
    """Register an in-memory client token for testing without a database."""
    token_clean = token.strip()
    if token_clean.lower().startswith("bearer "):
        token_clean = token_clean[7:].strip()
    token_sha256 = hashlib.sha256(token_clean.encode("utf-8")).hexdigest()
    _IN_MEMORY_MCP_CLIENT_TOKENS[token_sha256] = {
        "token_id": str(uuid.uuid4()),
        "token_sha256": token_sha256,
        "namespace_id": str(namespace_id),
        "principal_id": principal_id,
        "scopes": scopes or ["tools:read", "tools:call"],
        "allowed_engines": allowed_engines or ["*"],
        "tool_exposure_mode": tool_exposure_mode,
        "rate_limit_rpm": rate_limit_rpm,
        "expires_at": expires_at,
        "revoked_at": revoked_at,
    }
    return token_sha256


def get_configured_allowed_origins() -> set[str]:
    """Retrieve the set of allowed Origin values from config and environment."""
    from nce.config import cfg

    origins = set(DEFAULT_ALLOWED_ORIGINS)
    env_origins = os.getenv("NCE_MCP_ALLOWED_ORIGINS", "")
    if env_origins:
        for part in env_origins.split(","):
            part_str = part.strip()
            if part_str:
                origins.add(part_str)

    cfg_allowed = getattr(cfg, "NCE_MCP_ALLOWED_ORIGINS", None)
    if cfg_allowed:
        if isinstance(cfg_allowed, str):
            for part in cfg_allowed.split(","):
                part_str = part.strip()
                if part_str:
                    origins.add(part_str)
        elif isinstance(cfg_allowed, (list, set, tuple)):
            for item in cfg_allowed:
                origins.add(str(item).strip())
    return origins


def validate_origin(origin: str | None, allowed_origins: set[str]) -> bool:
    """Validate that Origin header is in the allowlist for DNS-rebinding defense."""
    if origin is None or origin == "":
        return True

    norm_origin = origin.strip().rstrip("/")
    norm_allowed = {o.strip().rstrip("/") for o in allowed_origins if o}
    if "*" in norm_allowed:
        return True
    return norm_origin in norm_allowed


def is_engine_allowed_for_session(
    engine_slug: str | None,
    allowed_engines: list[str],
    engine_descriptors: list[dict[str, Any]] | None = None,
) -> bool:
    """Check if an engine tool is permitted under the session's engine scope.

    Supports:
      - None (Core memory tools): always allowed
      - '*' or 'all': all engines allowed
      - Specific engine slug matching: 'odoo', 'salesforce'
      - Dual-axis type filter: 'type:erp-crm'
      - Dual-axis category filter: 'cat:commercial' or 'category:commercial'
    """
    if engine_slug is None or engine_slug == "":
        return True

    if not allowed_engines:
        return False

    slug = engine_slug.strip().lower()
    norm_allowed = [a.strip().lower() for a in allowed_engines if a]

    if "*" in norm_allowed or "all" in norm_allowed:
        return True

    if slug in norm_allowed:
        return True

    if engine_descriptors is None:
        try:
            from nce.plugins import list_plugin_engine_descriptors

            engine_descriptors = list_plugin_engine_descriptors()
        except Exception:
            engine_descriptors = []

    desc = None
    for d in engine_descriptors:
        if str(d.get("slug") or d.get("id") or "").lower() == slug:
            desc = d
            break

    if desc is not None:
        desc_types = {str(t).strip().lower() for t in desc.get("types", [])}
        desc_cats = {str(c).strip().lower() for c in desc.get("categories", [])}

        for pattern in norm_allowed:
            if pattern.startswith("type:"):
                type_name = pattern[5:].strip()
                if type_name in desc_types:
                    return True
            elif pattern.startswith("cat:"):
                cat_name = pattern[4:].strip()
                if cat_name in desc_cats:
                    return True
            elif pattern.startswith("category:"):
                cat_name = pattern[9:].strip()
                if cat_name in desc_cats:
                    return True

    return False


async def verify_mcp_token(token: str, pg_pool: Any = None) -> dict[str, Any]:
    """Verify an MCP client bearer token via SHA-256 or issuer-pinned RS256/ES256 OIDC JWT."""
    raw_token = token.strip()
    if raw_token.lower().startswith("bearer "):
        raw_token = raw_token[7:].strip()

    if not raw_token:
        raise ValueError("Empty or missing MCP client bearer token")

    token_sha256 = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()

    # 1. In-memory test registry (always authoritative for in-process test fixtures)
    record = _IN_MEMORY_MCP_CLIENT_TOKENS.get(token_sha256)
    if record is None and pg_pool is None:
        try:
            from nce.admin_plugins import MINTED_MCP_TOKENS

            record = MINTED_MCP_TOKENS.get(token_sha256)
        except Exception:
            record = None

    if record is not None:
        if record.get("revoked_at") is not None:
            raise ValueError("MCP client token has been revoked")
        exp_epoch = _parse_expires_at_epoch(record.get("expires_at"))
        if exp_epoch is not None and exp_epoch <= time.time():
            raise ValueError("MCP client token has been expired")
        pk = _normalize_gateway_principal_kind(record.get("principal_kind"))
        return {
            "token_id": record.get("token_id"),
            "token_sha256": token_sha256,
            "namespace_id": str(record["namespace_id"]),
            "principal_id": record["principal_id"],
            "scopes": list(record.get("scopes", ["tools:read", "tools:call"])),
            "allowed_engines": list(record.get("allowed_engines", ["*"])),
            "tool_exposure_mode": record.get("tool_exposure_mode", "compact"),
            "rate_limit_rpm": int(record.get("rate_limit_rpm", 120)),
            "expires_at": exp_epoch,
            "is_oidc": False,
            "principal_kind": pk,
            "external_scope_id": _parse_external_scope_id(record.get("external_scope_id"), pk),
        }

    # 2. Database lookup via lookup_mcp_client_token(p_token_sha256)
    if pg_pool is not None:
        db_lookup_completed = False
        try:
            async with pg_pool.acquire() as conn:
                row = await conn.fetchrow(
                    "SELECT * FROM lookup_mcp_client_token($1)",
                    token_sha256,
                )
                db_lookup_completed = True
                if row is not None:
                    scopes_val = row["scopes"]
                    if isinstance(scopes_val, str):
                        try:
                            scopes_list = json.loads(scopes_val)
                        except Exception:
                            scopes_list = []
                    elif isinstance(scopes_val, (list, tuple)):
                        scopes_list = list(scopes_val)
                    else:
                        scopes_list = ["tools:read", "tools:call"]

                    engines_val = row["allowed_engines"]
                    allowed_engines = list(engines_val) if engines_val else ["*"]

                    try:
                        raw_exp = row["expires_at"]
                    except (KeyError, IndexError, TypeError):
                        raw_exp = None
                    exp_epoch = _parse_expires_at_epoch(raw_exp)
                    pk = _normalize_gateway_principal_kind(
                        row["principal_kind"]
                        if hasattr(row, "keys") and "principal_kind" in row.keys()
                        else None
                    )
                    ext_scope = (
                        row["external_scope_id"]
                        if hasattr(row, "keys") and "external_scope_id" in row.keys()
                        else None
                    )

                    return {
                        "token_id": str(row["token_id"]),
                        "token_sha256": token_sha256,
                        "namespace_id": str(row["namespace_id"]),
                        "principal_id": str(row["principal_id"]),
                        "scopes": scopes_list,
                        "allowed_engines": allowed_engines,
                        "tool_exposure_mode": str(row["tool_exposure_mode"] or "compact"),
                        "rate_limit_rpm": int(row["rate_limit_rpm"] or 120),
                        "expires_at": exp_epoch,
                        "is_oidc": False,
                        "principal_kind": pk,
                        "external_scope_id": _parse_external_scope_id(ext_scope, pk),
                    }
        except Exception as db_exc:
            logger.warning("Database lookup_mcp_client_token failed: %s", db_exc)

        if not db_lookup_completed:
            try:
                from nce.admin_plugins import MINTED_MCP_TOKENS

                minted = MINTED_MCP_TOKENS.get(token_sha256)
                if minted is not None and minted.get("revoked_at") is None:
                    exp_epoch = _parse_expires_at_epoch(minted.get("expires_at"))
                    if exp_epoch is None or exp_epoch > time.time():
                        pk = _normalize_gateway_principal_kind(minted.get("principal_kind"))
                        return {
                            "token_id": minted.get("token_id"),
                            "token_sha256": token_sha256,
                            "namespace_id": str(minted["namespace_id"]),
                            "principal_id": minted["principal_id"],
                            "scopes": list(minted.get("scopes", ["tools:read", "tools:call"])),
                            "allowed_engines": list(minted.get("allowed_engines", ["*"])),
                            "tool_exposure_mode": minted.get("tool_exposure_mode", "compact"),
                            "rate_limit_rpm": int(minted.get("rate_limit_rpm", 120)),
                            "expires_at": exp_epoch,
                            "is_oidc": False,
                            "principal_kind": pk,
                            "external_scope_id": _parse_external_scope_id(
                                minted.get("external_scope_id"), pk
                            ),
                        }
            except Exception:
                pass

    # 3. Issuer-pinned RS256/ES256 OIDC JWT verification
    if raw_token.count(".") == 2:
        try:
            import jwt

            unverified_header = jwt.get_unverified_header(raw_token)
            alg = unverified_header.get("alg")

            # Strictly reject HS256 / symmetric algorithms on the OIDC path
            if (
                not alg
                or alg.startswith("HS")
                or alg
                not in (
                    "RS256",
                    "RS384",
                    "RS512",
                    "ES256",
                    "ES384",
                    "ES512",
                    "PS256",
                    "PS384",
                    "PS512",
                )
            ):
                raise ValueError(
                    f"OIDC JWT algorithm {alg!r} is strictly forbidden; only RS256/ES256 asymmetric algorithms are accepted"
                )

            from nce.config import cfg
            from nce.jwt_auth import _load_public_key

            if not cfg.NCE_JWT_PUBLIC_KEY:
                raise ValueError(
                    "NCE_JWT_PUBLIC_KEY is not configured for asymmetric OIDC JWT verification"
                )

            is_prod = bool(
                getattr(cfg, "IS_PROD", False)
                or os.environ.get("NCE_ENV", "").strip().lower() in ("production", "prod")
            )
            if is_prod and (
                not (cfg.NCE_JWT_AUDIENCE or "").strip() or not (cfg.NCE_JWT_ISSUER or "").strip()
            ):
                raise ValueError(
                    "NCE_JWT_AUDIENCE and NCE_JWT_ISSUER are required in production for OIDC JWT verification"
                )

            public_key = _load_public_key(cfg.NCE_JWT_PUBLIC_KEY)
            decode_kwargs: dict[str, Any] = {
                "algorithms": [alg],
                "options": {
                    "verify_signature": True,
                    "verify_exp": True,
                    "verify_nbf": True,
                    "require": ["exp"],
                },
            }
            if cfg.NCE_JWT_AUDIENCE:
                decode_kwargs["audience"] = cfg.NCE_JWT_AUDIENCE
            if cfg.NCE_JWT_ISSUER:
                decode_kwargs["issuer"] = cfg.NCE_JWT_ISSUER

            claims = jwt.decode(raw_token, public_key, **decode_kwargs)

            ns_id = claims.get("namespace_id") or claims.get("tid")
            if not ns_id:
                raise ValueError("JWT token missing namespace_id or tid claim")
            ns_uuid_str = str(uuid.UUID(str(ns_id).strip()))

            principal = (
                claims.get("sub") or claims.get("oid") or claims.get("upn") or "oidc-principal"
            )
            raw_scopes = claims.get("scopes") or claims.get("scp") or ["tools:read", "tools:call"]
            if isinstance(raw_scopes, str):
                scopes = raw_scopes.split()
            else:
                scopes = list(raw_scopes)

            allowlist_raw = getattr(cfg, "NCE_OIDC_ADMIN_SCOPES_ALLOWLIST", ()) or ()
            if not allowlist_raw:
                env_allow = os.getenv("NCE_OIDC_ADMIN_SCOPES_ALLOWLIST", "")
                allowlist_raw = tuple(s.strip() for s in env_allow.split(",") if s.strip())
            allowlist = {str(s).strip().lower() for s in allowlist_raw if str(s).strip()}
            if "admin" not in allowlist:
                scopes = [s for s in scopes if str(s).strip().lower() != "admin"]

            allowed_engines = claims.get("allowed_engines")
            if not allowed_engines or not isinstance(allowed_engines, list):
                allowed_engines = ["*"]

            exposure_mode = claims.get("tool_exposure_mode", "compact")
            default_rpm = max(1, int(getattr(cfg, "MCP_GATEWAY_DEFAULT_RPM", 120) or 120))
            rate_limit = max(1, int(claims.get("rate_limit_rpm", default_rpm)))
            if "admin" not in [str(s).strip().lower() for s in scopes]:
                rate_limit = min(rate_limit, default_rpm)
            exp_epoch = _parse_expires_at_epoch(claims.get("exp"))
            pk = _normalize_gateway_principal_kind(claims.get("principal_kind"))
            ext_scope = _parse_external_scope_id(claims.get("external_scope_id"), pk)

            return {
                "token_id": str(uuid.uuid4()),
                "token_sha256": token_sha256,
                "namespace_id": ns_uuid_str,
                "principal_id": str(principal),
                "scopes": scopes,
                "allowed_engines": allowed_engines,
                "tool_exposure_mode": exposure_mode,
                "rate_limit_rpm": rate_limit,
                "expires_at": exp_epoch,
                "is_oidc": True,
                "principal_kind": pk,
                "external_scope_id": ext_scope,
            }
        except Exception as jwt_exc:
            raise ValueError(f"OIDC JWT verification failed: {jwt_exc}") from jwt_exc

    raise ValueError("Invalid, expired, or revoked MCP client token")


DISCOVER_TOOLS_TOOL: dict[str, Any] = {
    "name": "discover_tools",
    "description": "Progressively discover and activate specialized engine tools matching a query, type_filter, or category_filter.",
    "inputSchema": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Search keyword matching engine tools, names, and descriptions",
            },
            "type_filter": {
                "type": "string",
                "description": "Filter by canonical engine type slug (core-domain, erp-crm, infra-iot, observability, portal)",
            },
            "category_filter": {
                "type": "string",
                "description": "Filter by canonical engine category slug (commercial, operations-delivery, finance-governance, service-support, av-it-integrator, enterprise-erp, field-service-ops)",
            },
            "limit": {
                "type": "integer",
                "description": "Optional maximum number of matching tool schemas to return (default 25, max 100)",
            },
        },
    },
}


_STRIPPED_COMPACT_SCHEMA_PROPS: frozenset[str] = frozenset({"mcp_api_key", "admin_api_key"})


def _compact_input_schema(schema: dict[str, Any] | None) -> dict[str, Any]:
    """Return a token-lean copy of *schema* omitting gateway-injected auth credential fields."""
    if not isinstance(schema, dict):
        return {"type": "object"}
    props = schema.get("properties")
    if not isinstance(props, dict) or not (props.keys() & _STRIPPED_COMPACT_SCHEMA_PROPS):
        return schema
    new_props = {k: v for k, v in props.items() if k not in _STRIPPED_COMPACT_SCHEMA_PROPS}
    out = dict(schema)
    out["properties"] = new_props
    req = out.get("required")
    if isinstance(req, list):
        out["required"] = [r for r in req if r not in _STRIPPED_COMPACT_SCHEMA_PROPS]
    return out


async def _enqueue_session_event(session: MCPGatewaySession, event_data: dict[str, Any]) -> None:
    """Enqueue a JSON-RPC notification into the session event queue and bounded replay history."""
    session.last_event_id += 1
    session.event_history.append((session.last_event_id, event_data))

    if session.event_queue.full():
        try:
            session.event_queue.get_nowait()
        except asyncio.QueueEmpty:
            pass

    try:
        session.event_queue.put_nowait(event_data)
    except asyncio.QueueFull:
        pass


def _all_gateway_tools() -> list[dict[str, Any]]:
    """Return canonical tool metadata dicts across Core + all registered plugins (cached O(1))."""
    from nce import plugins as _plugins_mod
    from nce.mcp_stdio_tools import TOOLS
    from nce.plugins import load_plugins
    from nce.tool_registry import TOOL_REGISTRY

    plugins_map = load_plugins()
    cache_key = (id(_plugins_mod._DISCOVERED_PLUGINS), len(TOOL_REGISTRY), len(TOOLS))
    cached = _ALL_GATEWAY_TOOLS_CACHE.get(cache_key)
    if cached is not None:
        return cached

    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for tool in TOOLS:
        result.append(
            {
                "name": tool.name,
                "description": tool.description or "",
                "inputSchema": tool.inputSchema,
            }
        )
        seen.add(tool.name)

    plugin_defs: dict[str, dict[str, Any]] = {}
    try:
        for _pid, plugin in plugins_map.items():
            getter = getattr(plugin, "get_mcp_tool_definitions", None)
            defs = getter() if callable(getter) else None
            if defs is None:
                mod_name = type(plugin).__module__
                pkg_root = mod_name.split(".")[0] if mod_name else ""
                if pkg_root:
                    try:
                        import importlib

                        tmod = importlib.import_module(f"{pkg_root}.tools")
                        defs = getattr(tmod, "MCP_TOOL_DEFINITIONS", None)
                    except Exception:
                        defs = None
            if isinstance(defs, list):
                for d in defs:
                    if isinstance(d, dict) and d.get("name"):
                        plugin_defs[str(d["name"])] = d
    except Exception:
        pass

    for name, spec in TOOL_REGISTRY.items():
        if name in seen:
            continue
        pdef = plugin_defs.get(name)
        if pdef is not None:
            result.append(
                {
                    "name": name,
                    "description": str(pdef.get("description") or ""),
                    "inputSchema": pdef.get("inputSchema") or {"type": "object"},
                }
            )
        else:
            doc = getattr(spec.handler, "__doc__", None) or f"Registered plugin tool {name}"
            result.append(
                {
                    "name": name,
                    "description": str(doc).strip(),
                    "inputSchema": {"type": "object"},
                }
            )
        seen.add(name)

    _ALL_GATEWAY_TOOLS_CACHE.clear()
    _ALL_GATEWAY_TOOLS_CACHE[cache_key] = result
    return result


async def _persist_session_redis(redis_client: Any, session: MCPGatewaySession) -> None:
    if redis_client is None:
        return
    try:
        from nce.config import cfg

        ttl_s = max(1, int(getattr(cfg, "NCE_MCP_SESSION_TTL_S", 3600)))
        payload = json.dumps(
            {
                "session_id": session.session_id,
                "namespace_id": session.namespace_id,
                "principal_id": session.principal_id,
                "scopes": session.scopes,
                "allowed_engines": session.allowed_engines,
                "tool_exposure_mode": session.tool_exposure_mode,
                "expanded_tools": sorted(session.expanded_tools),
                "rate_limit_rpm": session.rate_limit_rpm,
                "token_sha256": session.token_sha256,
                "expires_at": session.expires_at,
                "is_oidc": session.is_oidc,
                "principal_kind": session.principal_kind,
                "external_scope_id": session.external_scope_id,
            }
        )
        await redis_client.hset(_REDIS_MCP_SESSIONS_KEY, session.session_id, payload)
        if hasattr(redis_client, "expire"):
            await redis_client.expire(_REDIS_MCP_SESSIONS_KEY, ttl_s)
        session.last_redis_sync_mono = time.monotonic()
    except Exception:
        pass


_COMPACT_CORE_WORKING_MEMORY_TOOLS: frozenset[str] = frozenset(
    {
        "store_memory",
        "store_artifact",
        "semantic_search",
        "compile_working_memory",
        "graph_search",
        "describe_schema",
        "boost_memory",
        "forget_memory",
        "list_contradictions",
        "resolve_contradiction",
        "verify_memory",
    }
)


def _tokenize_search_text(text: str) -> set[str]:
    import re as _re

    return {tok for tok in _re.findall(r"[a-z0-9]+", text.lower()) if len(tok) >= 2}


_DISCOVER_INDEX_CACHE: dict[tuple[int, int], list[dict[str, Any]]] = {}


def _infer_discover_tool_engine(spec: Any, infer_fn: Any) -> str | None:
    tool_engine = infer_fn(spec)
    if tool_engine:
        return str(tool_engine)
    qualname = getattr(spec.handler, "__qualname__", "")
    module_name = qualname.rsplit(".", 1)[0] if "." in qualname else ""
    if not module_name:
        module_name = getattr(spec.handler, "__module__", "") or ""
    if module_name.startswith("nce_apps."):
        parts = module_name.split(".")
        if len(parts) >= 2 and parts[1]:
            return str(parts[1])
    return None


def _get_discover_index() -> list[dict[str, Any]]:
    from nce.plugins import list_plugin_engine_descriptors
    from nce.tool_registry import TOOL_REGISTRY, infer_tool_engine

    all_tools = _all_gateway_tools()
    try:
        descriptors = list_plugin_engine_descriptors()
    except Exception:
        descriptors = []
    cache_key = (id(all_tools), len(descriptors))
    cached = _DISCOVER_INDEX_CACHE.get(cache_key)
    if cached is not None:
        return cached

    descriptors_by_slug = {d.get("slug"): d for d in descriptors}
    indexed: list[dict[str, Any]] = []
    for idx, tool_dict in enumerate(all_tools):
        t_name = tool_dict["name"]
        t_desc = tool_dict["description"]
        t_schema = tool_dict["inputSchema"]
        t_compact_schema = _compact_input_schema(t_schema)
        spec = TOOL_REGISTRY.get(t_name)
        tool_engine = _infer_discover_tool_engine(spec, infer_tool_engine) if spec else None
        desc = descriptors_by_slug.get(tool_engine) if tool_engine else None
        t_name_low = t_name.lower()
        t_desc_low = (t_desc or "").lower()
        eng_low = tool_engine.lower() if tool_engine else ""
        eng_name_low = desc.get("name", "").lower() if desc else ""
        eng_desc_low = desc.get("description", "").lower() if desc else ""
        name_tokens = _tokenize_search_text(t_name_low)
        desc_tokens = _tokenize_search_text(t_desc_low)
        combined_tokens = (
            name_tokens
            | desc_tokens
            | _tokenize_search_text(f"{eng_low} {eng_name_low} {eng_desc_low}")
        )
        indexed.append(
            {
                "idx": idx,
                "name": t_name,
                "description": t_desc,
                "full_entry": {"name": t_name, "description": t_desc, "inputSchema": t_schema},
                "compact_entry": {
                    "name": t_name,
                    "description": t_desc,
                    "inputSchema": t_compact_schema,
                },
                "tool_engine": tool_engine,
                "desc": desc,
                "desc_types_low": {t.lower() for t in desc.get("types", [])} if desc else set(),
                "desc_cats_low": {c.lower() for c in desc.get("categories", [])} if desc else set(),
                "name_low": t_name_low,
                "desc_low": t_desc_low,
                "eng_low": eng_low,
                "eng_name_low": eng_name_low,
                "eng_desc_low": eng_desc_low,
                "name_tokens": name_tokens,
                "desc_tokens": desc_tokens,
                "combined_tokens": combined_tokens,
            }
        )
    _DISCOVER_INDEX_CACHE.clear()
    _DISCOVER_INDEX_CACHE[cache_key] = indexed
    return indexed


async def _resolve_connected_app_slugs(namespace_id: str | None, pg_pool: Any) -> set[str]:
    """Resolve connected app slugs for *namespace_id* via TenantConnectionVault (fail-open)."""
    if pg_pool is None or not namespace_id:
        return set()
    try:
        import nce.connectors.vault as _vault_mod

        vault_cls = (
            TenantConnectionVault
            if TenantConnectionVault is not _DEFAULT_TENANT_CONNECTION_VAULT
            else _vault_mod.TenantConnectionVault
        )
        slugs = await asyncio.wait_for(
            vault_cls(pg_pool).get_connected_app_slugs(namespace_id),
            timeout=1.0,
        )
        return {str(s).strip().lower() for s in slugs if str(s).strip()}
    except Exception:
        return set()


async def discover_tools_handler(
    session: MCPGatewaySession,
    arguments: dict[str, Any],
    *,
    redis_client: Any = None,
    pg_pool: Any = None,
) -> dict[str, Any]:
    """Handler for discover_tools meta-tool (connected-first ranking + O(1) BM25 index)."""
    query = str(arguments.get("query") or "").strip().lower()
    query_tokens = _tokenize_search_text(query) if query else set()
    type_filter = arguments.get("type_filter")
    category_filter = arguments.get("category_filter")
    t_wanted = type_filter.strip().lower() if type_filter else None
    c_wanted = category_filter.strip().lower() if category_filter else None
    raw_limit = arguments.get("limit")
    limit_val: int | None = None
    if raw_limit is not None and not isinstance(raw_limit, bool):
        try:
            limit_val = max(1, min(int(raw_limit), 100))
        except (ValueError, TypeError):
            limit_val = None

    from nce.plugins import list_plugin_engine_descriptors

    try:
        descriptors = list_plugin_engine_descriptors()
    except Exception:
        descriptors = []

    connected_slugs_low = await _resolve_connected_app_slugs(session.namespace_id, pg_pool)

    scored_tools: list[tuple[float, int, dict[str, Any]]] = []
    is_compact = session.tool_exposure_mode == "compact"
    min_overlap = max(1, (len(query_tokens) + 1) // 2) if query_tokens else 1
    allow_all_engines = "*" in session.allowed_engines or "all" in session.allowed_engines

    for item in _get_discover_index():
        tool_engine = item["tool_engine"]
        if not allow_all_engines and not is_engine_allowed_for_session(
            tool_engine, session.allowed_engines, descriptors
        ):
            continue

        if t_wanted and t_wanted not in item["desc_types_low"]:
            continue

        if c_wanted and c_wanted not in item["desc_cats_low"]:
            continue

        score = 1.0
        if query:
            t_name_low = item["name_low"]
            t_desc_low = item["desc_low"]
            eng_low = item["eng_low"]
            eng_name_low = item["eng_name_low"]
            eng_desc_low = item["eng_desc_low"]

            name_match = query in t_name_low
            desc_match = query in t_desc_low
            eng_match = bool(eng_low and query in eng_low)
            eng_desc_match = bool(query in eng_name_low or query in eng_desc_low)

            if name_match or desc_match or eng_match or eng_desc_match:
                score = (
                    (10.0 if name_match else 0.0)
                    + (6.0 if eng_match else 0.0)
                    + (4.0 if desc_match else 0.0)
                    + (2.0 if eng_desc_match else 0.0)
                )
                if query_tokens:
                    score += 3.0 * len(query_tokens & item["name_tokens"]) + 1.5 * len(
                        query_tokens & item["desc_tokens"]
                    )
            elif query_tokens:
                overlap = query_tokens & item["combined_tokens"]
                if len(overlap) < min_overlap:
                    continue
                score = (
                    3.0 * len(query_tokens & item["name_tokens"])
                    + 1.5 * len(query_tokens & item["desc_tokens"])
                    + 1.0 * len(overlap)
                )
            else:
                continue

        if connected_slugs_low and item["eng_low"] in connected_slugs_low:
            score += _CONNECTED_APP_BOOST

        scored_tools.append(
            (
                score,
                item["idx"],
                item["compact_entry"] if is_compact else item["full_entry"],
            )
        )

    if (query or connected_slugs_low) and len(scored_tools) > 1:
        scored_tools.sort(key=lambda entry: (-entry[0], entry[1]))

    if is_compact:
        limit_val = (
            _COMPACT_DISCOVER_LIMIT
            if limit_val is None
            else min(limit_val, _COMPACT_DISCOVER_LIMIT)
        )

    if limit_val is not None:
        scored_tools = scored_tools[:limit_val]

    matched_tools: list[dict[str, Any]] = []
    newly_expanded = False
    for _, _, t_entry in scored_tools:
        t_name = t_entry["name"]
        if t_name not in session.expanded_tools:
            session.expanded_tools.add(t_name)
            newly_expanded = True
        matched_tools.append(t_entry)

    if newly_expanded:
        await _persist_session_redis(redis_client, session)

    notification = {
        "jsonrpc": "2.0",
        "method": "notifications/tools/list_changed",
        "params": {},
    }
    await _enqueue_session_event(session, notification)

    return {
        "tools": matched_tools,
        "matched_count": len(matched_tools),
        "total_expanded": len(session.expanded_tools),
    }


def _normalize_uuid_str(val: Any) -> str:
    """Normalise a UUID-like value for canonical equality comparison."""
    s = str(val).strip()
    try:
        return str(uuid.UUID(s))
    except (ValueError, AttributeError):
        return s


def _get_tool_request_models() -> dict[str, Any]:
    """Return mapping of tool name -> strict Pydantic request model class."""
    from nce import models as m

    return {
        "store_memory": m.StoreMemoryRequest,
        "store_artifact": m.StoreArtifactRequest,
        "store_media": m.MediaPayload,
        "semantic_search": m.SemanticSearchRequest,
        "compile_working_memory": m.CompileWorkingMemoryRequest,
        "graph_search": m.GraphSearchRequest,
        "get_recent_context": m.GetRecentContextRequest,
        "index_code_file": m.IndexCodeFileRequest,
        "boost_memory": m.BoostMemoryRequest,
        "forget_memory": m.ForgetMemoryRequest,
        "unredact_memory": m.UnredactMemoryRequest,
        "shred_memory": m.ShredMemoryRequest,
        "replay_observe": m.ReplayObserveRequest,
        "replay_fork": m.ReplayForkRequest,
        "a2a_query_shared": m.A2AQuerySharedRequest,
        "manage_namespace": m.ManageNamespaceRequest,
        "manage_quotas": m.ManageQuotasRequest,
        "create_snapshot": m.CreateSnapshotRequest,
        "compare_states": m.CompareStatesRequest,
        "start_migration": m.MigrationStartRequest,
    }


def _tool_accepts_namespace_id(tool_name: str) -> bool:
    """Inspect Pydantic request models and MCP inputSchema to see if ``namespace_id`` is accepted."""
    model_cls = _get_tool_request_models().get(tool_name)
    if model_cls is not None:
        return "namespace_id" in model_cls.model_fields

    for tool_dict in _all_gateway_tools():
        if tool_dict["name"] == tool_name:
            schema = tool_dict.get("inputSchema") or {}
            if "properties" in schema and isinstance(schema["properties"], dict):
                return "namespace_id" in schema["properties"]
            # Synthetic / ad-hoc registered tool with bare {"type": "object"}
            return True

    return False


def _tool_schema_forbids_extra(tool_name: str) -> tuple[bool, set[str]]:
    """Return ``(forbids_extra, declared_properties)`` for *tool_name*'s MCP schema."""
    for tool_dict in _all_gateway_tools():
        if tool_dict["name"] == tool_name:
            schema = tool_dict.get("inputSchema") or {}
            props = schema.get("properties")
            prop_keys = set(props.keys()) if isinstance(props, dict) else set()
            forbids = schema.get("additionalProperties") is False
            return forbids, prop_keys
    return False, set()


def _apply_principal_tier_and_external_scope(
    tool_name: str,
    arguments: dict[str, Any],
    session: MCPGatewaySession,
    is_admin: bool,
    forbidden_fn: Any,
) -> dict[str, Any] | None:
    """Enforce verified principal tier and contractor/customer external scope binding."""
    arguments.pop("principal_kind", None)
    arguments.pop("_principal_tier", None)

    is_strict_model = tool_name in _get_tool_request_models()
    _forbids_extra, prop_keys = _tool_schema_forbids_extra(tool_name)

    if "_principal_tier" in prop_keys:
        arguments["_principal_tier"] = _normalize_gateway_principal_kind(session.principal_kind)

    ext_scope = session.external_scope_id
    pk = _normalize_gateway_principal_kind(session.principal_kind)
    if ext_scope and pk in ("contractor", "external-customer"):
        scope_key = "partner_scope_id" if pk == "contractor" else "customer_scope_id"
        if scope_key in arguments and arguments[scope_key] not in (None, ""):
            if not is_admin and _normalize_uuid_str(arguments[scope_key]) != _normalize_uuid_str(
                ext_scope
            ):
                return forbidden_fn(f"Cross-scope {scope_key} forbidden for session token.")
        if scope_key in prop_keys or (not is_strict_model and scope_key in arguments):
            arguments[scope_key] = str(ext_scope)
    return None


def bind_session_tenant_arguments(
    tool_name: str,
    arguments: dict[str, Any],
    session: MCPGatewaySession,
    *,
    req_id: Any = None,
) -> dict[str, Any] | None:
    """Schema-aware tenant binding for ``/mcp`` ``tools/call`` arguments.

    Mutates *arguments* (which must already be a shallow copy of the caller's
    dict) in-place and returns ``None`` when permitted, or returns a JSON-RPC
    ``-32005`` error payload when a non-admin session attempts cross-tenant access.
    """
    is_admin = "admin" in (session.scopes or ())
    sess_ns = str(session.namespace_id)
    norm_sess_ns = _normalize_uuid_str(sess_ns)

    def _forbidden(detail: str) -> dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {
                "code": -32005,
                "message": detail,
                "data": {"detail": detail},
            },
        }

    scope_err = _apply_principal_tier_and_external_scope(
        tool_name, arguments, session, is_admin, _forbidden
    )
    if scope_err is not None:
        return scope_err

    # 1. replay_fork & replay_reconstruct: extra="forbid", uses source_namespace_id.
    # Enforce source_namespace_id == session.namespace_id even when the tenant token
    # carries "admin" scope (required to invoke replay_fork), unless a valid global
    # server admin_api_key is explicitly presented.
    if tool_name in ("replay_fork", "replay_reconstruct"):
        has_global_admin_key = False
        if arguments.get("admin_api_key"):
            from nce.auth import ScopeError, _validate_scope

            try:
                _validate_scope("admin", {"admin_api_key": arguments["admin_api_key"]})
                has_global_admin_key = True
            except ScopeError:
                has_global_admin_key = False
        raw_src = arguments.get("source_namespace_id")
        if raw_src is None or str(raw_src).strip() == "":
            arguments["source_namespace_id"] = sess_ns
        elif not has_global_admin_key and _normalize_uuid_str(raw_src) != norm_sess_ns:
            return _forbidden("Cross-tenant source_namespace_id forbidden for session token.")
        return None

    # 2. a2a_query_shared: extra="forbid", uses consumer_namespace_id
    if tool_name == "a2a_query_shared":
        raw_cons = arguments.get("consumer_namespace_id")
        if raw_cons is None or str(raw_cons).strip() == "":
            arguments["consumer_namespace_id"] = sess_ns
        elif not is_admin and _normalize_uuid_str(raw_cons) != norm_sess_ns:
            return _forbidden("Cross-tenant consumer_namespace_id forbidden for session token.")
        return None

    # 3. import_snapshot: uses target_namespace_id (no namespace_id parameter)
    if tool_name == "import_snapshot":
        raw_tgt = arguments.get("target_namespace_id")
        if raw_tgt is None or str(raw_tgt).strip() == "":
            arguments["target_namespace_id"] = sess_ns
        elif not is_admin and _normalize_uuid_str(raw_tgt) != norm_sess_ns:
            return _forbidden("Cross-tenant target_namespace_id forbidden for session token.")
        return None

    # 4. Tools whose Pydantic model / inputSchema does NOT accept namespace_id
    if not _tool_accepts_namespace_id(tool_name):
        if (
            "namespace_id" in arguments
            and arguments["namespace_id"] not in (None, "")
            and not is_admin
            and _normalize_uuid_str(arguments["namespace_id"]) != norm_sess_ns
        ):
            return _forbidden("Cross-tenant namespace_id forbidden for session token.")
        return None

    # 5. Tools that DO accept namespace_id
    if tool_name == "explain_past_decision" and not is_admin:
        raw_src = arguments.get("source_namespace_id")
        if raw_src not in (None, "") and _normalize_uuid_str(raw_src) != norm_sess_ns:
            return _forbidden("Cross-tenant source_namespace_id forbidden for session token.")

    if is_admin:
        if arguments.get("namespace_id") in (None, ""):
            arguments["namespace_id"] = sess_ns
    else:
        arguments["namespace_id"] = sess_ns

    return None


def _check_session_rate_limit(session: MCPGatewaySession) -> bool:
    """Sliding-window rate limiter checking rate_limit_rpm. Returns True if OK, False if exceeded."""
    now = time.time()
    cutoff = now - 60.0
    session.request_timestamps = [t for t in session.request_timestamps if t >= cutoff]
    if len(session.request_timestamps) >= session.rate_limit_rpm:
        return False
    session.request_timestamps.append(now)
    return True


def create_mcp_gateway_app(engine: Any = None, lifespan: Any = None) -> Starlette:
    """Construct and configure the Starlette ASGI application for the /mcp gateway."""
    readiness_cache = SingleflightReadinessCache(ttl_seconds=5.0)

    async def healthz_endpoint(request: Request) -> JSONResponse:
        """Fast in-memory liveness probe (< 3 ms, zero DB/Redis calls)."""
        payload, status_code = build_liveness_payload("mcp-gateway", version=__version__)
        return JSONResponse(payload, status_code=status_code)

    async def readyz_endpoint(request: Request) -> JSONResponse:
        """Singleflight readiness probe cached for 5.0s using pooled datastore checks."""
        require_connected = getattr(request.app.state, "gateway_require_connected", False)

        async def _probe():
            return await probe_engine_readiness(
                engine,
                service="mcp-gateway",
                version=__version__,
                require_connected=bool(require_connected),
            )

        payload, status_code = await readiness_cache.get_or_probe(_probe)
        return JSONResponse(payload, status_code=status_code)

    async def _resolve_session(
        request: Request,
    ) -> tuple[MCPGatewaySession | None, JSONResponse | None]:
        from nce.config import cfg

        session_id = request.headers.get("mcp-session-id")
        auth_header = request.headers.get("authorization", "")
        redis_client = getattr(engine, "redis_client", None) if engine else None
        pg_pool = getattr(engine, "pg_pool", None) if engine else None

        now_mono = time.monotonic()
        existing_in_mem = _GATEWAY_SESSIONS.get(session_id) if session_id else None
        if (
            session_id
            and redis_client is not None
            and (
                existing_in_mem is None or (now_mono - existing_in_mem.last_redis_sync_mono) >= 2.0
            )
        ):
            try:
                raw_redis_sess = await redis_client.hget(_REDIS_MCP_SESSIONS_KEY, session_id)
                if raw_redis_sess is None:
                    # Evict if revoked on another worker process
                    _GATEWAY_SESSIONS.pop(session_id, None)
                else:
                    s_data = pydantic_core.from_json(
                        raw_redis_sess, allow_inf_nan=False, cache_strings=False
                    )
                    if session_id not in _GATEWAY_SESSIONS:
                        _store_gateway_session(
                            MCPGatewaySession(
                                session_id=session_id,
                                namespace_id=str(s_data["namespace_id"]),
                                principal_id=str(s_data["principal_id"]),
                                scopes=list(s_data.get("scopes", ["tools:read", "tools:call"])),
                                allowed_engines=list(s_data.get("allowed_engines", ["*"])),
                                tool_exposure_mode=str(s_data.get("tool_exposure_mode", "compact")),
                                expanded_tools=set(s_data.get("expanded_tools", [])),
                                rate_limit_rpm=int(s_data.get("rate_limit_rpm", 120)),
                                event_queue=asyncio.Queue(maxsize=256),
                                last_event_id=0,
                                token_sha256=str(s_data.get("token_sha256", "")),
                                expires_at=float(s_data.get("expires_at", 0.0) or 0.0),
                                is_oidc=bool(s_data.get("is_oidc", False)),
                                principal_kind=_normalize_gateway_principal_kind(
                                    s_data.get("principal_kind")
                                ),
                                external_scope_id=s_data.get("external_scope_id"),
                                last_redis_sync_mono=now_mono,
                            )
                        )
                    else:
                        _GATEWAY_SESSIONS[session_id].expanded_tools.update(
                            s_data.get("expanded_tools", [])
                        )
                        _GATEWAY_SESSIONS[session_id].last_redis_sync_mono = now_mono
            except Exception:
                pass

        if session_id and session_id in _GATEWAY_SESSIONS:
            session = _GATEWAY_SESSIONS[session_id]
            if await _is_session_revoked_or_expired(session, pg_pool):
                _GATEWAY_SESSIONS.pop(session_id, None)
                if redis_client is not None:
                    try:
                        await redis_client.hdel(_REDIS_MCP_SESSIONS_KEY, session_id)
                    except Exception:
                        pass
                return None, JSONResponse(
                    {"error": "Unauthorized"},
                    status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
            if auth_header.lower().startswith("bearer "):
                token = auth_header[7:].strip()
                try:
                    await verify_mcp_token(token, pg_pool=pg_pool)
                except Exception as exc:
                    logger.warning("MCP session bearer verification failed: %s", exc)
                    return None, JSONResponse({"error": "Unauthorized"}, status_code=401)
                tok_sha = hashlib.sha256(token.encode("utf-8")).hexdigest()
                if session.token_sha256 and tok_sha != session.token_sha256:
                    return None, JSONResponse(
                        {"error": "Forbidden: session token mismatch"},
                        status_code=403,
                    )
            if not _check_session_rate_limit(session):
                return None, JSONResponse(
                    {
                        "jsonrpc": "2.0",
                        "error": {
                            "code": -32029,
                            "message": "Rate limit exceeded",
                            "data": {"retry_after_s": 60},
                        },
                    },
                    status_code=429,
                    headers={"Retry-After": "60"},
                )
            return session, None
        if not auth_header.lower().startswith("bearer "):
            return None, JSONResponse(
                {"error": "Unauthorized: valid Bearer token or Mcp-Session-Id required"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )

        token = auth_header[7:].strip()
        try:
            token_data = await verify_mcp_token(token, pg_pool=pg_pool)
        except Exception as exc:
            logger.warning("MCP bearer verification failed: %s", exc)
            return None, JSONResponse({"error": "Unauthorized"}, status_code=401)

        ttl_s = max(1, int(getattr(cfg, "NCE_MCP_SESSION_TTL_S", 3600)))
        session_expires_at = time.time() + ttl_s
        token_exp = token_data.get("expires_at")
        if isinstance(token_exp, (int, float)) and token_exp > 0:
            session_expires_at = min(session_expires_at, float(token_exp))
        token_sha256 = str(
            token_data.get("token_sha256") or hashlib.sha256(token.encode("utf-8")).hexdigest()
        )

        new_session_id = f"mcp-session-{uuid.uuid4()}"
        session = MCPGatewaySession(
            session_id=new_session_id,
            namespace_id=token_data["namespace_id"],
            principal_id=token_data["principal_id"],
            scopes=token_data.get("scopes", ["tools:read", "tools:call"]),
            allowed_engines=token_data.get("allowed_engines", ["*"]),
            tool_exposure_mode=token_data.get("tool_exposure_mode", "compact"),
            expanded_tools=set(),
            rate_limit_rpm=token_data.get("rate_limit_rpm", 120),
            event_queue=asyncio.Queue(maxsize=256),
            last_event_id=0,
            token_sha256=token_sha256,
            expires_at=session_expires_at,
            is_oidc=bool(token_data.get("is_oidc", False)),
            principal_kind=_normalize_gateway_principal_kind(token_data.get("principal_kind")),
            external_scope_id=token_data.get("external_scope_id"),
        )
        _store_gateway_session(session)
        await _persist_session_redis(redis_client, session)

        if not _check_session_rate_limit(session):
            return None, JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "error": {
                        "code": -32029,
                        "message": "Rate limit exceeded",
                        "data": {"retry_after_s": 60},
                    },
                },
                status_code=429,
                headers={"Retry-After": "60"},
            )

        return session, None

    async def _handle_jsonrpc_request(
        session: MCPGatewaySession, req_data: dict[str, Any]
    ) -> dict[str, Any]:
        req_id = req_data.get("id")
        method = req_data.get("method")
        params = req_data.get("params") or {}

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {
                        "tools": {"listChanged": True},
                    },
                    "serverInfo": {
                        "name": "nce-memory-gateway",
                        "version": __version__,
                    },
                },
            }

        if method == "notifications/initialized":
            return {}

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            from nce.plugins import list_plugin_engine_descriptors
            from nce.tool_registry import TOOL_REGISTRY, infer_tool_engine

            all_tools = _all_gateway_tools()
            cache_key = (
                session.tool_exposure_mode,
                tuple(sorted(session.allowed_engines)),
                tuple(sorted(session.expanded_tools)),
                len(all_tools),
            )

            if cache_key in _TOOLS_LIST_CACHE:
                exposed_tools = _TOOLS_LIST_CACHE[cache_key]
            else:
                try:
                    descriptors = list_plugin_engine_descriptors()
                except Exception:
                    descriptors = []

                exposed_tools = [DISCOVER_TOOLS_TOOL]

                if session.tool_exposure_mode == "compact":
                    for tool_dict in all_tools:
                        t_name = tool_dict["name"]
                        spec = TOOL_REGISTRY.get(t_name)
                        tool_engine = infer_tool_engine(spec) if spec else None
                        if t_name in _COMPACT_CORE_WORKING_MEMORY_TOOLS:
                            # Core working-memory tool exposed upfront in compact mode
                            exposed_tools.append(
                                {
                                    "name": t_name,
                                    "description": tool_dict["description"],
                                    "inputSchema": _compact_input_schema(tool_dict["inputSchema"]),
                                }
                            )
                        elif t_name in session.expanded_tools:
                            if is_engine_allowed_for_session(
                                tool_engine, session.allowed_engines, descriptors
                            ):
                                exposed_tools.append(
                                    {
                                        "name": t_name,
                                        "description": tool_dict["description"],
                                        "inputSchema": _compact_input_schema(
                                            tool_dict["inputSchema"]
                                        ),
                                    }
                                )
                else:
                    for tool_dict in all_tools:
                        t_name = tool_dict["name"]
                        spec = TOOL_REGISTRY.get(t_name)
                        tool_engine = infer_tool_engine(spec) if spec else None
                        if is_engine_allowed_for_session(
                            tool_engine, session.allowed_engines, descriptors
                        ):
                            exposed_tools.append(tool_dict)

                if len(_TOOLS_LIST_CACHE) >= 128:
                    _TOOLS_LIST_CACHE.pop(next(iter(_TOOLS_LIST_CACHE)), None)
                _TOOLS_LIST_CACHE[cache_key] = exposed_tools

            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "tools": exposed_tools,
                },
            }

        if method == "tools/call":
            tool_name = params.get("name")
            arguments = dict(params.get("arguments") or {})

            if not tool_name:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": "Missing tool name in params"},
                }

            if tool_name == "discover_tools":
                redis_c = getattr(engine, "redis_client", None) if engine else None
                pg_p = getattr(engine, "pg_pool", None) if engine else None
                res = await discover_tools_handler(
                    session, arguments, redis_client=redis_c, pg_pool=pg_p
                )
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [
                            {
                                "type": "text",
                                "text": pydantic_core.to_json(
                                    res, inf_nan_mode="null", fallback=str
                                ).decode("utf-8"),
                            }
                        ],
                        "isError": False,
                    },
                }

            from nce.auth import (
                MCP_ADMIN_TOOL_NAMES,
                ScopeError,
                _validate_scope,
                bind_mcp_http_session,
            )
            from nce.config import cfg
            from nce.mcp_errors import McpError
            from nce.plugins import list_plugin_engine_descriptors
            from nce.tool_governance import GOVERNANCE, GovernanceUnavailable
            from nce.tool_registry import TOOL_REGISTRY, infer_tool_engine

            spec = TOOL_REGISTRY.get(tool_name)
            if spec is None:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": f"Unknown tool: '{tool_name}'"},
                }

            tool_engine = getattr(spec, "engine", None) or infer_tool_engine(spec)
            try:
                descriptors = list_plugin_engine_descriptors()
            except Exception:
                descriptors = []

            # Check engine scope before executing
            if not is_engine_allowed_for_session(tool_engine, session.allowed_engines, descriptors):
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {
                        "code": -32005,
                        "message": "Engine scope forbidden for token",
                    },
                }

            # Schema-aware tenant binding (prevents cross-tenant spoofing without
            # polluting extra="forbid" schemas that do not accept namespace_id)
            bind_error = bind_session_tenant_arguments(
                tool_name,
                arguments,
                session,
                req_id=req_id,
            )
            if bind_error is not None:
                return bind_error

            redis_client = getattr(engine, "redis_client", None) if engine else None
            is_prod = bool(
                getattr(cfg, "IS_PROD", False)
                or os.environ.get("NCE_ENV", "").strip().lower() in ("production", "prod")
            )

            # Tool governance gate (fail-closed in production)
            try:
                if await GOVERNANCE.is_disabled(redis_client, tool_name):
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {
                            "code": -32005,
                            "message": "Scope forbidden",
                            "data": {
                                "detail": f"Tool '{tool_name}' has been disabled by administrator."
                            },
                        },
                    }
            except GovernanceUnavailable:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {
                        "code": -32005,
                        "message": "Scope forbidden",
                        "data": {
                            "detail": "Tool governance registry unavailable; dispatch blocked."
                        },
                    },
                }
            except Exception:
                if is_prod:
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {
                            "code": -32005,
                            "message": "Scope forbidden",
                            "data": {
                                "detail": "Tool governance check failed in production (fail-closed)."
                            },
                        },
                    }

            # Engine runtime disable gate (fail-closed in production)
            if tool_engine:
                try:
                    from nce.admin_plugins import is_engine_disabled

                    if await is_engine_disabled(
                        tool_engine, redis_client=redis_client, is_prod=is_prod
                    ):
                        return {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "error": {
                                "code": -32001,
                                "message": f"Engine '{tool_engine}' is currently disabled by administrator.",
                            },
                        }
                except GovernanceUnavailable:
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {
                            "code": -32005,
                            "message": "Scope forbidden",
                            "data": {
                                "detail": "Tool governance registry unavailable; dispatch blocked."
                            },
                        },
                    }
                except Exception:
                    if is_prod:
                        return {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "error": {
                                "code": -32005,
                                "message": "Scope forbidden",
                                "data": {
                                    "detail": "Engine governance unavailable in production (fail-closed)."
                                },
                            },
                        }

            # Migration gate (default NCE_DISABLE_MIGRATION_MCP=true on HTTP gateway)
            disable_migration = os.getenv("NCE_DISABLE_MIGRATION_MCP", "true").strip().lower() in (
                "1",
                "true",
                "yes",
            ) or getattr(cfg, "NCE_DISABLE_MIGRATION_MCP", False)
            if getattr(spec, "migration", False) and disable_migration:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [
                            {
                                "type": "text",
                                "text": "Migration tools are disabled (NCE_DISABLE_MIGRATION_MCP=true).",
                            }
                        ],
                        "isError": False,
                    },
                }

            if tool_name in MCP_ADMIN_TOOL_NAMES or (spec is not None and spec.admin_only):
                if "admin" not in session.scopes:
                    has_explicit_admin_key = bool(arguments.get("admin_api_key"))
                    if has_explicit_admin_key:
                        try:
                            _validate_scope("admin", arguments)
                        except ScopeError:
                            has_explicit_admin_key = False
                    if not has_explicit_admin_key:
                        return {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "error": {
                                "code": -32005,
                                "message": "Scope forbidden",
                                "data": {"detail": "Admin scope required for this tool."},
                            },
                        }

            if getattr(spec, "mutation", False) and session.scopes:
                normalized_scopes = {str(s).strip().lower() for s in session.scopes if s}
                allowed_mut_scopes = {
                    "tools:call",
                    "mcp:tools:call",
                    "tools:write",
                    "admin",
                    "*",
                }
                if not (normalized_scopes & allowed_mut_scopes):
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {
                            "code": -32003,
                            "message": "Forbidden: insufficient token scope",
                        },
                    }

            # Execute tool handler with active HTTP session bound in ContextVar
            try:
                with bind_mcp_http_session(session):
                    raw_result = await spec.handler(engine, arguments)

                if getattr(spec, "mutation", False) and redis_client:
                    try:
                        from nce.mcp_args import bump_cache_generation

                        await bump_cache_generation(redis_client, engine=tool_engine)
                    except Exception:
                        pass

                if isinstance(raw_result, str):
                    res_text = raw_result
                elif isinstance(raw_result, list):
                    if raw_result and hasattr(raw_result[0], "text"):
                        if len(raw_result) == 1:
                            res_text = str(raw_result[0].text)
                        else:
                            res_text = pydantic_core.to_json(
                                [getattr(item, "text", str(item)) for item in raw_result],
                                inf_nan_mode="null",
                            ).decode("utf-8")
                    else:
                        res_text = pydantic_core.to_json(
                            raw_result, inf_nan_mode="null", fallback=str
                        ).decode("utf-8")
                elif isinstance(raw_result, dict):
                    res_text = pydantic_core.to_json(
                        raw_result, inf_nan_mode="null", fallback=str
                    ).decode("utf-8")
                else:
                    res_text = str(raw_result)

                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": res_text}],
                        "isError": False,
                    },
                }
            except McpError as mcp_exc:
                err_payload: dict[str, Any] = {
                    "code": mcp_exc.code,
                    "message": mcp_exc.message,
                }
                if mcp_exc.data is not None:
                    err_payload["data"] = mcp_exc.data
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": err_payload,
                }
            except ScopeError as scope_exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {
                        "code": -32005,
                        "message": "Scope forbidden",
                        "data": {"detail": str(scope_exc)},
                    },
                }
            except Exception as handler_exc:
                logger.exception("Error executing tool %s: %s", tool_name, handler_exc)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {
                        "code": -32603,
                        "message": "Internal error",
                        "data": "Internal server error" if is_prod else str(handler_exc),
                    },
                }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: '{method}'"},
        }

    async def mcp_post_endpoint(request: Request) -> Response:
        allowed_origins = get_configured_allowed_origins()
        origin = request.headers.get("origin")
        if not validate_origin(origin, allowed_origins):
            return JSONResponse({"error": "Forbidden: invalid origin"}, status_code=403)

        session, error_resp = await _resolve_session(request)
        if error_resp is not None:
            return error_resp

        assert session is not None

        try:
            body_bytes = await request.body()
            body_json = pydantic_core.from_json(
                body_bytes, allow_inf_nan=False, cache_strings=False
            )
        except Exception as parse_exc:
            return JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": "Parse error", "data": str(parse_exc)},
                },
                status_code=400,
                headers={"Mcp-Session-Id": session.session_id},
            )

        accept_header = request.headers.get("accept", "")
        wants_sse = "text/event-stream" in accept_header

        if isinstance(body_json, list):
            if not body_json or len(body_json) > 50:
                return JSONResponse(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32600, "message": "Invalid Request: invalid batch size"},
                    },
                    status_code=400,
                    headers={"Mcp-Session-Id": session.session_id},
                )
            for _ in range(len(body_json) - 1):
                if not _check_session_rate_limit(session):
                    return JSONResponse(
                        {
                            "jsonrpc": "2.0",
                            "error": {
                                "code": -32029,
                                "message": "Rate limit exceeded",
                                "data": {"retry_after_s": 60},
                            },
                        },
                        status_code=429,
                        headers={"Retry-After": "60"},
                    )
            results = []
            for item in body_json:
                if not isinstance(item, dict):
                    results.append(
                        {
                            "jsonrpc": "2.0",
                            "id": None,
                            "error": {"code": -32600, "message": "Invalid Request"},
                        }
                    )
                    continue
                res = await _handle_jsonrpc_request(session, item)
                if res:
                    results.append(res)
            response_payload = results
        elif not isinstance(body_json, dict):
            return JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32600, "message": "Invalid Request"},
                },
                status_code=400,
                headers={"Mcp-Session-Id": session.session_id},
            )
        else:
            response_payload = await _handle_jsonrpc_request(session, body_json)

        if wants_sse:

            async def sse_response_generator():
                data_str = pydantic_core.to_json(
                    response_payload, inf_nan_mode="null", fallback=str
                ).decode("utf-8")
                yield f"event: message\ndata: {data_str}\n\n"

            return StreamingResponse(
                sse_response_generator(),
                media_type="text/event-stream",
                headers={
                    "Mcp-Session-Id": session.session_id,
                    "Cache-Control": "no-cache",
                    "X-Accel-Buffering": "no",
                },
            )

        return Response(
            content=pydantic_core.to_json(response_payload, inf_nan_mode="null", fallback=str),
            media_type="application/json",
            headers={"Mcp-Session-Id": session.session_id},
        )

    async def mcp_get_endpoint(request: Request) -> Response:
        allowed_origins = get_configured_allowed_origins()
        origin = request.headers.get("origin")
        if not validate_origin(origin, allowed_origins):
            return JSONResponse({"error": "Forbidden: invalid origin"}, status_code=403)

        session, error_resp = await _resolve_session(request)
        if error_resp is not None:
            return error_resp

        assert session is not None

        last_event_id_header = request.headers.get("last-event-id")
        last_event_id: int | None = None
        if last_event_id_header:
            try:
                last_event_id = int(last_event_id_header.strip())
            except ValueError:
                pass

        async def sse_event_stream():
            if last_event_id is not None:
                for eid, item in list(session.event_history):
                    if eid > last_event_id:
                        yield f"id: {eid}\nevent: message\ndata: {json.dumps(item)}\n\n"

            while True:
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(session.event_queue.get(), timeout=1.0)
                    eid = session.last_event_id
                    yield f"id: {eid}\nevent: message\ndata: {json.dumps(event)}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                except asyncio.CancelledError:
                    break

        return StreamingResponse(
            sse_event_stream(),
            media_type="text/event-stream",
            headers={
                "Mcp-Session-Id": session.session_id,
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    async def mcp_delete_endpoint(request: Request) -> Response:
        allowed_origins = get_configured_allowed_origins()
        origin = request.headers.get("origin")
        if not validate_origin(origin, allowed_origins):
            return JSONResponse({"error": "Forbidden: invalid origin"}, status_code=403)

        session_id = request.headers.get("mcp-session-id")
        if not session_id:
            return JSONResponse({"error": "Session not found"}, status_code=404)

        redis_c = getattr(engine, "redis_client", None) if engine else None
        pg_pool = getattr(engine, "pg_pool", None) if engine else None
        session = _GATEWAY_SESSIONS.get(session_id)
        if session is None and redis_c is not None:
            try:
                raw_redis_sess = await redis_c.hget(_REDIS_MCP_SESSIONS_KEY, session_id)
                if raw_redis_sess is not None:
                    s_data = pydantic_core.from_json(
                        raw_redis_sess, allow_inf_nan=False, cache_strings=False
                    )
                    session = MCPGatewaySession(
                        session_id=session_id,
                        namespace_id=str(s_data["namespace_id"]),
                        principal_id=str(s_data["principal_id"]),
                        scopes=list(s_data.get("scopes", ["tools:read", "tools:call"])),
                        allowed_engines=list(s_data.get("allowed_engines", ["*"])),
                        tool_exposure_mode=str(s_data.get("tool_exposure_mode", "compact")),
                        expanded_tools=set(s_data.get("expanded_tools", [])),
                        rate_limit_rpm=int(s_data.get("rate_limit_rpm", 120)),
                        event_queue=asyncio.Queue(maxsize=256),
                        last_event_id=0,
                        token_sha256=str(s_data.get("token_sha256", "")),
                        expires_at=float(s_data.get("expires_at", 0.0) or 0.0),
                        is_oidc=bool(s_data.get("is_oidc", False)),
                        principal_kind=_normalize_gateway_principal_kind(
                            s_data.get("principal_kind")
                        ),
                        external_scope_id=s_data.get("external_scope_id"),
                    )
            except Exception:
                session = None

        if session is None:
            return JSONResponse({"error": "Session not found"}, status_code=404)

        if await _is_session_revoked_or_expired(session, pg_pool):
            _GATEWAY_SESSIONS.pop(session_id, None)
            if redis_c is not None:
                try:
                    await redis_c.hdel(_REDIS_MCP_SESSIONS_KEY, session_id)
                except Exception:
                    pass
            return JSONResponse(
                {"error": "Unauthorized"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )

        auth_header = request.headers.get("authorization", "")
        if auth_header.lower().startswith("bearer "):
            token = auth_header[7:].strip()
            try:
                await verify_mcp_token(token, pg_pool=pg_pool)
            except Exception:
                return JSONResponse({"error": "Unauthorized"}, status_code=401)
            tok_sha = hashlib.sha256(token.encode("utf-8")).hexdigest()
            if session.token_sha256 and tok_sha != session.token_sha256:
                return JSONResponse(
                    {"error": "Forbidden: session token mismatch"},
                    status_code=403,
                )

        _GATEWAY_SESSIONS.pop(session_id, None)
        if redis_c is not None:
            try:
                await redis_c.hdel(_REDIS_MCP_SESSIONS_KEY, session_id)
            except Exception:
                pass
        return Response(status_code=204)

    routes = [
        Route("/healthz", healthz_endpoint, methods=["GET"]),
        Route("/readyz", readyz_endpoint, methods=["GET"]),
        Route("/mcp", mcp_post_endpoint, methods=["POST"]),
        Route("/mcp", mcp_get_endpoint, methods=["GET"]),
        Route("/mcp", mcp_delete_endpoint, methods=["DELETE"]),
    ]

    return Starlette(
        debug=False,
        routes=routes,
        middleware=[Middleware(BoundedBodyMiddleware)],
        lifespan=lifespan,
    )
