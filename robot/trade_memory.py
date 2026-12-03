from __future__ import annotations

from collections import defaultdict
from typing import Any

from .models import Signal
from .storage import Storage


class TradeMemory:
    """Memoria estadística consultiva. No tiene acceso al motor de órdenes."""

    MINIMUM_SAMPLES = 20
    NEIGHBORS = 15

    def __init__(self, storage: Storage):
        self.storage = storage

    def remember(self, trade: dict[str, Any], environment: str = "PAPER_LOCAL") -> bool:
        return self.storage.remember_trade(trade, environment)

    def update_trade_realized_pnl(
        self, *, symbol: str, opened_at: int, net_pnl: float
    ) -> bool:
        """Corrige el net_pnl de un trade registrado con el PnL realizado real de
        Binance (rp del fill) que llegó después de registrarlo con el markPrice."""
        return self.storage.update_trade_realized_pnl(
            symbol=symbol, opened_at=opened_at, net_pnl=net_pnl
        )

    def report(
        self,
        signal: Signal | dict[str, Any] | None = None,
        symbol: str | None = None,
        interval: str | None = None,
        context_filter: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        rows = self.storage.trade_memory()
        wins = [row for row in rows if row["successful"]]
        groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in rows:
            groups[f'{row["symbol"]} · {row["interval"]} · {row["side"]}'].append(row)

        breakdown = []
        for label, values in sorted(groups.items(), key=lambda item: len(item[1]), reverse=True)[:12]:
            group_wins = sum(1 for row in values if row["successful"])
            breakdown.append(
                {
                    "label": label,
                    "samples": len(values),
                    "win_rate": group_wins / len(values),
                    "net_pnl": sum(float(row["net_pnl"]) for row in values),
                }
            )

        return {
            "authority": "ADVISORY_ONLY",
            "method": "SIMILARITY_HISTORY_V1",
            "total_samples": len(rows),
            "successful_samples": len(wins),
            "win_rate": len(wins) / len(rows) if rows else None,
            "net_pnl": sum(float(row["net_pnl"]) for row in rows),
            "breakdown": breakdown,
            "candidate": self._candidate(rows, signal, symbol, interval, context_filter),
            "warning": (
                "La memoria usa ganancias y pérdidas. No autoriza órdenes ni garantiza resultados futuros."
            ),
        }

    def _candidate(
        self,
        rows: list[dict[str, Any]],
        signal: Signal | dict[str, Any] | None,
        symbol: str | None,
        interval: str | None,
        context_filter: dict[str, Any] | None,
    ) -> dict[str, Any]:
        if signal is None:
            return {"status": "NO_SIGNAL", "message": "No hay una señal para comparar."}
        payload = signal.to_dict() if isinstance(signal, Signal) else signal
        if payload.get("action") not in {"LONG", "SHORT"}:
            return {"status": "NO_ENTRY", "message": "La señal actual no propone una entrada."}

        candidates = [
            row
            for row in rows
            if row["side"] == payload["action"]
            and (not symbol or row["symbol"] == symbol)
            and (not interval or row["interval"] == interval)
            and {"score", "regime", "atr_percent", "planned_reward_risk"}.issubset(
                row["context"]
            )
            and all(
                row["context"].get(key) == value
                for key, value in (context_filter or {}).items()
            )
        ]
        if len(candidates) < self.MINIMUM_SAMPLES:
            return {
                "status": "INSUFFICIENT_DATA",
                "samples": len(candidates),
                "minimum": self.MINIMUM_SAMPLES,
                "message": "Aún no hay suficientes operaciones comparables para estimar un patrón.",
            }

        current = {
            "score": float(payload.get("score", 0)),
            "atr_percent": (
                float(payload.get("atr", 0)) / float(payload.get("price", 0))
                if float(payload.get("price", 0))
                else 0.0
            ),
            "planned_reward_risk": self._reward_risk(payload),
        }

        def distance(row: dict[str, Any]) -> float:
            context = row["context"]
            score_distance = abs(float(context.get("score", 0)) - current["score"]) / 5
            atr_distance = abs(float(context.get("atr_percent", 0)) - current["atr_percent"]) / 0.02
            rr_distance = abs(
                float(context.get("planned_reward_risk", 0)) - current["planned_reward_risk"]
            ) / 2
            regime_penalty = 0 if context.get("regime") == payload.get("regime") else 0.5
            return score_distance + atr_distance + rr_distance + regime_penalty

        neighbors = sorted(candidates, key=distance)[: self.NEIGHBORS]
        weighted_wins = 0.0
        total_weight = 0.0
        for row in neighbors:
            weight = 1 / (1 + distance(row))
            total_weight += weight
            weighted_wins += weight * int(row["successful"])
        estimated = weighted_wins / total_weight if total_weight else 0.0
        return {
            "status": "READY",
            "samples": len(candidates),
            "neighbors": len(neighbors),
            "estimated_success_rate": estimated,
            "confidence": "MEDIA" if len(candidates) >= 50 else "BAJA",
            "message": "Estimación descriptiva; debe validarse fuera de muestra antes de usarse como filtro.",
        }

    @staticmethod
    def _reward_risk(payload: dict[str, Any]) -> float:
        price = float(payload.get("price", 0))
        stop = payload.get("stop")
        target = payload.get("target")
        if stop is None or target is None or float(stop) == price:
            return 0.0
        return abs(float(target) - price) / abs(price - float(stop))
