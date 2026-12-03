from __future__ import annotations

import secrets
import time
from typing import Any, Callable

from .production_readiness import ProductionReadiness
from .storage import Storage


class ProductionApproval:
    """Aprobación humana persistida; no almacena credenciales ni ejecuta órdenes."""

    CONFIRMATION = "SOLICITO HABILITAR PRODUCCION REAL"
    HARD_MAX_NOTIONAL_USDT = 1000.0
    HARD_MAX_RISK_PER_TRADE = 0.0025
    HARD_MAX_LEVERAGE = 2

    def __init__(
        self,
        storage: Storage,
        readiness: ProductionReadiness,
        alerts_status: Callable[[], dict[str, Any]],
        market_context: Callable[[], dict[str, str]] | None = None,
    ):
        self.storage = storage
        self.readiness = readiness
        self.alerts_status = alerts_status
        self.market_context = market_context or (lambda: {})

    def _readiness_report(self) -> dict:
        context = self.market_context()
        return self.readiness.report(
            self.alerts_status(),
            symbol=context.get("symbol"),
            interval=context.get("interval"),
        )

    def status(self, readiness: dict | None = None) -> dict:
        approval = self.storage.snapshot("production_approval") or {}
        readiness = readiness or self._readiness_report()
        approved = bool(approval.get("approved"))
        authorized = approved and readiness["eligible"]
        reason = None
        if not approved:
            reason = "Falta la aprobación humana de producción"
        elif not readiness["eligible"]:
            reason = "Las estadísticas o controles dejaron de cumplir los requisitos"
        return {
            "approved": approved,
            "authorized": authorized,
            "reason": reason,
            "approval_id": approval.get("approval_id"),
            "approved_at": approval.get("approved_at"),
            "limits": approval.get("limits"),
            "readiness": readiness,
            "credentials_persisted": False,
        }

    def approve(
        self,
        *,
        confirmation: str,
        risk_acknowledged: bool,
        max_notional_usdt: float,
        risk_per_trade: float,
        max_leverage: int,
    ) -> dict:
        readiness = self._readiness_report()
        if not readiness["eligible"]:
            raise RuntimeError("La puerta estadística y operativa todavía está bloqueada")
        if confirmation != self.CONFIRMATION:
            raise RuntimeError("La frase de confirmación de producción es inválida")
        if not risk_acknowledged:
            raise RuntimeError("Debes aceptar expresamente el riesgo de pérdida real")
        max_notional_usdt = float(max_notional_usdt)
        risk_per_trade = float(risk_per_trade)
        max_leverage = int(max_leverage)
        if not 5 <= max_notional_usdt <= self.HARD_MAX_NOTIONAL_USDT:
            raise ValueError(
                f"El límite nominal debe estar entre 5 y {self.HARD_MAX_NOTIONAL_USDT:.0f} USDT"
            )
        if not 0 < risk_per_trade <= self.HARD_MAX_RISK_PER_TRADE:
            raise ValueError("El riesgo real debe ser mayor que 0 y máximo 0,25%")
        if not 1 <= max_leverage <= self.HARD_MAX_LEVERAGE:
            raise ValueError("El apalancamiento real permitido es 1x o 2x")
        payload = {
            "approved": True,
            "approval_id": secrets.token_hex(8),
            "approved_at": int(time.time() * 1000),
            "limits": {
                "max_notional_usdt": max_notional_usdt,
                "risk_per_trade": risk_per_trade,
                "max_leverage": max_leverage,
            },
            "credentials_persisted": False,
        }
        self.storage.save_snapshot("production_approval", payload)
        self.storage.event(
            "REAL_PRODUCTION_APPROVED",
            {
                "approval_id": payload["approval_id"],
                "limits": payload["limits"],
                "credentials_persisted": False,
            },
        )
        return self.status()

    def revoke(self, confirmation: str) -> dict:
        if confirmation != "REVOCAR PRODUCCION REAL":
            raise RuntimeError("Confirmación de revocación inválida")
        previous = self.storage.snapshot("production_approval") or {}
        self.storage.save_snapshot(
            "production_approval",
            {
                "approved": False,
                "revoked_at": int(time.time() * 1000),
                "previous_approval_id": previous.get("approval_id"),
            },
        )
        self.storage.event(
            "REAL_PRODUCTION_REVOKED",
            {"previous_approval_id": previous.get("approval_id")},
        )
        return self.status()

    def authorization(self) -> dict:
        status = self.status()
        if not status["authorized"]:
            return {"authorized": False, "reason": status["reason"]}
        return {
            "authorized": True,
            **(status["limits"] or {}),
            "approval_id": status["approval_id"],
        }
