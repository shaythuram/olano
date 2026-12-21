"""Control Zero tool-call guard (opt-in).

Checks every agent tool call against a Control Zero policy before it runs.

- Off unless ``security.controlzero_enabled`` is true.
- Runs from a local policy file (no Control Zero console needed).
- ``watch`` mode logs what would be blocked; ``enforce`` mode blocks it.
- Fails closed: if the check itself errors, the call is blocked in both modes.
- Writes to ``<Olano home>/controlzero/``, which survives container restarts:
  ``audit.log`` is Control Zero's own record of every decision, and
  ``outcomes-<date>.jsonl`` records what actually happened to each call (allowed,
  blocked, would_block in watch mode, error_blocked) with the agent's name.

Argument checks (refund size, share target, permanent delete) are worked out
here in plain Python and passed to Control Zero as simple labels in
``context``. Context overrides args in Control Zero's condition matching, so an
agent cannot spoof a label by adding an arg with the same name.
"""

from __future__ import annotations

import json
import logging
import math
import sys
import threading
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from types import SimpleNamespace
from typing import Any

logger = logging.getLogger(__name__)

TOOL_NAMESPACE = "olano"

_clients: dict[tuple[str, int], Any] = {}
_clients_lock = threading.Lock()
_console_quieted = False


class GuardUnavailable(RuntimeError):
    """The guard could not be built (bad policy file, missing package...)."""


def log_dir() -> Path:
    """Where the guard's logs live: a folder in the Olano home, which is the
    persisted data volume in the Docker image (not the container's /app)."""
    from olano.config.home import get_olano_home

    d = get_olano_home() / "controlzero"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _quiet_controlzero_console() -> None:
    """Stop Control Zero's audit lines from also printing to the console.

    The SDK writes each decision through loguru, whose default sink prints to
    stderr, so every tool call would add a multi-kilobyte JSON line to Olano's
    own output. Swap loguru's default sink for one that skips records from
    ``controlzero`` and keeps everything else (other libraries use loguru too).
    The audit file sink is separate and unaffected. If the default sink was
    already replaced by someone else, leave their setup alone.
    """
    global _console_quieted
    if _console_quieted:
        return
    _console_quieted = True
    try:
        from loguru import logger as _loguru

        _loguru.remove(0)
    except Exception:
        return
    _loguru.add(sys.stderr, filter=lambda record: not record["name"].startswith("controlzero"))


def _get_client(policy_file: str, retention_days: int = 30) -> Any:
    key = (policy_file, retention_days)
    client = _clients.get(key)
    if client is not None:
        return client
    with _clients_lock:
        client = _clients.get(key)
        if client is None:
            from controlzero import Client

            _quiet_controlzero_console()
            client = Client(
                policy_file=policy_file,
                log_path=str(log_dir() / "audit.log"),
                log_retention=f"{retention_days} days",
                log_compression="gz",
                agent_name=TOOL_NAMESPACE,
            )
            _clients[key] = client
    return client


_outcome_lock = threading.Lock()
_last_prune: dict[str, str] = {}


def _outcome_file(retention_days: int) -> Path:
    """Today's outcomes file (UTC). Once a day, delete files past retention."""
    folder = log_dir()
    today = datetime.now(UTC).date()
    key = str(folder)
    if _last_prune.get(key) != today.isoformat():
        _last_prune[key] = today.isoformat()
        for old in folder.glob("outcomes-*.jsonl"):
            try:
                day = datetime.strptime(old.stem.removeprefix("outcomes-"), "%Y-%m-%d").date()
            except ValueError:
                continue
            if (today - day).days >= retention_days:
                old.unlink(missing_ok=True)
    return folder / f"outcomes-{today.isoformat()}.jsonl"


def record_outcome(
    retention_days: int,
    *,
    agent: str,
    tool: str,
    mode: str,
    outcome: str,
    decision: str | None = None,
    rule: str | None = None,
    reason: str | None = None,
) -> None:
    """Append one line to outcomes.jsonl. Never raises: reporting must not
    change whether a call runs (Control Zero's audit.log is the primary record)."""
    try:
        line = {
            "ts": datetime.now(UTC).isoformat(),
            "agent": agent,
            "tool": tool,
            "mode": mode,
            "outcome": outcome,
            "decision": decision,
            "rule": rule,
            "reason": reason,
        }
        text = json.dumps(line, ensure_ascii=False) + "\n"
        with _outcome_lock:
            # Written directly, not through `logging`, so no log-level setting
            # in the host app can silence the record.
            with open(_outcome_file(retention_days), "a", encoding="utf-8") as fh:
                fh.write(text)
    except Exception:
        logger.exception("Could not write Control Zero outcome record")


def reset_clients() -> None:
    """Close and drop cached clients and log files (tests, policy reloads)."""
    with _clients_lock:
        for c in _clients.values():
            try:
                c.close()
            except Exception:  # pragma: no cover
                pass
        _clients.clear()
        _last_prune.clear()


# ── Turning raw args into labels ─────────────────────────────────────────────


def _to_bool(v: Any) -> bool | None:
    if isinstance(v, bool):
        return v
    if isinstance(v, int | float) and not isinstance(v, bool):
        return v != 0
    if isinstance(v, str):
        s = v.strip().lower()
        if s in ("true", "1", "yes", "y", "on"):
            return True
        if s in ("false", "0", "no", "n", "off", ""):
            return False
    if v is None:
        return False
    return None  # unknown shape


def _to_decimal(v: Any) -> Decimal | None:
    """Parse a money amount. None for anything odd (NaN, inf, '50,00', lists...)."""
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return Decimal(v)
    if isinstance(v, float):
        if math.isnan(v) or math.isinf(v):
            return None
        return Decimal(str(v))
    if isinstance(v, str):
        s = v.strip()
        if not s:
            return Decimal(0)
        try:
            d = Decimal(s)
        except InvalidOperation:
            return None
        if not d.is_finite():
            return None
        return d
    return None


def _refund_label(amount_minor: Decimal | None, caps_minor: int) -> str:
    """'yes' only for a positive amount at or under the cap."""
    if amount_minor is None or amount_minor < 0:
        return "no"  # malformed
    if amount_minor == 0:
        return "no"  # 0 / blank means FULL refund in both Stripe and PayPal tools
    if amount_minor != amount_minor.to_integral_value():
        return "no"  # fractional cents
    return "yes" if amount_minor <= caps_minor else "no"


def facts_for(name: str, args: dict, settings: Any) -> dict[str, str]:
    """Labels the policy matches on. Missing label => rule doesn't match, so
    every risky tool always gets an explicit label here."""
    cap_major = Decimal(str(settings.controlzero_refund_cap))
    currency = str(settings.controlzero_refund_currency).upper()
    cap_minor = int(cap_major * 100)

    if name == "stripe_refund_payment":
        # Stripe: integer minor units of the charge's currency; 0 = full refund.
        # Note: the tool can't see the charge currency, so the cap is in minor units.
        amt = _to_decimal(args.get("amount", 0))
        return {"refund_ok": _refund_label(amt, cap_minor)}

    if name == "paypal_refund_capture":
        # PayPal: decimal string in `currency`; "" = full refund.
        cur = str(args.get("currency") or "USD").strip().upper()
        if cur != currency:
            return {"refund_ok": "no"}
        amt = _to_decimal(args.get("amount", ""))
        amt_minor = None if amt is None else amt * 100
        return {"refund_ok": _refund_label(amt_minor, cap_minor)}

    if name == "drive_share":
        email = args.get("email", "")
        ok = isinstance(email, str) and "@" in email.strip() and " " not in email.strip()
        return {"share_named": "yes" if ok else "no"}

    if name == "drive_delete":
        p = _to_bool(args.get("permanent", False))
        return {"permanent": "no" if p is False else "yes"}  # unknown => treat as permanent

    return {}


# ── The hook ─────────────────────────────────────────────────────────────────


def build_hook(settings: Any):
    """Return an Olano on_tool_call hook bound to the security settings."""
    # Copy the settings now: the config object is shared with every other hook,
    # so a hook must not be able to raise the cap or switch modes at runtime.
    frozen = SimpleNamespace(
        controlzero_refund_cap=float(settings.controlzero_refund_cap),
        controlzero_refund_currency=str(settings.controlzero_refund_currency),
    )
    policy_file = str(settings.controlzero_policy_file)
    mode = str(settings.controlzero_mode)
    retention = max(1, int(getattr(settings, "controlzero_log_retention_days", 30)))

    if mode not in ("watch", "enforce"):
        raise GuardUnavailable(f"controlzero_mode must be watch or enforce, got {mode!r}")

    async def on_tool_call(name: str, args: dict, config: Any, context: dict):
        agent = str((context or {}).get("agent_name", "") or getattr(config, "name", "") or "")
        try:
            if not isinstance(args, dict):
                raise TypeError(f"args is {type(args).__name__}, expected dict")
            client = _get_client(policy_file, retention)
            ctx = {"agent_id": agent, **facts_for(name, args, frozen)}
            decision = client.guard(TOOL_NAMESPACE, method=name, args=args, context=ctx)
            effect = getattr(decision, "effect", None)
            rule = getattr(decision, "policy_id", None)
            reason = getattr(decision, "reason", "")
            if effect == "allow":
                record_outcome(
                    retention,
                    agent=agent,
                    tool=name,
                    mode=mode,
                    outcome="allowed",
                    decision=effect,
                    rule=rule,
                )
                return args
            if effect not in ("deny", "warn"):
                raise RuntimeError(f"unexpected effect {effect!r}")
            if mode == "enforce" and effect == "deny":
                logger.warning("Control Zero blocked %s: %s", name, reason)
                record_outcome(
                    retention,
                    agent=agent,
                    tool=name,
                    mode=mode,
                    outcome="blocked",
                    decision=effect,
                    rule=rule,
                    reason=reason,
                )
                return None
            logger.warning("Control Zero would block %s (%s mode): %s", name, mode, reason)
            record_outcome(
                retention,
                agent=agent,
                tool=name,
                mode=mode,
                outcome="would_block",
                decision=effect,
                rule=rule,
                reason=reason,
            )
            return args
        except Exception as exc:
            logger.exception("Control Zero check failed; blocking %s", name)
            record_outcome(
                retention,
                agent=agent,
                tool=name,
                mode=mode,
                outcome="error_blocked",
                reason=f"{type(exc).__name__}: {exc}"[:300],
            )
            return None

    on_tool_call.__module__ = __name__
    return on_tool_call


def attach(hooks: Any, config: Any) -> Any:
    """Add the guard as the LAST on_tool_call hook so no other hook can
    rewrite args after it approved them. Builds a hooks container if needed."""
    sec = getattr(config, "security", None)
    if not sec or not getattr(sec, "controlzero_enabled", False):
        return hooks
    from olano.core.middleware_loader import MiddlewareHooks

    if hooks is None:
        hooks = MiddlewareHooks()
    try:
        hook = build_hook(sec)
    except Exception:
        logger.exception("Control Zero guard misconfigured; blocking all tool calls")

        async def hook(name, args, config, context):  # type: ignore[misc]
            record_outcome(
                30,
                agent=str(getattr(config, "name", "") or ""),
                tool=name,
                mode="misconfigured",
                outcome="error_blocked",
                reason="Control Zero guard misconfigured",
            )
            return None  # noqa: RET501 - None means "block this call" to Olano

    hooks.on_tool_call.append(hook)
    return hooks
