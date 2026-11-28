#!/usr/bin/env bash
# CardBrain - installation / mise à jour sans Docker (Debian 12+, Ubuntu 22.04+ ; bare metal, VM ou LXC).
#
#   Première installation :
#     curl -fsSL https://raw.githubusercontent.com/lululufr/CardBrain/main/scripts/install.sh | sudo bash
#   Les mises à jour se font ensuite toutes seules (cardbrain-update.timer), voir scripts/update.sh.
#   Relancer ce script est sans risque (config et données conservées).
#
# Variables optionnelles (utilisées seulement à la création de /etc/cardbrain/cardbrain.env) :
#   CARDBRAIN_PUBLIC_BASE_URL  CARDBRAIN_ADMIN_BASE_URL
# Autres : CARDBRAIN_REPO (URL git), CARDBRAIN_BRANCH (défaut main), CARDBRAIN_NO_HARDENING=1 (exporté)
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
UV_VERSION=0.13.7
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
    write_env_file
    log "Déploiement (dépendances, Chromium, services systemd)"
    chmod 0755 "$APP_DIR/scripts/update.sh"
    "$APP_DIR/scripts/update.sh" --force || die "Le déploiement a échoué. Logs : journalctl -u $SERVICE -n 50"
    summary
}

install_packages() {
    log "Paquets système (git, curl, certificats, libatomic1)"
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -qq
    # libatomic1: needed by the Node.js runtime bundled with Playwright (missing on minimal LXC images).
    apt-get install -y -qq --no-install-recommends ca-certificates curl git libatomic1 >/dev/null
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

# Mise à jour automatique depuis GitHub (vérification toutes les 10 min, retour arrière si échec).
# false = seulement signaler les mises à jour dans l'admin.
CARDBRAIN_AUTO_UPDATE=true

# Synchronisation quotidienne (cron) et fuseau horaire.
CARDBRAIN_SYNC_CRON="0 4 * * *"
CARDBRAIN_TIMEZONE=Europe/Paris
EOF
    chown root:"$SERVICE_USER" "$ENV_FILE"
    chmod 0640 "$ENV_FILE"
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
    echo "    Mises à jour  : automatiques (toutes les 10 min) ; à la main : $APP_DIR/scripts/update.sh"
    echo "                    état : systemctl list-timers cardbrain-update.timer"
}

main "$@"
exit 0
