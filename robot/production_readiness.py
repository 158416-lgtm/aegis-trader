from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from .storage import Storage
from .strategy import STRATEGY_POLICY_VERSION


@dataclass(frozen=True)
class ReadinessConfig:
    observation_days: int = 30
    minimum_paper_trades: int = 30
    minimum_active_days: int = 10
    minimum_testnet_entries: int = 10
    maximum_drawdown: float = 0.05
    minimum_profit_factor: float = 1.10
    require_positive_pnl: bool = True
    require_alerts: bool = True
    require_paper_stats: bool = True


class ProductionReadiness:
    """Checklist auditable. No contiene cliente Binance ni métodos de órdenes."""

    TESTNET_ACTIVITY = ["TESTNET_ARMED", "TESTNET_ENTRY_PROTECTED"]
    CRITICAL_EVENTS = [
        "TESTNET_ENTRY_FAILED",
        "TESTNET_RECONCILE_FAILED",
        "TESTNET_STRATEGY_HALTED",
        "REAL_ENTRY_FAILED",
        "REAL_RECONCILE_FAILED",
        "REAL_STRATEGY_HALTED",
    ]

    def __init__(
        self,
        storage: Storage,
        config: ReadinessConfig | None = None,
        initial_equity: float = 1000.0,
        strategy_policy_version: str = STRATEGY_POLICY_VERSION,
    ):
        self.storage = storage
        self.config = config or ReadinessConfig()
        self.initial_equity = max(float(initial_equity), 0.01)
        self.strategy_policy_version = strategy_policy_version

    def report(
        self,
        alerts: dict[str, Any] | None = None,
        now_ms: int | None = None,
        symbol: str | None = None,
        interval: str | None = None,
    ) -> dict:
        now_ms = now_ms or int(datetime.now(tz=timezone.utc).timestamp() * 1000)
        # Las estadísticas de desempeño pueden basarse en paper (simulado) o en
        # testnet (ejecución real contra el libro de órdenes de prueba).
        environment = "PAPER_LOCAL" if self.config.require_paper_stats else "TESTNET"
        source_label = "paper" if self.config.require_paper_stats else "testnet"
        # La puerta evalúa la CARTERA COMPLETA: al operar varios símbolos, el
        # desempeño real es la suma de todos los pares, no solo el símbolo del
        # gráfico. `symbol`/`interval` se conservan como referencia informativa.
        rows = self.storage.trade_memory(
            20_000,
            environment=environment,
        )
        chronological = sorted(
            [
                row
                for row in rows
                if row["context"].get("strategy_policy_version")
                == self.strategy_policy_version
            ],
            key=lambda row: row["closed_at"],
        )
        enriched = [
            row
            for row in chronological
            if {"score", "regime", "atr_percent", "planned_reward_risk"}.issubset(
                row["context"]
            )
        ]
        pnls = [float(row["net_pnl"]) for row in chronological]
        wins = [pnl for pnl in pnls if pnl > 0]
        losses = [pnl for pnl in pnls if pnl < 0]
        gross_loss = abs(sum(losses))
        profit_factor = sum(wins) / gross_loss if gross_loss else None
        # JSON no representa infinito de forma portable. Conservamos None para
        # mostrar "sin pérdidas", pero la puerta lo considera favorable solo si
        # existe al menos una operación ganadora.
        profit_factor_passed = (
            bool(wins) if gross_loss == 0 else profit_factor >= self.config.minimum_profit_factor
        )
        net_pnl = sum(pnls)
        observation_days = self._span_days(
            chronological[0]["closed_at"] if chronological else None,
            now_ms,
        )
        active_days = len(
            {
                datetime.fromtimestamp(row["closed_at"] / 1000, tz=timezone.utc).date()
                for row in chronological
            }
        )
        maximum_drawdown = self._drawdown(chronological)

        testnet = self.storage.event_statistics(self.TESTNET_ACTIVITY)
        first_testnet_ms = self._sqlite_timestamp_ms(testnet["first_at"])
        testnet_days = self._span_days(first_testnet_ms, now_ms)
        protected_entries = testnet["by_type"].get("TESTNET_ENTRY_PROTECTED", 0)
        evaluation_start_ms = now_ms - self.config.observation_days * 86_400_000
        critical = self.storage.event_statistics(
            self.CRITICAL_EVENTS,
            since_ms=evaluation_start_ms,
        )
        delivered_alerts = self.storage.event_statistics(["ALERT_DELIVERED"])
        failed_alerts = self.storage.event_statistics(
            ["ALERT_DELIVERY_FAILED"],
            since_ms=evaluation_start_ms,
        )
        alert_status = alerts or {}

        checks = [
            self._check(
                "observation_days",
                f"Periodo estadístico {source_label}",
                observation_days >= self.config.observation_days,
                observation_days,
                self.config.observation_days,
                "días",
            ),
            self._check(
                "paper_trades",
                f"Operaciones {source_label} cerradas",
                len(enriched) >= self.config.minimum_paper_trades,
                len(enriched),
                self.config.minimum_paper_trades,
                "operaciones con contexto",
            ),
            self._check(
                "active_days",
                "Días con operaciones",
                active_days >= self.config.minimum_active_days,
                active_days,
                self.config.minimum_active_days,
                "días",
            ),
            self._check(
                "profit_factor",
                f"Profit factor {source_label}",
                profit_factor_passed,
                profit_factor,
                self.config.minimum_profit_factor,
                "ratio",
            ),
            self._check(
                "positive_pnl",
                f"PnL {source_label} neto positivo",
                not self.config.require_positive_pnl or net_pnl > 0,
                net_pnl,
                "> 0",
                "USDT",
            ),
            self._check(
                "drawdown",
                f"Drawdown {source_label} máximo",
                maximum_drawdown <= self.config.maximum_drawdown,
                maximum_drawdown,
                self.config.maximum_drawdown,
                "porcentaje",
            ),
            self._check(
                "testnet_days",
                "Periodo operativo Testnet",
                testnet_days >= self.config.observation_days,
                testnet_days,
                self.config.observation_days,
                "días",
            ),
            self._check(
                "testnet_entries",
                "Entradas Testnet protegidas",
                protected_entries >= self.config.minimum_testnet_entries,
                protected_entries,
                self.config.minimum_testnet_entries,
                "entradas",
            ),
            self._check(
                "testnet_active_days",
                "Días con actividad Testnet",
                testnet["active_days"] >= self.config.minimum_active_days,
                testnet["active_days"],
                self.config.minimum_active_days,
                "días",
            ),
            self._check(
                "critical_events",
                "Fallos críticos registrados",
                critical["total"] == 0,
                critical["total"],
                0,
                "fallos",
            ),
            self._check(
                "alerts",
                "Canal de alertas operativo",
                (
                    not self.config.require_alerts
                    or (
                        bool(alert_status.get("configured"))
                        and delivered_alerts["total"] >= 1
                        and failed_alerts["total"] == 0
                        and int(alert_status.get("failed", 0)) == 0
                        and int(alert_status.get("dropped", 0)) == 0
                    )
                ),
                {
                    "configured": bool(alert_status.get("configured")),
                    "sent": delivered_alerts["total"],
                    "persistent_failed": failed_alerts["total"],
                    "failed": int(alert_status.get("failed", 0)),
                    "dropped": int(alert_status.get("dropped", 0)),
                },
                "configurado, sin fallos",
                "estado",
            ),
        ]
        eligible = all(check["passed"] for check in checks)
        return {
            "status": "ELIGIBLE_FOR_MANUAL_REVIEW" if eligible else "LOCKED_COLLECTING_DATA",
            "eligible": eligible,
            "automatic_live_execution": False,
            "authority": "READINESS_ONLY",
            "checks": checks,
            "summary": {
                "symbol": symbol,
                "interval": interval,
                "sample_environment": environment,
                "paper_samples": len(chronological),
                "strategy_policy_version": self.strategy_policy_version,
                "enriched_samples": len(enriched),
                "net_pnl": net_pnl,
                "profit_factor": profit_factor,
                "profit_factor_unbounded": bool(wins) and gross_loss == 0,
                "maximum_drawdown": maximum_drawdown,
                "testnet_protected_entries": protected_entries,
                "critical_events": critical["by_type"],
            },
            "warning": (
                "Cumplir los requisitos solo habilita una revisión manual. "
                "No concede permiso de trading ni activa órdenes reales."
            ),
        }

    def _drawdown(self, rows: list[dict[str, Any]]) -> float:
        equity = self.initial_equity
        peak = equity
        maximum = 0.0
        for row in rows:
            stored_equity = row["trade"].get("equity_after")
            equity = float(stored_equity) if stored_equity is not None else equity + float(row["net_pnl"])
            peak = max(peak, equity)
            maximum = max(maximum, (peak - equity) / peak if peak else 0.0)
        return maximum

    @staticmethod
    def _span_days(start_ms: int | None, end_ms: int) -> int:
        if start_ms is None:
            return 0
        return max(0, int((end_ms - int(start_ms)) // 86_400_000) + 1)

    @staticmethod
    def _sqlite_timestamp_ms(value: str | None) -> int | None:
        if not value:
            return None
        parsed = datetime.fromisoformat(value.replace(" ", "T")).replace(tzinfo=timezone.utc)
        return int(parsed.timestamp() * 1000)

    @staticmethod
    def _check(
        key: str,
        label: str,
        passed: bool,
        current: Any,
        required: Any,
        unit: str,
    ) -> dict:
        return {
            "key": key,
            "label": label,
            "passed": bool(passed),
            "current": current,
            "required": required,
            "unit": unit,
        }
