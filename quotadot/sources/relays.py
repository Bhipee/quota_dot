"""Relay balances. Each relay has a `type`; add a new type by decorating a fetch function with
@relay_type("name", required_fields...). Configure with RELAYS (JSON) or the NEXUS_* / COMPANY_* groups.
"""
from __future__ import annotations

import base64
import json
import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Callable

import requests

from ..config import env, short_error
from ..registry import Source, source

log = logging.getLogger("quotadot")
BROWSER_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36")


@dataclass
class RelayReading:
    name: str
    remaining: float | None = None     # None when the relay has no budget
    limit: float | None = None
    used: float | None = None
    unit: str = "USD"
    expires_at: datetime | None = None
    error: str | None = None


RelayFetch = Callable[[str, dict], RelayReading]
# Required config fields per relay type. An entry is either a field name, or a tuple of
# alternatives: a plain name (this field) or a tuple of names (all of these). At least one
# alternative must be satisfied; e.g. ("key", ("login_user", "login_password")).
RELAY_TYPES: dict[str, tuple[tuple, RelayFetch]] = {}


def relay_type(kind: str, *fields) -> Callable[[RelayFetch], RelayFetch]:
    def register(fn: RelayFetch) -> RelayFetch:
        RELAY_TYPES[kind] = (fields, fn)
        return fn
    return register


def _alternatives(item) -> list[tuple[str, ...]]:
    if isinstance(item, str):
        return [(item,)]
    return [(alt,) if isinstance(alt, str) else tuple(alt) for alt in item]


def missing_required(fields, values: dict) -> list[list[tuple[str, ...]]]:
    """Unmet requirements: each is a list of alternatives, each alternative a tuple of fields."""
    missing = []
    for item in fields:
        alts = _alternatives(item)
        if not any(all(values.get(f) for f in alt) for alt in alts):
            missing.append(alts)
    return missing


def describe_missing(missing, name=str) -> str:
    return ", ".join(" or ".join("+".join(name(f) for f in alt) for alt in alts) for alts in missing)


def _root(base: str) -> str:
    text = base.strip().rstrip("/")
    return text if "://" in text else "https://" + text


def _iso(value: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None
    except ValueError:
        return None


# ---- type: nexus (and other relays answering {base}/v1/usage, as in QuotaBar)

def nexus_usage_url(base: str) -> str:
    text = _root(base)
    if text.endswith("/v1/usage"):
        return text
    return text + ("/usage" if text.endswith("/v1") else "/v1/usage")


def parse_nexus(name: str, body: dict) -> RelayReading:
    quota = body.get("quota") or {}
    limit, used = quota.get("limit"), quota.get("used")
    remaining = quota.get("remaining", body.get("remaining"))
    if used is None and limit is not None and remaining is not None:
        used = limit - remaining
    if remaining is None and limit is not None and used is not None:
        remaining = max(0.0, limit - used)
    if remaining is None:
        raise ValueError("response has no remaining balance")
    return RelayReading(
        name=name, remaining=float(remaining),
        limit=float(limit) if limit is not None else None,
        used=float(used) if used is not None else None,
        unit=(quota.get("unit") or body.get("unit") or "USD").upper(),
        expires_at=_iso(body.get("expires_at")),
    )


@relay_type("nexus", "base", "key")
def fetch_nexus(name: str, cfg: dict) -> RelayReading:
    r = requests.get(nexus_usage_url(cfg["base"]), headers={
        "Authorization": f"Bearer {cfg['key']}", "Accept": "application/json",
        "User-Agent": BROWSER_UA,      # the relay's edge rejects bare clients with a browser check
    }, timeout=20)
    r.raise_for_status()
    return parse_nexus(name, r.json())


# ---- type: litellm (company API: your own spend inside a LiteLLM team, cc-switch extractor rules)

def parse_litellm_team(name: str, body: dict, user_id: str) -> RelayReading:
    me = next((m for m in body.get("team_memberships") or [] if m.get("user_id") == user_id), None)
    used = budget = None
    if me:
        used = me.get("spend")
        budget = (me.get("litellm_budget_table") or {}).get("max_budget")
    if used is None:
        used = sum(k.get("spend") or 0 for k in body.get("keys") or [] if k.get("user_id") == user_id)
        if me is None and used == 0:
            log.warning("relay %s: user_id %s is not in team_memberships and owns no team keys", name, user_id)
    used = float(used or 0)
    return RelayReading(
        name=name, used=used, unit="USD",
        limit=float(budget) if budget is not None else None,
        remaining=float(budget) - used if budget is not None else None,
    )


def _litellm_root(base: str) -> str:
    root = _root(base)
    return root[:-3] if root.endswith("/v1") else root   # /team/info and /login live at the root


def _jwt_payload(token: str) -> dict:
    try:
        part = token.split(".")[1]
        payload = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    except (IndexError, ValueError, TypeError):
        payload = None
    if not isinstance(payload, dict):
        raise ValueError("login response 'token' cookie is not a JWT")
    return payload


def litellm_login(login_base: str, user: str, password: str) -> tuple[str, float | None]:
    """Log in to LiteLLM's web UI and return (query key, JWT expiry or None)."""
    # Form-encoded like `curl -d`: requests URL-encodes special characters in the password.
    try:
        r = requests.post(f"{login_base}/login", data={"username": user, "password": password},
                          allow_redirects=False, timeout=20)
    except requests.RequestException as e:
        raise RuntimeError(f"LiteLLM login failed: {type(e).__name__}") from e
    token = r.cookies.get("token")
    if not token:
        raise RuntimeError(f"LiteLLM login failed: HTTP {r.status_code}, no 'token' cookie")
    payload = _jwt_payload(token)
    key = payload.get("key")
    if not isinstance(key, str) or not key:
        raise RuntimeError("LiteLLM login failed: 'token' cookie has no 'key'")
    exp = payload.get("exp")
    return key, float(exp) if isinstance(exp, (int, float)) and not isinstance(exp, bool) else None


# Login keys are cached in memory per (login URL, username); a new key is fetched when the
# JWT expires (or is about to) or when the API rejects it with 401.
_KEY_CACHE: dict[tuple[str, str], tuple[str, float | None]] = {}
_KEY_LOCK = threading.Lock()
KEY_REFRESH_SKEW = 60.0     # seconds before the JWT expiry to log in again


def _login_base(cfg: dict) -> str:
    return _litellm_root(cfg.get("login_base") or cfg["base"])


def _key_expires_soon(expires_at: float | None) -> bool:
    return expires_at is not None and time.time() >= expires_at - KEY_REFRESH_SKEW


def _litellm_key(cfg: dict, fresh: bool = False) -> str:
    cache_id = (_login_base(cfg), cfg["login_user"])
    with _KEY_LOCK:
        cached = _KEY_CACHE.get(cache_id)
        if cached and not fresh and not _key_expires_soon(cached[1]):
            return cached[0]
    key, expires_at = litellm_login(cache_id[0], cfg["login_user"], cfg["login_password"])
    with _KEY_LOCK:
        _KEY_CACHE[cache_id] = (key, expires_at)
    log.info("relay: logged in to LiteLLM for a fresh query key")
    return key


def _fetch_litellm_team(name: str, root: str, key: str, cfg: dict) -> RelayReading:
    r = requests.get(f"{root}/team/info", params={"team_id": cfg["team_id"]}, headers={
        "Authorization": f"Bearer {key}", "User-Agent": "cc-switch/1.0", "Accept": "application/json",
    }, timeout=20)
    r.raise_for_status()
    return parse_litellm_team(name, r.json(), cfg["user_id"])


@relay_type("litellm", "base", "team_id", "user_id", ("key", ("login_user", "login_password")))
def fetch_litellm(name: str, cfg: dict) -> RelayReading:
    root = _litellm_root(cfg["base"])
    if not cfg.get("login_user"):
        return _fetch_litellm_team(name, root, cfg["key"], cfg)
    fresh = False
    for attempt in (1, 2):
        key = _litellm_key(cfg, fresh=fresh)
        try:
            return _fetch_litellm_team(name, root, key, cfg)
        except requests.HTTPError as e:
            # A cached key can be revoked before its JWT expiry: log in once more and retry.
            if attempt == 1 and e.response is not None and e.response.status_code == 401:
                log.info("relay %s: LiteLLM key rejected (401), logging in again", name)
                fresh = True
                continue
            raise
    raise AssertionError("unreachable")


# ---- configuration

ENV_GROUPS = [   # (type, env prefix, default display name, {field: env var}, required fields)
    ("nexus", "NEXUS", "Nexus", {"base": "NEXUS_BASE", "key": "NEXUS_KEY"},
     ("base", "key")),
    ("litellm", "COMPANY", "Company", {
        "base": "COMPANY_BASE", "key": "COMPANY_KEY",
        "team_id": "COMPANY_TEAM_ID", "user_id": "COMPANY_USER_ID",
        "login_base": "COMPANY_LOGIN_BASE", "login_user": "COMPANY_LOGIN_USER",
        "login_password": "COMPANY_LOGIN_PASSWORD",
    }, ("base", "team_id", "user_id", ("key", ("login_user", "login_password")))),
]


def load_configs() -> list[dict]:
    raw = env("RELAYS")
    if raw:
        try:
            out = []
            for i, item in enumerate(json.loads(raw)):
                kind = (item.get("type") or "nexus").lower()
                if kind not in RELAY_TYPES:
                    raise ValueError(f"item {i}: unknown type {kind!r} (have: {', '.join(RELAY_TYPES)})")
                missing = missing_required(RELAY_TYPES[kind][0], item)
                if missing:
                    raise ValueError(f"item {i} ({kind}): missing {describe_missing(missing)}")
                out.append({**item, "type": kind, "name": item.get("name") or kind.capitalize()})
        except (ValueError, TypeError, AttributeError) as e:
            log.warning("RELAYS is set but invalid (%s). Quote the JSON in single quotes in .env", e)
            return []
        if not out:
            log.warning("RELAYS is an empty list; no relay will be shown")
        return out
    out = []
    for kind, prefix, default_name, fields, required in ENV_GROUPS:
        values = {f: env(var) for f, var in fields.items()}
        missing = missing_required(required, values)
        if not missing:
            out.append({"type": kind, "name": env(f"{prefix}_NAME", default_name), **values})
        elif any(values.get(f) for f in ("base", "key", "team_id", "user_id", "login_user", "login_password")):
            log.warning("%s relay half-configured: %s not set", default_name,
                        describe_missing(missing, lambda f: fields[f]))
    return out


@source
class Relays(Source):
    name = "relays"
    description = "Relay balances: RELAYS json, or NEXUS_* / COMPANY_* groups"

    def unavailable(self) -> str | None:
        return None if load_configs() else "no relay configured (NEXUS_* / COMPANY_* / RELAYS)"

    def fetch(self) -> list[RelayReading]:
        readings = []
        for cfg in load_configs():
            try:
                readings.append(RELAY_TYPES[cfg["type"]][1](cfg["name"], cfg))
            except Exception as e:
                log.warning("relay %s: %s", cfg["name"], e)
                readings.append(RelayReading(name=cfg["name"], error=short_error(e)))
        return readings
