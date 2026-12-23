#!/usr/bin/env bash
# ForgeOS — acciones remotas permitidas para la clave de despliegue de GitHub Actions.
#
# Instalación (una vez, en el servidor):
#   git -C /var/www/forgeos fetch origin
#   git -C /var/www/forgeos show origin/feature/ibkr-live-supervised-v1:deploy/remote/forgeos-remote.sh > /usr/local/bin/forgeos-remote
#   chmod 700 /usr/local/bin/forgeos-remote
# y en /root/.ssh/authorized_keys:
#   restrict,command="/usr/local/bin/forgeos-remote" ssh-ed25519 AAAA... forgeos-github-actions
#
# La clave SOLO puede ejecutar este script; la acción llega en SSH_ORIGINAL_COMMAND.
# Acciones: status | deploy | patches | broker-proposals | diff | align | readiness
# Nunca imprime secretos (.env.local no se muestra).

set -uo pipefail
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
APP=/var/www/forgeos
BRANCH=feature/ibkr-live-supervised-v1
RAW="${SSH_ORIGINAL_COMMAND:-${*:-}}"
ACTION="$(echo "$RAW" | awk '{print $1}' | tr -cd 'a-z0-9-')"
# Argumento opcional (p. ej. un ticker): solo mayúsculas, dígitos, punto y guion.
ARG="$(echo "$RAW" | awk '{print $2}' | tr -cd 'A-Z0-9._:-' | cut -c1-60)"

cd "$APP" || { echo "No existe $APP"; exit 1; }
API_KEY="$(grep -E '^IBKR_INTERNAL_API_KEY=' .env.local 2>/dev/null | head -1 | cut -d= -f2-)"

prune_state_copies() {
  ls -1dt /root/forgeos-state-* 2>/dev/null | tail -n +3 | xargs -r rm -rf
  for d in /root/forgeos-state-*; do [ -d "$d/cache" ] && rm -rf "$d/cache"; done
  return 0
}

sec() { printf '\n=== %s ===\n' "$1"; }

broker_python() {
  local p
  for p in services/ibkr-broker/.venv/bin/python services/ibkr-broker/venv/bin/python; do
    [ -x "$p" ] && { echo "$APP/$p"; return; }
  done
  command -v python3
}

do_status() {
  sec "GIT"
  git fetch -q origin 2>/dev/null
  echo "HEAD: $(git log -1 --format='%h %s')"
  echo "GitHub: $(git log -1 --format='%h %s' "origin/$BRANCH")"
  echo "Commits del servidor que no están en GitHub:"; git log --oneline --no-merges "origin/$BRANCH..HEAD" | head -20
  echo "Commits de GitHub pendientes de desplegar:"; git log --oneline "HEAD..origin/$BRANCH" | head -20
  echo "Cambios locales sin commit (sin .forgeos):"; git status --porcelain --untracked-files=no | grep -v ' .forgeos/' | head -20

  sec "PM2"
  pm2 jlist 2>/dev/null | python3 -c '
import sys, json, time
for p in json.load(sys.stdin):
    e = p.get("pm2_env", {})
    up = (time.time()*1000 - e.get("pm_uptime", 0)) / 60000 if e.get("status") == "online" else 0
    name, st, rs = p.get("name"), e.get("status"), e.get("restart_time")
    mem = (p.get("monit") or {}).get("memory", 0) // 1048576
    print("%-28s %-8s reinicios=%s uptime=%.0fm mem=%sMB" % (name, st, rs, up, mem))'

  sec "BROKER IBKR"
  local t0 t1
  t0=$(date +%s%N)
  curl -s --max-time 10 http://localhost:8002/api/ibkr/status -H "X-Internal-API-Key: $API_KEY" | python3 -c '
import sys, json
try: d = json.load(sys.stdin)
except Exception as e: print("sin respuesta:", e); sys.exit()
print("conectado=", d.get("connected"), "estado=", d.get("state"), "cuentas=", d.get("managedAccounts"))
for e in (d.get("recentErrors") or [])[-5:]: print("  error", e.get("code"), str(e.get("message"))[:120])'
  t1=$(date +%s%N); echo "tiempo de respuesta /status: $(( (t1 - t0) / 1000000 )) ms"
  pm2 logs ibkr-broker --lines 300 --nostream 2>&1 | grep -E "TICK NORMALIZE|ACCOUNT FIX|PLACE RESULT|err code=|Traceback|BROKER_NO_ACK" | tail -12

  sec "ÚLTIMAS PROPUESTAS IBKR"
  do_broker_proposals 12

  sec "KRAKEN FUTURES"
  grep -E "backfill|cycle .*signals|order error|held=" logs/forgeos-crypto-engine-out.log 2>/dev/null | tail -6

  sec "PANEL /investment"
  curl -s --max-time 40 "http://localhost:3000/api/investment/dashboard?wait=1" -H "X-Internal-API-Key: $API_KEY" | python3 -c '
import sys, json
try: d = json.load(sys.stdin)
except Exception as e: print("sin respuesta:", e); sys.exit()
b = d.get("brokerStatus") or {}
print("web: live=", d.get("liveTradingEnabled"), "readOnly=", d.get("ibkrReadOnly"), "modo=", d.get("mode"))
print("broker:", b.get("state"), b.get("dataSource"), "error=", b.get("error"))
for k in ("accountSummary", "positions", "portfolioSummary"):
    s = d.get(k) or {}
    print(k + ":", s.get("state"), "error=", s.get("error"))'
  echo "LIVE_TRADING_ENABLED en .env.local: $(grep -E '^LIVE_TRADING_ENABLED=' .env.local | cut -d= -f2)"
  echo "IBKR_READ_ONLY en .env.local: $(grep -E '^IBKR_READ_ONLY=' .env.local | cut -d= -f2)"

  sec "ACCIONES: CICLO Y PRE-MERCADO (últimas líneas)"
  pm2 logs forgeos --lines 600 --nostream 2>&1 | grep -E "\[Premarket\]|price-source|AutoExecute.*(enviada|ERROR|skip \(BROKER)|cuenta .* ignorada" | tail -12
}

do_broker_proposals() {
  local n="${1:-20}"
  python3 - "$n" <<'PY'
import sqlite3, json, sys
n = int(sys.argv[1])
try:
    c = sqlite3.connect("services/ibkr-broker/forgeos_ibkr.sqlite3")
    rows = c.execute("SELECT created_at,status,payload,ibkr_status,reject_reason FROM proposals ORDER BY created_at DESC LIMIT ?", (n,)).fetchall()
except Exception as e:
    print("sin acceso a la base de propuestas:", e); sys.exit()
for created, status, payload, ibs, reason in rows:
    try: p = json.loads(payload)
    except Exception: p = {}
    print(f"{str(created)[:19]} {status:9} {p.get('side','?'):4} {p.get('symbol','?'):6} qty={p.get('quantity')} lmt={p.get('limit_price')} sl={p.get('stop_loss')} cuenta={p.get('account')} ibkr={ibs} motivo={(reason or '')[:90]}")
PY
}

do_deploy() {
  sec "COMPROBACIONES PREVIAS"
  git fetch -q origin || { echo "git fetch falló"; exit 1; }
  local ahead dirty
  ahead=$(git rev-list --count --no-merges "origin/$BRANCH..HEAD")
  git checkout -q -- package-lock.json 2>/dev/null  # npm install lo reescribe en cada despliegue
  dirty=$(git status --porcelain --untracked-files=no | grep -v ' .forgeos/' | wc -l)
  if [ "$ahead" -gt 0 ]; then
    echo "ABORTADO: el servidor tiene $ahead commit(s) que no están en GitHub (usa la acción 'patches')."
    git log --oneline --no-merges "origin/$BRANCH..HEAD" | head
    exit 3
  fi
  if [ "$dirty" -gt 0 ]; then
    echo "ABORTADO: hay cambios locales sin commit:"; git status --porcelain --untracked-files=no | grep -v ' .forgeos/'
    exit 3
  fi
  echo "Desplegando $(git log -1 --format='%h %s' "origin/$BRANCH")"

  sec "COPIA DE ESTADO Y ACTUALIZACIÓN"
  local B; B=/root/forgeos-state-$(date +%Y%m%d-%H%M%S)
  # state copy without the rebuildable download cache, and keep only the last 3 copies
  # (05/11: 14 copies × 1.9 GB filled the disk and MT5/Wine stopped working)
  prune_state_copies
  cp -a .forgeos "$B" && rm -rf "$B/cache" && echo "estado copiado en $B (sin caché)"
  git checkout -- .forgeos 2>/dev/null
  if ! git merge --ff-only "origin/$BRANCH"; then
    cp -a "$B/." .forgeos/; echo "ABORTADO: no es fast-forward"; exit 3
  fi
  cp -a "$B/." .forgeos/

  # Actualiza este script desde el repo (el despliegue ya ejecuta código del repo como root).
  if [ -f deploy/remote/forgeos-remote.sh ] && ! cmp -s deploy/remote/forgeos-remote.sh /usr/local/bin/forgeos-remote; then
    install -m 700 deploy/remote/forgeos-remote.sh /usr/local/bin/forgeos-remote && echo "script remoto actualizado"
  fi

  sec "TESTS DEL BROKER"
  (cd services/ibkr-broker && "$(broker_python)" -m pytest -q tests 2>&1 | tail -3) || true

  sec "BUILD"
  # MT5 (Wine) + PM2 apps leave little RAM for next build: make sure a 4 GB swap file exists.
  if [ "$(swapon --show --noheadings | wc -l)" = 0 ]; then
    [ -f /swapfile ] || { fallocate -l 4G /swapfile && chmod 600 /swapfile && mkswap /swapfile >/dev/null; }
    swapon /swapfile && grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
    echo "swap activado: $(swapon --show --noheadings)"
  fi
  # Free RAM for the build: stop the MT5 bridge + terminal (restarted after the build).
  if pm2 describe forgeos-mt5-bridge >/dev/null 2>&1; then
    pm2 stop forgeos-mt5-bridge >/dev/null 2>&1
    echo "procesos MT5 antes: terminal=$(pgrep -fc terminal64.exe) puente=$(pgrep -fc mt5_bridge.py) wine=$(pgrep -fc wine)"
    pkill -f mt5_bridge.py; pkill -f terminal64.exe; sleep 3; pkill -9 -f mt5_bridge.py; pkill -9 -f terminal64.exe
    MT5_STOPPED=1
  fi
  free -m | sed -n 2,3p
  ps -eo rss,comm --sort=-rss | head -6 | awk '{printf "%6d MB %s\n", $1/1024, $2}'
  npm install --no-audit --no-fund 2>&1 | tail -2
  if ! npm run build > /tmp/forgeos-build.log 2>&1; then
    tail -30 /tmp/forgeos-build.log
    [ "${MT5_STOPPED:-0}" = 1 ] && pm2 restart forgeos-mt5-bridge >/dev/null 2>&1
    echo "ABORTADO: el build ha fallado — NO se reinicia nada."
    exit 4
  fi
  grep -E "Compiled|Generating static" /tmp/forgeos-build.log | tail -2

  sec "REINICIO"
  pm2 restart forgeos forgeos-scheduler forgeos-crypto-engine ibkr-broker --update-env > /dev/null && echo "reiniciados: forgeos forgeos-scheduler forgeos-crypto-engine ibkr-broker"
  if pm2 describe forgeos-forex-bot >/dev/null 2>&1; then pm2 restart forgeos-forex-bot --update-env >/dev/null && echo "reiniciado: forgeos-forex-bot"; fi
  for app in forgeos-eodhd-us-ws forgeos-alerts forgeos-scanner forgeos-reports; do
    pm2 describe "$app" >/dev/null 2>&1 && pm2 restart "$app" --update-env >/dev/null 2>&1 && echo "reiniciado: $app"
  done
  if [ "${MT5_STOPPED:-0}" = 1 ]; then pm2 restart forgeos-mt5-bridge --update-env >/dev/null && echo "reiniciado: forgeos-mt5-bridge"; fi
  sleep 20
  pm2 jlist 2>/dev/null | python3 -c '
import sys, json
for p in json.load(sys.stdin):
    if p.get("name") in ("forgeos","forgeos-scheduler","forgeos-crypto-engine","ibkr-broker"):
        print(p["name"], p["pm2_env"]["status"])'
}

do_diff() {
  git fetch -q origin
  sec "DIFERENCIAS servidor (HEAD) vs GitHub (origin/$BRANCH) — archivos"
  git diff --stat "origin/$BRANCH" HEAD -- . ':(exclude).forgeos' ':(exclude).env*' ':(exclude)package-lock.json' | tail -60
  sec "DIFERENCIAS — contenido (código)"
  git diff "origin/$BRANCH" HEAD -- app lib src scripts services ':(exclude)**/__tests__/**' ':(exclude).env*' | head -3000
}

# Alinea el servidor con GitHub: guarda el estado actual en una rama local de respaldo,
# deja HEAD = origin/$BRANCH (conserva .forgeos, .env.local y archivos no versionados)
# y despliega. Reversible: git reset --hard <rama de respaldo>.
do_align() {
  git fetch -q origin || { echo "git fetch falló"; exit 1; }
  local backup="server-backup-$(date +%Y%m%d-%H%M%S)"
  git branch "$backup" HEAD && echo "respaldo del estado actual: rama local $backup ($(git rev-parse --short HEAD))"
  git stash push -q -m "align $backup" -- package-lock.json 2>/dev/null && echo "package-lock.json local guardado en git stash"
  local B; B=/root/forgeos-state-$(date +%Y%m%d-%H%M%S)
  prune_state_copies
  cp -a .forgeos "$B" && rm -rf "$B/cache"
  git reset -q --hard "origin/$BRANCH" && echo "HEAD ahora = $(git log -1 --format='%h %s')"
  cp -a "$B/." .forgeos/
  do_deploy
}

show_env_file() {
  # Solo claves de configuración; cualquier clave con KEY/SECRET/TOKEN/PASS se muestra como "definida".
  local f="$1"
  [ -f "$f" ] || { echo "(no existe $f)"; return; }
  grep -E '^[A-Z0-9_]+=' "$f" | while IFS='=' read -r k v; do
    case "$k" in
      *KEY*|*SECRET*|*TOKEN*|*PASS*|*PASSWORD*|*WEBHOOK*|*CHAT_ID*) echo "$k=(definida)";;
      STOCKS_*|CRYPTO_*|FUTURES_*|LIVE_*|IBKR_*|US_*|EU_*|TRADING_*|PAPER_*|MAX_*|ALLOW*|KRAKEN_*|FOREX_*|PREMARKET*|IN_PLAY*|RUNNERS*|EODHD_WS*|RISK_*|DAILY_*) echo "$k=$v";;
    esac
  done
}

do_readiness() {
  sec "CONFIGURACIÓN .env.local (sin secretos)"
  show_env_file .env.local
  sec "CONFIGURACIÓN broker services/ibkr-broker/.env (sin secretos)"
  show_env_file services/ibkr-broker/.env
  sec "FRENOS Y BLOQUEOS"
  for f in ibkr-stocks-execution-pause.json ibkr-broker-no-ack-symbol-day.json ibkr-non-tradable.json kraken-futures-daily-risk.json; do
    echo "--- $f"; head -c 1500 ".forgeos/cache/$f" 2>/dev/null || echo "(no existe)"; echo
  done
  sec "PRE-MERCADO: preparación para operar en real"
  python3 - <<'PY'
import json
try:
    d = json.load(open(".forgeos/cache/us-premarket-shadow.json"))
except Exception as e:
    print("sin archivo de sombra:", e); raise SystemExit
sig = d.get("signals", [])
closed = [s for s in sig if s.get("closePrice") is not None and s.get("improved") is not None]
imp = sum(1 for s in closed if s.get("improved") is True)
print(f"señales registradas={len(sig)} cerradas={len(closed)} mejoraron={imp} → listo={len(closed) >= 20 and imp > len(closed)/2} (requiere ≥20 cerradas y mayoría mejorando)")
PY
  sec "CUENTAS IBKR (efectivo y posiciones)"
  curl -s --max-time 20 http://localhost:8002/api/ibkr/account -H "X-Internal-API-Key: $API_KEY" | python3 -c '
import sys, json
try: d = json.load(sys.stdin)
except Exception as e: print("sin respuesta:", e); sys.exit()
for acct, tags in (d or {}).items():
    if not isinstance(tags, dict): continue
    g = lambda k: (tags.get(k) or {}).get("value")
    c = lambda k: (tags.get(k) or {}).get("currency")
    print(acct, "base=", c("NetLiquidation"), "NAV=", g("NetLiquidation"), "Disponible=", g("AvailableFunds"), "USD=", g("CashBalance_USD"), "EUR=", g("CashBalance_EUR"))'
  pm2 logs ibkr-broker --lines 400 --nostream 2>&1 | grep "CASH BY CURRENCY" | tail -1 | cut -c1-1500
  curl -s --max-time 20 http://localhost:8002/api/ibkr/positions -H "X-Internal-API-Key: $API_KEY" | python3 -c '
import sys, json
try: rows = json.load(sys.stdin)
except Exception as e: print("sin respuesta:", e); sys.exit()
for r in rows or []:
    print("  ", r.get("account"), r.get("symbol"), r.get("position"), r.get("currency"), "coste=", r.get("avgCost"))'
  sec "BROKER: último error de Python (Traceback)"
  pm2 logs ibkr-broker --lines 3000 --nostream 2>&1 | grep -n "Traceback" | tail -3
  pm2 logs ibkr-broker --lines 3000 --nostream 2>&1 | awk '/Traceback/{buf=""; c=25} c>0{buf=buf $0 "\n"; c--} END{printf "%s", buf}' | cut -c1-220
  sec "ACCIONES: decisiones recientes del ciclo"
  pm2 logs forgeos --lines 4000 --nostream 2>&1 | grep -E "RECHAZADO|APROBADO|orden enviada|ORDER_REJECTED|Live IBKR submit blocked|premarket live not ready|Ninguna estrategia|fuera de sesión|capital insuficiente|STOCKS_EXECUTION|BROKER_NO_ACK|skip \(" | cut -c1-230 | tail -40
  sec "ACCIONES: resumen de ciclos"
  pm2 logs forgeos --lines 4000 --nostream 2>&1 | grep -iE "cycle (stocks|complete)|\[Cycle\]|phase=|session=" | cut -c1-200 | tail -10
  sec "SCHEDULER"
  pm2 logs forgeos-scheduler --lines 400 --nostream 2>&1 | grep -vE "^\s*$" | cut -c1-200 | tail -15
  sec "CRIPTO: motor"
  grep -E "venue=|held=|order error|ERROR|spot" logs/forgeos-crypto-engine-out.log 2>/dev/null | cut -c1-230 | tail -10
  tail -5 logs/forgeos-crypto-engine-error.log 2>/dev/null | cut -c1-230
}

do_trace() {
  local sym="$1"
  [ -n "$sym" ] || { echo "falta el ticker (ej.: trace NVDA)"; exit 2; }
  sec "TRAZA $sym en forgeos (últimas 6000 líneas)"
  pm2 logs forgeos --lines 6000 --nostream 2>&1 | grep -E "(\b|\[)$sym(\b|\])" | cut -c1-260 | tail -60
  sec "TRAZA $sym en broker"
  pm2 logs ibkr-broker --lines 3000 --nostream 2>&1 | grep -E "\b$sym\b" | cut -c1-260 | tail -20
}

do_cycle_trace() {
  sec "ÚLTIMO CICLO DE ACCIONES COMPLETO (forgeos, últimas 900 líneas sin ruido)"
  pm2 logs forgeos --lines 900 --nostream 2>&1 | grep -vE "ExperimentalWarning|trace-warnings|^\s*$" | cut -c1-240 | tail -250
  sec "BROKER: final del último Traceback"
  pm2 logs ibkr-broker --lines 3000 --nostream 2>&1 | awk '/Traceback/{buf=""; c=60} c>0{buf=buf $0 "\n"; c--} END{printf "%s", buf}' | grep -vE "site-packages|dist-packages|\^\^\^" | cut -c1-240 | tail -25
}

broker_pm2_python() {
  # Intérprete con el que PM2 ejecuta ibkr-broker (para instalar dependencias en el mismo entorno).
  pm2 jlist 2>/dev/null | python3 -c '
import sys, json
for p in json.load(sys.stdin):
    if p.get("name") == "ibkr-broker":
        e = p.get("pm2_env", {})
        print(e.get("exec_interpreter") or "", e.get("pm_exec_path") or "", e.get("pm_cwd") or "")'
}

wait_broker_connected() {
  local i
  for i in $(seq 1 30); do
    if curl -s --max-time 5 http://localhost:8002/api/ibkr/status -H "X-Internal-API-Key: $API_KEY" | grep -q '"connected":true'; then
      echo "broker conectado (tras $((i*3)) s)"; return 0
    fi
    sleep 3
  done
  echo "broker NO conectado tras 90 s"; return 1
}

do_install_twsapi() {
  local DEST="$APP/services/ibkr-broker/tws-api/pythonclient"
  sec "INTÉRPRETE DEL BROKER"
  read -r INTERP EXEC CWD <<< "$(broker_pm2_python)"
  echo "intérprete=$INTERP script=$EXEC cwd=$CWD"
  local PY="$INTERP"
  case "$PY" in ""|none|bash|sh|/bin/bash|/bin/sh) PY="$(broker_python)";; esac
  case "$PY" in */python*|python*) ;; *) PY="$(broker_python)";; esac
  echo "python usado: $PY ($("$PY" --version 2>&1))"

  sec "DESCARGA TWS API (Mac/Unix, versión estable)"
  command -v unzip >/dev/null || apt-get install -y -q unzip >/dev/null
  local page url tmp
  local base="https://download2.interactivebrokers.com/installers/tws-api"
  page="$(curl -sL --max-time 30 "$base/index.html")"
  [ -n "$page" ] || page="$(curl -sL --max-time 30 https://interactivebrokers.github.io/)"
  echo "página: $(printf '%s' "$page" | wc -c) bytes"
  # Enlaces candidatos (zip / macunix) tal como aparecen en la página
  printf '%s' "$page" | grep -oiE '(href|src)="[^"]*(zip|unix|download)[^"]*"' | sort -u | head -20
  url="$base/stable/tws-api-stable-linux-x64.sh"
  echo "url: $url"
  tmp="$(mktemp -d)"
  curl -sSL --max-time 300 -o "$tmp/twsapi.sh" "$url" || { echo "descarga fallida"; exit 5; }
  ls -la "$tmp/twsapi.sh"; head -c 400 "$tmp/twsapi.sh" | tr -cd '[:print:]\n' | head -5
  # Instalador desatendido (install4j: -q silencioso, -dir destino)
  (cd "$tmp" && timeout 600 sh twsapi.sh -q -dir "$tmp/inst" 2>&1 | tail -5)
  local pyc
  pyc="$(find "$tmp/inst" -type d -path '*source/pythonclient' 2>/dev/null | head -1)"
  if [ -z "$pyc" ]; then
    echo "No se encontró source/pythonclient tras instalar. Contenido:"; find "$tmp/inst" -maxdepth 3 | head -30
    exit 5
  fi
  echo "pythonclient: $pyc"
  rm -rf "$DEST.new"; mkdir -p "$(dirname "$DEST")"; cp -a "$pyc" "$DEST.new"
  cat "$(dirname "$(dirname "$pyc")")"/../API_VersionNum.txt 2>/dev/null | head -2

  sec "COMPROBACIÓN DE IMPORTACIÓN"
  if ! (cd /tmp && "$PY" -c "import sys; sys.path.insert(0, '$DEST.new'); import ibapi.client; from ibapi import server_versions as v; print('MAX_CLIENT_VER', v.MAX_CLIENT_VER)" 2>&1); then
    echo "falta alguna dependencia; instalando protobuf…"
    "$PY" -m pip install -q --break-system-packages protobuf 2>&1 | tail -2
    (cd /tmp && "$PY" -c "import sys; sys.path.insert(0, '$DEST.new'); import ibapi.client; from ibapi import server_versions as v; print('MAX_CLIENT_VER', v.MAX_CLIENT_VER)") || { echo "ABORTADO: no importa"; rm -rf "$DEST.new"; exit 5; }
  fi
  (cd /tmp && "$PY" -c "import sys; sys.path.insert(0, '$DEST.new'); from ibapi import server_versions as v; print('MIN_SERVER_VER_FRACTIONAL_SIZE_SUPPORT', getattr(v,'MIN_SERVER_VER_FRACTIONAL_SIZE_SUPPORT','?'))" 2>&1 | tail -1)

  sec "TESTS DEL BROKER CON LA LIBRERÍA OFICIAL"
  (cd services/ibkr-broker && IBKR_TWS_API_PYTHONPATH="$DEST.new" "$PY" -m pytest -q tests 2>&1 | tail -3)

  sec "ACTIVACIÓN"
  rm -rf "$DEST.old"; [ -d "$DEST" ] && mv "$DEST" "$DEST.old"
  mv "$DEST.new" "$DEST"
  pm2 restart ibkr-broker --update-env >/dev/null && echo "ibkr-broker reiniciado"
  if wait_broker_connected; then
    pm2 logs ibkr-broker --lines 80 --nostream 2>&1 | grep -E "ibapi path=" | tail -1
  else
    echo "ROLLBACK: vuelvo a la librería anterior"
    rm -rf "$DEST.failed"; mv "$DEST" "$DEST.failed"; [ -d "$DEST.old" ] && mv "$DEST.old" "$DEST"
    pm2 restart ibkr-broker --update-env >/dev/null; wait_broker_connected
    pm2 logs ibkr-broker --lines 80 --nostream 2>&1 | grep -iE "error|traceback|ibapi path" | tail -8
    exit 6
  fi
}

set_env_flag() {
  local key="$1" val="$2"
  mkdir -p /root/env-backups && chmod 700 /root/env-backups
  cp -a .env.local "/root/env-backups/.env.local.$(date +%Y%m%d-%H%M%S)"
  if grep -qE "^$key=" .env.local; then sed -i "s/^$key=.*/$key=$val/" .env.local; else echo "$key=$val" >> .env.local; fi
  echo "$key=$(grep -E "^$key=" .env.local | cut -d= -f2)"
}

do_fractional_on() {
  sec "PRUEBA whatIf DE FRACCIÓN (no envía orden real)"
  local out
  out="$(curl -s --max-time 40 -X POST http://localhost:8002/api/ibkr/fractional-whatif-probe -H "X-Internal-API-Key: $API_KEY" -H 'Content-Type: application/json' -d '{"account":"U24225949","symbol":"AAPL","quantity":0.1}')"
  echo "$out" | cut -c1-600
  if ! echo "$out" | grep -q '"ok":true'; then
    echo "ABORTADO: la prueba de fracciones no ha pasado; IBKR_FRACTIONAL_ENABLED sin cambios"; exit 7
  fi
  sec "ACTIVAR IBKR_FRACTIONAL_ENABLED"
  set_env_flag IBKR_FRACTIONAL_ENABLED true
  pm2 restart forgeos forgeos-scheduler --update-env >/dev/null && echo "forgeos y scheduler reiniciados"
}

do_fractional_off() {
  set_env_flag IBKR_FRACTIONAL_ENABLED false
  pm2 restart forgeos forgeos-scheduler --update-env >/dev/null && echo "forgeos y scheduler reiniciados"
}

do_unblock_eu() {
  python3 - <<'PY'
import json, datetime
p = ".forgeos/cache/ibkr-non-tradable.json"
d = json.load(open(p))
removed = [s for s in ("ITX", "DTE", "TEF") if d.get("entries", {}).pop(s, None) is not None]
d["updatedAt"] = datetime.datetime.utcnow().isoformat() + "Z"
json.dump(d, open(p, "w"), indent=2)
print("desbloqueados:", removed, "| siguen bloqueados:", sorted(d.get("entries", {}).keys()))
PY
}

do_orders() {
  sec "ÓRDENES ABIERTAS EN IBKR"
  curl -s --max-time 25 http://localhost:8002/api/ibkr/orders -H "X-Internal-API-Key: $API_KEY" | python3 -c '
import sys, json
try: rows = json.load(sys.stdin)
except Exception as e: print("sin respuesta:", e); sys.exit()
if isinstance(rows, dict): rows = rows.get("orders") or rows.get("data") or []
for o in rows or []:
    print("id=%s padre=%s %s %s %s %s qty=%s lmt=%s aux=%s estado=%s cuenta=%s tif=%s" % (
        o.get("orderId"), o.get("parentId"), o.get("action"), o.get("symbol"), o.get("orderType"),
        o.get("currency"), o.get("quantity"), o.get("limitPrice"), o.get("auxPrice"),
        o.get("status"), o.get("account"), o.get("tif")))
print("total:", len(rows or []))'
}

do_cancel_order() {
  local id="$1"
  case "$id" in ""|*[!0-9]*) echo "id de orden inválido: '$id'"; exit 2;; esac
  sec "CANCELAR ORDEN $id"
  curl -s --max-time 25 -X DELETE "http://localhost:8002/api/orders/$id" -H "X-Internal-API-Key: $API_KEY"; echo
  sleep 4
  do_orders
}

do_futures() {
  sec "KRAKEN FUTURES: diagnóstico de estrategias"
  curl -s --max-time 30 http://localhost:3000/api/trading/crypto/diagnostics -H "X-Internal-API-Key: $API_KEY" | python3 -c '
import sys, json
try: d = json.load(sys.stdin)
except Exception as e: print("sin respuesta:", e); sys.exit()
f = d.get("futures") or {}
e = f.get("engine") or {}
print("venue=", f.get("venue"), "shadow=", f.get("shadowMode"), "apalancamiento=", f.get("leverageCap"), "estrategias live=", f.get("liveStrategies"))
print("margen=", e.get("availableMargin"), "último ciclo=", e.get("lastCycleAt"), "lastCycle=", e.get("lastCycle"))
print("riesgo diario=", f.get("dailyRisk"))
diag = f.get("diagnostics") or {}
print("diagnóstico actualizado=", diag.get("updatedAt"), "último ciclo=", diag.get("lastCycleAt"))
for name, dirs in sorted((diag.get("strategies") or {}).items()):
    for side in ("long", "short"):
        r = (dirs or {}).get(side) or {}
        if not r.get("attempts"): continue
        top = sorted((r.get("discardReasons") or {}).items(), key=lambda x: -x[1])[:3]
        print("  %-28s %-5s intentos=%-6s señales=%-4s casi=%-3s | %s" % (name, side, r.get("attempts"), r.get("signals", r.get("buys")), r.get("nearMisses"), "; ".join("%s×%s" % (n, k) for k, n in top)))
bt = f.get("backtestReport") or {}
print("puerta backtest:", json.dumps(bt)[:600])'
  sec "KRAKEN FUTURES: /instruments (público)"
  python3 - <<'PY'
import json, urllib.request
try:
    d = json.load(urllib.request.urlopen("https://futures.kraken.com/derivatives/api/v3/instruments", timeout=20))
except Exception as e:
    print("error:", e); raise SystemExit
rows = d.get("instruments") or []
print("result=", d.get("result"), "filas=", len(rows), "claves=", list(d.keys())[:6])
pf = [r for r in rows if str(r.get("symbol", "")).upper().startswith("PF_")]
print("PF_* =", len(pf), "ejemplos de símbolo:", [r.get("symbol") for r in pf[:5]])
for want in ("PF_ETHUSD", "PF_LTCUSD", "PF_XBTUSD"):
    r = next((x for x in rows if str(x.get("symbol", "")).upper() == want), None)
    if r:
        print(want, {k: r.get(k) for k in ("symbol", "tradeable", "tickSize", "contractSize", "contractValueTradePrecision", "type", "postOnly", "minimumOrderSize")})
    else:
        print(want, "NO ENCONTRADO")
PY
  sec "KRAKEN FUTURES: cuenta, posiciones y órdenes (API privada)"
  python3 - <<'PY'
import time, hmac, hashlib, base64, urllib.request, json
env = dict(l.strip().split("=", 1) for l in open(".env.local") if "=" in l and not l.lstrip().startswith("#"))
def get(p):
    n = str(int(time.time() * 1000))
    a = base64.b64encode(hmac.new(base64.b64decode(env["KRAKEN_FUTURES_API_SECRET"]), hashlib.sha256((n + p).encode()).digest(), hashlib.sha512).digest()).decode()
    req = urllib.request.Request("https://futures.kraken.com/derivatives" + p, headers={"APIKey": env["KRAKEN_FUTURES_API_KEY"], "Nonce": n, "Authent": a})
    return json.load(urllib.request.urlopen(req, timeout=20))
try:
    flex = get("/api/v3/accounts")["accounts"]["flex"]
    print("margen disponible:", flex.get("availableMargin"), "| valor cartera:", flex.get("portfolioValue"), "| PnL:", flex.get("pnl"))
    pos = get("/api/v3/openpositions").get("openPositions", [])
    print("posiciones:", [(p.get("symbol"), p.get("side"), p.get("size"), p.get("price")) for p in pos] or "ninguna")
    ords = get("/api/v3/openorders").get("openOrders", [])
    for o in ords:
        print("  orden:", o.get("order_id"), o.get("symbol"), o.get("side"), o.get("orderType"), "size=", o.get("unfilledSize"), "lmt=", o.get("limitPrice"), "stop=", o.get("stopPrice"), "reduceOnly=", o.get("reduceOnly"))
    print("órdenes abiertas:", len(ords))
except Exception as e:
    print("error API privada:", e)
PY
  sec "KRAKEN FUTURES: últimas líneas del motor"
  grep -E "Kraken/Futures\] cycle" logs/forgeos-crypto-engine-out.log | tail -3 | cut -c1-900
  echo "--- errores de órdenes"
  grep -hE "order error|sendorder|private HTTP|setLeverage|leverage|TP en exchange|sin stop|Exit|exit" logs/forgeos-crypto-engine-out.log logs/forgeos-crypto-engine-error.log 2>/dev/null | tail -8 | cut -c1-600
  echo "--- últimas 15 líneas del motor (sin ciclos)"
  grep -vE "Kraken/Futures\] cycle|CryptoEngine\] analysis|ExperimentalWarning|trace-warnings" logs/forgeos-crypto-engine-out.log | tail -15 | cut -c1-400
}

# set-flag CLAVE:VALOR — solo claves de la lista y valores numéricos / true / false.
do_set_flag() {
  local key="${1%%:*}" val="${1#*:}"
  case "$key" in
    CRYPTO_LIVE_MAX_NOTIONAL_EUR|CRYPTO_LIVE_MAX_POSITIONS|FUTURES_MAX_LEVERAGE|STOCKS_EXECUTION_ENABLED|STOCKS_EXECUTION_US|STOCKS_EXECUTION_EU|STOCKS_EXECUTION_PREMARKET|STOCKS_MAX_POSITIONS_PER_ACCOUNT|FOREX_BOT_MODE|FOREX_BOT_LIVE_CONFIRM|FOREX_BOT_RISK_PCT|FOREX_BOT_MAX_POSITIONS|FOREX_BOT_MIN_LOT_MAX_RISK_PCT|IB_COST_GATE|IB_MAX_ROUNDTRIP_COST_PCT|STOCKS_US_FROM_EUR_ACCOUNT|GAP_GO_ENABLED|GAP_GO_NOTIONAL_USD|STOCKS_CYCLE_MAX_TICKERS|PM_BOT_ENABLED|PM_BOT_NOTIONAL_USD|STOCKS_MONITOR_HOLD|FUTURES_EXTRA_DISABLED|FUTURES_LIVE_STRATEGIES|FUTURES_SHADOW_MODE|FX_REAL_MIN_TF|FX_FWD_MIN_TRADES|FX_FWD_WINDOW|FUTURES_FWD_MIN_TRADES|FUTURES_FWD_WINDOW|FX_OWNER_CONFIRMED|FUTURES_LIVE_ONLY|FUTURES_OWNER_CONFIRMED|IB_SIZE_TO_COST_GATE) ;;
    *) echo "clave no permitida: $key"; exit 2;;
  esac
  if [ "$key" = STOCKS_MONITOR_HOLD ] || [ "$key" = FUTURES_EXTRA_DISABLED ] || [ "$key" = FUTURES_LIVE_STRATEGIES ] || [ "$key" = FX_OWNER_CONFIRMED ] || [ "$key" = FUTURES_LIVE_ONLY ] || [ "$key" = FUTURES_OWNER_CONFIRMED ]; then
    val="$(echo "$val" | tr -cd 'A-Z0-9_.')"; val="${val//./,}"
  elif [ "$key" = FOREX_BOT_MODE ]; then
    val="$(echo "$val" | tr 'A-Z' 'a-z')"
    case "$val" in shadow|live) ;; *) echo "valor no permitido: $val (shadow|live)"; exit 2;; esac
  else
    val="$(echo "$val" | sed 's/^TRUE$/true/; s/^FALSE$/false/')"
    case "$val" in true|false) ;; *[!0-9.]*|"") echo "valor no permitido: $val"; exit 2;; esac
  fi
  # Owner approved 2x on 27-10-2026; the engine caps leverage at 2 anyway.
  if [ "$key" = "FUTURES_MAX_LEVERAGE" ] && [ "${val%%.*}" -gt 2 ] 2>/dev/null; then echo "FUTURES_MAX_LEVERAGE > 2 no permitido"; exit 2; fi
  sec "AJUSTE $key"
  echo "antes: $(grep -E "^$key=" .env.local | cut -d= -f2)"
  set_env_flag "$key" "$val"
  case "$key" in
    CRYPTO_*|FUTURES_*) pm2 restart forgeos-crypto-engine --update-env >/dev/null && echo "forgeos-crypto-engine reiniciado";;
    FOREX_*) pm2 restart forgeos-forex-bot --update-env >/dev/null && echo "forgeos-forex-bot reiniciado";;
    *) pm2 restart forgeos forgeos-scheduler --update-env >/dev/null && echo "forgeos y scheduler reiniciados";;
  esac
}

do_gateway_info() {
  sec "IB GATEWAY (Docker)"
  docker ps --format '{{.ID}} {{.Image}} {{.Names}} {{.Status}} {{.Ports}}' 2>&1 | head
  local c; c="$(docker ps --format '{{.Names}} {{.Image}}' | grep -iE 'ib|gateway|tws' | head -1 | awk '{print $1}')"
  [ -n "$c" ] || { echo "no encuentro el contenedor del gateway"; return; }
  echo "contenedor: $c"
  docker inspect "$c" --format 'imagen={{.Config.Image}} creado={{.Created}} restart={{.HostConfig.RestartPolicy.Name}}' 2>&1
  echo "variables (solo nombres):"; docker inspect "$c" --format '{{range .Config.Env}}{{println .}}{{end}}' | cut -d= -f1 | tr '\n' ' '; echo
  echo "TWS_VERSION / IB_GATEWAY_VERSION:"; docker inspect "$c" --format '{{range .Config.Env}}{{println .}}{{end}}' | grep -E '^(TWS_|IB_GATEWAY_VERSION|IBC_VERSION|TRADING_MODE|TWOFA|EXISTING_SESSION|AUTO_RESTART|RELOGIN)' | grep -viE 'PASSWORD|USERID|PASS' 
  echo "compose:"; docker inspect "$c" --format '{{index .Config.Labels "com.docker.compose.project.working_dir"}} {{index .Config.Labels "com.docker.compose.project.config_files"}}' 2>&1
}

GW_IMAGE_REPO="ghcr.io/gnzsnz/ib-gateway"

do_gateway_check() {
  sec "VERSIONES DISPONIBLES DE IB GATEWAY (solo descarga, no toca el contenedor)"
  local cur; cur="$(docker inspect ib-gateway --format '{{range .Config.Env}}{{println .}}{{end}}' | grep '^IB_GATEWAY_VERSION=' | cut -d= -f2)"
  echo "en uso: $cur"
  for tag in stable latest; do
    docker pull -q "$GW_IMAGE_REPO:$tag" >/dev/null 2>&1 || { echo "$tag: no se pudo descargar"; continue; }
    echo "$tag: $(docker inspect "$GW_IMAGE_REPO:$tag" --format '{{range .Config.Env}}{{println .}}{{end}}' | grep '^IB_GATEWAY_VERSION=' | cut -d= -f2)"
  done
}

# gateway-upgrade TAG — recrea el contenedor con la misma configuración y la imagen TAG
# (stable|latest). Si el broker no vuelve a conectar en 6 min, vuelve al contenedor anterior.
do_gateway_upgrade() {
  local tag="${1:-stable}"; tag="$(echo "$tag" | tr 'A-Z' 'a-z')"
  case "$tag" in stable|latest) ;; *) echo "tag no permitido: $tag"; exit 2;; esac
  local img="$GW_IMAGE_REPO:$tag"
  sec "ACTUALIZAR IB GATEWAY → $img"
  docker pull -q "$img" >/dev/null || { echo "no se pudo descargar $img"; exit 8; }
  local newv curv
  newv="$(docker inspect "$img" --format '{{range .Config.Env}}{{println .}}{{end}}' | grep '^IB_GATEWAY_VERSION=' | cut -d= -f2)"
  curv="$(docker inspect ib-gateway --format '{{range .Config.Env}}{{println .}}{{end}}' | grep '^IB_GATEWAY_VERSION=' | cut -d= -f2)"
  echo "actual=$curv nueva=$newv"
  if [ "$newv" = "$curv" ]; then echo "ya está en esa versión"; return 0; fi

  local envf; envf="$(mktemp)"; chmod 600 "$envf"
  # Solo variables propias (credenciales y ajustes); las de la imagen las pone la imagen nueva.
  docker inspect ib-gateway --format '{{range .Config.Env}}{{println .}}{{end}}' \
    | grep -E '^(TWS_USERID|TWS_PASSWORD|TRADING_MODE|CUSTOM_CONFIG|READ_ONLY_API|TWOFA_|EXISTING_SESSION|AUTO_RESTART|RELOGIN|TIME_ZONE|TZ=|VNC_|JAVA_HEAP|TWS_ACCEPT_INCOMING|BYPASS_WARNING|ALLOW_BLIND|SAVE_TWS|TWS_SETTINGS_PATH|TWS_COLD_RESTART|TWS_PASSWORD_FILE|TWS_USERID_PAPER|TWS_PASSWORD_PAPER)' > "$envf"
  local mounts ports
  mounts="$(docker inspect ib-gateway --format '{{range .Mounts}}-v {{.Source}}:{{.Destination}} {{end}}')"
  ports="$(docker inspect ib-gateway --format '{{range $p, $b := .HostConfig.PortBindings}}{{range $b}}-p {{.HostIp}}{{if .HostIp}}:{{end}}{{.HostPort}}:{{$p}} {{end}}{{end}}' | sed 's#/tcp##g')"
  echo "puertos: $ports"; echo "volúmenes: ${mounts:-ninguno}"; echo "variables trasladadas: $(cut -d= -f1 "$envf" | tr '\n' ' ')"

  docker rm -f ib-gateway-old >/dev/null 2>&1
  docker stop ib-gateway >/dev/null && docker rename ib-gateway ib-gateway-old
  # shellcheck disable=SC2086
  if ! docker run -d --name ib-gateway --restart always --env-file "$envf" $ports $mounts "$img" >/dev/null; then
    rm -f "$envf"; echo "docker run falló → vuelvo al anterior"
    docker rm -f ib-gateway >/dev/null 2>&1; docker rename ib-gateway-old ib-gateway && docker start ib-gateway >/dev/null; exit 8
  fi
  rm -f "$envf"
  echo "contenedor nuevo arrancado; esperando login (si IBKR pide 2FA, apruébalo en el móvil)…"
  local i ok=1
  for i in $(seq 1 36); do
    sleep 10
    curl -s --max-time 8 -X POST http://localhost:8002/api/ibkr/reconnect -H "X-Internal-API-Key: $API_KEY" >/dev/null 2>&1
    if curl -s --max-time 5 http://localhost:8002/api/ibkr/status -H "X-Internal-API-Key: $API_KEY" | grep -q '"connected":true'; then
      echo "broker conectado al gateway nuevo tras $((i*10)) s"; ok=0; break
    fi
  done
  if [ $ok -ne 0 ]; then
    echo "ROLLBACK: sin conexión en 6 min"
    docker logs --tail 30 ib-gateway 2>&1 | grep -viE 'password|userid' | tail -15
    docker rm -f ib-gateway >/dev/null; docker rename ib-gateway-old ib-gateway && docker start ib-gateway >/dev/null
    sleep 60; curl -s --max-time 8 -X POST http://localhost:8002/api/ibkr/reconnect -H "X-Internal-API-Key: $API_KEY" >/dev/null
    wait_broker_connected; exit 9
  fi
  curl -s --max-time 10 http://localhost:8002/api/ibkr/status -H "X-Internal-API-Key: $API_KEY" | python3 -c 'import sys,json; d=json.load(sys.stdin); print("estado:", d.get("state"), [e.get("code") for e in d.get("recentErrors", [])][-6:])'
  echo "el contenedor anterior queda parado como ib-gateway-old (borrar cuando todo vaya bien)"
}

do_gateway_rollback() {
  sec "VOLVER AL IB GATEWAY ANTERIOR"
  docker inspect ib-gateway-old >/dev/null 2>&1 || { echo "no existe ib-gateway-old"; exit 2; }
  mkdir -p /root/gateway-backups
  local ts; ts="$(date +%Y%m%d-%H%M%S)"
  # Guardar la configuración de ambos para hacer bien la actualización después.
  docker cp ib-gateway-old:/home/ibgateway/Jts "/root/gateway-backups/Jts-old-$ts" 2>/dev/null && echo "copia Jts antiguo: /root/gateway-backups/Jts-old-$ts"
  docker cp ib-gateway:/home/ibgateway/Jts "/root/gateway-backups/Jts-new-$ts" 2>/dev/null && echo "copia Jts nuevo: /root/gateway-backups/Jts-new-$ts"
  docker stop ib-gateway >/dev/null; docker rm -f ib-gateway-1050 >/dev/null 2>&1; docker rename ib-gateway ib-gateway-1050
  docker rename ib-gateway-old ib-gateway && docker start ib-gateway >/dev/null && echo "ib-gateway anterior arrancado"
  sleep 45
  pm2 restart ibkr-broker --update-env >/dev/null && echo "ibkr-broker reiniciado"
  wait_broker_connected
  sec "DIFERENCIAS DE CONFIGURACIÓN (jts.ini y ajustes API)"
  diff <(cat /root/gateway-backups/Jts-old-$ts/jts.ini 2>/dev/null) <(cat /root/gateway-backups/Jts-new-$ts/jts.ini 2>/dev/null) | grep -viE 'password|user' | head -30
  find /root/gateway-backups/Jts-old-$ts -maxdepth 2 -type f \( -name '*.xml' -o -name '*.ini' \) 2>/dev/null | head -10
}

do_gateway_logs() {
  sec "CONTENEDORES"
  docker ps -a --format '{{.Names}} {{.Image}} {{.Status}}' | grep -i gateway
  sec "LOG ib-gateway (últimas líneas, sin credenciales)"
  docker logs --tail 60 ib-gateway 2>&1 | grep -viE 'password|userid' | cut -c1-220 | tail -40
  sec "RECONEXIÓN DEL BROKER"
  curl -s --max-time 30 -X POST http://localhost:8002/api/ibkr/reconnect -H "X-Internal-API-Key: $API_KEY" | cut -c1-300; echo
  wait_broker_connected || true
}

# protect SYMBOL:CCY:ACCOUNT:QTY:STOP:TP — repone SL+TP (OCA, GTC) a una posición larga.
do_protect() {
  IFS=':' read -r sym ccy acct qty sl tp <<< "$1"
  [ -n "$tp" ] || { echo "uso: protect SYMBOL:CCY:ACCOUNT:QTY:STOP:TP"; exit 2; }
  sec "PROTEGER $sym ($acct) qty=$qty SL=$sl TP=$tp"
  curl -s --max-time 40 -X POST http://localhost:8002/api/ibkr/protect-position -H "X-Internal-API-Key: $API_KEY" -H 'Content-Type: application/json' \
    -d "{\"symbol\":\"$sym\",\"currency\":\"$ccy\",\"account\":\"$acct\",\"quantity\":$qty,\"stop_price\":$sl,\"take_profit\":$tp}"; echo
  sleep 3; do_orders
}

# trades-review [DÍAS] — operaciones reales recientes de las 3 plataformas (por defecto 10 días).
do_trades_review() {
  local days="${1:-10}"
  DAYS="$days" python3 - <<'PY'
import json, os, glob, sqlite3, datetime as dt
days = int(os.environ.get("DAYS") or 10)
since = dt.datetime.utcnow() - dt.timedelta(days=days)
print("\n=== TELEGRAM: mensajes de operaciones reales (ledger) ===")
for f in sorted(glob.glob(".forgeos/telegram-trades/*.jsonl")):
    day = os.path.basename(f)[:10]
    try:
        if dt.datetime.strptime(day, "%Y-%m-%d") < since - dt.timedelta(days=1): continue
    except Exception: continue
    for l in open(f):
        try: r = json.loads(l)
        except Exception: continue
        print(r.get("at","")[:16], r.get("platform"), "|", " ".join(str(r.get("text","")).split())[:230])
print("\n=== KRAKEN: diario cripto (reales cerradas y abiertas) ===")
p = ".forgeos/journal/crypto-trades.jsonl"
rows = []
if os.path.exists(p):
    for l in open(p):
        try: r = json.loads(l)
        except Exception: continue
        if r.get("shadow"): continue
        try: at = dt.datetime.fromisoformat(str(r.get("at")).replace("Z","+00:00")).replace(tzinfo=None)
        except Exception: continue
        if at < since: continue
        rows.append(r)
tot = 0.0; byS = {}
for r in rows:
    n = r.get("netPnlEur")
    if r.get("exitReason") and n is not None:
        tot += n; s = byS.setdefault(r.get("strategy"), [0,0,0.0]); s[0]+=1; s[1]+= 1 if n>0 else 0; s[2]+=n
    print(str(r.get("at"))[:16], r.get("strategy"), r.get("pfSymbol") or r.get("pair"), r.get("positionSide") or r.get("side"),
          "entrada", r.get("entry"), "salida", r.get("exit"), "motivo", r.get("exitReason"), "neto€", None if n is None else round(n,3),
          "dur_min", None if not r.get("durationMs") else round(r["durationMs"]/60000), "mae%", r.get("maePct"), "mfe%", r.get("mfePct"),
          "abierta" if r.get("open") and not r.get("exitReason") else "")
print("total neto cerradas €:", round(tot,2))
for k,v in sorted(byS.items(), key=lambda x: x[1][2]):
    print("  ", k, "ops", v[0], "ganadas", v[1], "neto€", round(v[2],2))
print("\n=== IBKR: propuestas ejecutadas (broker) ===")
try:
    c = sqlite3.connect("services/ibkr-broker/forgeos_ibkr.sqlite3")
    cols = [x[1] for x in c.execute("PRAGMA table_info(proposals)")]
    q = "SELECT created_at,status,payload,ibkr_status,reject_reason FROM proposals WHERE created_at >= ? ORDER BY created_at"
    for ca, st, pl, ist, rr in c.execute(q, (since.isoformat(),)):
        try: j = json.loads(pl or "{}")
        except Exception: j = {}
        if st not in ("executed","EXECUTED","filled","FILLED") and ist not in ("Filled",) and not rr: continue
        print(str(ca)[:16], st, ist, j.get("side") or j.get("action"), j.get("symbol") or j.get("ticker"), "qty", j.get("quantity") or j.get("qty"),
              "lmt", j.get("limit_price") or j.get("limitPrice"), "|", (rr or "")[:120])
except Exception as e:
    print("sin acceso:", e)
PY
  sec "IBKR: ventas/cierres en logs (monitor)"
  pm2 logs forgeos --lines 40000 --nostream 2>&1 | grep -E "PositionMonitor\] .*(tocado|SELL|cerrad)|position closed|Posición cerrada|SELL Filled|\[IB\].*(VENTA|SELL)" | cut -c1-230 | tail -40
}

do_telegram_stats() {
  sec "TELEGRAM: envíos por proceso (logs actuales de PM2)"
  local f n
  for f in /root/.pm2/logs/*-out.log logs/*-out.log; do
    [ -f "$f" ] || continue
    n=$(grep -cE "sendMessage OK|Telegram.*enviado|telegram sent|sendDocument OK" "$f" 2>/dev/null)
    [ "${n:-0}" -gt 0 ] && echo "$n  $(basename "$f")  (desde $(head -c 25 "$f" | tr -d '\n'))"
  done
  sec "TELEGRAM: qué se envía (línea anterior a cada envío, agrupado)"
  for f in /root/.pm2/logs/forgeos-out.log /root/.pm2/logs/forgeos-scheduler-out.log logs/forgeos-crypto-engine-out.log /root/.pm2/logs/forgeos-alerts-out.log /root/.pm2/logs/forgeos-scanner-out.log /root/.pm2/logs/forgeos-reports-out.log; do
    [ -f "$f" ] || continue
    echo "--- $(basename "$f")"
    tail -n 200000 "$f" | grep -B3 "sendMessage intento" | grep -vE "sendMessage|^--$" \
      | sed -E 's/^[0-9: +-]+: //; s/^[0-9]+\|[a-z-]+ *\| //; s/[0-9]+(\.[0-9]+)?/N/g' | cut -c1-90 | sort | uniq -c | sort -rn | head -15
  done
  sec "TELEGRAM: mensajes enviados recientes (vista previa)"
  grep -hoE "sendMessage intento.*«.*»" /root/.pm2/logs/forgeos-out.log logs/forgeos-crypto-engine-out.log 2>/dev/null | sed -E 's/.*«(.*)»/\1/; s/[0-9]+([.,][0-9]+)?/N/g' | sort | uniq -c | sort -rn | head -25
  echo "duplicados omitidos: $(grep -hc 'duplicado omitido' /root/.pm2/logs/forgeos-out.log logs/forgeos-crypto-engine-out.log 2>/dev/null | paste -sd+ | bc 2>/dev/null)"
  sec "PROCESOS PM2 QUE PUEDEN ENVIAR A TELEGRAM"
  pm2 jlist 2>/dev/null | python3 -c '
import sys, json
for p in json.load(sys.stdin):
    e = p.get("pm2_env", {})
    print("%-26s %-8s script=%s" % (p.get("name"), e.get("status"), e.get("pm_exec_path")))'
}

# screenshot RUTA — RUTA en mayúsculas con '.' como '/', p. ej. INVESTMENT o INVESTMENT.PORTFOLIO
do_screenshot() {
  local path="/$(echo "${1:-INVESTMENT}" | tr 'A-Z.' 'a-z/')"
  if [ ! -d /opt/forgeos-shot/node_modules/playwright ]; then
    sec "INSTALANDO PLAYWRIGHT (solo la primera vez)"
    mkdir -p /opt/forgeos-shot && cd /opt/forgeos-shot && npm init -y >/dev/null 2>&1 && npm i -s playwright@1.48.2 >/dev/null 2>&1
    npx -y playwright@1.48.2 install --with-deps chromium 2>&1 | tail -2
    cd "$APP"
  fi
  sec "CAPTURA $path"
  node deploy/remote/page-shot.cjs "$path" /tmp/forgeos-shot 2>&1 | tail -40
  for v in desktop movil; do
    [ -f "/tmp/forgeos-shot-$v.jpg" ] || continue
    echo "-----BEGIN SHOT $v-----"; base64 -w0 "/tmp/forgeos-shot-$v.jpg"; echo; echo "-----END SHOT $v-----"
  done
}

do_signals() {
  local L=/root/.pm2/logs/forgeos-out.log
  sec "RESÚMENES DE CICLO DE ACCIONES (últimos)"
  grep -E "\[Cycle/stocks\] fase=" "$L" | tail -8 | cut -c1-260
  sec "SEÑALES BUY Y SU DESTINO (hoy, agrupado)"
  grep -E "\[Signal\] [A-Z.]+ BUY agents|\[Signal\] [A-Z.]+: BUY status|EXECUTED conf|SIGNAL_NO_CAPITAL|sin capital|capital insuficiente|RECHAZADO|Premarket SHADOW|posición duplicada|orden de compra pendiente|compra sin stop|ORDER_REJECTED|BROKER_NO_ACK|ManualBlock|no tradable|skip \(" "$L" \
    | sed -E 's/^[0-9]+\|[a-z-]+ *\| //; s/[0-9]+(\.[0-9]+)?/N/g' | cut -c1-150 | sort | uniq -c | sort -rn | head -40
  sec "ÚLTIMAS 30 SEÑALES BUY CON DETALLE"
  grep -E "\[Signal\] [A-Z.]+ BUY agents|\[Signal\] [A-Z.]+: BUY status|❌ RECHAZADO|SIGNAL_NO_CAPITAL|Premarket SHADOW" "$L" | tail -30 | cut -c1-260
  sec "MOTIVOS DE «ninguna señal» (estrategias, agrupado)"
  grep -oE "ninguna señal \([A-Z_]+\)" "$L" | sort | uniq -c | sort -rn | head
}

do_forex_backtest() {
  sec "BACKTEST FOREX (EODHD 5m → M15, ${1:-180} días)"
  local days; days="$(echo "${1:-180}" | tr -cd '0-9')"; [ -n "$days" ] || days=180
  timeout 900 node scripts/forex-bot.cjs backtest "$days" 2>&1 | grep -vE "ExperimentalWarning|trace-warnings" | tail -45
}

do_forex_optimize() {
  local tfs; tfs="$(echo "${1:-H1:H4}" | tr -cd 'A-Z0-9:')"; [ -n "$tfs" ] || tfs="H1:H4"
  sec "ESTRATEGIAS POR PAR (historia de OANDA vía MT5, marcos $tfs)"
  timeout 2400 node scripts/forex-bot.cjs optimize "$tfs" 2>&1 | grep -vE "ExperimentalWarning|trace-warnings" | tail -60
}

do_gap_backtest() {
  local days; days="$(echo "${1:-250}" | tr -cd '0-9')"; [ -n "$days" ] || days=250
  sec "GAP & GO (acciones EE. UU. que abren con hueco al alza) — backtest $days sesiones"
  timeout 3900 node scripts/forex-bot.cjs gap "$days" 2>&1 | grep -vE "ExperimentalWarning|trace-warnings|^\[ForexBot\] boot" | tail -60
}

do_pm_backtest() {
  local days; days="$(echo "${1:-250}" | tr -cd '0-9')"; [ -n "$days" ] || days=250
  sec "MOMENTO POR % DE SUBIDA (preapertura y primera hora) — backtest $days sesiones"
  GAP_MODE=pm timeout 3900 node scripts/forex-bot.cjs gap "$days" 2>&1 | grep -vE "ExperimentalWarning|trace-warnings|^\[ForexBot\] boot|HTTP 402" | tail -45
}

do_forex_forum40() {
  sec "40 ESTRATEGIAS (lista del propietario) — backtest con historia de OANDA"
  local tfs; tfs="$(echo "${1:-H1:H4:D1}" | tr -cd 'A-Z0-9:')"; [ -n "$tfs" ] || tfs="H1:H4:D1"
  timeout 3600 node scripts/forex-bot.cjs forum40 "$tfs" 2>&1 | grep -vE "ExperimentalWarning|trace-warnings|^\[ForexBot\] boot" | grep -vE "^\[F40\] .*ninguna" | tail -70
}

do_f40_exits() {
  sec "OANDA: salidas más rápidas para las combinaciones en real (mismo backtest, solo cambia la salida)"
  timeout 3600 node scripts/forex-bot.cjs f40exits 2>&1 | grep -vE "ExperimentalWarning|trace-warnings|^\[ForexBot\] boot|^\[salidas\] .*: actual" | tail -60
}

do_intraday_backtest() {
  local days; days="$(echo "${1:-300}" | tr -cd '0-9')"; [ -n "$days" ] || days=300
  sec "COMBINACIONES INTRADÍA (acciones EE. UU. 5 min + CFD de índices) — backtest $days días"
  timeout 3600 node scripts/forex-bot.cjs intraday "$days" 2>&1 | grep -vE "ExperimentalWarning|trace-warnings|^\[ForexBot\] boot" | tail -60
}

do_crypto40() {
  # ARG: DÍAS o DÍAS:MARCOS (p. ej. 365:M15 o 720:H1:H4)
  local days tfs; days="$(echo "${1:-720}" | cut -d: -f1 | tr -cd '0-9')"; [ -n "$days" ] || days=720
  tfs="$(echo "${1:-720:H1:H4}" | cut -s -d: -f2- | tr -cd 'A-Z0-9:')"; [ -n "$tfs" ] || tfs="H1:H4"
  sec "LISTA DE 40 EN KRAKEN FUTURES ($tfs, largos y cortos) — backtest $days días"
  timeout 3600 node scripts/forex-bot.cjs crypto40 "$days" "$tfs" 2>&1 | grep -vE "ExperimentalWarning|trace-warnings|^\[ForexBot\] boot" | tail -70
}

do_forex_playbook() {
  sec "FICHAS POR INSTRUMENTO (guía) — backtest con historia de OANDA"
  timeout 2400 node scripts/forex-bot.cjs playbook 2>&1 | grep -vE "ExperimentalWarning|trace-warnings" | tail -40
}

do_forex_methods() {
  sec "MÉTODOS PUBLICADOS (Raschke, Lien, Connors) — backtest con historia de OANDA"
  timeout 2400 node scripts/forex-bot.cjs methods 2>&1 | grep -vE "ExperimentalWarning|trace-warnings" | grep -vE "velas: .*fetch failed" | tail -45
}

do_forex_meanrev() {
  sec "RSI2 EN TENDENCIA (Connors) H1/H4 — backtest con historia de OANDA"
  timeout 2700 node scripts/forex-bot.cjs meanrev 2>&1 | grep -vE "ExperimentalWarning|trace-warnings|velas: " | grep -E "^\\||^#|Apta|Datos|\\[RSI2\\] .*(APTA|sin historia)|error" | tail -70
}

do_forex_ignition() {
  sec "IGNICIÓN DE MOMENTO + NOTICIAS (FX/CFD por MT5, cripto por Kraken) — backtest"
  timeout 3300 node scripts/forex-bot.cjs ignition 2>&1 | grep -vE "ExperimentalWarning|trace-warnings" | grep -E "APTA|noticias:|sin historia|error|^\\| " | tail -110
}

do_forex_bot() {
  sec "BOT FOREX"
  if ! pm2 describe forgeos-forex-bot >/dev/null 2>&1; then
    pm2 start ecosystem.config.js --only forgeos-forex-bot >/dev/null 2>&1 && pm2 save >/dev/null 2>&1 && echo "forgeos-forex-bot arrancado (primera vez)"
    sleep 40
  fi
  pm2 jlist 2>/dev/null | python3 -c '
import sys, json
for p in json.load(sys.stdin):
    if p.get("name") == "forgeos-forex-bot":
        e = p.get("pm2_env", {}); print("proceso:", e.get("status"), "reinicios:", e.get("restart_time"))'
  echo "modo: $(grep -E '^FOREX_BOT_MODE=' .env.local | cut -d= -f2 || true) (vacío = shadow) · OANDA: $(grep -qE '^OANDA_API_TOKEN=.+' .env.local && echo configurado || echo 'no configurado') · entorno: $(grep -E '^OANDA_ENV=' .env.local | cut -d= -f2)"
  echo "--- últimos ciclos"
  grep -hE "\[ForexBot\]" logs/forgeos-forex-bot-out.log 2>/dev/null | tail -6 | cut -c1-400
  echo "--- resumen diario"; grep -hE "\[Resumen\]" logs/forgeos-forex-bot-out.log logs/forgeos-forex-bot-error.log 2>/dev/null | tail -4 | cut -c1-200
  tail -5 logs/forgeos-forex-bot-error.log 2>/dev/null | cut -c1-300
  echo "--- operaciones"
  python3 - <<'PY'
import json
try:
    t = json.load(open(".forgeos/forex-bot/trades.json"))
except Exception:
    print("sin operaciones todavía"); raise SystemExit
real = [x for x in t if x.get("mode") != "shadow"]
sim = [x for x in t if x.get("mode") == "shadow"]
print("reales:", len(real), "· simuladas:", len(sim))
for x in real[-15:] + sim[-6:]:
    print(x.get("mode"), x.get("strategy"), x.get("instrument"), x.get("side"), x.get("lots") or x.get("units"), "abierta", (x.get("openedAt") or "")[:16], "entrada", x.get("entry"), "SL", round(x.get("stop", 0), 5), "TP", round(x.get("takeProfit", 0), 5),
          "| cierre", (x.get("closedAt") or "abierta")[:16], x.get("exitReason"), "P&L", x.get("pnl") if x.get("pnl") is None else round(x.get("pnl"), 2), "R", x.get("rMultiple") if x.get("rMultiple") is None else round(x.get("rMultiple"), 2))
PY
}

MT5_DIR=/root/mt5-config

mt5_key() { cat "$MT5_DIR/forgeos/bridge-key.txt" 2>/dev/null; }

do_mt5_setup() {
  sec "RECURSOS"
  df -h / | tail -1; free -m | sed -n '1,2p'
  sec "CONTENEDOR MT5"
  mkdir -p "$MT5_DIR/forgeos" && chmod 700 "$MT5_DIR" "$MT5_DIR/forgeos"
  if [ ! -s "$MT5_DIR/forgeos/bridge-key.txt" ]; then
    head -c 32 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 40 > "$MT5_DIR/forgeos/bridge-key.txt"; chmod 600 "$MT5_DIR/forgeos/bridge-key.txt"
  fi
  cp services/mt5-bridge/mt5_bridge.py "$MT5_DIR/forgeos/mt5_bridge.py"
  if ! docker inspect mt5 >/dev/null 2>&1; then
    docker pull -q gmag11/metatrader5_vnc:latest >/dev/null && echo "imagen descargada"
    local vncpass; vncpass="$(head -c 24 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 20)"
    echo "$vncpass" > "$MT5_DIR/forgeos/vnc-pass.txt"; chmod 600 "$MT5_DIR/forgeos/vnc-pass.txt"
    docker run -d --name mt5 --restart always \
      -e CUSTOM_USER=forgeos -e PASSWORD="$vncpass" \
      -p 127.0.0.1:3100:3000 -p 127.0.0.1:8004:8004 \
      -v "$MT5_DIR":/config gmag11/metatrader5_vnc:latest >/dev/null && echo "contenedor mt5 creado (solo accesible desde el propio servidor)"
  else
    docker start mt5 >/dev/null 2>&1; echo "contenedor mt5 ya existía"
  fi
  echo "esperando la primera instalación de MT5 + Python (hasta 15 min)…"
  local i
  for i in $(seq 1 90); do
    if docker exec mt5 sh -c 'ls /config/.wine/drive_c/Program\ Files/MetaTrader\ 5/terminal64.exe >/dev/null 2>&1 && find /config/.wine/drive_c -iname python.exe 2>/dev/null | grep -q .'; then
      echo "MT5 y Python instalados (tras $((i*10)) s)"; break
    fi
    sleep 10
  done
  docker logs --tail 15 mt5 2>&1 | cut -c1-200
  sec "ENTORNO"
  if ! grep -q '^MT5_BRIDGE_KEY=' .env.local; then echo "MT5_BRIDGE_KEY=$(mt5_key)" >> .env.local; echo "MT5_BRIDGE_KEY añadido a .env.local"; fi
  grep -q '^MT5_BRIDGE_URL=' .env.local || echo "MT5_BRIDGE_URL=http://127.0.0.1:8004" >> .env.local
  sec "PUENTE"
  if pm2 describe forgeos-mt5-bridge >/dev/null 2>&1; then pm2 restart forgeos-mt5-bridge >/dev/null; else pm2 start ecosystem.config.js --only forgeos-mt5-bridge >/dev/null; pm2 save >/dev/null 2>&1; fi
  sleep 20
  tail -5 logs/forgeos-mt5-bridge-out.log 2>/dev/null; tail -5 logs/forgeos-mt5-bridge-error.log 2>/dev/null
  echo "credenciales: $( [ -s "$MT5_DIR/forgeos/mt5-credentials.json" ] && echo guardadas || echo 'PENDIENTES (comando oculto)')"
}

do_mt5_shot() {
    docker exec mt5 sh -c 'xwd -root -silent -display :1' > /tmp/mt5.xwd 2>/dev/null
    if false; then :
    else python3 -c "import PIL" 2>/dev/null || pip3 install -q --break-system-packages pillow >/dev/null 2>&1
      python3 - <<'PY'
import struct
from PIL import Image
d = open("/tmp/mt5.xwd", "rb").read()
h = struct.unpack(">25I", d[:100])
hsize, w, ht, border, bpp, bpl, ncolors = h[0], h[4], h[5], h[7], h[11], h[12], h[19]
off = hsize + ncolors * 12
raw = d[off:off + bpl * ht]
mode = "BGRX" if border == 0 else "XRGB"
im = Image.frombytes("RGB", (w, ht), raw, "raw", mode, bpl)
im.thumbnail((1280, 1280)); im.save("/tmp/mt5.png")
PY
    fi
    echo "PNG-BEGIN"; base64 -w0 /tmp/mt5.png; echo; echo "PNG-END" 
}

do_mt5_status() {
  sec "MT5"
  docker ps --format '{{.Names}} {{.Status}}' | grep -E '^mt5 ' || echo "contenedor mt5 no está en marcha"
  pm2 jlist 2>/dev/null | python3 -c '
import sys, json
for p in json.load(sys.stdin):
    if p.get("name") == "forgeos-mt5-bridge": print("puente:", p["pm2_env"]["status"], "reinicios:", p["pm2_env"]["restart_time"])'
  # Sync bridge code + ownership (the Wine user inside the container must read /config/forgeos).
  if [ -d /root/mt5-config/forgeos ]; then
    local WU; WU="$(stat -c %u /root/mt5-config/.wine 2>/dev/null || echo 0)"
    if ! cmp -s services/mt5-bridge/mt5_bridge.py /root/mt5-config/forgeos/mt5_bridge.py; then
      cp services/mt5-bridge/mt5_bridge.py /root/mt5-config/forgeos/mt5_bridge.py; echo "puente actualizado"; MT5_RESTART=1
    fi
    if [ -n "$(find /root/mt5-config/forgeos ! -uid "$WU" 2>/dev/null | head -1)" ]; then
      chown -R "$WU" /root/mt5-config/forgeos; echo "permisos ajustados a uid $WU"; MT5_RESTART=1
    fi
    curl -s --max-time 10 http://127.0.0.1:8004/health >/dev/null 2>&1 || echo "puente sin respuesta (puede estar arrancando)"
    if [ "${MT5_RESTART:-0}" = 1 ] || [ "$(pm2 jlist 2>/dev/null | python3 -c 'import sys,json; print(next((p["pm2_env"]["status"] for p in json.load(sys.stdin) if p.get("name")=="forgeos-mt5-bridge"),""))')" != online ]; then
      pm2 restart forgeos-mt5-bridge --update-env >/dev/null 2>&1 || pm2 start ecosystem.config.js --only forgeos-mt5-bridge >/dev/null 2>&1
      echo "puente reiniciado; esperando 90 s…"; sleep 90
    fi
  fi
  echo "--- diagnóstico contenedor"
  docker exec mt5 sh -c 'ls -ld /config/.wine; ls "/config/.wine/drive_c/Program Files/MetaTrader 5/terminal64.exe" 2>&1; find /config/.wine/drive_c -iname python.exe 2>/dev/null | grep -vi scripts' 2>&1 | head -8
  docker exec mt5 sh -c 'ps -eo pid,etime,args | grep -iE "terminal64|python" | grep -v grep' 2>&1 | cut -c1-200 | head -6
  echo "--- logs del terminal"
  find /root/mt5-config/.wine/drive_c -path '*logs*' -name '2*.log' -mmin -180 2>/dev/null | head -4 | while IFS= read -r f; do
    echo "## ${f#/root/mt5-config/.wine/drive_c}"
    iconv -f UTF-16LE -t UTF-8 "$f" 2>/dev/null | tr -d '\r' | tail -15 | cut -c1-220
  done
  echo "--- herramientas X: $(docker exec mt5 sh -c 'for t in xwd import scrot xdotool wmctrl; do command -v $t >/dev/null && printf "%s " $t; done')"
  docker exec mt5 sh -c 'command -v wmctrl >/dev/null && DISPLAY=:1 wmctrl -l' 2>&1 | head -8
  : docker exec mt5 sh -c 'ls -t "/config/.wine/drive_c/Program Files/MetaTrader 5/logs/"*.log 2>/dev/null | head -1 | xargs -r -I{} sh -c "tail -15 \"{}\" | iconv -f UTF-16LE -t UTF-8 2>/dev/null || tail -15 \"{}\""' 2>&1 | tr -d '\000' | cut -c1-220 | tail -15
  local K; K="$(mt5_key)"
  for path in "/health" "/tradecheck" "/resolve?base=EUR_USD"; do
    echo "--- $path"; curl -s --max-time 90 "http://127.0.0.1:8004$path" -H "X-Bridge-Key: $K" | cut -c1-900; echo
  done
  local S; S="$(curl -s --max-time 30 "http://127.0.0.1:8004/resolve?base=EUR_USD" -H "X-Bridge-Key: $K" | python3 -c 'import sys,json; print(json.load(sys.stdin).get("symbol") or "")' 2>/dev/null)"
  if [ -n "$S" ]; then
    echo "--- /symbol $S"; curl -s --max-time 30 "http://127.0.0.1:8004/symbol?symbol=$S" -H "X-Bridge-Key: $K" | cut -c1-900; echo
    echo "--- velas M15 (últimas 2)"; curl -s --max-time 30 "http://127.0.0.1:8004/rates?symbol=$S&tf=M15&count=2" -H "X-Bridge-Key: $K" | cut -c1-400; echo
  fi
  tail -6 logs/forgeos-mt5-bridge-out.log 2>/dev/null | cut -c1-300; tail -6 logs/forgeos-mt5-bridge-error.log 2>/dev/null | cut -c1-300
}

do_patches() {
  git fetch -q origin
  local n; n=$(git rev-list --count --no-merges "origin/$BRANCH..HEAD")
  echo "commits del servidor no presentes en GitHub: $n"
  [ "$n" -gt 0 ] && git format-patch --stdout --no-merges "origin/$BRANCH..HEAD" -- . ':(exclude).env*' ':(exclude).forgeos'
}

case "$ACTION" in
  status) do_status ;;
  deploy) do_deploy ;;
  patches) do_patches ;;
  broker-proposals) do_broker_proposals 40 ;;
  diff) do_diff ;;
  align) do_align ;;
  readiness) do_readiness ;;
  trace) do_trace "$ARG" ;;
  cycle-trace) do_cycle_trace ;;
  install-twsapi) do_install_twsapi ;;
  fractional-on) do_fractional_on ;;
  fractional-off) do_fractional_off ;;
  unblock-eu) do_unblock_eu ;;
  orders) do_orders ;;
  futures) do_futures ;;
  set-flag) do_set_flag "$ARG" ;;
  gateway-info) do_gateway_info ;;
  gateway-check) do_gateway_check ;;
  gateway-upgrade) do_gateway_upgrade "$ARG" ;;
  gateway-rollback) do_gateway_rollback ;;
  gateway-persist)
    # 20/12: keep the gateway settings (and IBC's autorestart file) on a host volume, so the daily
    # 04:30 restart does not ask for the phone approval again. Same image; the previous container
    # stays stopped as ib-gateway-old for rollback.
    sec "IB GATEWAY: guardar sesión entre reinicios"
    img="$(docker inspect ib-gateway --format '{{.Config.Image}}')"
    envf="$(mktemp)"; chmod 600 "$envf"
    docker inspect ib-gateway --format '{{range .Config.Env}}{{println .}}{{end}}' \
      | grep -E '^(TWS_USERID|TWS_PASSWORD|TRADING_MODE|CUSTOM_CONFIG|READ_ONLY_API|TWOFA_|EXISTING_SESSION|AUTO_RESTART|RELOGIN|TIME_ZONE|TZ=|VNC_|JAVA_HEAP|TWS_ACCEPT_INCOMING|BYPASS_WARNING|ALLOW_BLIND|SAVE_TWS|TWS_COLD_RESTART)' > "$envf"
    echo "TWS_SETTINGS_PATH=/home/ibgateway/tws_settings" >> "$envf"
    mkdir -p /root/ib-tws-settings && chown 1000:1000 /root/ib-tws-settings 2>/dev/null
    ports="$(docker inspect ib-gateway --format '{{range $p, $b := .HostConfig.PortBindings}}{{range $b}}-p {{.HostIp}}{{if .HostIp}}:{{end}}{{.HostPort}}:{{$p}} {{end}}{{end}}' | sed 's#/tcp##g')"
    mounts="$(docker inspect ib-gateway --format '{{range .Mounts}}-v {{.Source}}:{{.Destination}} {{end}}')"
    echo "imagen: $img"; echo "puertos: $ports"; echo "volúmenes: $mounts -v /root/ib-tws-settings:/home/ibgateway/tws_settings"
    docker rm -f ib-gateway-old >/dev/null 2>&1
    docker stop ib-gateway >/dev/null && docker rename ib-gateway ib-gateway-old
    # shellcheck disable=SC2086
    if ! docker run -d --name ib-gateway --restart always --env-file "$envf" $ports $mounts -v /root/ib-tws-settings:/home/ibgateway/tws_settings "$img" >/dev/null; then
      rm -f "$envf"; echo "docker run falló → vuelvo al anterior"
      docker rm -f ib-gateway >/dev/null 2>&1; docker rename ib-gateway-old ib-gateway && docker start ib-gateway >/dev/null; exit 8
    fi
    rm -f "$envf"
    echo "contenedor nuevo arrancado — APRUEBA el aviso de IBKR en el móvil"
    ok=1
    for i in $(seq 1 30); do
      sleep 10
      if curl -s --max-time 5 http://localhost:8002/api/ibkr/status -H "X-Internal-API-Key: $API_KEY" | grep -q '"connected":true'; then echo "conectado tras $((i*10)) s"; ok=0; break; fi
      curl -s --max-time 8 -X POST http://localhost:8002/api/ibkr/reconnect -H "X-Internal-API-Key: $API_KEY" >/dev/null 2>&1
    done
    [ $ok -ne 0 ] && { echo "sin conexión en 5 min (el contenedor nuevo sigue esperando la aprobación; ib-gateway-old queda para volver atrás)"; docker logs --tail 15 ib-gateway 2>&1 | grep -viE 'password|userid' | grep IBC | cut -c1-200; }
    ls -la /root/ib-tws-settings | head
    true
    ;;
  ib-convert)
    # ARG = ACCOUNT:EUR (simulación) | ACCOUNT:EUR:REAL. One real conversion per day (marker file).
    IFS=':' read -r acct eur real <<< "$ARG"
    [ -n "$eur" ] || { echo "uso: ib-convert CUENTA:EUR[:REAL]"; exit 2; }
    ibc() { curl -s --max-time 90 "$@" -H "X-Internal-API-Key: $API_KEY" -H 'Content-Type: application/json'; }
    cash() { ibc http://localhost:8002/api/ibkr/account | A="$acct" python3 -c 'import json,os,sys; d=json.load(sys.stdin).get(os.environ["A"],{}); print({k:v.get("value") for k,v in d.items() if k.startswith("CashBalance") or k in ("AvailableFunds","NetLiquidation","TotalCashValue")})'; }
    sec "IB: saldo antes ($acct)"; cash
    px="$(node -e '
      const fs=require("fs"); const env={}; for (const l of fs.readFileSync(".env.local","utf8").split("\n")) { const m=/^(MT5_[A-Z_]+)=(.*)$/.exec(l); if (m) env[m[1]]=m[2].replace(/^["\x27]|["\x27]$/g,""); }
      const base=(env.MT5_BRIDGE_URL||"http://127.0.0.1:8004").replace(/\/$/,""); const h={"X-Bridge-Key":env.MT5_BRIDGE_KEY||""};
      (async()=>{ const r=await (await fetch(`${base}/resolve?base=EUR_USD`,{headers:h})).json();
        const a=(await (await fetch(`${base}/symbol?symbol=${encodeURIComponent(r.symbol)}`,{headers:h})).json()).bid;
        const k=Number(Object.values((await (await fetch("https://api.kraken.com/0/public/Ticker?pair=EURUSD")).json()).result)[0].b[0]);
        console.error("EUR/USD MT5",a,"Kraken",k); if (a>0.8 && Math.abs(a-k)/k<0.003) console.log(a); })().catch(e=>console.error(e.message));')"
    [ -n "$px" ] || { echo "sin precio de referencia fiable: no se hace nada"; exit 7; }
    wi=true; mark="/var/www/forgeos/.forgeos/ib-convert-$(date +%F)-$acct"
    if [ "$real" = REAL ]; then
      [ -f "$mark" ] && { echo "ya se hizo un cambio real hoy en $acct: no se repite"; exit 9; }
      wi=false; date -u > "$mark"
    fi
    sec "IB: vender $eur EUR → USD (simulación=$wi)"
    r="$(ibc -X POST http://localhost:8002/api/ibkr/convert-eur-usd -d "{\"account\":\"$acct\",\"eur\":$eur,\"what_if\":$wi,\"ref_bid\":$px}")"; echo "$r"
    if [ "$wi" = false ] && ! echo "$r" | grep -q '"status":"Filled"'; then echo "NO confirmado como ejecutado: revisar saldo antes de repetir"; fi
    sleep 6; sec "IB: saldo después"; cash
    true
    ;;
  fx-specs)
    # Read-only: broker contract data + current risk limits (ARG = symbols separated by '.')
    sec "OANDA: límites de riesgo"
    grep -E "^(FOREX_BOT_[A-Z_]*(RISK|POS|LOSS|LEVERAGE)[A-Z_]*|FX_[A-Z_]+)=" .env.local
    sec "KRAKEN: límites"
    grep -E "^(FUTURES_[A-Z_]+|CRYPTO_LIVE_[A-Z_]+|CRYPTO_MAX[A-Z_]*)=" .env.local | grep -viE "key|secret"
    sec "OANDA: contratos"
    node -e '
      const fs=require("fs"); const env={}; for (const l of fs.readFileSync(".env.local","utf8").split("\n")) { const m=/^(MT5_[A-Z_]+)=(.*)$/.exec(l); if (m) env[m[1]]=m[2].replace(/^["\x27]|["\x27]$/g,""); }
      const base=(env.MT5_BRIDGE_URL||"http://127.0.0.1:8004").replace(/\/$/,""); const h={"X-Bridge-Key":env.MT5_BRIDGE_KEY||""};
      (async()=>{ for (const s of (process.argv[1]||"DE30.US100.USD_JPY.GOLD").split(".")) { try {
        const r=await (await fetch(`${base}/resolve?base=${encodeURIComponent(s)}`,{headers:h})).json();
        const i=await (await fetch(`${base}/symbol?symbol=${encodeURIComponent(r.symbol)}`,{headers:h})).json(); console.log(s, JSON.stringify(i).slice(0,700)); } catch(e){ console.log(s,"error",e.message);} } })();
    ' "$ARG"
    true
    ;;
  gateway-restart-log)
    # Read-only: launcher.log around a daily restart (ARG = YYYYMMDD), no credentials
    f="/root/ib-tws-settings/launcher.${ARG:-20261221}.log"; [ -f "$f" ] || f=/root/ib-tws-settings/launcher.log
    sec "LAUNCHER $f 04:29:55–04:32"
    grep -a "DISCONNECT_AUTHORIZATION_FAILED" "$f" | grep -aoE "reason=[A-Z_]+|systemMessage=[^]]{0,300}|cause=[^,]{0,120}" | sort | uniq -c | head
    grep -aE "04:(29:5|3[01])" "$f" | grep -avE "GSTAT|Gstat" | grep -aviE "password|userid|username|user=|token" | grep -aE "WARN|ERROR|ialog|ogin|uth|onnect|essage|xpir|ompet|utorestart|oft" | cut -c1-230 | head -70
    true
    ;;
  gateway-restart)
    # Cold restart: IB sends ONE phone approval. Waits up to 8 min without restarting again.
    sec "IB GATEWAY: reinicio (aprobar el aviso en el móvil)"
    up=$(( $(date +%s) - $(date -d "$(docker inspect ib-gateway --format '{{.State.StartedAt}}')" +%s) ))
    if [ "$up" -lt 600 ]; then echo "ya se reinició hace $up s: no se repite"
    else docker restart ib-gateway >/dev/null && echo "reiniciado $(date -u +%H:%M:%S) UTC"; fi
    ok=""
    for i in $(seq 1 48); do
      sleep 10
      curl -s --max-time 8 -X POST http://localhost:8002/api/ibkr/reconnect -H "X-Internal-API-Key: $API_KEY" >/dev/null 2>&1
      if curl -s --max-time 5 http://localhost:8002/api/ibkr/status -H "X-Internal-API-Key: $API_KEY" | grep -qE '"connected": ?true'; then ok=1; echo "CONECTADO tras $((i*10)) s"; break; fi
    done
    [ -n "$ok" ] || echo "SIN CONEXIÓN en 8 min"
    docker logs --since 10m ib-gateway 2>&1 | grep " IBC: " | grep -iE "Second Factor|Login (has|attempt)|detected dialog|re-login|exit" | cut -c1-170 | tail -14
    true
    ;;
  gateway-diag)
    # Read-only: why the IB Gateway does not finish logging in (no credentials printed)
    sec "CONTENEDOR"
    docker inspect ib-gateway --format 'estado={{.State.Status}} reinicios={{.RestartCount}} inicio={{.State.StartedAt}} salud={{if .State.Health}}{{.State.Health.Status}}{{end}} politica={{.HostConfig.RestartPolicy.Name}}' 2>&1
    docker inspect ib-gateway --format '{{range .Config.Env}}{{println .}}{{end}}' | grep -E '^(TWOFA|EXISTING_SESSION|RELOGIN|AUTO_RESTART|TRADING_MODE|READ_ONLY|TIME_ZONE|TWS_ACCEPT|BYPASS)' 
    sec "EVENTOS IBC (últimas 3000 líneas)"
    docker logs ib-gateway 2>&1 | grep -viE 'password|userid|socat' | tail -400 | grep -iE "second factor|2fa|authenticat|login|logged|session|existing|exit|restart|shutdown|error|failed|timeout|challenge|dialog|frame entitled: [A-Z]" | grep -vE "Lost focus|Deactivated|Activated|Focused" | cut -c1-200 | tail -60
    sec "ARRANQUES DEL CONTENEDOR"
    docker logs ib-gateway 2>&1 | grep -iE "Starting IBC|IBC version|ibcstart|Starting Gateway|Running GATEWAY" | cut -c1-160 | tail -10
    sec "HISTORIAL DE CONEXIÓN DEL BROKER (pm2 ibkr-broker)"
    pm2 logs ibkr-broker --lines 20000 --nostream 2>&1 | grep -iE "connected|disconnect|reconnect|login|2fa|1100|1101|1102|2110|logged" | grep -viE "password" | awk '{print substr($0,1,200)}' | tail -25
    sec "LAUNCHER.LOG tras el último reinicio diario (sin credenciales)"
    ls -la --time-style=+%F_%H:%M /root/ib-tws-settings | cut -c1-150 | head -20
    grep -aiE "error|fail|dialog|expired|autorestart|authenticat|login|disconnect|reject|soft token|message" /root/ib-tws-settings/launcher.log 2>/dev/null | grep -aviE "password|userid|username|token=" | tail -40 | cut -c1-230
    sec "VENTANAS ABIERTAS AHORA"
    docker exec ib-gateway sh -c 'for d in 1 0 99; do DISPLAY=:$d xwininfo -root -tree 2>/dev/null | grep -E "\"" | head -15; done' 2>&1 | cut -c1-160
    sec "VOLÚMENES DEL CONTENEDOR"
    docker inspect ib-gateway --format '{{range .Mounts}}{{.Source}} -> {{.Destination}}{{println}}{{end}}'
    true
    ;;
  gateway-logs) do_gateway_logs ;;
  protect) do_protect "$ARG" ;;
  telegram-stats) do_telegram_stats ;;
  trades-review) do_trades_review "$ARG" ;;
  gap-backtest) do_gap_backtest "$ARG" ;;
  pm-backtest) do_pm_backtest "$ARG" ;;
  forex-forum40) do_forex_forum40 "$ARG" ;;
  intraday-backtest) do_intraday_backtest "$ARG" ;;
  crypto40) do_crypto40 "$ARG" ;;
  f40-exits) do_f40_exits ;;
  ib-fills)
    # Read-only: IB fills (broker + monitor logs) to rebuild what each closed stock trade made.
    sec "IBKR: ejecuciones en los logs (compras y ventas)"
    for app in ibkr-broker forgeos; do
      pm2 logs "$app" --lines 60000 --nostream 2>&1 | grep -iE "execDetails|Filled|filled|exec_id|avgFillPrice|stop (hit|tocado)|STOP_LOSS|TAKE_PROFIT|SELL .*(filled|ejecut)|cerrad" | grep -viE "HYDC legacy|PreSubmitted" | grep -iE "SELL|venta|stop|take|cerrad|BUY" | cut -c1-240 | tail -60
    done
    sec "IBKR: diario local de operaciones de acciones (si existe)"
    for f in /var/www/forgeos/.forgeos/stocks-journal.json /var/www/forgeos/.forgeos/positions.json /var/www/forgeos/.forgeos/trades.json; do [ -f "$f" ] && { echo "--- $f"; tail -c 6000 "$f"; echo; }; done
    ls -t /var/www/forgeos/.forgeos | head -40
    ;;
  fmp-usage)
    # Read-only: is Financial Modeling Prep still configured / called? (no key value is printed)
    sec "FMP: configuración (solo si existe, nunca el valor)"
    for k in FMP_API_KEY FMP_DISABLED EODHD_API_KEY FINNHUB_API_KEY; do
      if grep -qE "^$k=.+" .env.local 2>/dev/null; then echo "$k: definido$( [ "$k" = FMP_DISABLED ] && echo " = $(grep -E "^$k=" .env.local | cut -d= -f2)")"; else echo "$k: no definido"; fi
    done
    sec "FMP: actividad en los logs de PM2 (últimas 40000 líneas por app)"
    for app in $(pm2 jlist 2>/dev/null | python3 -c "import json,sys; print(' '.join(a['name'] for a in json.load(sys.stdin)))"); do
      n=$(pm2 logs "$app" --lines 40000 --nostream 2>&1 | grep -ciE "\[FMP\]|financialmodelingprep|fmp-quote")
      echo "$app: $n líneas con FMP"
    done
    sec "FMP: últimas líneas"
    pm2 logs --lines 40000 --nostream 2>&1 | grep -iE "\[FMP\]|financialmodelingprep" | tail -15 | cut -c1-220
    ;;
  live-scorecard)
    # Read-only: real-money result of every strategy (forex + crypto), with its shadow twin for comparison.
    sec "Resultado real por estrategia (desde ARG días, por defecto 45)"
    DAYS="${ARG:-45}" python3 - <<'PY'
import json, os, datetime as dt
days = int(os.environ.get("DAYS") or 45)
since = dt.datetime.utcnow() - dt.timedelta(days=days)
def ts(x):
    try: return dt.datetime.fromisoformat(str(x).replace("Z","+00:00")).replace(tzinfo=None)
    except Exception: return None
def table(title, rows):
    print("\n## " + title)
    print("estrategia | ops | ganadas | neto € | suma R | PF | últimas 8 R | racha pérdidas | sombra: ops / suma R")
    for k, v in sorted(rows.items(), key=lambda x: x[1]["eur"]):
        rs = v["r"]; g = sum(x for x in rs if x > 0); l = -sum(x for x in rs if x < 0)
        pf = (g / l) if l > 0 else 99
        streak = 0
        for x in reversed(rs):
            if x < 0: streak += 1
            else: break
        sh = v.get("sh", [])
        print("%s | %d | %d | %.2f | %.2f | %.2f | %.2f | %d | %d / %.2f" % (k, len(rs), sum(1 for x in rs if x > 0), v["eur"], sum(rs), pf, sum(rs[-8:]), streak, len(sh), sum(sh)))
# forex
T = json.load(open(".forgeos/forex-bot/trades.json")) if os.path.exists(".forgeos/forex-bot/trades.json") else []
if isinstance(T, dict): T = T.get("trades", [])
fx = {}
for t in sorted(T, key=lambda t: str(t.get("closedAt") or "")):
    c = ts(t.get("closedAt"))
    if not c or c < since or t.get("rMultiple") is None: continue
    k = "%s %s" % (t.get("strategy"), t.get("instrument"))
    d = fx.setdefault(k, {"r": [], "eur": 0.0, "sh": []})
    if t.get("mode") == "shadow": d["sh"].append(float(t["rMultiple"]))
    else: d["r"].append(float(t["rMultiple"])); d["eur"] += float(t.get("pnl") or 0)
table("OANDA (real)", {k: v for k, v in fx.items() if v["r"]})
# crypto
cr = {}
p = ".forgeos/journal/crypto-trades.jsonl"
rows = []
if os.path.exists(p):
    for l in open(p):
        try: rows.append(json.loads(l))
        except Exception: pass
for r in sorted(rows, key=lambda r: str(r.get("closedAt") or r.get("at") or "")):
    if not r.get("exitReason") or r.get("exitReason") == "ENTRY_NOT_FILLED": continue
    a = ts(r.get("at"))
    if not a or a < since: continue
    n = r.get("netPnlEur")
    if n is None: continue
    k = "%s %s" % (r.get("strategy"), r.get("positionSide") or r.get("side"))
    d = cr.setdefault(k, {"r": [], "eur": 0.0, "sh": []})
    rr = r.get("rMultiple")
    if rr is None:
        risk = r.get("riskEur") or 0
        rr = (n / risk) if risk else (1.0 if n > 0 else -1.0)
    if r.get("shadow"): d["sh"].append(float(rr))
    else: d["r"].append(float(rr)); d["eur"] += float(n)
table("Kraken (real)", {k: v for k, v in cr.items() if v["r"]})
PY
    ;;
  live-stats)
    # Read-only: real vs simulated results per strategy (OANDA + Kraken futures), last ARG days (default 30).
    DAYS="${ARG:-30}" python3 - <<'PY'
import json, os, collections, datetime
days = int(os.environ.get("DAYS") or 30)
cut = (datetime.datetime.utcnow() - datetime.timedelta(days=days)).isoformat()
R = "/var/www/forgeos/.forgeos"
def table(title, rows):
    print("\n=== %s (últimos %d días) ===" % (title, days))
    print("modo|estrategia|ops|ganadas|neto|R_total|R_medio")
    for (mode, k), v in sorted(rows.items(), key=lambda x: (x[0][0], x[1][2])):
        n, w, p, r = v
        print("%s|%s|%d|%d|%.2f|%.2f|%.3f" % (mode, k, n, w, p, r, r / n if n else 0))
try:
    T = json.load(open(R + "/forex-bot/trades.json"))
    T = T.get("trades", T) if isinstance(T, dict) else T
    agg = collections.defaultdict(lambda: [0, 0, 0.0, 0.0])
    for t in T:
        if not t.get("closedAt") or t["closedAt"] < cut: continue
        mode = "REAL" if t.get("mode") != "shadow" else "sim"
        a = agg[(mode, t.get("strategy", "?"))]
        p = float(t.get("pnl") or 0); r = float(t.get("rMultiple") or 0)
        a[0] += 1; a[1] += r > 0; a[2] += p; a[3] += r
    table("OANDA", agg)
except Exception as e:
    print("OANDA error", e)
try:
    last = {}
    for line in open(R + "/journal/crypto-trades.jsonl"):
        try: t = json.loads(line)
        except Exception: continue
        if t.get("venue") != "futures": continue
        key = t.get("signalKey") or (t.get("at"), t.get("strategy"), t.get("pair"))
        last[str(key)] = t
    agg = collections.defaultdict(lambda: [0, 0, 0.0, 0.0])
    for t in last.values():
        if t.get("open") or t.get("netPnlEur") is None or (t.get("at") or "") < cut: continue
        if t.get("exitReason") == "ENTRY_NOT_FILLED": continue
        mode = "sim" if t.get("shadow") else "REAL"
        side = "short" if (t.get("positionSide") == "short" or t.get("side") == "SELL") else "long"
        a = agg[(mode, "%s_%s" % (t.get("strategy"), side))]
        p = float(t["netPnlEur"]); r = float(t.get("rMultiple") or 0)
        a[0] += 1; a[1] += p > 0; a[2] += p; a[3] += r
    table("KRAKEN futuros", agg)
except Exception as e:
    print("KRAKEN error", e)
PY
    ;;
  kraken-journal-fix)
    # Owner 14/12: rewrite the net P&L of past REAL Kraken Futures closes with what the exchange booked
    # (account log fills + fees). Backup kept next to the journal.
    sec "KRAKEN: corregir diario con el registro de la cuenta"
    timeout 600 node scripts/forex-bot.cjs kledger 2026-10-01 rows 2>/dev/null | grep "^F|" > /tmp/kraken-fills.txt
    echo "ejecuciones: $(wc -l < /tmp/kraken-fills.txt)"
    [ -s /tmp/kraken-fills.txt ] || { echo "sin ejecuciones — no se toca nada"; exit 0; }
    pm2 stop forgeos-crypto-engine >/dev/null 2>&1
    python3 - <<'PY'
import json, collections, datetime as dt, shutil, urllib.request
J = "/var/www/forgeos/.forgeos/journal/crypto-trades.jsonl"
shutil.copy(J, J + ".bak-20261214")
try:
    fx = float(json.load(urllib.request.urlopen("https://api.kraken.com/0/public/Ticker?pair=EURUSD", timeout=15))["result"]["ZEURZUSD"]["c"][0])
except Exception:
    fx = 1.16
g = collections.defaultdict(lambda: [0.0, 0.0])
for l in open("/tmp/kraken-fills.txt"):
    _, d, c, p, fee, px, info = l.rstrip("\n").split("|")
    a = g[(d, c.lower(), px)]
    if abs(float(p)) > abs(a[0]): a[0] = float(p)
    a[1] += float(fee)
fills = [(dt.datetime.fromisoformat(k[0].replace("Z", "+00:00")), k[1], v[0], v[1]) for k, v in g.items()]
lines = open(J).read().split("\n")
rows = []
for i, l in enumerate(lines):
    if not l.strip(): continue
    try: t = json.loads(l)
    except Exception: continue
    if t.get("venue") != "futures" or t.get("shadow") or not t.get("exitReason") or t.get("exitReason") == "ENTRY_NOT_FILLED" or t.get("netPnlEur") is None: continue
    end = dt.datetime.fromisoformat(t["at"].replace("Z", "+00:00"))
    start = end - dt.timedelta(milliseconds=float(t.get("durationMs") or 0))
    base = (t.get("pfSymbol") or "").lower() or ("pf_" + {"XBT": "xbt", "XDG": "doge"}.get(t["pair"][:-3], t["pair"][:-3].lower()) + "usd")
    rows.append({"i": i, "t": t, "c": base, "a": start, "b": end, "pnl": 0.0, "fee": 0.0, "n": 0})
un = 0
for when, c, p, fee in fills:
    cand = [x for x in rows if x["c"] == c and x["a"] - dt.timedelta(minutes=3) <= when <= x["b"] + dt.timedelta(minutes=15)]
    if not cand: un += 1; continue
    x = min(cand, key=lambda x: abs((when - x["b"]).total_seconds())); x["pnl"] += p; x["fee"] += fee; x["n"] += 1
fixed = 0; before = after = 0.0
for x in rows:
    t = x["t"]; before += float(t["netPnlEur"])
    if x["n"] == 0:
        after += float(t["netPnlEur"]); continue
    new = (x["pnl"] - x["fee"]) / fx
    old = float(t["netPnlEur"])
    if t.get("rMultiple") not in (None, 0) and old not in (0,):
        t["rMultiple"] = float(t["rMultiple"]) * new / old if abs(old) > 1e-6 else t["rMultiple"]
    t["estimatedNetPnlEur"] = old
    t["netPnlEur"] = new
    t["feesEur"] = x["fee"] / fx
    t["grossPnlEur"] = x["pnl"] / fx
    t["netSource"] = "exchange"
    lines[x["i"]] = json.dumps(t)
    fixed += 1; after += new
open(J + ".tmp", "w").write("\n".join(lines))
import os; os.replace(J + ".tmp", J)
print("EURUSD %.4f · cierres reales: %d · corregidos: %d · ejecuciones sin operación: %d" % (fx, len(rows), fixed, un))
print("neto del diario: antes %.2f € → ahora %.2f €" % (before, after))
PY
    pm2 start forgeos-crypto-engine >/dev/null 2>&1 && echo "forgeos-crypto-engine arrancado"
    ;;
  fx-trend-filter)
    # Read-only backtest (owner 14/12): higher-timeframe trend filter on the 40-list combinations
    sec "OANDA: filtro de tendencia (backtest)"
    timeout 3600 node scripts/forex-bot.cjs trendfilter "${ARG:-2026-10-23}" 2>&1 | grep -E "^(C|S)\||^#|marco|error"
    ;;
  walkforward)
    # Owner 17/12: out-of-sample validation, runs in the background (ARG = fx | crypto)
    m="${ARG:-fx}"; m=$(echo "$m" | tr 'A-Z' 'a-z')
    nohup node scripts/forex-bot.cjs walkforward "$m" > "/var/www/forgeos/.forgeos/walkforward-$m.log" 2>&1 &
    echo "walkforward $m lanzado (pid $!) — leer con walkforward-report $m"
    ;;
  walkforward-report)
    m="${ARG:-fx}"; m=$(echo "$m" | tr 'A-Z' 'a-z')
    sec "WALK-FORWARD $m"
    f="/var/www/forgeos/.forgeos/walkforward-$m.log"
    pgrep -f "forex-bot.cjs walkforward $m" >/dev/null && echo "EN CURSO ($(grep -c '^#' "$f" 2>/dev/null) bloques)" || echo "TERMINADO"
    grep '^#' "$f" 2>/dev/null | tail -4; ls -la --time-style=+%H:%M "$f" | awk '{print "log modificado", $6}'; date -u +"ahora %H:%M UTC"
    grep -E "^(S|P)\||error" "$f" 2>/dev/null || true
    [ -f "/var/www/forgeos/.forgeos/walkforward-$m.json" ] && M="$m" python3 - <<'PY'
import json, os, collections
j = json.load(open("/var/www/forgeos/.forgeos/walkforward-%s.json" % os.environ["M"]))
fam = collections.defaultdict(list)
for r in j["rows"]:
    fam[(r["rule"], r["tf"], r["variant"])].append(r)
out = []
for k, rs in fam.items():
    o = [r for r in rs if r["oos"]["trades"] >= 8]
    if len(o) < 3: continue
    n = sum(r["oos"]["trades"] for r in o); tot = sum(r["oos"]["totalR"] for r in o)
    ni = sum(r["is"]["trades"] for r in o); toti = sum(r["is"]["totalR"] for r in o)
    st = sum(r["oos"]["stress"] * r["oos"]["trades"] for r in o)
    pos = sum(1 for r in o if r["oos"]["meanR"] > 0)
    out.append((tot / n if n else 0, k, len(o), pos, n, toti / ni if ni else 0, st / n if n else 0))
out.sort(reverse=True)
print("F|familia (regla, marco, variante)|instrumentos|positivos fuera|ops fuera|R medio fuera|R medio dentro|R medio fuera con costes x1.5")
for m_, k, ni, pos, n, mi, st in out[:30]:
    print("F|%s %s %s|%d|%d|%d|%.3f|%.3f|%.3f" % (k[0], k[1], k[2], ni, pos, n, m_, mi, st))
print("F|... peores")
for m_, k, ni, pos, n, mi, st in out[-8:]:
    print("F|%s %s %s|%d|%d|%d|%.3f|%.3f|%.3f" % (k[0], k[1], k[2], ni, pos, n, m_, mi, st))
PY
    true
    ;;
  walkforward-select)
    # Owner 17/12: pick the strategies that survived out of sample. ARG = fx|crypto, or FX:APPLY / CRYPTO:APPLY to apply.
    A="${ARG:-fx}"; m=$(echo "${A%%:*}" | tr 'A-Z' 'a-z'); apply=""; [ "${A#*:}" = "APPLY" ] && apply=1
    sec "SELECCIÓN walk-forward $m $( [ -n "$apply" ] && echo '(APLICADA)' || echo '(solo propuesta)')"
    M="$m" APPLY="$apply" python3 - <<'PY'
import json, os, collections, shutil
m = os.environ["M"]; apply = bool(os.environ.get("APPLY"))
R = "/var/www/forgeos/.forgeos"
j = json.load(open(f"{R}/walkforward-{m}.json"))
variant = "tendencia" if m == "fx" else "base"
fam = collections.defaultdict(list)
for r in j["rows"]:
    if r["variant"] == variant and r["tf"] in ("H1", "H4", "D1"):
        fam[(r["rule"], r["tf"])].append(r)
good = []
for k, rs in fam.items():
    o = [r for r in rs if r["oos"]["trades"] >= 8]
    if len(o) < 3: continue
    n = sum(r["oos"]["trades"] for r in o); ni = sum(r["is"]["trades"] for r in o)
    oos = sum(r["oos"]["totalR"] for r in o) / n; ins = sum(r["is"]["totalR"] for r in o) / ni if ni else 0
    st = sum(r["oos"]["stress"] * r["oos"]["trades"] for r in o) / n
    share = sum(1 for r in o if r["oos"]["meanR"] > 0) / len(o)
    ok = ins > 0 and oos >= 0.05 and st > 0.02 and share >= 0.6
    print("FAM|%s %s|instr %d|positivos fuera %.0f%%|R dentro %.3f|R fuera %.3f|estrés %.3f|%s" % (k[0], k[1], len(o), share * 100, ins, oos, st, "ELEGIDA" if ok else "-"))
    if ok: good.append(k)
cands = []
for k in good:
    for r in fam[k]:
        # instrument chosen with in-sample data only; out-of-sample must not be negative
        if r["is"]["trades"] >= (20 if r["tf"] == "D1" else 30) and r["is"]["meanR"] > 0.03 and r["oos"]["trades"] >= 8 and r["oos"]["meanR"] > 0 and r["oos"]["stress"] > 0:
            cands.append(r)
cands.sort(key=lambda r: -(r["is"]["meanR"] * r["is"]["trades"] ** 0.5))
cap = 10
sel, per = [], collections.Counter()
for r in cands:
    if per[r["instrument"]] >= 1: continue
    sel.append(r); per[r["instrument"]] += 1
    if len(sel) >= cap: break
for r in sel:
    print("SEL|%s|%s|%s|dentro %dop %.3fR|fuera %dop %.3fR PF %.2f estrés %.3f" % (r["rule"], r["instrument"], r["tf"], r["is"]["trades"], r["is"]["meanR"], r["oos"]["trades"], r["oos"]["meanR"], r["oos"]["pf"], r["oos"]["stress"]))
if m == "fx":
    try:
        lk = {(r["rule"], r["instrument"], r["tf"]) for r in json.load(open(f"{R}/forex-bot/forum40-latest.json"))["results"] if r.get("locked")}
        for r in j["rows"]:
            if (r["rule"], r["instrument"], r["tf"]) in lk and r["variant"] == variant:
                print("LOCK|%s %s %s|dentro %dop %.3fR|fuera %dop %.3fR estrés %.3f" % (r["rule"], r["instrument"], r["tf"], r["is"]["trades"], r["is"]["meanR"], r["oos"]["trades"], r["oos"]["meanR"], r["oos"]["stress"]))
    except Exception as e:
        print("LOCK|error", e)
if m == "fx" and not sel:
    # no family has an out-of-sample edge: keep only the combinations already in real that held up
    # after the cut (≥35 trades, ≥0.07 R and ≥0.05 R with costs ×1.5)
    lk = {(r["rule"], r["instrument"], r["tf"]) for r in json.load(open(f"{R}/forex-bot/forum40-latest.json"))["results"] if r.get("locked")}
    sel = [r for r in j["rows"] if r["variant"] == variant and (r["rule"], r["instrument"], r["tf"]) in lk and r["oos"]["trades"] >= 35 and r["oos"]["meanR"] >= 0.07 and r["oos"]["stress"] >= 0.05]
    for r in sel: print("SEL|%s|%s|%s|(ya en real) fuera %dop %.3fR estrés %.3f" % (r["rule"], r["instrument"], r["tf"], r["oos"]["trades"], r["oos"]["meanR"], r["oos"]["stress"]))
if not apply:
    raise SystemExit(0)
if m == "fx":
    p = f"{R}/forex-bot/forum40-latest.json"; shutil.copy(p, p + ".bak-wf")
    f40 = json.load(open(p)); ids = []
    want = {(r["rule"], r["instrument"], r["tf"]) for r in sel}
    for r in f40["results"]:
        if (r["rule"], r["instrument"], r["tf"]) in want:
            r["liveEligible"] = True; r["locked"] = True; ids.append(r["id"])
    json.dump(f40, open(p, "w"), indent=2)
    json.dump({"generatedAt": j["generatedAt"], "cut": j["cut"], "ids": ids}, open(f"{R}/forex-bot/wf-selected.json", "w"), indent=2)
    print("APLICADO: %d estrategias con permiso de real (el resto en simulación): %s" % (len(ids), ", ".join(ids)))
else:
    p = f"{R}/crypto-forum40-latest.json"; shutil.copy(p, p + ".bak-wf")
    c = json.load(open(p)); have = set()
    for r in c["results"]:
        key = (r["rule"], r["instrument"].upper(), r["tf"])
        r["locked"] = False
        if key in {(x["rule"], x["instrument"].upper(), x["tf"]) for x in sel}:
            r["locked"] = True; r["liveEligible"] = True; have.add(key)
    for x in sel:
        key = (x["rule"], x["instrument"].upper(), x["tf"])
        if key not in have:
            c["results"].append({"id": "%s_%s_%s" % key, "rule": x["rule"], "name": x["rule"], "instrument": x["instrument"], "tf": x["tf"], "liveEligible": True, "locked": True, "all": {"trades": x["oos"]["trades"], "meanR": x["oos"]["meanR"], "pf": x["oos"]["pf"], "winRate": 0, "totalR": x["oos"]["totalR"]}, "firstHalf": {"meanR": x["oos"]["h1"]}, "secondHalf": {"meanR": x["oos"]["h2"]}, "stressed": {"meanR": x["oos"]["stress"]}})
    json.dump(c, open(p, "w"), indent=2)
    print("APLICADO en Kraken (simulación mientras FUTURES_SHADOW_MODE=true): %d" % len(sel))
PY
    ;;
  kraken-ledger)
    # Read-only: Kraken Futures account log (realized P&L, fees, funding) since ARG (YYYY-MM-DD)
    sec "KRAKEN: registro de la cuenta"
    A="${ARG:-2026-10-01}"; timeout 600 node scripts/forex-bot.cjs kledger "${A%%:*}" "$( [ "${A#*:}" != "$A" ] && echo rows )" 2>&1 | grep -vE "ExperimentalWarning|trace-warnings"
    ;;
  trade-study)
    # Read-only (owner 14/12): OANDA configuration + every trade with MFE/MAE, Kraken futures trades.
    sec "OANDA (estudio)"
    timeout 2400 node scripts/forex-bot.cjs study "${ARG:-90}" 2>&1 | grep -E "^(CFG|T)\|"
    sec "KRAKEN (estudio)"
    DAYS="${ARG:-90}" python3 - <<'PY'
import json, os, datetime
days = int(os.environ.get("DAYS") or 90)
cut = (datetime.datetime.utcnow() - datetime.timedelta(days=days)).isoformat()
last = {}
for line in open("/var/www/forgeos/.forgeos/journal/crypto-trades.jsonl"):
    try: t = json.loads(line)
    except Exception: continue
    if t.get("venue") != "futures": continue
    last[str(t.get("signalKey") or (t.get("at"), t.get("strategy"), t.get("pair")))] = t
for t in sorted(last.values(), key=lambda x: x.get("at") or ""):
    if t.get("open") or t.get("netPnlEur") is None: continue
    if t.get("shadow") and (t.get("at") or "") < cut: continue
    side = t.get("positionSide") or ("short" if t.get("side") == "SELL" else "long")
    f = lambda k: "" if t.get(k) is None else t.get(k)
    print("K|%s|%s|%s|%s|%s|%s|%s|%s|%s|%s|%s|%s|%s|%s|%s|%s" % ("sim" if t.get("shadow") else "REAL", t.get("strategy"), t.get("pair"), side, t.get("at"), f("entry"), f("stopLoss"), f("takeProfit"), f("exit"), f("exitReason"), f("netPnlEur"), f("rMultiple"), f("mfePct"), f("maePct"), f("durationMs"), f("regime")))
PY
    sec "KRAKEN configuración"
    grep -E "^(FUTURES_LIVE_STRATEGIES|FUTURES_EXTRA_DISABLED|FUTURES_MAX_SAME_SIDE|FUTURES_LEVERAGE)=" .env.local 2>/dev/null
    python3 -c "
import json
j=json.load(open('/var/www/forgeos/.forgeos/crypto-forum40-latest.json'))
for r in j['results']:
    if r.get('locked') and r.get('liveEligible'): print('C40|%s|%s|%s|%s' % (r['rule'], r['instrument'], r['tf'], r.get('name','')))
"
    ;;
  forex-forum40-lock-all)
    # Owner order: every passing row of ONE timeframe → real (ARG = M30, or CM30 for Kraken).
    # Rows of other timeframes are not touched; rows of this timeframe that do not pass are unlocked.
    TFONLY="${ARG:-M30}" python3 - <<'PY'
import json, os
arg = os.environ["TFONLY"].upper()
crypto = arg.startswith("C") and arg[1:2] in ("M", "H")
tf = arg[1:] if crypto else arg
p = "/var/www/forgeos/.forgeos/crypto-forum40-latest.json" if crypto else "/var/www/forgeos/.forgeos/forex-bot/forum40-latest.json"
j = json.load(open(p))
n = 0
for r in j["results"]:
    if r["tf"] != tf:
        continue
    r["locked"] = bool(r.get("liveEligible"))
    if r["locked"]:
        n += 1
        print("REAL:", r["id"], "ops=%d media=%.3fR" % (r["all"]["trades"], r["all"]["meanR"]))
json.dump(j, open(p, "w"), indent=2)
print("bloqueadas en %s %s: %d" % ("Kraken" if crypto else "OANDA", tf, n))
print("total en real:", sum(1 for r in j["results"] if r.get("locked")))
PY
    ;;
  forex-forum40-preview)
    # Read-only: every passing row of a timeframe (ARG = M30, or CM30 for Kraken) and whether it
    # also meets the robust lock filter. Changes nothing.
    TFONLY="${ARG:-M30}" python3 - <<'PY'
import json, os
arg = os.environ["TFONLY"].upper()
crypto = arg.startswith("C") and arg[1:2] in ("M", "H")
tf = arg[1:] if crypto else arg
p = "/var/www/forgeos/.forgeos/crypto-forum40-latest.json" if crypto else "/var/www/forgeos/.forgeos/forex-bot/forum40-latest.json"
R = json.load(open(p))["results"]
mt = 100 if crypto else 120
rows = [r for r in R if r["tf"] == tf]
ok = sorted([r for r in rows if r.get("liveEligible")], key=lambda r: -r["all"]["meanR"])
print("pruebas %s: %d · aptas: %d (%.1f%%)" % (tf, len(rows), len(ok), 100.0 * len(ok) / max(1, len(rows))))
for r in ok:
    a = r["all"]
    rob = a["trades"] >= mt and min(r["firstHalf"]["meanR"], r["secondHalf"]["meanR"]) >= 0.05 and r["stressed"]["meanR"] >= 0.08
    print("%s %-34s ops=%4d acierto=%2.0f%% PF=%.2f media=%.3fR mitades=%.3f/%.3f estres=%.3f" % ("ROBUSTA" if rob else "  -    ", r["id"], a["trades"], a["winRate"]*100, a["pf"], a["meanR"], r["firstHalf"]["meanR"], r["secondHalf"]["meanR"], r["stressed"]["meanR"]))
PY
    ;;
  forex-forum40-lock-best)
    # Robust subset of the 40-list: ≥120 trades, both halves ≥ +0.05R, ≥ +0.08R with 1.5× spread,
    # best per instrument, at most 8 → real money (locked). Everything else stays in shadow.
    TFONLY="$ARG" python3 - <<'PY'
import json, os
only = (os.environ.get("TFONLY") or "").upper()
p = "/var/www/forgeos/.forgeos/forex-bot/forum40-latest.json"
j = json.load(open(p))
cand = [r for r in j["results"] if r.get("liveEligible") and r["all"]["trades"] >= 120 and (not only or r["tf"] == only)
        and min(r["firstHalf"]["meanR"], r["secondHalf"]["meanR"]) >= 0.05 and r["stressed"]["meanR"] >= 0.08]
best = {}
for r in sorted(cand, key=lambda r: -r["all"]["meanR"]):
    best.setdefault(r["instrument"], r)
pick = sorted(best.values(), key=lambda r: -r["all"]["meanR"])[:8]
ids = {r["id"] for r in pick}
for r in j["results"]:
    if only and r["tf"] != only:
        continue  # other timeframes keep their confirmation
    r["locked"] = r["id"] in ids
json.dump(j, open(p, "w"), indent=2)
print("candidatas robustas:", len(cand))
for r in pick:
    a = r["all"]
    print("REAL: %-28s ops=%4d acierto=%2.0f%% PF=%.2f media=%.3fR mitades=%.3f/%.3f spread1.5=%.3f  %s" % (r["id"], a["trades"], a["winRate"]*100, a["pf"], a["meanR"], r["firstHalf"]["meanR"], r["secondHalf"]["meanR"], r["stressed"]["meanR"], r["name"]))
PY
    ;;
  ib-hist-check)
    # How long IBKR takes to answer historical / price requests for a US stock (ARG = ticker).
    T="${ARG:-JNJ}"
    for q in "duration=10%20D&barSize=1%20hour&bar=1%20hour" "duration=5%20D&barSize=5%20mins&bar=5%20mins" "duration=1%20Y&barSize=1%20day&bar=1%20day"; do
      s0=$(date +%s.%N)
      out=$(curl -s --max-time 60 "http://localhost:8002/api/ibkr/historical?symbol=$T&$q&exchange=SMART&currency=USD&secType=STK&useRTH=0" -H "X-Internal-API-Key: $API_KEY")
      s1=$(date +%s.%N)
      echo "$q → $(echo "$s1 - $s0" | bc) s · $(echo "$out" | python3 -c 'import sys,json
try:
  b=json.load(sys.stdin).get("bars") or []; print(len(b),"velas; últimas:", b[-2:])
except Exception as e: print("sin JSON", e)' 2>&1 | head -c 400)"
    done
    s0=$(date +%s.%N); out=$(curl -s --max-time 60 "http://localhost:8002/api/ibkr/market-data?symbol=$T&exchange=SMART&currency=USD&secType=STK" -H "X-Internal-API-Key: $API_KEY"); s1=$(date +%s.%N)
    echo "market-data → $(echo "$s1 - $s0" | bc) s · $(echo "$out" | head -c 200)"
    pm2 logs ibkr-broker --lines 3000 --nostream 2>&1 | grep -E "Error|error|162|354|10167|pacing" | tail -8 | cut -c1-220
    ;;
  stocks-day)
    # Why IB did or did not trade: signals, rejections and skips over the last ~250k log lines.
    sec "ACCIONES: señales y motivos (logs de forgeos)"
    L=/tmp/forgeos-stocks-day.log
    ls -1tr /root/.pm2/logs/forgeos-out*.log* 2>/dev/null | tail -4 | while read f; do case "$f" in *.gz) zcat "$f";; *) cat "$f";; esac; done > $L
    ls -la /root/.pm2/logs/ | grep forgeos-out | tail -5
    echo "desde: $(grep -m1 -oE '20[0-9]{2}-[0-9]{2}-[0-9]{2}T[0-9:]+' $L)  hasta: $(tail -n 2000 $L | grep -oE '20[0-9]{2}-[0-9]{2}-[0-9]{2}T[0-9:]+' | tail -1)"
    echo "--- ciclos de acciones con universo > 0:"; cat $L | grep -c "Cycle/stocks\] ✅"
    echo "--- tickers evaluados (ProStrategy ... evaluadas):"; cat $L | grep -c "ninguna señal"
    echo "--- señales BUY/SELL:"; cat $L | grep -E "\[Signal\] [A-Z.]+ (BUY|SELL) agents" | sed -E 's/.*\[Signal\] ([A-Z.]+) (BUY|SELL).*conf=([0-9]+%).*/\1 \2 \3/' | sort | uniq -c | sort -rn | head -30
    echo "--- qué pasó con ellas:"; cat $L | grep -E "\[AutoExecute\] [A-Z.]+ (→ skip|BLOCKED|→ EJECUTADO|→ orden enviada)|RECHAZADO|REJECTED_RISK|skip \(coste\)|capital insuficiente|No trading permissions|Live IBKR submit blocked" | sed -E 's/[0-9]+\|forgeos \| //' | sed -E 's/\$[0-9.]+/$X/g; s/€[0-9.]+/€X/g; s/[0-9]+\.[0-9]+%/N%/g' | cut -c1-150 | sort | uniq -c | sort -rn | head -40
    echo "--- estrategias que más rechazan (motivo HOLD):"; cat $L | grep -oE "skip \([^)]*\)|Ya subió|no comprar en pico|ninguna señal \([A-Z_]+\)" | sort | uniq -c | sort -rn | head -15
    ;;
  crypto40-lock-best)
    # Kraken: robust subset of the 40-list → real (≥100 ops, both halves ≥ +0.05R, ≥ +0.08R with costs ×1.5,
    # best per contract, at most 6).
    TFONLY="$ARG" python3 - <<'PY'
import json, os
only = (os.environ.get("TFONLY") or "").upper()
p = "/var/www/forgeos/.forgeos/crypto-forum40-latest.json"
j = json.load(open(p))
cand = [r for r in j["results"] if r.get("liveEligible") and r["all"]["trades"] >= 100 and (not only or r["tf"] == only)
        and min(r["firstHalf"]["meanR"], r["secondHalf"]["meanR"]) >= 0.05 and r["stressed"]["meanR"] >= 0.08]
best = {}
for r in sorted(cand, key=lambda r: -r["all"]["meanR"]):
    best.setdefault(r["instrument"], r)
pick = sorted(best.values(), key=lambda r: -r["all"]["meanR"])[:6]
ids = {r["id"] for r in pick}
for r in j["results"]:
    if only and r["tf"] != only:
        continue
    r["locked"] = r["id"] in ids
json.dump(j, open(p, "w"), indent=2)
print("candidatas robustas:", len(cand))
for r in pick:
    a = r["all"]
    print("REAL: C40_%s_%s %-10s ops=%4d acierto=%2.0f%% PF=%.2f media=%.3fR mitades=%.3f/%.3f costes1.5=%.3f  %s" % (r["rule"], r["tf"], r["instrument"], a["trades"], a["winRate"]*100, a["pf"], a["meanR"], r["firstHalf"]["meanR"], r["secondHalf"]["meanR"], r["stressed"]["meanR"], r["name"]))
PY
    ;;
  forex-forum40-why)
    # Why rules fail, by pair group (ARG = timeframe, default M15): trades / costs / one half / no edge.
    TFONLY="${ARG:-M15}" python3 - <<'PY'
import json, os, collections
arg = os.environ["TFONLY"].upper()
crypto = arg.startswith("C")  # e.g. CM15 / CH1 → Kraken results
tf = arg[1:] if crypto else arg
j = json.load(open("/var/www/forgeos/.forgeos/crypto-forum40-latest.json" if crypto else "/var/www/forgeos/.forgeos/forex-bot/forum40-latest.json"))
R = [r for r in j["results"] if r["tf"] == tf]
G = {"principales": {"EUR_USD","GBP_USD","USD_JPY","AUD_USD","USD_CAD","USD_CHF","NZD_USD"},
     "cruces yen": {"EUR_JPY","GBP_JPY","AUD_JPY","CAD_JPY","CHF_JPY","NZD_JPY"},
     "cruces euro/libra": {"EUR_GBP","EUR_CHF","EUR_AUD","EUR_CAD","GBP_CHF","GBP_AUD"},
     "materias primas": {"AUD_NZD","AUD_CAD"}, "oro": {"GOLD"}, "índices": {"US500","US100","DE30"},
     "BTC/ETH": {"PF_XBTUSD","PF_ETHUSD"}, "alts grandes": {"PF_SOLUSD","PF_XRPUSD","PF_ADAUSD","PF_LINKUSD","PF_DOGEUSD","PF_LTCUSD"},
     "alts": {"PF_AVAXUSD","PF_DOTUSD","PF_SUIUSD","PF_NEARUSD"}}
grp = lambda inst: next((k for k, v in G.items() if inst in v), "otros")
def why(r):
    a = r["all"]
    if r.get("liveEligible"): return "APTA"
    if a["trades"] < 60: return "pocas ops"
    gross_pos = a["meanR"] > 0
    halves = r["firstHalf"]["meanR"] > 0 and r["secondHalf"]["meanR"] > 0
    if gross_pos and not halves: return "solo una mitad"
    if gross_pos and r["stressed"]["meanR"] <= 0: return "frágil a costes"
    if gross_pos: return "gana poco (PF<1.15)"
    return "pierde"
print("%-22s %-18s %4s %5s %6s %6s  %s" % ("regla", "grupo", "n", "ops", "PF", "mediaR", "motivo dominante"))
by = collections.defaultdict(list)
for r in R: by[(r["rule"], grp(r["instrument"]))].append(r)
for (rule, g), rs in sorted(by.items()):
    ops = sum(r["all"]["trades"] for r in rs)
    gp = sum(max(r["all"]["meanR"], 0) * r["all"]["trades"] for r in rs)
    mean = sum(r["all"]["meanR"] * r["all"]["trades"] for r in rs) / ops if ops else 0
    pfm = sorted(r["all"]["pf"] for r in rs)[len(rs)//2]
    reasons = collections.Counter(why(r) for r in rs)
    best = max(rs, key=lambda r: r["all"]["meanR"])
    print("%-22s %-18s %4d %5d %6.2f %6.3f  %s | mejor: %s %.3fR (%d ops)" % (rule, g, len(rs), ops, pfm, mean, ", ".join("%s×%d" % kv for kv in reasons.most_common()), best["instrument"], best["all"]["meanR"], best["all"]["trades"]))
PY
    ;;
  forex-forum40-report)
    python3 - <<'PY'
import json, collections
j = json.load(open("/var/www/forgeos/.forgeos/forex-bot/forum40-latest.json"))
R = j["results"]
ok = [r for r in R if r.get("liveEligible")]
print("pruebas:", len(R), "aptas:", len(ok), "bloqueadas:", sum(1 for r in R if r.get("locked")))
by = collections.defaultdict(list)
for r in R: by[r["rule"]].append(r)
for rule, rs in sorted(by.items()):
    p = [r for r in rs if r.get("liveEligible")]
    tested = [r for r in rs if r["all"]["trades"] >= 60]
    pos = sum(1 for r in tested if r["all"]["meanR"] > 0)
    print("%-18s pruebas>=60ops %3d  media>0 %3d  aptas %2d  %s" % (rule, len(tested), pos, len(p), ", ".join("%s %s" % (r["instrument"], r["tf"]) for r in p)))
inst = collections.Counter(r["instrument"] for r in ok)
print("aptas por instrumento:", dict(inst.most_common()))
PY
    ;;
  screenshot) do_screenshot "$ARG" ;;
  signals) do_signals ;;
  forex-backtest) do_forex_backtest "$ARG" ;;
  forex-bot) do_forex_bot ;;
  forex-optimize) do_forex_optimize "$ARG" ;;
  forex-playbook) do_forex_playbook ;;
  forex-methods) do_forex_methods ;;
  forex-meanrev) do_forex_meanrev ;;
  forex-ignition) do_forex_ignition ;;
  forex-unlock)
    # Back to simulation (no real orders) for a strategy id or a pair's per-pair strategy (ARG).
    ID="$ARG" python3 - <<'PY'
import json, os
want = os.environ["ID"].upper()
d = "/var/www/forgeos/.forgeos/forex-bot"
hit = False
for name, key in (("meanrev-latest.json", "results"), ("methods-latest.json", "results"), ("playbook-latest.json", "results"), ("pair-strategies.json", "choices"), ("forum40-latest.json", "results")):
    p = os.path.join(d, name)
    if not os.path.exists(p):
        continue
    j = json.load(open(p))
    for r in j.get(key, []):
        ids = {str(r.get("id", "")).upper(), str(r.get("instrument", "")).upper(), str((r.get("spec") or {}).get("id", "")).upper()}
        if want in ids and r.get("locked"):
            r["locked"] = False; hit = True
            print("a simulación:", r.get("id") or r.get("instrument"), "·", r.get("name") or r.get("description"))
    json.dump(j, open(p, "w"), indent=2)
if not hit:
    print("sin cambios para", want)
PY
    ;;
  telegram-summary)
    sec "RESUMEN DEL DÍA → TELEGRAM"
    timeout 300 node scripts/forex-bot.cjs summary 2>&1 | grep -vE "ExperimentalWarning|trace-warnings|^\[ForexBot\] boot" | tail -40 ;;
  forex-lock)
    # Owner confirmation: lock a validated strategy so it may trade real money (ARG = strategy id).
    ID="$ARG" python3 - <<'PY'
import json, os, glob
want = os.environ["ID"].upper()
d = "/var/www/forgeos/.forgeos/forex-bot"
hit = False
for name in ("meanrev-latest.json", "methods-latest.json", "playbook-latest.json", "forum40-latest.json"):
    p = os.path.join(d, name)
    if not os.path.exists(p):
        continue
    j = json.load(open(p))
    for r in j.get("results", []):
        if r.get("id", "").upper() == want:
            if not r.get("liveEligible"):
                print("NO: %s no pasó la validación (%s)" % (r["id"], r.get("reason")))
            else:
                r["locked"] = True; hit = True
                print("confirmada para real: %s (%s)" % (r["id"], r.get("name")))
    json.dump(j, open(p, "w"), indent=2)
# Per-pair strategies (pair-strategies.json): ARG = instrument (EUR_USD) or the spec id.
p = os.path.join(d, "pair-strategies.json")
if os.path.exists(p):
    j = json.load(open(p))
    for c in j.get("choices", []):
        ids = {str(c.get("instrument", "")).upper(), str((c.get("spec") or {}).get("id", "")).upper()}
        if want in ids:
            if not c.get("spec") or not c.get("liveEligible"):
                print("NO: %s no pasó la validación (%s)" % (c.get("instrument"), c.get("reason")))
            else:
                c["locked"] = True; hit = True
                print("confirmada para real: %s → %s" % (c["instrument"], c.get("description")))
    json.dump(j, open(p, "w"), indent=2)
if not hit:
    print("sin cambios para %s" % want)
PY
    ;;
  mt5-setup) do_mt5_setup ;;
  mt5-status) do_mt5_status ;;
  mt5-wine9)
    # MT5 recent builds show "A debugger has been found" under Wine ≥10: pin Wine 9.0 inside the container.
    pm2 stop forgeos-mt5-bridge >/dev/null 2>&1; pkill -f mt5_bridge.py; pkill -f terminal64.exe; sleep 2; pkill -9 -f terminal64.exe
    docker exec mt5 sh -c '. /etc/os-release; echo "$PRETTY_NAME"; apt-get update -qq >/dev/null 2>&1; apt-cache madison winehq-stable | head -5'
    docker exec mt5 sh -c 'dpkg -l | grep -i wine | awk "{print \$2, \$3}"; ls /etc/apt/sources.list.d/; cat /etc/apt/sources.list.d/* 2>/dev/null | head -5; apt-cache madison wine wine64 winehq-devel winehq-staging 2>/dev/null | head -12'
    V="$(docker exec mt5 sh -c 'apt-cache madison winehq-stable | awk "{print \$3}" | grep "^9\.0" | head -1')"
    echo "versión 9.0 disponible: ${V:-ninguna}"
    if [ -z "$V" ]; then
      echo "instalando Wine 9.0 desde el pool de WineHQ…"
      docker exec mt5 sh -c 'set -e; cd /tmp; P=https://dl.winehq.org/wine-builds/debian/pool/main/w/wine; V=9.0.0.0~bookworm-1
        for f in wine-stable-amd64_${V}_amd64 wine-stable-i386_${V}_i386 wine-stable_${V}_amd64 winehq-stable_${V}_amd64; do
          curl -sSfLo "$f.deb" "$P/$f.deb" || { echo "no se pudo descargar $f"; exit 1; }; done
        DEBIAN_FRONTEND=noninteractive dpkg -i wine-stable-amd64_*.deb wine-stable-i386_*.deb wine-stable_*.deb winehq-stable_*.deb 2>&1 | tail -3
        apt-mark hold winehq-stable wine-stable wine-stable-amd64 wine-stable-i386 >/dev/null; wine --version' 2>&1 | tail -6
    fi
    if [ -n "$V" ]; then
      docker exec mt5 sh -c "DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --allow-downgrades winehq-stable=$V wine-stable=$V wine-stable-amd64=$V wine-stable-i386=$V >/tmp/wine9.log 2>&1; tail -3 /tmp/wine9.log; apt-mark hold winehq-stable wine-stable wine-stable-amd64 wine-stable-i386 >/dev/null"
      docker exec mt5 wine --version
    fi
    # Update the prefix for the new Wine without the Mono/Gecko install dialogs (they block the terminal).
    WU="$(stat -c %u /root/mt5-config/.wine)"
    docker exec -u "$WU" -e HOME=/config -e WINEPREFIX=/config/.wine -e DISPLAY=:1 mt5 sh -c 'wineserver -k 2>/dev/null; WINEDLLOVERRIDES="mscoree=d;mshtml=d" wineboot -u >/dev/null 2>&1; wineserver -w; echo "prefijo actualizado"'
    pm2 restart forgeos-mt5-bridge >/dev/null 2>&1; echo "puente reiniciado" ;;
  mt5-wine-staging)
    # MetaQuotes forum: wine-staging ≥11.3 + Windows 11 mode carries a patch for the false "debugger found".
    pm2 stop forgeos-mt5-bridge >/dev/null 2>&1; pkill -f mt5_bridge.py; pkill -f terminal64.exe; sleep 2; pkill -9 -f terminal64.exe
    docker exec mt5 sh -c '
      set -e; cd /tmp; P=https://dl.winehq.org/wine-builds/debian/pool/main/w/wine-staging
      V=$(curl -sSf "$P/" | grep -o "wine-staging_[0-9.]*~bookworm-[0-9]*_amd64.deb" | sed "s/wine-staging_//; s/_amd64.deb//" | sort -V | tail -1)
      echo "wine-staging disponible: $V"; [ -n "$V" ]
      for f in wine-staging-amd64_${V}_amd64 wine-staging-i386_${V}_i386 wine-staging_${V}_amd64 winehq-staging_${V}_amd64; do
        curl -sSfLo "$f.deb" "$P/$f.deb"; done
      apt-mark unhold winehq-stable wine-stable wine-stable-amd64 wine-stable-i386 >/dev/null 2>&1 || true
      dpkg -r winehq-stable wine-stable wine-stable-amd64 wine-stable-i386:i386 >/dev/null 2>&1 || true
      apt-get update -qq >/dev/null 2>&1 || true
      DEBIAN_FRONTEND=noninteractive apt-get install -y -qq ./wine-staging-amd64_*.deb ./wine-staging-i386_*.deb ./wine-staging_*.deb ./winehq-staging_*.deb 2>&1 | tail -3
      wine --version' 2>&1 | tail -8
    WU="$(stat -c %u /root/mt5-config/.wine)"
    docker exec -u "$WU" -e HOME=/config -e WINEPREFIX=/config/.wine -e DISPLAY=:1 -e "WINEDLLOVERRIDES=mscoree=d;mshtml=d" mt5 sh -c '
      wineserver -k 2>/dev/null; wineboot -u >/dev/null 2>&1; wineserver -w
      wine winecfg /v win11 >/dev/null 2>&1; wineserver -w
      echo "versión Windows: $(wine reg query "HKLM\Software\Microsoft\Windows NT\CurrentVersion" /v CurrentBuild 2>/dev/null | grep -o "[0-9]\{5\}")"'
    pm2 restart forgeos-mt5-bridge >/dev/null 2>&1; echo "puente reiniciado" ;;
  mt5-oanda)
    # Install OANDA TMS' own MT5 build (ships OANDA's server list, so the terminal can reach OANDATMS-MT5).
    pm2 stop forgeos-mt5-bridge >/dev/null 2>&1; pkill -f mt5_bridge.py; pkill -f terminal64.exe; sleep 2; pkill -9 -f terminal64.exe
    WU="$(stat -c %u /root/mt5-config/.wine)"
    URL="$(curl -sSL -A 'Mozilla/5.0' https://www.oanda.com/eu-en/download 2>/dev/null | grep -oE 'https://download\.mql5\.com/cdn/web/[^"'"'"' ]+5setup\.exe[^"'"'"' ]*' | head -1)"
    [ -z "$URL" ] && URL="$(curl -sSL -A 'Mozilla/5.0' https://www.oanda.com/eu-en/trading/platforms/metatrader-5/ 2>/dev/null | grep -oE 'https://download\.mql5\.com/cdn/web/[^"'"'"' ]+5setup\.exe[^"'"'"' ]*' | head -1)"
    echo "instalador OANDA: ${URL:-no encontrado}"
    if [ -n "$URL" ]; then
      docker exec -u "$WU" -e HOME=/config -e WINEPREFIX=/config/.wine -e DISPLAY=:1 -e WINEDEBUG=-all -e "WINEDLLOVERRIDES=mscoree=d;mshtml=d" mt5 sh -c "
        cd /tmp && curl -sSLo oanda5setup.exe '$URL' && ls -la oanda5setup.exe && timeout 600 wine oanda5setup.exe /auto; sleep 20
        find /config/.wine/drive_c -iname terminal64.exe | grep -v '/MetaTrader 5/terminal64'; 
        find /config/.wine/drive_c -iname servers.dat -newer /tmp/oanda5setup.exe 2>/dev/null | head -3"
      pkill -f terminal64.exe
    fi
    pm2 restart forgeos-mt5-bridge >/dev/null 2>&1; echo "puente reiniciado" ;;
  mt5-stop)
    pm2 stop forgeos-mt5-bridge >/dev/null 2>&1; pkill -f mt5_bridge.py; pkill -f terminal64.exe; sleep 2; pkill -9 -f terminal64.exe
    echo "puente y terminal MT5 parados (sin reintentos de login)" ;;
  disk-usage)
    df -h / | tail -1
    du -xh --max-depth=3 / 2>/dev/null | sort -rh | head -30
    ;;
  disk-clean)
    # Frees space: backtest download caches (rebuildable), rotated PM2 logs, journald, apt and npm caches.
    df -h / | tail -1
    prune_state_copies
    rm -rf /var/www/forgeos/.forgeos/cache/gap /var/www/forgeos/.forgeos/cache/intraday
    find /root/.pm2/logs -name "*__*.log" -mtime +2 -delete 2>/dev/null
    find /root/.pm2/logs /var/www/forgeos/logs -name "*.log" -size +200M -exec truncate -s 50M {} \; 2>/dev/null
    journalctl --vacuum-size=200M >/dev/null 2>&1; apt-get clean >/dev/null 2>&1; rm -rf /root/.npm/_cacache 2>/dev/null
    docker exec mt5 sh -c 'rm -rf /tmp/* 2>/dev/null; true'
    find /tmp -maxdepth 1 -name "*.xwd" -delete 2>/dev/null
    df -h / | tail -1
    ;;
  mt5-diag)
    WU="$(stat -c %u /root/mt5-config/.wine)"
    echo "--- disco/memoria host"; df -h / /root 2>/dev/null | tail -2; free -m | head -3
    echo "--- disco contenedor"; docker exec mt5 sh -c 'df -h /config /tmp 2>/dev/null | tail -2'
    echo "--- python en wine"; docker exec -u "$WU" -e HOME=/config -e WINEPREFIX=/config/.wine -e WINEDEBUG=err+all mt5 sh -c 'timeout 90 wine "C:\\Python312-64\\python.exe" -c "import sys, MetaTrader5; print(sys.version, MetaTrader5.__version__)" 2>&1 | tail -8'
    echo "--- procesos"; docker exec mt5 sh -c 'ps -eo pid,etime,args | grep -iE "wine|\.exe" | grep -v grep | head -12'
    ;;
  mt5-container-restart)
    # Last resort: restart the whole MT5 container (fresh Wine + display), then the bridge.
    pm2 stop forgeos-mt5-bridge >/dev/null 2>&1; pkill -f mt5_bridge.py
    docker restart mt5 >/dev/null && echo "contenedor mt5 reiniciado"
    sleep 45
    pm2 restart forgeos-mt5-bridge --update-env >/dev/null && echo "puente reiniciado; esperando 5 min…"
    sleep 300
    K="$(mt5_key)"; curl -s --max-time 30 http://127.0.0.1:8004/tradecheck -H "X-Bridge-Key: $K"; echo
    pm2 logs forgeos-mt5-bridge --lines 15 --nostream 2>&1 | tail -10 | cut -c1-200
    ;;
  mt5-wine-reset)
    # Hard reset of the Wine session (05/11: a crashed taskkill.exe dialog + dead wineserver kept the
    # terminal from starting): stop the bridge, kill every Wine process and the wineserver, restart.
    pm2 stop forgeos-mt5-bridge >/dev/null 2>&1; pkill -f mt5_bridge.py; pkill -f terminal64.exe
    WU="$(stat -c %u /root/mt5-config/.wine)"
    docker exec -u "$WU" -e HOME=/config -e WINEPREFIX=/config/.wine mt5 sh -c 'wineserver -k 2>/dev/null; sleep 3; wineserver -k 2>/dev/null; true'
    docker exec mt5 sh -c 'pkill -9 -f "winedbg|taskkill|start.exe|terminal64|python.exe|wineserver|winedevice|services.exe|plugplay|explorer.exe" 2>/dev/null; true'
    sleep 5
    docker exec mt5 sh -c 'ps -eo pid,etime,args | grep -iE "wine|\.exe" | grep -v grep | head -10'
    pm2 restart forgeos-mt5-bridge --update-env >/dev/null && echo "puente reiniciado tras limpiar Wine; esperando 4 min…"
    sleep 240
    K="$(mt5_key)"; curl -s --max-time 30 http://127.0.0.1:8004/tradecheck -H "X-Bridge-Key: $K"; echo
    ;;
  mt5-webview)
    # MT5 dialogs (login, risk warning) are WebView2 pages: install the Edge WebView2 runtime + xdotool.
    WU="$(stat -c %u /root/mt5-config/.wine)"
    docker exec mt5 sh -c 'command -v xdotool >/dev/null || (apt-get update -qq >/dev/null 2>&1; DEBIAN_FRONTEND=noninteractive apt-get install -y -qq xdotool >/dev/null 2>&1); command -v xdotool && echo "xdotool ok"'
    docker exec -u "$WU" -e HOME=/config -e WINEPREFIX=/config/.wine -e DISPLAY=:1 -e WINEDEBUG=-all mt5 sh -c '
      cd /tmp && curl -sSLo wv2.exe "https://go.microsoft.com/fwlink/?linkid=2124701" && ls -la wv2.exe &&
      timeout 900 wine wv2.exe /silent /install; echo "instalador WebView2 terminado: $?"
      find /config/.wine/drive_c -maxdepth 6 -iname msedgewebview2.exe 2>/dev/null | head -2'
    pm2 restart forgeos-mt5-bridge >/dev/null 2>&1; echo "puente reiniciado (el terminal se reabre)" ;;
  mt5-ui)
    # Drive the MT5 window: ARG like CLICK:500:300-TAB-ENTER-SPACE-ESC-WAIT (then a screenshot).
    for step in $(echo "$ARG" | tr '-' ' '); do
      case "$step" in
        CLICK:*) xy="${step#CLICK:}"; docker exec mt5 sh -c "DISPLAY=:1 xdotool mousemove ${xy%%:*} ${xy##*:} click 1" ;;
        DCLICK:*) xy="${step#DCLICK:}"; docker exec mt5 sh -c "DISPLAY=:1 xdotool mousemove ${xy%%:*} ${xy##*:} click --repeat 2 1" ;;
        TAB) docker exec mt5 sh -c 'DISPLAY=:1 xdotool key Tab' ;;
        ENTER) docker exec mt5 sh -c 'DISPLAY=:1 xdotool key Return' ;;
        SPACE) docker exec mt5 sh -c 'DISPLAY=:1 xdotool key space' ;;
        ESC) docker exec mt5 sh -c 'DISPLAY=:1 xdotool key Escape' ;;
        WAIT) sleep 5 ;;
        *) echo "paso desconocido: $step" ;;
      esac
      sleep 1
    done
    sleep 3
    docker exec mt5 sh -c 'DISPLAY=:1 xdotool search --onlyvisible --name . getwindowname %@ 2>/dev/null' | sort -u | head -12
    do_mt5_shot ;;
  mt5-shot) do_mt5_shot ;;
  mt5-test-order)
    # Real end-to-end test requested by the owner: BUY 0.01 EURUSD with SL/TP 20 pips, then close it.
    K="$(mt5_key)"; B=http://127.0.0.1:8004
    S="$(curl -s --max-time 30 "$B/resolve?base=EUR_USD" -H "X-Bridge-Key: $K" | python3 -c 'import sys,json; print(json.load(sys.stdin).get("symbol") or "")')"
    Q="$(curl -s --max-time 30 "$B/symbol?symbol=$S" -H "X-Bridge-Key: $K")"
    echo "símbolo: $S"; echo "$Q" | python3 -c 'import sys,json; d=json.load(sys.stdin); print("bid/ask:", d["bid"], d["ask"], "spread:", round((d["ask"]-d["bid"])/d["point"]/10,1), "pips")'
    echo "--- comprobación en seco"; curl -s --max-time 30 "$B/tradecheck" -H "X-Bridge-Key: $K"; echo
    BODY="$(echo "$Q" | python3 -c 'import sys,json; d=json.load(sys.stdin); a=d["ask"]; p=d["point"]; print(json.dumps({"symbol":d["symbol"],"side":"long","volume":0.01,"sl":round(a-200*p,d["digits"]),"tp":round(a+200*p,d["digits"]),"comment":"forgeos test"}))')"
    echo "--- orden: $BODY"
    R="$(curl -s --max-time 60 -X POST "$B/order" -H "X-Bridge-Key: $K" -H 'Content-Type: application/json' -d "$BODY")"; echo "$R"
    T="$(echo "$R" | python3 -c 'import sys,json; print(json.load(sys.stdin).get("order") or "")' 2>/dev/null)"
    if [ -n "$T" ]; then
      sleep 5
      echo "--- posición abierta"; curl -s --max-time 30 "$B/positions" -H "X-Bridge-Key: $K" | python3 -c "import sys,json; [print(p) for p in json.load(sys.stdin) if str(p['ticket'])=='$T']"
      echo "--- cierre"; curl -s --max-time 60 -X POST "$B/close" -H "X-Bridge-Key: $K" -H 'Content-Type: application/json' -d "{\"ticket\": $T}"; echo
      sleep 3
      echo "--- resultado"; curl -s --max-time 30 "$B/closed?ticket=$T" -H "X-Bridge-Key: $K"; echo
    fi ;;
  cancel-order) do_cancel_order "$ARG" ;;
  update-script)
    git fetch -q origin && git show "origin/$BRANCH:deploy/remote/forgeos-remote.sh" > /tmp/forgeos-remote.new \
      && bash -n /tmp/forgeos-remote.new && install -m 700 /tmp/forgeos-remote.new /usr/local/bin/forgeos-remote \
      && echo "script remoto actualizado a $(git log -1 --format=%h "origin/$BRANCH")" ;;
  *) echo "Acción no permitida: '$ACTION' (status | deploy | patches | broker-proposals | diff | align | readiness | update-script | trace TICKER | cycle-trace)"; exit 2 ;;
esac
