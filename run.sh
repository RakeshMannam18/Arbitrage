#!/usr/bin/env bash
# =============================================================================
# run.sh — Arbitrage bot startup script for Ubuntu
# =============================================================================
# Usage:
#   ./run.sh              → runs 'execute' command (default)
#   ./run.sh scan         → one-shot spread scan
#   ./run.sh watch        → live WebSocket spread watch
#   ./run.sh execute      → scan + execute with risk checks
#
# First-time setup:
#   chmod +x run.sh
#   ./run.sh --setup
# =============================================================================
 
set -euo pipefail
 
# ── config ────────────────────────────────────────────────────────────────────
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="$SCRIPT_DIR/.venv"
LOG_DIR="$SCRIPT_DIR/logs"
ENV_FILE="$SCRIPT_DIR/.env"
REQUIREMENTS="$SCRIPT_DIR/requirements.txt"
PYTHON_MIN="3.10"
 
# ── colours ───────────────────────────────────────────────────────────────────
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
BOLD='\033[1m'
NC='\033[0m' # no colour
 
log()  { echo -e "${CYAN}[run.sh]${NC} $*"; }
ok()   { echo -e "${GREEN}[✓]${NC} $*"; }
warn() { echo -e "${YELLOW}[!]${NC} $*"; }
fail() { echo -e "${RED}[✗]${NC} $*"; exit 1; }
 
# ── --setup mode ──────────────────────────────────────────────────────────────
setup() {
    echo -e "${BOLD}=== Arbitrage Bot — First-Time Setup ===${NC}"
 
    # Check Python version
    if ! command -v python3 &>/dev/null; then
        fail "python3 not found. Install it with: sudo apt install python3 python3-venv python3-pip"
    fi
    PYTHON_VERSION=$(python3 -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')")
    log "Python version: $PYTHON_VERSION"
    if python3 -c "import sys; exit(0 if sys.version_info >= (3,10) else 1)"; then
        ok "Python >= $PYTHON_MIN"
    else
        fail "Python $PYTHON_MIN+ required. Found $PYTHON_VERSION"
    fi
 
    # Create virtualenv
    if [ ! -d "$VENV_DIR" ]; then
        log "Creating virtual environment at .venv …"
        python3 -m venv "$VENV_DIR"
        ok "Virtual environment created"
    else
        ok "Virtual environment already exists"
    fi
 
    # Install/upgrade dependencies
    log "Installing dependencies from requirements.txt …"
    "$VENV_DIR/bin/pip" install --upgrade pip -q
    "$VENV_DIR/bin/pip" install -r "$REQUIREMENTS"
    ok "Dependencies installed"
 
    # Add rich if not in requirements
    if ! grep -q "rich" "$REQUIREMENTS"; then
        log "Installing rich (terminal UI) …"
        "$VENV_DIR/bin/pip" install rich -q
        echo "rich>=13.0.0" >> "$REQUIREMENTS"
        ok "rich installed and added to requirements.txt"
    fi
 
    # Create logs directory
    mkdir -p "$LOG_DIR"
    ok "Logs directory ready at ./logs/"
 
    # .env setup
    if [ ! -f "$ENV_FILE" ]; then
        if [ -f "$SCRIPT_DIR/_env" ]; then
            cp "$SCRIPT_DIR/_env" "$ENV_FILE"
            warn ".env created from _env template — fill in your API keys before running."
        else
            cat > "$ENV_FILE" <<'EOF'
# Fill in your exchange API keys. Never commit this file.
 
BINANCE_API_KEY=
BINANCE_API_SECRET=
BINANCE_SANDBOX=false
 
BYBIT_API_KEY=
BYBIT_API_SECRET=
BYBIT_SANDBOX=false
 
BITGET_API_KEY=
BITGET_API_SECRET=
BITGET_SANDBOX=false
EOF
            warn ".env created — fill in your API keys before running."
        fi
    else
        ok ".env already exists"
    fi
 
    echo ""
    echo -e "${GREEN}${BOLD}Setup complete!${NC}"
    echo -e "Next steps:"
    echo -e "  1. Edit ${BOLD}.env${NC} and add your API keys"
    echo -e "  2. Edit ${BOLD}config.json${NC} to enable/disable exchanges and set limits"
    echo -e "  3. Run ${BOLD}./run.sh scan${NC} to test (no API keys needed for scanning)"
    echo ""
}
 
# ── pre-flight checks ─────────────────────────────────────────────────────────
preflight() {
    # Virtualenv must exist
    if [ ! -d "$VENV_DIR" ]; then
        fail "Virtual environment not found. Run: ./run.sh --setup"
    fi
 
    # .env must exist
    if [ ! -f "$ENV_FILE" ]; then
        warn ".env not found — API keys will not be loaded. Scanning (public data) still works."
    fi
 
    # Ensure logs dir exists
    mkdir -p "$LOG_DIR"
}
 
# ── main ──────────────────────────────────────────────────────────────────────
if [[ "${1:-}" == "--setup" ]]; then
    setup
    exit 0
fi
 
preflight
 
COMMAND="${1:-execute}"  # default command is 'execute'
shift || true            # shift away the command; remaining args passed through
 
log "Starting arbitrage bot — command: ${BOLD}$COMMAND${NC}"
log "Logs → $LOG_DIR/arbitrage.log"
log "Trades → $LOG_DIR/trades.jsonl"
echo ""
 
# Activate venv and run
source "$VENV_DIR/bin/activate"
exec python "$SCRIPT_DIR/main.py" "$COMMAND" "$@"