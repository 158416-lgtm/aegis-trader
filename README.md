# Aegis Trader

Robot para Binance USDⓈ-M Futures con dashboard, estrategia explicable, gestión
de riesgo, paper trading, backtest, Testnet y un motor real fuertemente bloqueado.
**La ejecución real solo puede configurarse después de superar la puerta
estadística, aprobar límites manualmente, cargar credenciales temporales y armar
la sesión con una segunda confirmación**.

Dispone de dos capas separadas:

1. Reglas cuantitativas, que generan las señales.
2. Revisión IA opcional, manual y únicamente consultiva.

## Principios del diseño

- Tendencia y momentum: EMA 20/50 con pendiente lineal configurable.
- Confirmación: ruptura Donchian de 20 velas y volumen configurable (1,5x por defecto).
- Volatilidad: ATR para stops y dimensionamiento.
- Riesgo: 0,5% por operación, exposición nominal máxima 2x y corte diario del 2%.
- Salida: stop de 2 ATR combinado con estructura reciente y objetivo 2:1.
- Sin martingala, sin promediar pérdidas y una sola posición.
- Decisiones únicamente con velas cerradas.
- Simulación con comisión de 0,05% por lado y deslizamiento de 0,02% por lado;
  el backtest entra en la apertura siguiente y el Paper local al cierre de la
  vela de señal, ambos con tratamiento conservador de gaps.
- Buscador de contratos perpetuos USDT activos y selector de temporalidad.
- Persistencia local en `data/aegis.db`: mercado, saldo, posición e historial.
- Memoria estadística local de operaciones ganadoras y perdedoras, sin autoridad
  de ejecución.
- Estado separado para datos públicos, cuenta Testnet y ejecución.

Estos parámetros son hipótesis iniciales, no una promesa de rentabilidad.

### Perfiles por temporalidad

El motor aplica un perfil explícito al cambiar las velas. Producción, Paper,
Testnet, backtest e IA consultiva reciben el mismo perfil:

| Velas | Ruptura | Volumen | Stop | Score | Rango ATR por vela |
|---|---|---:|---:|---:|---:|
| 1m | 20 | 1,50x | 2,8 ATR | 4/5 | 0,03%–1,50% |
| 3m | 20 | 1,40x | 2,6 ATR | 4/5 | 0,05%–2,00% |
| 5m | 20 | 1,35x | 2,5 ATR | 4/5 | 0,07%–2,50% |
| 15m | 18 | 1,30x | 2,2 ATR | 4/5 | 0,10%–3,50% |
| 30m | 18 | 1,30x | 2,2 ATR | 4/5 | 0,15%–4,00% |
| 1h | 18 | 1,25x | 2,0 ATR | 4/5 | 0,20%–5,00% |
| 2h | 16 | 1,20x | 2,1 ATR | 4/5 | 0,25%–6,00% |
| 4h | 16 | 1,20x | 2,2 ATR | 4/5 | 0,30%–8,00% |
| 6h | 16 | 1,15x | 2,3 ATR | 4/5 | 0,40%–9,00% |
| 8h | 16 | 1,15x | 2,3 ATR | 4/5 | 0,45%–10,00% |
| 12h | 15 | 1,10x | 2,4 ATR | 4/5 | 0,60%–12,00% |
| 1d | 15 | 1,05x | 2,5 ATR | 4/5 | 0,80%–15,00% |

Las temporalidades cortas requieren más confirmaciones porque contienen más
ruido, spreads y señales falsas. Las largas usan menos velas de ruptura porque
cada vela representa muchas horas. En la política `TIMEFRAME_PROFILES_V2` la
puerta de 5/5 confirmaciones de las temporalidades cortas se redujo a 4/5 y se
rebajaron los multiplicadores de volumen y periodos de ruptura, porque en la
práctica la combinación exacta de todas las condiciones casi nunca ocurría y el
robot no abría operaciones. Estos perfiles siguen siendo bases prudentes, no
parámetros optimizados: deben validarse con walk-forward, sensibilidad, costos y
varios contratos antes de elevar capital real.

La política está versionada como `TIMEFRAME_PROFILES_V2`. Las operaciones de
versiones anteriores permanecen visibles, pero no cuentan para desbloquear
producción ni para calcular similitud con el perfil nuevo. Esto evita autorizar
dinero real usando estadísticas obtenidas con reglas diferentes.

La puerta de producción exige las 30 operaciones y sus métricas para el
**contrato y temporalidad actualmente seleccionados**. Cambiar de BTCUSDT 15m a
ETHUSDT 1h no hereda la autorización estadística del mercado anterior.

## Ejecutar

Requiere Python 3.10 o superior.

### En GNU/Linux (recomendado): lanzador `aegis.sh`

El script `aegis.sh` instala el entorno, arranca, detiene y gestiona el bot
como un servicio local:

```bash
cd /home/kevin/Documentos/trading_robot
./aegis.sh install    # primera vez: crea .venv, dependencias y .env
./aegis.sh            # arranca en primer plano (Ctrl+C detiene)
./aegis.sh start      # arranca en segundo plano (daemon)
./aegis.sh stop       # detiene el daemon
./aegis.sh restart    # reinicia
./aegis.sh status     # estado del daemon
./aegis.sh logs       # sigue los registros en vivo
./aegis.sh run        # arranca y abre el dashboard en el navegador
./aegis.sh desktop    # crea acceso directo en el menú de aplicaciones
./aegis.sh service    # genera una unidad systemd de usuario
./aegis.sh doctor     # comprueba el entorno
```

La configuración se lee de `.env` (se crea automáticamente desde
`.env.example`); las variables exportadas en la línea de comandos tienen
prioridad sobre el archivo (por ejemplo `PORT=8099 ./aegis.sh start`).
Registros en `logs/aegis.log` y `logs/aegis.err`, PID en `logs/aegis.pid`.

### Manual

```bash
cd /home/kevin/Documentos/trading_robot
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python app.py
```

Abrir `http://127.0.0.1:8080`.

### Activar la revisión IA

La estrategia no necesita IA para funcionar. El proveedor puede configurarse en
el bloque **Revisión IA → Configurar proveedor de IA** del dashboard. Están
disponibles OpenAI, Google Gemini, Anthropic Claude, APIs compatibles con OpenAI
y Ollama local.

También puede definirse al iniciar. Ejemplo con OpenAI:

```bash
OPENAI_API_KEY=tu_clave OPENAI_MODEL=gpt-5.6-sol python3 app.py
```

Configuración genérica:

```bash
AEGIS_AI_PROVIDER=gemini \
AEGIS_AI_API_KEY=tu_clave \
AEGIS_AI_MODEL=gemini-3.5-flash \
python3 app.py
```

Para Ollama local no se necesita clave:

```bash
AEGIS_AI_PROVIDER=ollama \
AEGIS_AI_MODEL=gemma3 \
AEGIS_AI_BASE_URL=http://127.0.0.1:11434 \
python3 app.py
```

Las claves escritas en el dashboard permanecen únicamente en la memoria del
proceso: no se guardan en SQLite ni se devuelven al navegador. La IA recibe
solamente la señal, las reglas de riesgo y 30 velas recientes; no recibe
credenciales de Binance, no dispone de herramientas y no puede abrir, cerrar ni
modificar posiciones. Los proveedores remotos requieren HTTPS y Ollama se limita
a `localhost`.

También se puede cambiar mercado y temporalidad:

```bash
TRADING_SYMBOL=ETHUSDT TRADING_INTERVAL=1h python3 app.py
```

También puedes cambiar ambos desde el buscador del dashboard. Por seguridad debes
pausar el robot y no tener una posición abierta. La selección se conserva al reiniciar.

## Activar Binance Futures Testnet

Usa claves creadas exclusivamente en Binance Futures Testnet. El motor arranca
siempre desarmado y limita el apalancamiento a un máximo de 5x.

La forma recomendada es iniciar normalmente:

```bash
cd /home/kevin/Documentos/trading_robot
.venv/bin/python app.py
```

En el dashboard abre **Cuenta Binance de prueba**, pega la API Key y el secreto
Testnet, selecciona el apalancamiento y pulsa **Conectar Testnet**. Las claves:

- permanecen únicamente en memoria;
- no se guardan en SQLite, archivos, eventos ni respuestas del servidor;
- se eliminan al pulsar **Desconectar** o cerrar Aegis;
- se transmiten solo entre el navegador local y `127.0.0.1`.

También puedes iniciar Testnet mediante variables de entorno:

```bash
cd /home/kevin/Documentos/trading_robot
BINANCE_TESTNET_API_KEY=tu_clave_de_prueba \
BINANCE_TESTNET_API_SECRET=tu_secreto_de_prueba \
AEGIS_TESTNET_EXECUTION=true \
AEGIS_TESTNET_LEVERAGE=2 \
.venv/bin/python app.py
```

Después:

1. Abre `http://127.0.0.1:8080`.
2. Comprueba que diga `TESTNET` y `User Stream activo`.
3. Pulsa **Reconciliar**.
4. Pulsa **Armar Testnet** y escribe `ARMAR TESTNET`.
5. Pulsa **Iniciar robot**. Solo una señal LONG/SHORT de una vela cerrada puede
   crear una entrada.
6. Para detener nuevas entradas usa **Desarmar**. Para cancelar todo y cerrar
   posiciones Testnet usa **Emergencia** y escribe `CERRAR TESTNET`.

Emergencia está disponible aunque el motor esté desarmado: esto es intencional,
porque permite limpiar órdenes o posiciones residuales después de una desconexión.

La cuenta debe tener saldo ficticio, permiso de trading y modo unilateral
(*One-way Mode*). Aegis usa margen aislado, órdenes de entrada `MARKET` y aloja
stop y objetivo en Binance como `STOP_MARKET` y `TAKE_PROFIT_MARKET` con precio
de marca.

El sistema además:

- valida `tickSize`, `stepSize`, cantidades mínimas/máximas y nocional mínimo;
- asigna identificadores deterministas para no duplicar órdenes tras un timeout;
- consulta cuenta, posiciones y órdenes al arrancar, cada 60 segundos y después
  de eventos del User Data Stream;
- intenta reconstruir una protección ausente desde la intención persistida;
- desarma la ejecución ante estado desconocido o posición sin protección;
- conserva eventos e intenciones en `data/aegis.db`.
- invalida señales pendientes al pausar, desarmar o activar emergencia;
- resincroniza el reloj antes de operar y reintenta una sola vez el error `-1021`;
- aplica un límite diario Testnet persistente;
- bloquea entradas durante el cooldown post-salida, con el límite diario o si ya
  hay posición abierta, registrando el evento `TESTNET_EXECUTION_BLOCKED` sin
  detener la estrategia (los bloqueos esperados no desarman el motor);
- reconcilia inmediatamente antes de cada entrada, cerrando la ventana de
  entradas duplicadas si la posición cambió entre ciclos;
- aplica cooldown solo cuando se consumió el stop: si el take-profit fue el que
  se disparó, no enfría (comportamiento alineado con paper);
- reintenta la reconciliación ante fallos transitorios de red (SSL, timeouts):
  solo desarma tras un error HTTP o tres fallos consecutivos de red;
- detecta huecos entre velas consecutivas (mantenimiento o feed caído) y alerta
  por webhook con el evento `CANDLE_GAP_DETECTED`, una vez por hueco;
- expone métricas operativas en vivo (`metrics` en `/api/state`): en paper,
  win rate, profit factor, drawdown y expectativa de la serie; en testnet,
  entradas por estado, cooldown, límite diario y última reconciliación;
- expone desfase del reloj, latencia de ejecución y reconexiones en el dashboard;
- puede enviar alertas JSON a `AEGIS_ALERT_WEBHOOK_URL` mediante una cola limitada,
  un único worker y hasta tres intentos por entrega.

## Memoria de operaciones

Cada operación paper, testnet y real cerrada se guarda de forma idempotente en la
tabla `trade_memory` de `data/aegis.db`, incluyendo:

- mercado, temporalidad, lado y resultado neto;
- score y régimen presentes al entrar;
- ATR relativo, reward:risk planeado y razones de la señal;
- apertura, cierre y motivo de salida.

Se almacenan ganancias **y pérdidas**. Guardar únicamente éxitos produciría sesgo
de supervivencia y una estimación artificialmente optimista. Cuando existen al
menos 20 operaciones comparables del mismo mercado, temporalidad y lado, el
dashboard muestra una estimación de similitud con la señal actual. Esta memoria:

- es descriptiva y tiene autoridad `ADVISORY_ONLY`;
- no modifica la estrategia ni puede abrir órdenes;
- muestra confianza baja hasta disponer de al menos 50 muestras comparables;
- debe comprobarse con walk-forward y datos fuera de muestra antes de convertirse
  en cualquier filtro operativo.

El historial paper de versiones anteriores se migra al total y al PnL, pero no se
usa para calcular similitud si no contiene el contexto técnico de entrada.

Los backtests ejecutados desde el dashboard también registran sus operaciones en
la memoria (entorno `BACKTEST`), lo que acelera la acumulación de muestras para
la estimación de patrones.

### Parámetros configurables

```bash
AEGIS_PAPER_INITIAL_EQUITY=2500
AEGIS_VOLUME_MULTIPLIER=1.5
AEGIS_TREND_SLOPE_LOOKBACK=5
AEGIS_STRUCTURE_STOP=true
AEGIS_STRUCTURE_STOP_PERIOD=10
AEGIS_ALERT_WEBHOOK_URL=https://tu-servidor.example/alertas
AEGIS_COOLDOWN_AFTER_STOP=4
AEGIS_MAX_ENTRIES_PER_DAY=5
AEGIS_RECONCILE_SECONDS=20
AEGIS_TRAILING_ENABLED=false
AEGIS_TRAILING_ACTIVATION_ATR=1.5
AEGIS_TRAILING_DISTANCE_ATR=1.0
```

- `AEGIS_RECONCILE_SECONDS`: intervalo del supervisor que consulta cuenta,
  posiciones y órdenes (20 s por defecto; antes 60 s).

- `AEGIS_COOLDOWN_AFTER_STOP`: velas de espera tras una salida por stop-loss
  antes de abrir otra entrada. **Solo aplica cuando se consume el stop real**:
  un cierre por take-profit o un cierre manual (con ganancia o no) no enfría.
  El cooldown es **por símbolo**: una salida por stop en BTC no bloquea entradas
  en otros pares (corregido para que el cierre manual con ganancia no detuviera
  al bot entero).

### Auto-rearme tras fallos transitorios

Cuando el bot se desarma por un fallo de red puntual (p. ej. `read operation timed
out`), queda marcado como auto-rearmable y el supervisor lo vuelve a armar solo en
cuanto la conexión responde. Para que **no** se rearme solo:

- Pulsa **"Mantener desarmado"** en el panel de control Testnet del dashboard
  (requiere confirmación). El bot se mantendrá desarmado hasta que lo armes
  manualmente con "Armar Testnet".

Los desarmes por motivos de seguridad reales (posición sin protección, emergencia,
puerta de producción no válida) nunca se rearman solos.

Las alertas de **Entrada bloqueada** en Discord incluyen el **lado** (LONG/SHORT)
y la **estrategia** (ruptura, reversión o cruce de EMA) que se intentaba abrir,
para que sepas qué quería hacer el bot cuando una posición existente lo bloqueó.

### Cierre automático por señal contraria

Cuando el robot está operando (`running=true`) y una estrategia emite una señal
**fuerte** (score 5) en dirección **contraria** a una posición abierta que además
va **en pérdida** (PnL sin realizar negativo), el bot:

1. **Cierra la posición** automáticamente (motivo "señal contraria fuerte").
2. Envía alerta `🔒 Posición cerrada por señal contraria` a Discord.
3. En el siguiente ciclo evalúa si abre la nueva posición en la dirección correcta.

Si la señal contraria es informativa (score menor a 5 o la posición va ganando),
solo se envía `⚠️ Señal contraria a tu posición` y **no** se toca la posición.
Cuando el robot está pausado, no cierra nada automáticamente.

### Puerta de preparación multi-símbolo

La puerta de dinero real evalúa la **cartera completa**: suma las operaciones de
todos los símbolos operados (BTC, PAXG, ZEC, ADA, etc.), no solo las del símbolo
del gráfico. Así, una ganancia en PAXG o ZEC cuenta para el PnL neto positivo y el
profit factor de la preparación. El símbolo primario se conserva como referencia
informativa en el resumen, pero no limita las estadísticas.
- `AEGIS_MAX_ENTRIES_PER_DAY`: máximo de entradas por día de calendario **por
  símbolo** (5 por defecto). Con varias estrategias y símbolos, cada par tiene su
  propio cupo: una entrada en BTC no agota el cupo de BNB ni de ZEC.

### Overrides de take profit y stop loss en USDT (opcional)

El usuario puede **sobrescribir los cálculos automáticos** del bot con objetivos
fijos en USDT, desde el panel "Posiciones y salidas" del dashboard:

- `AEGIS_TAKE_PROFIT_USDT` (o campo "Take profit en USDT"): cierra la posición
  cuando la ganancia sin realizar alcanza ese valor (0 = automático del bot).
- `AEGIS_STOP_LOSS_USDT` (o campo "Stop loss en USDT"): cierra la posición cuando
  la pérdida sin realizar llega a ese valor (0 = automático del bot).

El bot convierte el valor en USDT a un **precio objetivo** según la cantidad de la
posición (`precio + take_profit_usdt / cantidad` para LONG) y coloca el stop o el
take-profit condicional correspondiente. Con ambos en 0 se usan los cálculos por
defecto (stop a 2 ATR y objetivo a 2:1). Cada override es independiente: puedes
fijar solo el take profit en USDT y dejar el stop automático (recomendado).

> Nota: el stop loss en USDT depende de la cantidad, que a su vez depende del
> stop automático. Un stop manual muy ajustado puede provocar salidas prematuras
> por el ruido normal del mercado. Si eres principiante, deja el stop automático.
- `AEGIS_MAX_PARALLEL_ENTRIES`: cuántas operaciones puede tener el bot abiertas
  simultáneamente en el mismo símbolo (1 por defecto, hasta 2). Cada entrada
  adicional suma a la posición existente y recibe su propio stop y target
  independientes. Ejemplo: `AEGIS_MAX_PARALLEL_ENTRIES=2` permite abrir dos
  entradas en BTCUSDT al mismo tiempo, cada una con sus propias protecciones.
- `AEGIS_TRADING_SYMBOLS`: símbolos en los que opera el bot, separados por coma
  (ej. `BTCUSDT,PAXGUSDT`). Vacío = solo el símbolo primario. Con varios
  símbolos el bot procesa cada uno por ciclo y permite posiciones simultáneas
  por par. El dashboard muestra el gráfico del símbolo primario.
- `AEGIS_TRAILING_ENABLED=true`: activa el trailing stop opcional. El stop se
  bloquea al activarse el trailing y ya no retrocede. Desactivado por defecto.
- `AEGIS_TRAILING_ACTIVATION_ATR` / `AEGIS_TRAILING_DISTANCE_ATR`: el trailing
  se activa cuando el precio se mueve a favor `activation_atr × ATR` y arrastra
  el stop a `distance_atr × ATR` del extremo.

### Configuración desde el dashboard (recomendado)

La mayoría de estos ajustes se gestionan sin tocar el código desde el panel
**Ajustes del día a día** del dashboard, que los persiste en SQLite (el `.env`
queda solo como valor inicial):

- **Mercado**: símbolos a operar, símbolo principal y temporalidad (selector).
  El buscador de contrato y la lista de operación están sincronizados: al elegir
  un símbolo en el buscador se añade automáticamente a los que el bot opera.
  Para quitar un símbolo, edítalo en "Símbolos a operar".
- **Temporalidad por símbolo**: cada par puede tener su propia temporalidad. En
  la sección Mercado de los ajustes, bajo "Temporalidad de cada símbolo", se
  asigna un intervalo a cada par. Si un símbolo queda en "Herencia", usa la
  temporalidad global que se elige en el buscador de mercado.
- **Riesgo**: riesgo por operación, límite de pérdida diaria y entradas por día.
- **Posiciones y salidas**: posiciones simultáneas, velas de espera tras stop
  (cooldown) y stop dinámico (trailing) con su activación y distancia en ATR.
- **Estrategia**: volumen mínimo, pendiente de tendencia, stop de estructura y
  su ventana.

Al pulsar **Guardar ajustes** los cambios se aplican en caliente (sin reiniciar):
el riesgo se reconstruye en memoria y la estrategia recarga sus parámetros.

### Gestión manual de posiciones

Con la cuenta Testnet (o real) conectada, el panel **Posición** muestra cada
operación abierta con su P&L sin realizar y dos controles:

- **Cerrar `<símbolo>`**: cierra manualmente una posición concreta (cancela su
  stop/objetivo y envía una orden de mercado de reducción).
- **Pausar y cerrar todo**: pausa el robot y cierra todas las posiciones abiertas
  de golpe.

El botón superior **Iniciar robot / Pausar entradas** sigue siendo el control
principal para parar o reanudar la estrategia.

### Segunda estrategia: reversión a la media

El bot puede ejecutar una **segunda estrategia en paralelo** que complementa a la
ruptura sin contradecirla:

- **Ruptura** (estrategia principal): opera quiebres de rango y sigue la tendencia
  en temporalidades largas (4h por defecto).
- **Reversión a la media**: compra caídas excesivas (RSI por debajo de 30) y vende
  subidas excesivas (RSI por encima de 70), en temporalidad corta (1h) y en
  símbolos líquidos (BTC, ETH). Es rentable en mercados laterales donde la ruptura
  casi no opera.

**Coordinación**: ambas estrategias comparten el motor, así que el límite de "una
posición por símbolo" aplica a las dos juntas — la reversión nunca abre una
posición si la ruptura ya tiene una en ese símbolo (ni en dirección opuesta).

Configuración desde el dashboard (sección "Segunda estrategia") o `.env`:
- `AEGIS_REVERSION_SYMBOLS`: símbolos de reversión. Los validados son
  `BTCUSDT,ETHUSDT,LINKUSDT,BNBUSDT` (rentables y líquidos en la reversión).
- `AEGIS_REVERSION_INTERVAL`: temporalidad (1h por defecto).

Los símbolos de la reversión no se añaden automáticamente a la ruptura: cada
estrategia tiene sus mejores símbolos (la ruptura rinde en ZEC/ADA/PAXG; la
reversión en BTC/ETH/LINK/BNB). Verificado con walk-forward: LINK y BNB pierden
en la ruptura (−43 y −20 USDT en 250 días) pero ganan en la reversión (+54 y +56).

### Tercera estrategia: cruce de EMA (configurable)

El bot puede ejecutar **cruces de EMA** (entra cuando la media rápida cruza la
lenta: LONG arriba, SHORT abajo), configurables por estrategia desde el panel
"Cruce de EMA":

- **EMA 5/13 en 4h**: validada en ZEC (+89 USDT en 250 días, rentable en 3/3
  segmentos de walk-forward). Es la más robusta de las EMAs probadas.
- **EMA 9/21 en 1h**: validada en BTC (+62 USDT, rentable en 2/3 segmentos).

Cada estrategia EMA define nombre, periodos (rápida/lenta), recompensa:riesgo,
stop en ATR, temporalidad y símbolos. Comparte el límite de **1 posición por
símbolo** con la ruptura y la reversión: todas se turnan, nunca dos a la vez en
el mismo par. La configuración por defecto es la validada; puedes cambiarla desde
el dashboard cuando lo entiendas mejor.

### Entrada intrabarra (reduce el retraso)

Las estrategias EMA usan **entrada intrabarra**: evalúan también la vela en curso
(no solo las cerradas) para detectar el cruce ANTES de que la vela cierre. Esto
reduce el retraso de entrada de una vela completa (hasta 3% en ADA 4h) a casi
tiempo real, con un filtro de confirmación de 0.5 ATR para evitar falsas rupturas
por picos aislados. Beneficio: se entra más cerca del punto ideal del cruce.

### Entrada anticipada en la ruptura (intrabarra de ruptura)

La **ruptura intrabarra** detecta el quiebre de nivel en la vela EN CURSO (usando
su HIGH/LOW), sin esperar a que cierre. Así entra ANTES del movimiento, en vez de
perseguirlo cuando ya subió/bajó demasiado (el caso de ADA, que abrió en la parte
más alta de una vela de +11%). Validada en 250 días con walk-forward:

| Símbolo | Ruptura cerrada | Ruptura intrabarra | Activa |
|---|---|---|---|
| BTC (4h) | +4.3 | **+48.7** | Sí |
| SOL (4h) | +4.3 | **+28.2** | Sí |
| ADA (4h) | +3.1 | -8.1 | No |
| ZEC (4h) | +25.3 | +19.2 | No |
| ETH (4h) | +16.7 | +8.7 | No |
| BNB (4h) | -12.3 | -35.6 | No |

Se configura en el panel "Entrada anticipada · Ruptura intrabarra" del dashboard
(por defecto BTC, SOL). En los símbolos donde empeora se mantiene la ruptura con
velas cerradas.

### Entrada intrabarra en acciones (proxy NASDAQ)

La ruptura intrabarra también se aplica a las **acciones tokenizadas**, pero solo
en los símbolos validados con datos reales. Con el historial disponible (QQQ y MU
solo ~2 meses):

| Símbolo | 4h cerrada | 4h intrabarra | Activa |
|---|---|---|---|
| QQQ (proxy NASDAQ) | +4.9 | **+13.1** | Sí |
| TSLA | -23.3 | -16.8 | Sí |
| SPX (S&P 500) | -18.2 | -5.4 | Sí |
| MU | +11.3 | -20.8 | No |
| NVDA | -8.1 | -7.0 | No |

La intrabarra mejora el proxy del NASDAQ (QQQ) en 4h más del doble, pero empeora
MU y NVDA. Se configura en el panel "Ruptura en acciones" (campo "Acciones con
entrada intrabarra", por defecto QQQ). En 1h la intrabarra empeora QQQ, por eso
solo se recomienda en 4h.

### Cuarta estrategia: ruptura en acciones tokenizadas

El bot puede operar **acciones tokenizadas** (MU, QQQ, etc.) con una ruptura de
perfil exigente (score mínimo 5, recompensa:riesgo 2.0). Validada en 250 días:
MU es rentable en 3/3 segmentos de walk-forward y QQQ en 2/3. Beneficio principal:
**diversificación** — las acciones tienen baja correlación con el cripto, lo que
reduce la volatilidad de la cartera. Configurable desde el panel "Ruptura en
acciones" (símbolos, temporalidad, score, rr, rango ATR).

Los parámetros de estrategia son hipótesis. Deben compararse fuera de muestra y
en varios contratos antes de adoptar otros valores.

## Operar metales (oro)

El catálogo del dashboard incluye los contratos TradFi de Binance: `XAUUSDT`
(oro, el recomendado) y `XAGUSDT` (plata), además de `PAXGUSDT`. Se seleccionan
igual que cualquier otro símbolo en el buscador o con:

```bash
TRADING_SYMBOL=XAUUSDT TRADING_INTERVAL=1h python3 app.py
```

El oro tiene una volatilidad de 2 a 3 veces menor que la de los principales
criptoactivos, por lo que la ventana ATR por defecto de cada temporalidad puede
dejar fuera velas operables. Si las señales escasean, la ventana se puede
ajustar sin tocar código:

```bash
# Ejemplo para oro en 1h: ATR entre 0,05% y 2% (el perfil 1h exige 0,20%–5,00%)
AEGIS_ATR_PERCENT_MIN=0.0005 AEGIS_ATR_PERCENT_MAX=0.02 \
TRADING_SYMBOL=XAUUSDT TRADING_INTERVAL=1h python3 app.py
```

Valores de referencia medidos en `XAUUSDT`: ATR relativo mediano de ~0,13 % en
15m, ~0,28 % en 1h, ~0,63 % en 4h y ~2,2 % en 1d. Ajusta los límites a la
temporalidad que operes y valida con backtest y walk-forward antes de usar
capital real. El oro también cumple mejor la condición de tendencia, así que con
perfiles relajados recibe alrededor de una señal diaria en 1h.

## Consultar una cuenta Binance real

Al final de la configuración existe un panel plegado llamado **Acceso avanzado ·
consultar cuenta real**. Esta integración es exclusivamente de solo lectura:

- consulta saldo y posiciones USDⓈ-M reales;
- no puede crear, cancelar ni modificar órdenes;
- no cambia el motor de Paper/Testnet;
- requiere marcar la advertencia y escribir `SOLO LECTURA REAL`;
- conserva las claves únicamente en memoria y las elimina al desconectar o cerrar;
- nunca incluye las credenciales en el estado, eventos o respuestas.

Crea una API Key independiente sin permisos de trading ni retiros y restringe su
uso a la IP pública de este equipo. Esta clave de consulta permanece aislada y
nunca se entrega al motor de ejecución real.

## Puerta de preparación para producción

El dashboard calcula una lista de requisitos antes de considerar una futura
revisión manual para dinero real. Los valores predeterminados son:

- 30 días de observación estadística paper;
- 30 operaciones paper cerradas con contexto técnico;
- operaciones distribuidas en al menos 10 días;
- profit factor mínimo de 1,10 y PnL neto positivo;
- drawdown paper máximo del 5%;
- 30 días desde la primera actividad Testnet;
- actividad Testnet distribuida en al menos 10 días;
- 10 entradas Testnet con stop y objetivo confirmados;
- cero fallos críticos Testnet o reales durante los últimos 30 días;
- canal de alertas con al menos una entrega correcta y sin fallos ni descartes.

Paper mide la conducta estadística de la estrategia; Testnet mide la fiabilidad
operativa de órdenes, protecciones y reconciliación. Una capa no sustituye a la
otra.

Cumplir todos los requisitos cambia el estado a
`ELIGIBLE_FOR_MANUAL_REVIEW`. Todavía no activa órdenes: habilita el panel
restringido donde el usuario debe aprobar límites absolutos, conectar una clave
real temporal y armar explícitamente la sesión.

Los criterios pueden endurecerse mediante variables de entorno:

```bash
AEGIS_READINESS_DAYS=30
AEGIS_READINESS_PAPER_TRADES=30
AEGIS_READINESS_ACTIVE_DAYS=10
AEGIS_READINESS_TESTNET_ENTRIES=10
AEGIS_READINESS_MAX_DRAWDOWN=0.05
AEGIS_READINESS_MIN_PROFIT_FACTOR=1.10
AEGIS_READINESS_REQUIRE_ALERTS=true
# true: estadísticas de desempeño con operaciones paper simuladas.
# false: con operaciones testnet reales (útil si solo se opera en testnet).
AEGIS_READINESS_REQUIRE_PAPER=true
```

Reducir estos valores no convierte una estrategia en segura ni rentable.
El programa impone pisos duros: las variables solo pueden endurecer los
requisitos, no reducirlos por debajo de 30 días, 30 operaciones, 10 días activos,
10 entradas Testnet, profit factor 1,10 o elevar el drawdown sobre 5%.

## Ejecución real automática

El panel **Acceso restringido · ejecución automática con dinero real** permanece
oculto hasta que la puerta sea elegible. Su activación requiere cuatro acciones
separadas:

1. Aprobar límites escribiendo `SOLICITO HABILITAR PRODUCCION REAL`.
2. Cargar una API Key real independiente y escribir
   `CONECTAR EJECUCION REAL`.
3. Comprobar reconciliación, saldo, posiciones y User Data Stream real.
4. Armar la sesión escribiendo `ARMAR DINERO REAL` y después pulsar
   **Iniciar robot**.

Límites duros de esta versión:

- máximo nominal configurable entre 5 y 1.000 USDT por posición;
- riesgo máximo del 0,25% por operación;
- apalancamiento máximo 2x;
- pérdida diaria real máxima del 1%;
- una posición, margen aislado, sin martingala;
- stop y objetivo obligatorios alojados en Binance;
- autorización revalidada antes de conectar, armar y enviar cada entrada;
- reconciliación inmediata y precio de marca actualizado antes de cada entrada;
- reserva del 2% bajo el límite nominal para reducir el riesgo de variación del fill;
- desarmado automático si las estadísticas o controles dejan de ser aptos;
- emergencia real mediante `CERRAR TODO REAL`;
- credenciales reales operativas exclusivamente en memoria.

La aprobación guarda únicamente identificador, fecha y límites; nunca API Key ni
secreto. Al reiniciar, la aprobación puede persistir, pero la sesión real vuelve
sin credenciales y desarmada. Revocar requiere `REVOCAR PRODUCCION REAL`.

Usa una clave exclusiva para Futures con permiso de trading, **sin retiros** y
restringida a la IP pública del servidor. No reutilices la clave de consulta.
Cumplir estos controles reduce errores operativos; no garantiza rentabilidad ni
evita pérdidas, liquidación, gaps o fallos externos.

Antes de que la puerta pueda aprobar producción, pulsa **Probar alertas** y
confirma la recepción en el webhook. El resultado queda auditado en SQLite y
sobrevive reinicios.

## Historial masivo para validación

El bot puede descargar **años de historial** de Binance (paginando la API) y
guardarlo en la tabla `candles_history` de SQLite. Esto permite hacer backtests
mucho más robustos que con las últimas 1000 velas, y da a la memoria estadística
un contexto amplio de patrones.

```bash
# Descarga ~4 años de 1h/4h/1d para los símbolos configurados
PYTHONPATH=. .venv/bin/python -m robot.history_downloader

# Personalizar símbolos y temporalidades
HISTORY_SYMBOLS="BTCUSDT,SOLUSDT,PAXGUSDT" HISTORY_INTERVALS="1h,4h,1d" \
  PYTHONPATH=. .venv/bin/python -m robot.history_downloader
```

La descarga es **idempotente**: si se interrumpe y se vuelve a ejecutar,
continúa desde donde quedó (las velas ya guardadas se ignoran). El endpoint
`/api/history` muestra cuántos datos hay disponibles por símbolo.

> Honestidad: el bot usa **reglas** (EMA, RSI, ruptura), no un modelo que se
> "entrena". Añadir más historial mejora la **validación** (backtests de 4 años
> en vez de 2 meses) y el contexto de la memoria estadística, pero no cambia
> las reglas por sí solo.

## Probar

```bash
cd /home/kevin/Documentos/trading_robot
python3 -m unittest discover -s tests -v
```

La suite incluye una prueba de integración determinista del ciclo paper completo:
velas predefinidas → señal real de la estrategia → entrada → target → PnL con
costos → `trade_memory` → reapertura de SQLite → protección contra duplicados.
No depende de la red ni de respuestas variables de Binance.

## Controles de consistencia

- Una entrada aceptada y protegida no se reclasifica como fallida por un timeout
  posterior de reconciliación. Queda como `PROTECTED_RECONCILE_PENDING`, se
  registra la incidencia y el motor permanece desarmado hasta verificar Binance.
- Si Binance Demo devuelve `canTrade=false`, Testnet valida el permiso TRADE con
  `POST /fapi/v1/order/test`, que comprueba la orden sin enviarla al mercado.
  Un rechazo mantiene el motor desarmado. Esta excepción nunca se aplica a LIVE.
- SQLite usa WAL y el readiness filtra por entorno, símbolo y temporalidad antes
  de limitar las muestras.
- Cada reconexión del User Data Stream cierra explícitamente la listenKey anterior.
- El dashboard espera a que termine cada actualización antes de programar la
  siguiente, evitando consultas periódicas superpuestas.
- Las señales se dimensionan con una reserva de deriva de fill del 0,1% del
  precio, de modo que una entrada de mercado que llena peor que el precio de la
  señal no exceda el presupuesto de riesgo en el stop.
- Una señal solo se ejecuta si su vela de cierre tiene menos de dos intervalos
  de antigüedad; tras reinicios o caídas prolongadas las señales viejas se
  descartan (`STALE_SIGNAL_SKIPPED`).

## Limitaciones deliberadas

- El backtest rápido usa hasta 1.000 velas: sirve como control técnico, no como
  validación estadística definitiva.
- No simula funding ni liquidación.
- La memoria estadística no es un modelo predictivo validado ni una garantía de
  que un patrón histórico continúe.
- Si stop y objetivo se tocan en la misma vela, supone primero el stop
  (criterio conservador).
- El paper broker se guarda en SQLite; no borres `data/aegis.db` si deseas conservarlo.
- Testnet no reproduce exactamente liquidez, deslizamiento, funding ni
  liquidaciones del entorno real.
- Las pruebas automatizadas usan un cliente simulado; para una prueba autenticada
  completa debes aportar tus propias claves Testnet.
- Para operación real desatendida todavía son necesarias pruebas prolongadas,
  supervisión del proceso, copias de seguridad y redundancia del servidor.

## Base de investigación

El motor toma como punto de partida la literatura pública sobre *time-series
momentum* y seguimiento de tendencias. No replica un robot comercial ni señales
personales de traders. Se conserva la trazabilidad de cada regla para evitar una
caja negra.
