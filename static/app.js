const $ = (id) => document.getElementById(id);
const money = (value, digits = 2) => Number(value).toLocaleString("es-CO", {minimumFractionDigits: digits, maximumFractionDigits: digits});
let marketCatalogLoaded = false;
let currentMarket = null;
let marketFormDirty = false;
let uiError = null;
let pollTimer = null;
let resizeTimer = null;
let aiFormDirty = false;
let aiProviders = [];
let settingsFormDirty = false;
let globalInterval = "15m";

function compactPayload(payload, maximum = 1200) {
  const serialized = JSON.stringify(payload);
  return serialized.length > maximum
    ? `${serialized.slice(0, maximum)}…`
    : serialized;
}

function showError(message) {
  uiError = message;
  $("error").hidden = !message;
  $("error").textContent = message || "";
}

function drawChart(candles) {
  const canvas = $("chart");
  const ratio = window.devicePixelRatio || 1;
  const width = canvas.clientWidth;
  const height = canvas.clientHeight;
  canvas.width = width * ratio;
  canvas.height = height * ratio;
  const ctx = canvas.getContext("2d");
  ctx.scale(ratio, ratio);
  ctx.clearRect(0, 0, width, height);
  if (!candles?.length) return;

  const visible = candles.slice(-90);
  const min = Math.min(...visible.map(c => c.low));
  const max = Math.max(...visible.map(c => c.high));
  const pad = 18;
  const y = value => pad + (max - value) / (max - min || 1) * (height - pad * 2);
  const step = (width - pad * 2) / visible.length;
  ctx.strokeStyle = "#202a27";
  ctx.lineWidth = 1;
  for (let row = 0; row < 5; row++) {
    const lineY = pad + row * (height - pad * 2) / 4;
    ctx.beginPath(); ctx.moveTo(pad, lineY); ctx.lineTo(width - pad, lineY); ctx.stroke();
  }
  visible.forEach((candle, index) => {
    const x = pad + step * index + step / 2;
    const up = candle.close >= candle.open;
    ctx.strokeStyle = up ? "#49d39a" : "#ff6b6b";
    ctx.fillStyle = ctx.strokeStyle;
    ctx.beginPath(); ctx.moveTo(x, y(candle.high)); ctx.lineTo(x, y(candle.low)); ctx.stroke();
    const top = y(Math.max(candle.open, candle.close));
    const bodyHeight = Math.max(1, Math.abs(y(candle.open) - y(candle.close)));
    ctx.fillRect(x - Math.max(1, step * .27), top, Math.max(2, step * .54), bodyHeight);
  });
}

function render(data) {
  $("connection").textContent = data.connected ? "Datos públicos activos" : "Datos sin conexión";
  $("connection").className = `pill ${data.connected ? "online" : ""}`;
  $("toggle").textContent = data.running ? "Pausar entradas" : "Iniciar robot";
  const isTestnet = data.mode === "TESTNET";
  const isLive = data.mode === "LIVE";
  const isRemote = isTestnet || isLive;
  $("modeBadge").textContent = isLive ? "DINERO REAL" : isTestnet ? "TESTNET" : "PAPER LOCAL";
  $("modeBadge").className = `pill paper ${isRemote ? "online" : ""}`;
  $("testnetPanel").hidden = !isTestnet;
  $("credentialsStatus").textContent = data.testnet?.configured
    ? data.testnet.connected ? "Testnet conectada" : "Claves cargadas · sin conexión"
    : "No configurada";
  $("credentialsStatus").className = `pill ${data.testnet?.connected ? "online" : ""}`;
  $("connectTestnet").disabled = Boolean(data.testnet?.configured || data.running);
  $("disconnectTestnet").disabled = !data.testnet?.configured || data.testnet?.armed;
  $("testnetLeverage").value = String(data.testnet?.leverage || 2);
  renderLiveAccount(data.live_account || {});
  renderReadiness(data.production_readiness || {});
  renderProduction(data);
  $("equityLabel").textContent = isLive ? "Saldo Binance real" : isTestnet ? "Saldo Binance Testnet" : "Capital simulado";
  $("pnlNote").textContent = isRemote ? "Según cuenta Binance reconciliada" : "Incluye costos simulados";
  $("tradesTitle").textContent = isLive ? "Eventos y órdenes reales" : isTestnet ? "Eventos y órdenes Testnet" : "Operaciones simuladas";
  $("equity").textContent = money(data.equity);
  $("pnl").textContent = `${data.realized_pnl >= 0 ? "+" : ""}${money(data.realized_pnl)} USDT`;
  $("pnl").className = data.realized_pnl >= 0 ? "positive" : "negative";
  $("risk").textContent = `${money(data.risk.risk_per_trade * 100, 1)}%`;
  $("aiStatus").textContent = data.ai?.configured
    ? `Lista · ${data.ai.provider_label} · ${data.ai.model}`
    : "No configurada";
  $("aiStatus").className = `pill ${data.ai?.configured ? "online" : ""}`;
  $("aiReview").disabled = !data.ai?.configured;
  $("connectAI").disabled = Boolean(data.ai?.configured);
  $("disconnectAI").disabled = !data.ai?.configured;
  aiProviders = data.ai?.providers || aiProviders;
  if (!aiFormDirty && aiProviders.length) {
    $("aiProvider").value = data.ai?.provider || "openai";
    $("aiModel").value = data.ai?.model || "";
    $("aiBaseUrl").value = data.ai?.base_url || "";
    updateAIProviderFields(false);
  }
  if (!data.ai?.configured) {
    $("aiResults").textContent = "Configura OpenAI, Gemini, Anthropic, un proveedor compatible u Ollama. Las reglas continúan funcionando sin IA.";
  }
  $("symbol").textContent = data.symbol;
  $("interval").textContent = data.interval;
  $("dataSource").textContent = data.connected ? "Binance Futures" : "Sin conexión";
  $("accountStatus").textContent = isLive ? (data.live_execution?.connected ? "Real conectada" : "Real sin conexión") : data.testnet?.connected ? "Testnet conectada" : data.testnet?.configured ? "Testnet sin conexión" : "No conectada";
  $("executionStatus").textContent = isLive ? (data.live_execution?.armed ? "REAL ARMADA" : "Real desarmada") : isTestnet ? (data.testnet?.armed ? "Testnet armada" : "Testnet desarmada") : "Paper local";
  currentMarket = `${data.symbol}:${data.interval}`;
  globalInterval = data.interval || globalInterval;
  if (!marketFormDirty) {
    $("marketSearch").value = data.symbol;
    $("intervalSelect").value = data.interval;
  }

  const signal = data.signal || {action: "WAIT", score: 0, regime: "SIN DATOS", reasons: []};
  const labels = {WAIT: "ESPERAR", LONG: "COMPRAR", SHORT: "VENDER"};
  $("action").textContent = labels[signal.action] || signal.action;
  $("regime").textContent = `Régimen ${signal.regime}`;
  $("score").textContent = `${signal.score}/5`;
  $("decisionBadge").textContent = labels[signal.action] || signal.action;
  $("decisionBadge").className = `decision-badge ${signal.action.toLowerCase()}`;
  $("reasons").innerHTML = (signal.reasons || []).map(reason => `<li>${escapeHtml(reason)}</li>`).join("") || "<li>Esperando suficientes datos</li>";
  $("price").textContent = signal.price ? money(signal.price, 2) : "—";
  $("stop").textContent = signal.stop ? money(signal.stop, 2) : "—";
  $("target").textContent = signal.target ? money(signal.target, 2) : "—";
  $("updated").textContent = data.last_update ? `Actualizado ${new Date(data.last_update).toLocaleTimeString("es-CO")}` : "Sin actualizar";
  renderTradeMemory(data.trade_memory || {});
  renderSettings(data);

  const activePositions = isLive ? (data.live_execution?.positions || []) : isTestnet ? (data.testnet?.positions || []) : (data.position ? [data.position] : []);
  $("openPositions").textContent = String(activePositions.length);
  $("positionCountNote").textContent = activePositions.length ? `En ${activePositions.length} símbolo${activePositions.length > 1 ? "s" : ""}` : "En todos los símbolos";
  if (activePositions.length) {
    const totalPnl = activePositions.reduce((sum, p) => sum + Number(p.unRealizedProfit || p.unrealized_pnl || 0), 0);
    $("positionPnlTotal").hidden = false;
    $("positionPnlTotal").textContent = `P&L sin realizar: ${totalPnl >= 0 ? "+" : ""}${money(totalPnl)} USDT`;
    $("positionPnlTotal").className = `position-pnl-total ${totalPnl >= 0 ? "positive" : "negative"}`;
    $("closeAllPositions").disabled = false;
    $("position").innerHTML = activePositions.map(p => {
      if (isRemote) {
        const amount = Number(p.positionAmt || 0);
        const pnl = Number(p.unRealizedProfit || 0);
        return `<div class="position-grid">
          <div><span>MERCADO</span><strong>${escapeHtml(p.symbol)}</strong></div>
          <div><span>LADO</span><strong>${amount >= 0 ? "LONG" : "SHORT"}</strong></div>
          <div><span>CANTIDAD</span><strong>${money(Math.abs(amount), 6)}</strong></div>
          <div><span>ENTRADA</span><strong>${money(p.entryPrice)}</strong></div>
          <div><span>MARCA</span><strong>${money(p.markPrice)}</strong></div>
          <div><span>P&L SIN REALIZAR</span><strong class="${pnl >= 0 ? "positive" : "negative"}">${pnl >= 0 ? "+" : ""}${money(pnl)} USDT</strong></div>
          <div class="position-close-cell"><button data-close-position="${escapeHtml(p.symbol)}" class="danger">Cerrar ${escapeHtml(p.symbol)}</button></div>
        </div>`;
      }
      return `<div class="position-grid">
        <div><span>MERCADO</span><strong>${escapeHtml(p.symbol || "—")}</strong></div>
        <div><span>LADO</span><strong>${p.side}</strong></div>
        <div><span>ENTRADA</span><strong>${money(p.entry)}</strong></div>
        <div><span>CANTIDAD</span><strong>${money(p.quantity, 5)}</strong></div>
        <div><span>STOP</span><strong>${money(p.stop)}</strong></div>
        <div><span>OBJETIVO</span><strong>${money(p.target)}</strong></div>
        <div><span>RIESGO</span><strong>${money(p.risk_usdt)} USDT</strong></div>
      </div>`;
    }).join("");
  } else {
    $("position").className = "empty";
    $("position").textContent = "No hay posición abierta";
    $("positionPnlTotal").hidden = true;
    $("closeAllPositions").disabled = true;
  }

  if (isRemote) {
    const history = data.trades_history || [];
    if (history.length) {
      $("tradesHead").innerHTML = "<th>Mercado</th><th>Lado</th><th>Estrategia</th><th>Entrada</th><th>Salida</th><th>Motivo</th><th>Resultado</th>";
      $("trades").innerHTML = history.map(t => {
        const opened = t.opened_at ? new Date(t.opened_at).toISOString().slice(0, 16).replace("T", " ") : "—";
        return `<tr>
          <td>${escapeHtml(t.symbol || "—")} <small>${escapeHtml(t.interval || "")}</small><br><small>${opened} UTC</small></td>
          <td>${t.side}</td>
          <td><small>${escapeHtml(t.strategy || "—")}</small></td>
          <td>${money(t.entry)}</td>
          <td>${money(t.exit)}</td>
          <td><small>${escapeHtml(t.reason || "—")}</small></td>
          <td class="${t.net_pnl >= 0 ? "positive" : "negative"}">${t.net_pnl >= 0 ? "+" : ""}${money(t.net_pnl)} USDT</td>
        </tr>`;
      }).join("");
    } else {
      $("tradesHead").innerHTML = "<th>Fecha UTC</th><th>Evento</th><th colspan=\"4\">Detalle</th>";
      $("trades").innerHTML = data.events?.length ? data.events.map(event => `<tr>
        <td>${escapeHtml(event.created_at)}</td>
        <td>${escapeHtml(event.type)}</td>
        <td colspan="4"><small>${escapeHtml(compactPayload(event.payload))}</small></td>
      </tr>`).join("") : `<tr><td colspan="6" class="empty">Todavía no hay operaciones ${isLive ? "reales" : "Testnet"}</td></tr>`;
    }
  } else {
    $("tradesHead").innerHTML = "<th>Mercado</th><th>Lado</th><th>Entrada</th><th>Salida</th><th>Motivo</th><th>Resultado</th>";
    $("trades").innerHTML = data.trades?.length ? data.trades.map(t => `<tr>
      <td>${escapeHtml(t.symbol || "—")} <small>${escapeHtml(t.interval || "")}</small></td>
      <td>${t.side}</td><td>${money(t.entry)}</td><td>${money(t.exit)}</td><td>${t.reason}</td>
      <td class="${t.net_pnl >= 0 ? "positive" : "negative"}">${t.net_pnl >= 0 ? "+" : ""}${money(t.net_pnl)} USDT</td>
    </tr>`).join("") : '<tr><td colspan="6" class="empty">Todavía no hay operaciones</td></tr>';
  }

  const visibleError = data.last_error || uiError;
  $("error").hidden = !visibleError;
  $("error").textContent = visibleError || "";
  if (isTestnet) renderTestnet(data);
  drawChart(data.candles);
}

function renderSettings(data) {
  const settings = data.settings || {};
  $("settingsStatus").textContent = data.settings ? "Ajustes activos" : "Valores base";
  $("settingsStatus").className = `pill ${data.settings ? "online" : ""}`;
  if (settingsFormDirty) return;
  const symbols = (settings.trading_symbols || []).join(",");
  if (symbols) $("settingsSymbols").value = symbols;
  $("settingsParallel").value = String(settings.max_parallel_entries || 1);
  $("settingsTrailing").checked = Boolean(settings.use_trailing_stop);
  $("settingsTrailingActivation").value = settings.trailing_activation_atr || "";
  $("settingsTrailingDistance").value = settings.trailing_distance_atr || "";
  $("settingsRiskPerTrade").value = String(settings.risk_per_trade || 0.005);
  $("settingsDailyLoss").value = String(settings.daily_loss_limit || 0.02);
  $("settingsMaxEntries").value = settings.max_entries_per_day != null ? settings.max_entries_per_day : "";
  $("settingsCooldown").value = settings.cooldown_after_stop != null ? settings.cooldown_after_stop : "";
  $("settingsTakeProfitUsdt").value = settings.take_profit_usdt != null && settings.take_profit_usdt > 0 ? settings.take_profit_usdt : "";
  $("settingsStopLossUsdt").value = settings.stop_loss_usdt != null && settings.stop_loss_usdt > 0 ? settings.stop_loss_usdt : "";
  $("settingsVolume").value = settings.volume_multiplier != null ? settings.volume_multiplier : "";
  $("settingsSlope").value = settings.trend_slope_lookback != null ? settings.trend_slope_lookback : "";
  $("settingsStructureStop").checked = Boolean(settings.use_structure_stop);
  $("settingsStructurePeriod").value = settings.structure_stop_period != null ? settings.structure_stop_period : "";
  const reversion = (settings.reversion_symbols || []).join(",");
  if (reversion) $("settingsReversion").value = reversion;
  $("settingsReversionInterval").value = settings.reversion_intervals?.[settings.reversion_symbols?.[0]] || "1h";
  const intrabar = (settings.intrabar_symbols || []).join(",");
  if (intrabar) $("settingsIntrabar").value = intrabar;
  const stockIntrabar = (settings.stock_intrabar_symbols || []).join(",");
  if (stockIntrabar) $("settingsStockIntrabar").value = stockIntrabar;
  renderSymbolIntervals(settings.trading_symbols || [], settings.symbol_intervals || {}, data.interval || "15m");
  renderEmaStrategies(settings.ema_strategies || []);
  renderStockStrategies(settings.stock_strategies || []);
}

function currentSymbolsFromInput() {
  return $("settingsSymbols").value.split(",").map(item => item.trim().toUpperCase()).filter(Boolean);
}

function renderSymbolIntervals(symbols, intervals, globalInterval) {
  const fallback = (intervals[globalInterval] ? null : globalInterval);
  const list = $("symbolIntervalList");
  if (!symbols.length) {
    list.innerHTML = '<p class="empty">Escribe símbolos a operar para asignarles temporalidad.</p>';
    return;
  }
  list.innerHTML = symbols.map(symbol => {
    const current = intervals[symbol] || fallback || "";
    return `<div class="symbol-interval-row">
      <strong>${escapeHtml(symbol)}</strong>
      <select data-symbol-interval="${escapeHtml(symbol)}">
        <option value="">Herencia (${escapeHtml(fallback || "")})</option>
        ${["1m","3m","5m","15m","30m","1h","2h","4h","6h","8h","12h","1d"]
          .map(i => `<option value="${i}" ${i === current ? "selected" : ""}>${i}</option>`)
          .join("")}
      </select>
    </div>`;
  }).join("");
}

function collectSymbolIntervals() {
  const result = {};
  document.querySelectorAll("[data-symbol-interval]").forEach(select => {
    if (select.value) result[select.dataset.symbolInterval] = select.value;
  });
  return result;
}

const emaIntervalsOptions = ["15m","1h","4h"].map(i => `<option value="${i}">${i}</option>`).join("");

function renderEmaStrategies(strategies) {
  const list = $("emaStrategyList");
  if (!list) return;
  if (!strategies || !strategies.length) {
    list.innerHTML = '<p class="empty">No hay estrategias EMA configuradas.</p>';
    return;
  }
  list.innerHTML = strategies.map((strategy, index) => `
    <div class="ema-strategy-row" data-ema-index="${index}">
      <div class="ema-strategy-head">
        <strong>${escapeHtml(strategy.name)}</strong>
        <span>EMA ${strategy.fast}/${strategy.slow} · RR ${strategy.reward_risk} · ATR ${strategy.atr_mult}</span>
      </div>
      <div class="ema-strategy-fields">
        <label><span>Nombre</span><input data-ema-name value="${escapeHtml(strategy.name)}"></label>
        <label><span>EMA rápida</span><input data-ema-fast type="number" min="1" value="${strategy.fast}"></label>
        <label><span>EMA lenta</span><input data-ema-slow type="number" min="2" value="${strategy.slow}"></label>
        <label><span>Recompensa:riesgo</span><input data-ema-rr type="number" step="0.1" min="0.1" value="${strategy.reward_risk}"></label>
        <label><span>Stop (ATR)</span><input data-ema-atr type="number" step="0.1" min="0.1" value="${strategy.atr_mult}"></label>
        <label><span>Temporalidad</span>
          <select data-ema-interval>${emaIntervalsOptions.replace(`value="${strategy.interval}"`, `value="${strategy.interval}" selected`)}</select>
        </label>
        <label class="ema-symbols-field"><span>Símbolos</span><input data-ema-symbols value="${escapeHtml((strategy.symbols || []).join(","))}"></label>
      </div>
    </div>`).join("");
}

function collectEmaStrategies() {
  const result = [];
  document.querySelectorAll("[data-ema-index]").forEach(row => {
    const name = row.querySelector("[data-ema-name]").value.trim() || "EMA";
    const fast = Number(row.querySelector("[data-ema-fast]").value || 5);
    const slow = Number(row.querySelector("[data-ema-slow]").value || 13);
    const reward_risk = Number(row.querySelector("[data-ema-rr]").value || 1.5);
    const atr_mult = Number(row.querySelector("[data-ema-atr]").value || 2.0);
    const interval = row.querySelector("[data-ema-interval]").value;
    const symbols = row.querySelector("[data-ema-symbols]").value.split(",").map(s => s.trim().toUpperCase()).filter(Boolean);
    result.push({name, fast, slow, reward_risk, atr_mult, interval, symbols});
  });
  return result;
}

function renderStockStrategies(strategies) {
  const list = $("stockStrategyList");
  if (!list) return;
  if (!strategies || !strategies.length) {
    list.innerHTML = '<p class="empty">No hay estrategias de acciones configuradas.</p>';
    return;
  }
  list.innerHTML = strategies.map((strategy, index) => `
    <div class="ema-strategy-row" data-stock-index="${index}">
      <div class="ema-strategy-head">
        <strong>${escapeHtml(strategy.name)}</strong>
        <span>Score ${strategy.minimum_score} · RR ${strategy.reward_risk} · ATR ${strategy.atr_percent_min}-${strategy.atr_percent_max}</span>
      </div>
      <div class="ema-strategy-fields">
        <label><span>Nombre</span><input data-stock-name value="${escapeHtml(strategy.name)}"></label>
        <label><span>Temporalidad</span>
          <select data-stock-interval>${emaIntervalsOptions.replace(`value="${strategy.interval}"`, `value="${strategy.interval}" selected`)}</select>
        </label>
        <label><span>Recompensa:riesgo</span><input data-stock-rr type="number" step="0.1" min="0.1" value="${strategy.reward_risk}"></label>
        <label><span>Score mínimo</span><input data-stock-score type="number" min="1" max="5" value="${strategy.minimum_score}"></label>
        <label><span>ATR mín</span><input data-stock-atrmin type="number" step="0.0005" value="${strategy.atr_percent_min}"></label>
        <label><span>ATR máx</span><input data-stock-atrmax type="number" step="0.001" value="${strategy.atr_percent_max}"></label>
        <label class="ema-symbols-field"><span>Símbolos</span><input data-stock-symbols value="${escapeHtml((strategy.symbols || []).join(","))}"></label>
      </div>
    </div>`).join("");
}

function collectStockStrategies() {
  const result = [];
  document.querySelectorAll("[data-stock-index]").forEach(row => {
    const name = row.querySelector("[data-stock-name]").value.trim() || "Ruptura Acciones";
    const interval = row.querySelector("[data-stock-interval]").value;
    const reward_risk = Number(row.querySelector("[data-stock-rr]").value || 2.0);
    const minimum_score = Number(row.querySelector("[data-stock-score]").value || 5);
    const atr_percent_min = Number(row.querySelector("[data-stock-atrmin]").value || 0.001);
    const atr_percent_max = Number(row.querySelector("[data-stock-atrmax]").value || 0.05);
    const symbols = row.querySelector("[data-stock-symbols]").value.split(",").map(s => s.trim().toUpperCase()).filter(Boolean);
    result.push({name, interval, reward_risk, minimum_score, atr_percent_min, atr_percent_max, symbols});
  });
  return result;
}

function renderReadiness(readiness) {
  const eligible = Boolean(readiness.eligible);
  $("readinessStatus").textContent = eligible ? "Apto para revisión manual" : "Bloqueado · recolectando datos";
  $("readinessStatus").className = `pill ${eligible ? "online" : ""}`;
  $("readinessWarning").textContent = readiness.warning
    || "Cumplir los requisitos no activa órdenes reales.";
  const formatCheck = check => {
    if (check.unit === "porcentaje") {
      return `${money(Number(check.current || 0) * 100, 2)}% / ${money(Number(check.required || 0) * 100, 2)}%`;
    }
    if (check.unit === "ratio") {
      return `${check.current == null ? "—" : money(check.current, 2)} / ${money(check.required, 2)}`;
    }
    if (check.unit === "estado") {
      return check.current?.configured && check.current?.sent >= 1
        && !check.current?.failed && !check.current?.persistent_failed && !check.current?.dropped
        ? "Configurado · sin fallos" : "Pendiente o con fallos";
    }
    if (check.key === "positive_pnl") {
      return `${check.current >= 0 ? "+" : ""}${money(check.current || 0)} USDT`;
    }
    return `${check.current} / ${check.required} ${escapeHtml(check.unit || "")}`;
  };
  $("readinessChecks").innerHTML = (readiness.checks || []).map(check => `
    <div class="readiness-check ${check.passed ? "passed" : "pending"}">
      <span class="readiness-mark">${check.passed ? "OK" : "—"}</span>
      <div><strong>${escapeHtml(check.label)}</strong><small>${formatCheck(check)}</small></div>
    </div>`).join("") || '<p class="empty">Todavía no hay información de preparación.</p>';
}

function renderTradeMemory(memory) {
  const total = Number(memory.total_samples || 0);
  $("memoryStatus").textContent = `${total} muestra${total === 1 ? "" : "s"}`;
  $("memoryStatus").className = `pill ${total >= 20 ? "online" : ""}`;
  const candidate = memory.candidate || {};
  const candidateText = candidate.status === "READY"
    ? `${money(candidate.estimated_success_rate * 100, 1)}% estimado · confianza ${escapeHtml(candidate.confidence)} · ${candidate.neighbors} similares`
    : escapeHtml(candidate.message || "Todavía no hay una señal comparable.");
  const groups = (memory.breakdown || []).slice(0, 6).map(group => `
    <div>
      <span>${escapeHtml(group.label)}</span>
      <strong>${group.samples} · ${money(group.win_rate * 100, 1)}%</strong>
      <small class="${group.net_pnl >= 0 ? "positive" : "negative"}">${group.net_pnl >= 0 ? "+" : ""}${money(group.net_pnl)} USDT</small>
    </div>`).join("");
  $("memoryResults").innerHTML = `<div class="memory-summary">
    <div><span>TOTAL</span><strong>${total}</strong></div>
    <div><span>EXITOSAS</span><strong>${memory.successful_samples || 0}</strong></div>
    <div><span>ACIERTOS</span><strong>${memory.win_rate == null ? "—" : `${money(memory.win_rate * 100, 1)}%`}</strong></div>
    <div><span>PNL ACUMULADO</span><strong class="${memory.net_pnl >= 0 ? "positive" : "negative"}">${memory.net_pnl >= 0 ? "+" : ""}${money(memory.net_pnl || 0)} USDT</strong></div>
  </div>
  <div class="memory-candidate"><span>COMPARACIÓN CON LA SEÑAL ACTUAL</span><strong>${candidateText}</strong></div>
  ${groups ? `<div class="memory-groups">${groups}</div>` : '<p class="empty">La tabla de patrones aparecerá después de cerrar operaciones paper.</p>'}`;
}

function renderLiveAccount(live) {
  $("liveAccountStatus").textContent = live.connected
    ? "Conectada · solo lectura"
    : live.configured ? "Configurada · sin conexión" : "No conectada";
  $("liveWalletBalance").textContent = live.connected
    ? `${money(live.account?.totalWalletBalance || 0)} USDT` : "—";
  $("liveAvailableBalance").textContent = live.connected
    ? `${money(live.account?.availableBalance || 0)} USDT` : "—";
  $("liveUnrealizedPnl").textContent = live.connected
    ? `${money(live.account?.totalUnrealizedProfit || 0)} USDT` : "—";
  $("livePositions").textContent = live.positions?.length || 0;
  $("connectLiveReadOnly").disabled = Boolean(live.configured);
  $("disconnectLiveReadOnly").disabled = !live.configured;
  $("liveAccountError").textContent = live.last_error
    || "Las credenciales reales permanecen únicamente en memoria y no tienen una ruta hacia el motor de órdenes.";
}

function renderProduction(data) {
  const approval = data.production_approval || {};
  const readiness = data.production_readiness || {};
  const engine = data.live_execution || {};
  const stream = data.live_user_stream || {};
  $("productionVault").hidden = !(readiness.eligible || approval.approved || engine.configured);
  $("productionAuthorization").textContent = approval.authorized
    ? "Aprobada y vigente" : approval.approved ? "Suspendida por requisitos" : "No aprobada";
  $("productionLimit").textContent = approval.limits
    ? `${money(approval.limits.max_notional_usdt)} USDT · ${money(approval.limits.risk_per_trade * 100, 2)}%`
    : "—";
  $("productionEngineStatus").textContent = engine.ready
    ? "REAL ARMADA" : engine.connected ? "Conectada · desarmada" : engine.configured ? "Configurada · sin conexión" : "Bloqueada";
  $("productionEngineStatus").className = `pill ${engine.ready ? "online" : ""}`;
  $("productionBalance").textContent = engine.connected
    ? `${money(engine.account?.totalWalletBalance || 0)} USDT` : "—";
  $("productionPositions").textContent = engine.positions?.length || 0;
  $("productionOrders").textContent = engine.open_orders?.length || 0;
  $("productionAlgoOrders").textContent = engine.open_algo_orders?.length || 0;
  $("approveProduction").disabled = !readiness.eligible || approval.approved || engine.configured;
  $("revokeProduction").disabled = !approval.approved || engine.configured;
  $("connectProduction").disabled = !approval.authorized || engine.configured;
  $("disconnectProduction").disabled = !engine.configured || engine.armed;
  $("reconcileProduction").disabled = !engine.configured;
  $("armProduction").disabled = !approval.authorized || !engine.connected || engine.armed;
  $("disarmProduction").disabled = !engine.armed;
  $("emergencyProduction").disabled = !engine.configured;
  $("productionError").textContent = approval.reason
    || engine.last_error
    || (stream.connected ? "User Data Stream real activo." : "Las credenciales reales no se guardan y la sesión arranca desarmada.");
}

function renderTestnet(data) {
  const testnet = data.testnet || {};
  const stream = data.user_stream || {};
  $("streamStatus").textContent = stream.connected
    ? "User Stream activo"
    : stream.running
      ? "Stream reconectando"
      : stream.dependency_available
        ? "Stream detenido"
        : "Falta websocket-client";
  $("streamStatus").className = `pill ${stream.connected ? "online" : ""}`;
  $("testnetEngineStatus").textContent = testnet.ready ? "LISTO Y ARMADO" : testnet.connected ? "Conectado · desarmado" : "Sin conexión";
  $("testnetBalance").textContent = `${money(testnet.account?.totalWalletBalance || 0)} USDT`;
  $("testnetPositions").textContent = testnet.positions?.length || 0;
  $("testnetOrders").textContent = testnet.open_orders?.length || 0;
  $("testnetAlgoOrders").textContent = testnet.open_algo_orders?.length || 0;
  $("lastReconcile").textContent = testnet.last_reconcile ? new Date(testnet.last_reconcile).toLocaleTimeString("es-CO") : "—";
  $("clockOffset").textContent = testnet.clock_offset_ms == null ? "—" : `${testnet.clock_offset_ms} ms`;
  $("executionLatency").textContent = testnet.last_execution_latency_ms == null ? "—" : `${testnet.last_execution_latency_ms} ms`;
  $("streamReconnects").textContent = stream.reconnects || 0;
  $("alertsStatus").textContent = data.alerts?.configured
    ? data.alerts.last_error ? "Con error" : "Configuradas"
    : "No configuradas";
  $("testnetError").textContent = !testnet.configured
    ? "Faltan las claves exclusivas de Binance Futures Testnet. No hay ninguna cuenta conectada."
    : testnet.last_error || "Testnet utiliza exclusivamente fondos ficticios.";
  $("armTestnet").disabled = !testnet.configured || !testnet.enabled || testnet.armed;
  $("disarmTestnet").disabled = !testnet.armed;
  $("holdDisarmed").disabled = !testnet.armed;
  $("emergencyStop").disabled = !testnet.configured;
  const regular = (testnet.open_orders || []).map(order => ({
    symbol: order.symbol,
    type: "REGULAR",
    subtype: order.type,
    side: order.side,
    id: order.clientOrderId,
  }));
  const algo = (testnet.open_algo_orders || []).map(order => ({
    symbol: order.symbol,
    type: "ALGO",
    subtype: order.type || order.orderType,
    side: order.side,
    id: order.clientAlgoId,
  }));
  const all = [...regular, ...algo];
  $("testnetOrderList").innerHTML = all.map(order => `<div class="testnet-order">
    <strong>${escapeHtml(order.symbol)}</strong>
    <span>${escapeHtml(order.type)}</span>
    <span>${escapeHtml(order.subtype || "—")}</span>
    <span>${escapeHtml(order.id || "—")}</span>
    <button data-cancel-order data-symbol="${escapeHtml(order.symbol)}" data-order-type="${escapeHtml(order.type)}" data-client-id="${escapeHtml(order.id || "")}">Cancelar</button>
  </div>`).join("");
}

function escapeHtml(value) {
  return String(value).replace(/[&<>"']/g, char => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#039;"}[char]));
}

async function load() {
  try {
    const [stateRes, tradesRes] = await Promise.all([
      fetch("/api/state"),
      fetch("/api/trades"),
    ]);
    const data = await stateRes.json();
    try {
      data.trades_history = (await tradesRes.json()).trades || [];
    } catch (e) { data.trades_history = []; }
    render(data);
  } catch (error) {
    showError(`Dashboard sin conexión: ${error.message}`);
  }
}

async function loadMarkets() {
  try {
    const response = await fetch("/api/markets");
    const result = await response.json();
    if (result.error) throw new Error(result.error);
    $("marketOptions").innerHTML = result.symbols
      .map(item => `<option value="${escapeHtml(item.symbol)}">${escapeHtml(item.baseAsset)}/USDT perpetuo</option>`)
      .join("");
    $("intervalSelect").innerHTML = result.intervals
      .map(interval => `<option value="${escapeHtml(interval)}">${escapeHtml(interval)}</option>`)
      .join("");
    marketCatalogLoaded = true;
    await load();
  } catch (error) {
    showError(`No fue posible cargar los mercados: ${error.message}`);
  }
}

$("applyMarket").addEventListener("click", async () => {
  const symbol = $("marketSearch").value.trim().toUpperCase();
  const interval = $("intervalSelect").value;
  if (!symbol || !interval || `${symbol}:${interval}` === currentMarket) return;
  $("applyMarket").disabled = true;
  $("applyMarket").textContent = "Cambiando…";
  try {
    const response = await fetch("/api/market", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({symbol, interval}),
    });
    const result = await response.json();
    if (result.error) throw new Error(result.error);
    marketFormDirty = false;
    settingsFormDirty = false;
    $("settingsSymbols").value = (result.trading_symbols || []).join(",");
    $("backtestResults").textContent = "Ejecuta un backtest para el nuevo mercado.";
    $("aiResults").textContent = "Solicita una nueva revisión para este mercado.";
    await load();
  } catch (error) {
    showError(error.message);
  } finally {
    $("applyMarket").disabled = false;
    $("applyMarket").textContent = "Cambiar mercado";
  }
});
$("marketSearch").addEventListener("input", () => { marketFormDirty = true; });
$("intervalSelect").addEventListener("change", () => { marketFormDirty = true; });

const settingsInputEvents = {
  settingsSymbols: "input",
  settingsParallel: "change",
  settingsTrailing: "change",
  settingsTrailingActivation: "input",
  settingsTrailingDistance: "input",
  settingsRiskPerTrade: "change",
  settingsDailyLoss: "change",
  settingsMaxEntries: "input",
  settingsCooldown: "input",
  settingsTakeProfitUsdt: "input",
  settingsStopLossUsdt: "input",
  settingsVolume: "input",
  settingsSlope: "input",
  settingsStructureStop: "change",
  settingsStructurePeriod: "input",
  settingsReversion: "input",
  settingsReversionInterval: "change",
  settingsIntrabar: "input",
  settingsStockIntrabar: "input",
};
Object.keys(settingsInputEvents).forEach(id => {
  $(id).addEventListener(settingsInputEvents[id], () => { settingsFormDirty = true; });
});

$("settingsSymbols").addEventListener("input", () => {
  settingsFormDirty = true;
  const symbols = currentSymbolsFromInput();
  renderSymbolIntervals(symbols, collectSymbolIntervals(), globalInterval);
});

document.addEventListener("change", event => {
  if (event.target.matches("[data-symbol-interval]") || event.target.closest("[data-ema-index]") || event.target.closest("[data-stock-index]")) {
    settingsFormDirty = true;
  }
});
document.addEventListener("input", event => {
  if (event.target.closest("[data-ema-index]") || event.target.closest("[data-stock-index]")) {
    settingsFormDirty = true;
  }
});

$("saveSettings").addEventListener("click", async () => {
  const symbols = $("settingsSymbols").value.split(",").map(item => item.trim().toUpperCase()).filter(Boolean);
  if (!symbols.length) { showError("Escribe al menos un símbolo a operar."); return; }
  $("saveSettings").disabled = true;
  $("saveSettings").textContent = "Guardando…";
  $("settingsSaved").hidden = true;
  try {
    const response = await fetch("/api/settings", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({
        trading_symbols: symbols,
        symbol_intervals: collectSymbolIntervals(),
        reversion_symbols: $("settingsReversion").value.split(",").map(item => item.trim().toUpperCase()).filter(Boolean),
        reversion_intervals: {[$("settingsReversion").value.split(",").map(item => item.trim().toUpperCase()).filter(Boolean)[0] || ""]: $("settingsReversionInterval").value},
        intrabar_symbols: $("settingsIntrabar").value.split(",").map(item => item.trim().toUpperCase()).filter(Boolean),
        stock_intrabar_symbols: $("settingsStockIntrabar").value.split(",").map(item => item.trim().toUpperCase()).filter(Boolean),
        ema_strategies: collectEmaStrategies(),
        stock_strategies: collectStockStrategies(),
        max_parallel_entries: Number($("settingsParallel").value),
        use_trailing_stop: $("settingsTrailing").checked,
        trailing_activation_atr: Number($("settingsTrailingActivation").value || 1.5),
        trailing_distance_atr: Number($("settingsTrailingDistance").value || 1.0),
        risk_per_trade: Number($("settingsRiskPerTrade").value),
        daily_loss_limit: Number($("settingsDailyLoss").value),
        max_entries_per_day: Number($("settingsMaxEntries").value || 5),
        cooldown_after_stop: Number($("settingsCooldown").value || 4),
        take_profit_usdt: Number($("settingsTakeProfitUsdt").value || 0),
        stop_loss_usdt: Number($("settingsStopLossUsdt").value || 0),
        volume_multiplier: Number($("settingsVolume").value || 1.5),
        trend_slope_lookback: Number($("settingsSlope").value || 5),
        use_structure_stop: $("settingsStructureStop").checked,
        structure_stop_period: Number($("settingsStructurePeriod").value || 10),
      }),
    });
    const result = await response.json();
    if (result.error) throw new Error(result.error);
    settingsFormDirty = false;
    $("settingsSaved").hidden = false;
    showError(null);
    await loadMarkets();
  } catch (error) {
    showError(error.message);
  } finally {
    $("saveSettings").disabled = false;
    $("saveSettings").textContent = "Guardar ajustes";
  }
});

$("runScreener").addEventListener("click", async () => {
  $("runScreener").disabled = true;
  $("runScreener").textContent = "Evaluando…";
  $("screenerStatus").textContent = "Analizando volumen y validando";
  $("screenerStatus").className = "pill";
  try {
    const response = await fetch("/api/screener");
    const result = await response.json();
    if (result.error) throw new Error(result.error);
    renderScreener(result.candidates || [], result.new_listings || []);
    const n = (result.new_listings || []).length;
    $("screenerStatus").textContent = `${(result.candidates || []).length} candidatas · ${n} nuevas`;
    $("screenerStatus").className = "pill online";
  } catch (error) {
    showError(`Evaluador: ${error.message}`);
    $("screenerStatus").textContent = "Error";
  } finally {
    $("runScreener").disabled = false;
    $("runScreener").textContent = "Evaluar monedas nuevas";
  }
});

function renderScreener(candidates, newListings) {
  const list = $("screenerList");
  const fresh = (newListings && newListings.length)
    ? `<p class="symbol-intervals-title">🆕 Listados nuevos (últimos 30 días)</p>` +
      newListings.map(n => `<div class="ema-strategy-card"><strong>${escapeHtml(n.symbol)}</strong> <small>${n.listing_days} días</small></div>`).join("")
    : "";
  if (!candidates.length && !fresh) {
    list.innerHTML = '<p class="empty">Sin candidatas con volumen suficiente.</p>';
    return;
  }
  list.innerHTML = fresh + candidates.map(c => {
    const verdict = c.verdict || "?";
    const vclass = verdict === "APTA" ? "positive" : (verdict === "NO_APTA" ? "negative" : "");
    const net = (c.net != null && c.verdict !== "SIN_DATOS") ? `${c.net >= 0 ? "+" : ""}${c.net} (backtest)` : "—";
    const age = c.listing_days != null ? `${c.listing_days}d listado` : "";
    const pumpWarn = c.pumped ? "⚠️ ya bombeada" : "";
    const accel = c.accelerating ? "📈 vol. acelerando" : "";
    const taker = c.taker_buy_ratio != null ? `compra ${(c.taker_buy_ratio * 100).toFixed(0)}%` : "";
    const oi = c.oi_change_6h != null ? `OI ${c.oi_change_6h >= 0 ? "+" : ""}${c.oi_change_6h}%` : "";
    const funding = c.funding_rate != null ? `funding ${c.funding_rate}%` : "";
    const extra = [age, pumpWarn, accel, taker, oi, funding].filter(Boolean).join(" · ");
    const addBtn = verdict === "APTA" && !c.pumped
      ? `<button type="button" data-add-symbol="${escapeHtml(c.symbol)}">Añadir</button>`
      : "";
    return `<div class="ema-strategy-card">
      <strong>${escapeHtml(c.symbol)}</strong>
      <span class="${vclass}">${escapeHtml(verdict)}</span><br>
      <small>Cambio 24h: ${c.change_pct >= 0 ? "+" : ""}${c.change_pct}% · Vol: $${Math.round(c.volume_m)}M · Backtest: ${c.ops || 0} ops ${net}</small><br>
      <small>${escapeHtml(extra)}</small>
      ${addBtn}
    </div>`;
  }).join("");
  list.querySelectorAll("[data-add-symbol]").forEach(btn => {
    btn.addEventListener("click", () => {
      const sym = btn.getAttribute("data-add-symbol");
      const current = $("settingsSymbols").value.split(",").map(s => s.trim().toUpperCase()).filter(Boolean);
      if (!current.includes(sym)) {
        current.push(sym);
        $("settingsSymbols").value = current.join(",");
        settingsFormDirty = true;
        showError(null);
      }
    });
  });
}

$("runMemecoins").addEventListener("click", async () => {
  $("runMemecoins").disabled = true;
  $("runMemecoins").textContent = "Buscando…";
  $("memecoinStatus").textContent = "Analizando DEX (puede tardar)";
  try {
    const response = await fetch("/api/memecoins");
    const result = await response.json();
    if (result.error) throw new Error(result.error);
    renderMemecoins(result.candidates || []);
    $("memecoinStatus").textContent = `${(result.candidates || []).length} candidatas`;
    $("memecoinStatus").className = "pill online";
  } catch (error) {
    showError(`Memecoins: ${error.message}`);
    $("memecoinStatus").textContent = "Error";
  } finally {
    $("runMemecoins").disabled = false;
    $("runMemecoins").textContent = "Buscar memecoins nuevas";
  }
});

function renderMemecoins(candidates) {
  const list = $("memecoinList");
  if (!candidates.length) {
    list.innerHTML = '<p class="empty">Sin memecoins que superen los filtros ahora mismo.</p>';
    return;
  }
  list.innerHTML = candidates.map(c => {
    const verdict = c.verdict || "?";
    const vclass = verdict === "PROMETEDORA" ? "positive" : (verdict === "DESCARTAR" ? "negative" : "");
    const warn = (c.warnings || []).length ? `⚠️ ${(c.warnings || []).join(" · ")}` : "";
    const sd = c.safety_detail || {};
    const t10 = sd.top10_concentration != null ? `top10 ${sd.top10_concentration}%` : "";
    const hold = sd.total_holders != null ? `${sd.total_holders} holders` : "";
    const ins = sd.insider_networks ? `insiders ${sd.insider_networks}` : "";
    const safetyLine = [t10, hold, ins].filter(Boolean).join(" · ");
    const axiomChains = ["solana", "bsc", "base", "robinhood"];
    const axiom = axiomChains.includes((c.network || "").toLowerCase()) ? "✅ Axiom" : "⚠️ no en Axiom";
    const contract = c.token_address || "";
    const link = c.link || c.explorer || "";
    const linkHtml = link ? `<br><a href="${escapeHtml(link)}" target="_blank" rel="noopener">🔗 Ver en DexScreener</a>` : "";
    return `<div class="ema-strategy-card">
      <strong>${escapeHtml(c.symbol || "?")}</strong>
      <span class="${vclass}">${escapeHtml(verdict)} ${c.score}</span>
      <small> ${escapeHtml(c.network || "")} · ${axiom}</small><br>
      <small>Liq: $${Math.round(c.liquidity_usd || 0).toLocaleString()} · Vol24h: $${Math.round(c.volume_h24 || 0).toLocaleString()} · FDV: $${Math.round(c.fdv_usd || 0).toLocaleString()} · ${Math.round(c.age_minutes || 0)}m</small><br>
      <small>Compras ${c.buys} / Ventas ${c.sells} · Seguridad: ${escapeHtml(c.safety || "")}</small><br>
      <small>${escapeHtml(safetyLine)}</small><br>
      <small>Contrato: ${escapeHtml(contract)}</small>${linkHtml}<br>
      <small class="negative">${escapeHtml(warn)}</small>
    </div>`;
  }).join("");
}

$("runFomo").addEventListener("click", async () => {
  $("runFomo").disabled = true;
  $("runFomo").textContent = "Buscando…";
  $("fomoStatus").textContent = "Consultando FOMO";
  try {
    const response = await fetch("/api/fomo");
    const result = await response.json();
    if (result.error) throw new Error(result.error);
    renderFomo(result.candidates || [], result.credits_remaining);
    $("fomoStatus").textContent = `${(result.candidates || []).length} candidatas`;
    $("fomoStatus").className = "pill online";
  } catch (error) {
    showError(`FOMO: ${error.message}`);
    $("fomoStatus").textContent = "Falta API key o error";
  } finally {
    $("runFomo").disabled = false;
    $("runFomo").textContent = "Buscar en FOMO";
  }
});

function renderFomo(candidates, credits) {
  const list = $("fomoList");
  if (!candidates.length) {
    list.innerHTML = '<p class="empty">Sin candidatas. Añade AEGIS_FOMO_API_KEY para usar esta fuente.</p>';
    return;
  }
  const head = credits != null ? `<p class="symbol-intervals-title">Créditos restantes: ${credits}</p>` : "";
  list.innerHTML = head + candidates.map(c => {
    const verdict = c.verdict || "?";
    const vclass = verdict === "PROMETEDORA" ? "positive" : (verdict === "DESCARTAR" ? "negative" : "");
    const net = c.network || "";
    const addr = c.address || "";
    const link = addr ? `https://dexscreener.com/${net}/${addr}` : "";
    const warn = (c.warnings || []).length ? `⚠️ ${(c.warnings || []).join(" · ")}` : "";
    const linkHtml = link ? `<br><a href="${escapeHtml(link)}" target="_blank" rel="noopener">🔗 Ver token</a>` : "";
    return `<div class="ema-strategy-card">
      <strong>${escapeHtml(c.symbol || "?")}</strong>
      <span class="${vclass}">${escapeHtml(verdict)} ${c.score}</span>
      <small> ${escapeHtml(net)} · board ${escapeHtml(c.board || "")}</small><br>
      <small>MCap: $${Math.round(c.market_cap_usd || 0).toLocaleString()} · Holders: ${c.holders ?? "?"} · 24h: ${c.change_24h ?? "?"}%</small><br>
      <small>Contrato: ${escapeHtml(addr)}</small>${linkHtml}<br>
      <small class="negative">${escapeHtml(warn)}</small>
    </div>`;
  }).join("");
}

$("toggle").addEventListener("click", async () => {
  const response = await fetch("/api/toggle", {method: "POST"});
  const result = await response.json();
  if (result.error) {
    showError(result.error);
    return;
  }
  showError(null);
  await load();
});

async function closePosition(symbol) {
  const confirmation = window.confirm(`¿Cerrar la posición de ${symbol} ahora mismo?`);
  if (!confirmation) return;
  try {
    const response = await fetch("/api/close", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({symbol}),
    });
    const result = await response.json();
    if (result.error) throw new Error(result.error);
    showError(null);
    await load();
  } catch (error) {
    showError(error.message);
  }
}

$("position").addEventListener("click", event => {
  const button = event.target.closest("[data-close-position]");
  if (!button) return;
  closePosition(button.dataset.closePosition);
});

$("closeAllPositions").addEventListener("click", async () => {
  const confirmation = window.confirm("¿Cerrar TODAS las posiciones abiertas y pausar el robot?");
  if (!confirmation) return;
  $("closeAllPositions").disabled = true;
  $("closeAllPositions").textContent = "Cerrando…";
  try {
    const response = await fetch("/api/close-all", {method: "POST"});
    const result = await response.json();
    if (result.error) throw new Error(result.error);
    const summary = result.closed?.length
      ? `Cerradas: ${result.closed.join(", ")}` : "No había posiciones que cerrar";
    if (result.failed?.length) {
      showError(`Error en: ${result.failed.join(" · ")}`);
    } else {
      showError(null);
      window.alert(`${summary}. El robot quedó pausado.`);
    }
    await load();
  } catch (error) {
    showError(error.message);
  } finally {
    $("closeAllPositions").disabled = false;
    $("closeAllPositions").textContent = "Pausar y cerrar todo";
  }
});
$("connectTestnet").addEventListener("click", async () => {
  const apiKey = $("testnetApiKey").value.trim();
  const apiSecret = $("testnetApiSecret").value.trim();
  if (!apiKey || !apiSecret) {
    showError("Escribe la API Key y el secreto exclusivos de Futures Testnet.");
    return;
  }
  $("connectTestnet").disabled = true;
  $("connectTestnet").textContent = "Validando…";
  let failure = null;
  try {
    const response = await fetch("/api/testnet/connect", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({
        api_key: apiKey,
        api_secret: apiSecret,
        leverage: Number($("testnetLeverage").value),
      }),
    });
    const result = await response.json();
    if (result.error) throw new Error(result.error);
    $("testnetApiKey").value = "";
    $("testnetApiSecret").value = "";
    await loadMarkets();
  } catch (error) {
    failure = error.message;
  } finally {
    $("connectTestnet").textContent = "Conectar Testnet";
  }
  if (failure) {
    showError(failure);
    $("connectTestnet").disabled = false;
    return;
  }
  showError(null);
  await load();
});
$("disconnectTestnet").addEventListener("click", async () => {
  if (!confirm("¿Desconectar Testnet y borrar las claves de la memoria?")) return;
  await testnetAction("/api/testnet/disconnect", {});
  await loadMarkets();
});
$("connectLiveReadOnly").addEventListener("click", async () => {
  if (!$("liveRiskAck").checked) {
    showError("Debes confirmar que la clave real no tiene permisos de trading ni retiros.");
    return;
  }
  const apiKey = $("liveApiKey").value.trim();
  const apiSecret = $("liveApiSecret").value.trim();
  const confirmation = $("liveConfirmation").value.trim();
  if (!apiKey || !apiSecret || confirmation !== "SOLO LECTURA REAL") {
    showError('Completa las credenciales y escribe exactamente "SOLO LECTURA REAL".');
    return;
  }
  $("connectLiveReadOnly").disabled = true;
  $("connectLiveReadOnly").textContent = "Validando cuenta real…";
  try {
    const response = await fetch("/api/live/connect", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({api_key: apiKey, api_secret: apiSecret, confirmation}),
    });
    const result = await response.json();
    if (result.error) throw new Error(result.error);
    $("liveApiKey").value = "";
    $("liveApiSecret").value = "";
    $("liveConfirmation").value = "";
    $("liveRiskAck").checked = false;
    showError(null);
    await load();
  } catch (error) {
    showError(error.message);
    $("connectLiveReadOnly").disabled = false;
  } finally {
    $("connectLiveReadOnly").textContent = "Conectar solo lectura";
  }
});
$("disconnectLiveReadOnly").addEventListener("click", async () => {
  if (!confirm("¿Borrar de la memoria las credenciales de la cuenta real?")) return;
  await testnetAction("/api/live/disconnect", {});
});
$("approveProduction").addEventListener("click", async () => {
  if (!$("productionApprovalAck").checked) {
    showError("Debes aceptar expresamente el riesgo de pérdida real.");
    return;
  }
  await testnetAction("/api/production/approve", {
    confirmation: $("productionApprovalPhrase").value.trim(),
    risk_acknowledged: true,
    max_notional_usdt: Number($("productionMaxNotional").value),
    risk_per_trade: Number($("productionRisk").value),
    max_leverage: Number($("productionLeverage").value),
  });
  $("productionApprovalPhrase").value = "";
  $("productionApprovalAck").checked = false;
});
$("revokeProduction").addEventListener("click", async () => {
  const confirmation = prompt('Escribe exactamente "REVOCAR PRODUCCION REAL".');
  if (!confirmation) return;
  await testnetAction("/api/production/revoke", {confirmation});
});
$("connectProduction").addEventListener("click", async () => {
  if (!$("productionConnectAck").checked) {
    showError("Confirma que la clave real no permite retiros y está restringida por IP.");
    return;
  }
  const apiKey = $("productionApiKey").value.trim();
  const apiSecret = $("productionApiSecret").value.trim();
  if (!apiKey || !apiSecret) {
    showError("Escribe las credenciales reales exclusivas para Futures.");
    return;
  }
  await testnetAction("/api/production/connect", {
    api_key: apiKey,
    api_secret: apiSecret,
    confirmation: $("productionConnectPhrase").value.trim(),
    risk_acknowledged: true,
    leverage: Number($("productionLeverage").value),
  });
  $("productionApiKey").value = "";
  $("productionApiSecret").value = "";
  $("productionConnectPhrase").value = "";
  $("productionConnectAck").checked = false;
  await loadMarkets();
});
$("disconnectProduction").addEventListener("click", async () => {
  if (!confirm("¿Desconectar la ejecución real y borrar las credenciales de memoria?")) return;
  await testnetAction("/api/production/disconnect", {});
  await loadMarkets();
});
$("reconcileProduction").addEventListener("click", async () => {
  await testnetAction("/api/production/reconcile", {});
});
$("armProduction").addEventListener("click", async () => {
  const confirmation = prompt('Escribe exactamente "ARMAR DINERO REAL".');
  if (!confirmation) return;
  await testnetAction("/api/production/arm", {confirmation});
});
$("disarmProduction").addEventListener("click", async () => {
  await testnetAction("/api/production/disarm", {});
});
$("emergencyProduction").addEventListener("click", async () => {
  const confirmation = prompt('EMERGENCIA REAL: escribe exactamente "CERRAR TODO REAL".');
  if (!confirmation) return;
  await testnetAction("/api/production/emergency", {confirmation});
});
$("armTestnet").addEventListener("click", async () => {
  const confirmation = prompt('Escribe exactamente "ARMAR TESTNET". Esto solo habilita fondos ficticios.');
  if (!confirmation) return;
  await testnetAction("/api/testnet/arm", {confirmation});
});
$("disarmTestnet").addEventListener("click", async () => {
  // Desarme normal: si luego ocurre un fallo de red transitorio, el bot puede
  // volver a armarse solo. No cierra posiciones.
  await testnetAction("/api/testnet/disarm", {rearmable: true});
});
$("holdDisarmed").addEventListener("click", async () => {
  // Mantener desarmado: el bot NO se rearma solo tras un fallo transitorio.
  // Requiere rearmar manualmente.
  const confirmation = prompt('Escribe exactamente "MANTENER DESARMADO". El bot no se rearmará solo hasta que lo vuelvas a armar manualmente.');
  if (!confirmation || confirmation !== "MANTENER DESARMADO") return;
  await testnetAction("/api/testnet/disarm", {rearmable: false});
});
$("reconcileTestnet").addEventListener("click", async () => {
  await testnetAction("/api/testnet/reconcile", {});
});
$("testAlerts").addEventListener("click", async () => {
  await testnetAction("/api/alerts/test", {});
});
$("emergencyStop").addEventListener("click", async () => {
  const confirmation = prompt('EMERGENCIA TESTNET: cancelará órdenes y cerrará posiciones ficticias. Escribe "CERRAR TESTNET".');
  if (!confirmation) return;
  await testnetAction("/api/testnet/emergency", {confirmation});
});
$("testnetOrderList").addEventListener("click", async event => {
  const button = event.target.closest("[data-cancel-order]");
  if (!button) return;
  await testnetAction("/api/testnet/cancel", {
    symbol: button.dataset.symbol,
    order_type: button.dataset.orderType,
    client_id: button.dataset.clientId,
  });
});

async function testnetAction(url, payload) {
  try {
    const response = await fetch(url, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(payload),
    });
    const result = await response.json();
    if (result.error) throw new Error(result.error);
    showError(null);
    await load();
  } catch (error) {
    showError(error.message);
  }
}
$("backtest").addEventListener("click", async () => {
  $("backtest").disabled = true;
  $("backtestResults").textContent = "Ejecutando…";
  try {
    const response = await fetch("/api/backtest");
    const result = await response.json();
    if (result.error) throw new Error(result.error);
    $("backtestResults").innerHTML = `<div class="result-grid">
      <div><span>RETORNO</span><strong class="${result.total_return >= 0 ? "positive" : "negative"}">${money(result.total_return * 100, 2)}%</strong></div>
      <div><span>DRAWDOWN</span><strong>${money(result.max_drawdown * 100, 2)}%</strong></div>
      <div><span>OPERACIONES</span><strong>${result.trades}</strong></div>
      <div><span>ACIERTOS</span><strong>${money(result.win_rate * 100, 1)}%</strong></div>
      <div><span>PROFIT FACTOR</span><strong>${result.profit_factor == null ? "—" : money(result.profit_factor, 2)}</strong></div>
      <div><span>CAPITAL FINAL</span><strong>${money(result.final_equity)}</strong></div>
    </div>`;
  } catch (error) {
    $("backtestResults").textContent = error.message;
  } finally {
    $("backtest").disabled = false;
  }
});

function selectedAIProvider() {
  return aiProviders.find(item => item.id === $("aiProvider").value) || null;
}

function updateAIProviderFields(applyDefaults = true) {
  const provider = selectedAIProvider();
  if (!provider) return;
  const isCustom = provider.id === "openai_compatible";
  const isOllama = provider.id === "ollama";
  $("aiApiKey").disabled = !provider.requires_api_key;
  $("aiApiKeyLabel").style.opacity = provider.requires_api_key ? "1" : ".55";
  $("aiBaseUrl").readOnly = !isCustom && !isOllama;
  if (applyDefaults) {
    $("aiModel").value = provider.default_model || "";
    $("aiBaseUrl").value = provider.default_base_url || "";
    $("aiApiKey").value = "";
  }
}

$("aiProvider").addEventListener("change", () => {
  aiFormDirty = true;
  updateAIProviderFields(true);
});
["aiModel", "aiApiKey", "aiBaseUrl"].forEach(id => {
  $(id).addEventListener("input", () => { aiFormDirty = true; });
});

$("connectAI").addEventListener("click", async () => {
  $("connectAI").disabled = true;
  $("connectAI").textContent = "Configurando…";
  let configured = false;
  try {
    const response = await fetch("/api/ai/configure", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({
        provider: $("aiProvider").value,
        model: $("aiModel").value.trim(),
        api_key: $("aiApiKey").value.trim(),
        base_url: $("aiBaseUrl").value.trim(),
      }),
    });
    const result = await response.json();
    if (result.error) throw new Error(result.error);
    $("aiApiKey").value = "";
    aiFormDirty = false;
    configured = true;
    showError(null);
    await load();
  } catch (error) {
    showError(error.message);
  } finally {
    $("connectAI").textContent = "Conectar IA";
    $("connectAI").disabled = configured;
  }
});

$("disconnectAI").addEventListener("click", async () => {
  if (!confirm("¿Desconectar el proveedor de IA y borrar su clave de la memoria?")) return;
  try {
    const response = await fetch("/api/ai/disconnect", {method: "POST"});
    const result = await response.json();
    if (result.error) throw new Error(result.error);
    $("aiApiKey").value = "";
    aiFormDirty = false;
    $("aiResults").textContent = "Proveedor desconectado. Las reglas continúan funcionando.";
    showError(null);
    await load();
  } catch (error) {
    showError(error.message);
  }
});

$("aiReview").addEventListener("click", async () => {
  $("aiReview").disabled = true;
  $("aiResults").textContent = "La IA está revisando la señal y sus riesgos…";
  try {
    const response = await fetch("/api/ai-review", {method: "POST"});
    const result = await response.json();
    if (result.error) throw new Error(result.error);
    $("aiResults").innerHTML = `<div class="ai-review">
      <div class="ai-verdict">
        <span>VEREDICTO CONSULTIVO</span>
        <strong>${escapeHtml(result.verdict)}</strong>
        <small>${escapeHtml(result.provider_label || result.provider)} · ${escapeHtml(result.model)} · No ejecuta órdenes</small>
      </div>
      <div class="ai-copy">
        <p>${escapeHtml(result.summary)}</p>
        <div class="ai-lists">
          <div><h3>Riesgos detectados</h3><ul>${result.risks.map(item => `<li>${escapeHtml(item)}</li>`).join("")}</ul></div>
          <div><h3>Comprobaciones</h3><ul>${result.checks.map(item => `<li>${escapeHtml(item)}</li>`).join("")}</ul></div>
        </div>
      </div>
    </div>`;
  } catch (error) {
    $("aiResults").textContent = error.message;
  } finally {
    $("aiReview").disabled = false;
  }
});
window.addEventListener("resize", () => {
  clearTimeout(resizeTimer);
  resizeTimer = setTimeout(load, 150);
});

async function poll() {
  clearTimeout(pollTimer);
  await load();
  pollTimer = setTimeout(poll, 10000);
}

loadMarkets().finally(() => {
  pollTimer = setTimeout(poll, 10000);
});
