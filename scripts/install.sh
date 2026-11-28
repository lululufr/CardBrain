#!/usr/bin/env bash
# CardBrain - installation / mise à jour sans Docker (Debian 12+, Ubuntu 22.04+ ; bare metal, VM ou LXC).
#
#   Première installation :
#     curl -fsSL https://raw.githubusercontent.com/lululufr/CardBrain/main/scripts/install.sh | sudo bash
#   Mise à jour (même commande, ou) :
#     sudo /opt/cardbrain/scripts/install.sh
#
# Variables optionnelles (utilisées seulement à la création de /etc/cardbrain/cardbrain.env) :
#   CARDBRAIN_PUBLIC_BASE_URL  CARDBRAIN_ADMIN_BASE_URL
# Autres : CARDBRAIN_REPO (URL git), CARDBRAIN_BRANCH (défaut main), CARDBRAIN_NO_HARDENING=1
set -euo pipefail

REPO_URL="${CARDBRAIN_REPO:-https://github.com/lululufr/CardBrain.git}"
BRANCH="${CARDBRAIN_BRANCH:-main}"
APP_DIR=/opt/cardbrain
DATA_DIR=/var/lib/cardbrain
CONF_DIR=/etc/cardbrain
ENV_FILE="$CONF_DIR/cardbrain.env"
CACHE_DIR=/var/cache/cardbrain
SERVICE_USER=cardbrain
SERVICE=cardbrain
UNIT_DIR=/etc/systemd/system
UV_VERSION=0.13.7
PYTHON_VERSION=3.12
DEFAULT_PUBLIC_URL="${CARDBRAIN_PUBLIC_BASE_URL:-https://cardbrain.lululu.fr}"
DEFAULT_ADMIN_URL="${CARDBRAIN_ADMIN_BASE_URL:-https://adm-cardbrain.lululu.fr}"

log()  { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[!]\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31m[x]\033[0m %s\n' "$*" >&2; exit 1; }

# Everything lives in main() so that bash parses the whole script before running it:
# the update step rewrites this very file through git pull.
main() {
    [[ $EUID -eq 0 ]] || die "Lance ce script en root (sudo)."
    command -v apt-get >/dev/null || die "Distribution non supportée : Debian ou Ubuntu requis."
    command -v systemctl >/dev/null || die "systemd est requis."

    install_packages
    install_uv
    create_user_and_dirs
    fetch_source
    install_python_deps
    install_browser
    write_env_file
    install_service
    start_and_check
    summary
}

install_packages() {
    log "Paquets système (git, curl, certificats)"
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -qq
    apt-get install -y -qq --no-install-recommends ca-certificates curl git >/dev/null
}

install_uv() {
    if command -v uv >/dev/null && [[ "$(uv --version | awk '{print $2}')" == "$UV_VERSION" ]]; then
        return
    fi
    log "Installation de uv $UV_VERSION"
    curl -LsSf "https://astral.sh/uv/$UV_VERSION/install.sh" \
        | env UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh >/dev/null
}

create_user_and_dirs() {
    if ! id -u "$SERVICE_USER" >/dev/null 2>&1; then
        log "Création de l'utilisateur système $SERVICE_USER"
        useradd --system --home-dir "$DATA_DIR" --no-create-home --shell /usr/sbin/nologin "$SERVICE_USER"
    fi
    install -d -o "$SERVICE_USER" -g "$SERVICE_USER" -m 0750 "$DATA_DIR"
    install -d -o root -g "$SERVICE_USER" -m 0750 "$CONF_DIR"
    install -d -o root -g root -m 0755 "$CACHE_DIR"
}

fetch_source() {
    if [[ -d "$APP_DIR/.git" ]]; then
        log "Mise à jour du code ($BRANCH)"
        git -C "$APP_DIR" fetch --quiet origin "$BRANCH"
        git -C "$APP_DIR" checkout --quiet "$BRANCH"
        git -C "$APP_DIR" merge --ff-only --quiet "origin/$BRANCH" \
            || die "Des modifications locales dans $APP_DIR empêchent la mise à jour."
    elif [[ -d "$APP_DIR" && -n "$(ls -A "$APP_DIR")" ]]; then
        die "$APP_DIR existe déjà et n'est pas un dépôt git."
    else
        log "Récupération du code depuis $REPO_URL"
        git clone --quiet --branch "$BRANCH" "$REPO_URL" "$APP_DIR"
    fi
}

install_python_deps() {
    log "Python $PYTHON_VERSION et dépendances"
    # Python and the venv live under /opt/cardbrain (owned by root, readable by the service user).
    (
        cd "$APP_DIR"
        UV_PYTHON_INSTALL_DIR="$APP_DIR/.python" UV_CACHE_DIR="$CACHE_DIR/uv" UV_PYTHON_PREFERENCE=only-managed \
            uv sync --frozen --no-dev --python "$PYTHON_VERSION" --quiet
    )
}

install_browser() {
    log "Chromium headless (Playwright) et bibliothèques système"
    PLAYWRIGHT_BROWSERS_PATH="$APP_DIR/.playwright" \
        "$APP_DIR/.venv/bin/playwright" install --with-deps --only-shell chromium >/dev/null
    chmod -R a+rX "$APP_DIR"
}

write_env_file() {
    if [[ -f "$ENV_FILE" ]]; then
        log "Configuration existante conservée ($ENV_FILE)"
        return
    fi
    log "Création de $ENV_FILE"
    ADMIN_PASSWORD_GENERATED="$(tr -dc 'A-Za-z0-9' </dev/urandom | head -c 24 || true)"
    cat >"$ENV_FILE" <<EOF
# CardBrain - configuration (relancer : systemctl restart $SERVICE)

# URL publique (MCP + OAuth) vue par Claude, et URL de l'admin vue par ton navigateur via le bastion.
CARDBRAIN_PUBLIC_BASE_URL=$DEFAULT_PUBLIC_URL
CARDBRAIN_ADMIN_BASE_URL=$DEFAULT_ADMIN_URL

# Écoutes. 0.0.0.0 car le reverse proxy est en général hors du conteneur :
# filtre ces ports au niveau du pare-feu / de l'hôte.
CARDBRAIN_PUBLIC_BIND=0.0.0.0
CARDBRAIN_PUBLIC_PORT=8000
CARDBRAIN_ADMIN_BIND=0.0.0.0
CARDBRAIN_ADMIN_PORT=8080

# Mot de passe de l'admin (HTTP Basic, utilisateur "admin"). Commente la ligne pour le désactiver.
CARDBRAIN_ADMIN_PASSWORD=$ADMIN_PASSWORD_GENERATED

# Synchronisation quotidienne (cron) et fuseau horaire.
CARDBRAIN_SYNC_CRON="0 4 * * *"
CARDBRAIN_TIMEZONE=Europe/Paris
EOF
    chown root:"$SERVICE_USER" "$ENV_FILE"
    chmod 0640 "$ENV_FILE"
}

install_service() {
    log "Service systemd"
    install -m 0644 "$APP_DIR/deploy/cardbrain.service" "$UNIT_DIR/$SERVICE.service"
    install -d -m 0755 "$UNIT_DIR/$SERVICE.service.d"
    if [[ "${CARDBRAIN_NO_HARDENING:-0}" == "1" || -f "$UNIT_DIR/$SERVICE.service.d/.no-hardening" ]]; then
        rm -f "$UNIT_DIR/$SERVICE.service.d/hardening.conf"
    else
        install -m 0644 "$APP_DIR/deploy/hardening.conf" "$UNIT_DIR/$SERVICE.service.d/hardening.conf"
    fi
    systemctl daemon-reload
    systemctl enable --quiet "$SERVICE"
}

wait_healthy() {
    local port
    port="$(sed -n 's/^CARDBRAIN_ADMIN_PORT=//p' "$ENV_FILE" | tail -n1)"
    for _ in $(seq 1 30); do
        if curl -fsS "http://127.0.0.1:${port:-8080}/healthz" >/dev/null 2>&1; then
            return 0
        fi
        if [[ "$(systemctl show -p ActiveState --value "$SERVICE")" == "failed" ]]; then
            return 1
        fi
        sleep 1
    done
    return 1
}

start_and_check() {
    log "Démarrage de $SERVICE"
    systemctl restart "$SERVICE"
    if wait_healthy; then
        return
    fi
    if [[ "$(systemctl show -p ExecMainStatus --value "$SERVICE")" == "226" ]]; then
        warn "Ce conteneur ne permet pas le sandboxing systemd (status=226/NAMESPACE) : il est désactivé."
        rm -f "$UNIT_DIR/$SERVICE.service.d/hardening.conf"
        touch "$UNIT_DIR/$SERVICE.service.d/.no-hardening"
        systemctl daemon-reload
        systemctl restart "$SERVICE"
        wait_healthy && return
    fi
    journalctl -u "$SERVICE" -n 40 --no-pager >&2 || true
    die "Le service ne répond pas. Logs : journalctl -u $SERVICE -f"
}

summary() {
    local public admin
    public="$(sed -n 's/^CARDBRAIN_PUBLIC_BASE_URL=//p' "$ENV_FILE" | tail -n1)"
    admin="$(sed -n 's/^CARDBRAIN_ADMIN_BASE_URL=//p' "$ENV_FILE" | tail -n1)"
    echo
    log "CardBrain est en route."
    echo "    Public (MCP)  : port 8000  ->  ${public}/mcp"
    echo "    Admin         : port 8080  ->  ${admin}"
    if [[ -n "${ADMIN_PASSWORD_GENERATED:-}" ]]; then
        echo "    Admin         : utilisateur 'admin', mot de passe : ${ADMIN_PASSWORD_GENERATED}"
        echo "                    (aussi dans $ENV_FILE)"
    fi
    echo "    Config        : $ENV_FILE"
    echo "    Données       : $DATA_DIR"
    echo "    Logs          : journalctl -u $SERVICE -f"
    echo "    Mise à jour   : sudo $APP_DIR/scripts/install.sh"
}

main "$@"
exit 0
