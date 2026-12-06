#!/usr/bin/env bash
# CardBrain - mise à jour depuis le dépôt git, avec retour arrière automatique en cas d'échec.
#
#   update.sh            met à jour s'il y a un nouveau commit sur la branche suivie
#   update.sh --check    vérifie seulement (met à jour l'état affiché dans l'admin)
#   update.sh --force    redéploie même sans nouveau commit
#   update.sh --auto     mode timer : met à jour si CARDBRAIN_AUTO_UPDATE n'est pas "false", et seulement un
#                        commit dont les tests GitHub (.github/workflows/tests.yml) sont au vert
#   update.sh --service  mode systemd : traite une demande de l'admin, sinon se comporte comme --auto
#
# Appelé par cardbrain-update.service (timer toutes les 10 min + bouton de l'admin) ou à la main en root.
set -euo pipefail

APP_DIR=/opt/cardbrain
DATA_DIR=/var/lib/cardbrain
ENV_FILE=/etc/cardbrain/cardbrain.env
CACHE_DIR=/var/cache/cardbrain
UNIT_DIR=/etc/systemd/system
SERVICE=cardbrain
SERVICE_USER=cardbrain
PYTHON_VERSION=3.12
STATUS_FILE="$DATA_DIR/update-status.json"
LOG_FILE="$DATA_DIR/update.log"
REQUEST_FILE="$DATA_DIR/update-request"
SKIP_FILE="$DATA_DIR/update-skip"
LOCK_FILE=/run/cardbrain-update.lock
HEALTH_TIMEOUT=60

export APP_DIR
export UV_PYTHON_INSTALL_DIR="$APP_DIR/.python"
export UV_CACHE_DIR="$CACHE_DIR/uv"
export UV_PYTHON_PREFERENCE=only-managed
export PLAYWRIGHT_BROWSERS_PATH="$APP_DIR/.playwright"
export PATH="/usr/local/bin:$PATH"

log() { printf '%s  %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*"; }
die() { log "ERREUR : $*"; exit 1; }

env_value() {
    [[ -f "$ENV_FILE" ]] || return 0
    sed -n "s/^$1=//p" "$ENV_FILE" | tail -n1 | tr -d '"'"'"
}

branch() { git -C "$APP_DIR" rev-parse --abbrev-ref HEAD; }

# GitHub checks (the Actions test run) of a commit: success, pending, failure, disabled (nothing to check: not a
# GitHub repository, or CARDBRAIN_REQUIRE_CI=false) or unknown (GitHub unreachable).
ci_state() {
    local sha="$1" url repo body re='github\.com[:/]([^/]+/[^/]+)$'
    if [[ "$(env_value CARDBRAIN_REQUIRE_CI | tr '[:upper:]' '[:lower:]')" =~ ^(false|0|no)$ ]]; then
        echo disabled
        return
    fi
    url="$(git -C "$APP_DIR" remote get-url origin 2>/dev/null || true)"
    if [[ ! $url =~ $re ]]; then
        echo disabled
        return
    fi
    repo="${BASH_REMATCH[1]%.git}"
    local api="https://api.github.com/repos/$repo/commits/$sha/check-runs?per_page=100"
    if ! body="$(curl -fsS --max-time 20 -H "Accept: application/vnd.github+json" "$api" 2>/dev/null)"; then
        echo unknown
        return
    fi
    printf '%s' "$body" | "$APP_DIR/.venv/bin/python" -c '
import json, sys
runs = json.load(sys.stdin)["check_runs"]
if not runs or any(r.get("status") != "completed" for r in runs):
    print("pending")  # not started yet, or still running
elif all(r.get("conclusion") in ("success", "skipped", "neutral") for r in runs):
    print("success")
else:
    print("failure")
' 2>/dev/null || echo unknown
}

# State shown in the admin UI. Written with the venv's Python when available so JSON escaping is right.
write_status() {
    local state="$1" message="$2"
    local py="$APP_DIR/.venv/bin/python" b
    b="$(branch 2>/dev/null || echo main)"
    local tmp="$STATUS_FILE.tmp"
    if [[ -x "$py" ]]; then
        STATE="$state" MESSAGE="$message" BRANCH="$b" AUTO="$(env_value CARDBRAIN_AUTO_UPDATE)" \
        "$py" - >"$tmp" <<'PY'
import json, os, subprocess
from datetime import datetime, timezone

def git(*args):
    try:
        return subprocess.run(["git", "-C", os.environ["APP_DIR"], *args], capture_output=True, text=True,
                              check=True).stdout.strip()
    except Exception:
        return None

branch = os.environ["BRANCH"]
remote = f"origin/{branch}"
print(json.dumps({
    "state": os.environ["STATE"],
    "message": os.environ["MESSAGE"],
    "branch": branch,
    "current": git("rev-parse", "--short", "HEAD"),
    "current_subject": git("log", "-1", "--format=%s", "HEAD"),
    "remote": git("rev-parse", "--short", remote),
    "remote_subject": git("log", "-1", "--format=%s", remote),
    "pending_commits": int(git("rev-list", "--count", f"HEAD..{remote}") or 0),
    "auto_update": os.environ.get("AUTO", "").lower() not in ("false", "0", "no"),
    "updated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
}, ensure_ascii=False))
PY
    else
        printf '{"state":"%s"}\n' "$state" >"$tmp"
    fi
    chown root:"$SERVICE_USER" "$tmp" 2>/dev/null || true
    chmod 0640 "$tmp"
    mv -f "$tmp" "$STATUS_FILE"
}

# --- deployment --------------------------------------------------------------------------------
# NB: these functions run inside `if deploy; then`, where bash ignores `set -e`: every step that
# can fail ends with `|| return 1` so a failure really triggers the rollback.

# Playwright's bundled Node.js needs libatomic before it can even install the browser's own deps.
ensure_node_runtime_libs() {
    if ldconfig -p 2>/dev/null | grep -q 'libatomic\.so\.1'; then
        return 0
    fi
    log "Installation de libatomic1 (requis par Playwright)"
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -qq || return 1
    apt-get install -y -qq --no-install-recommends libatomic1 >/dev/null
}

deploy_code() {
    log "Dépendances Python"
    (cd "$APP_DIR" && uv sync --frozen --no-dev --python "$PYTHON_VERSION" --quiet) || return 1

    ensure_node_runtime_libs || return 1

    local pw_version marker="$APP_DIR/.playwright/.deps-for"
    pw_version="$("$APP_DIR/.venv/bin/python" -c 'import importlib.metadata as m; print(m.version("playwright"))')"         || return 1
    if [[ "$(cat "$marker" 2>/dev/null || true)" != "$pw_version" ]]; then
        log "Chromium + bibliothèques système (Playwright $pw_version)"
        "$APP_DIR/.venv/bin/playwright" install --with-deps --only-shell chromium >/dev/null || return 1
        mkdir -p "$APP_DIR/.playwright" && echo "$pw_version" >"$marker"
    else
        "$APP_DIR/.venv/bin/playwright" install --only-shell chromium >/dev/null || return 1
    fi

    "$APP_DIR/.venv/bin/python" - >"$APP_DIR/.version.json" <<'PY'
import json, os, subprocess
def git(*a):
    return subprocess.run(["git", "-C", os.environ["APP_DIR"], *a], capture_output=True, text=True).stdout.strip()
print(json.dumps({"commit": git("rev-parse", "--short", "HEAD"), "subject": git("log", "-1", "--format=%s"),
                  "date": git("log", "-1", "--format=%cI"), "branch": git("rev-parse", "--abbrev-ref", "HEAD")},
                 ensure_ascii=False))
PY
    chmod -R a+rX "$APP_DIR" || return 1
}

install_units() {
    log "Unités systemd"
    local unit
    for unit in cardbrain.service cardbrain-update.service cardbrain-update.timer cardbrain-update.path; do
        install -m 0644 "$APP_DIR/deploy/$unit" "$UNIT_DIR/$unit" || return 1
    done
    install -d -m 0755 "$UNIT_DIR/$SERVICE.service.d"
    if [[ "${CARDBRAIN_NO_HARDENING:-0}" == "1" || -f "$UNIT_DIR/$SERVICE.service.d/.no-hardening" ]]; then
        rm -f "$UNIT_DIR/$SERVICE.service.d/hardening.conf"
    else
        install -m 0644 "$APP_DIR/deploy/hardening.conf" "$UNIT_DIR/$SERVICE.service.d/hardening.conf"
    fi
    systemctl daemon-reload || return 1
    systemctl enable --quiet "$SERVICE" || return 1
    systemctl enable --quiet --now cardbrain-update.timer cardbrain-update.path || return 1
}

healthy() {
    local expected="$1" port body
    port="$(env_value CARDBRAIN_ADMIN_PORT)"
    for _ in $(seq 1 "$HEALTH_TIMEOUT"); do
        body="$(curl -fsS "http://127.0.0.1:${port:-8080}/healthz" 2>/dev/null || true)"
        if [[ "$body" == *"\"version\":\"$expected\""* ]]; then
            return 0
        fi
        [[ "$(systemctl show -p ActiveState --value "$SERVICE")" == "failed" ]] && return 1
        sleep 1
    done
    return 1
}

restart_service() {
    local expected
    expected="$(git -C "$APP_DIR" rev-parse --short HEAD)"
    log "Redémarrage de $SERVICE ($expected)"
    systemctl restart "$SERVICE"
    healthy "$expected" && return 0
    if [[ "$(systemctl show -p ExecMainStatus --value "$SERVICE")" == "226" ]]; then
        log "Sandboxing systemd impossible dans ce conteneur (status=226/NAMESPACE) : désactivé."
        rm -f "$UNIT_DIR/$SERVICE.service.d/hardening.conf"
        touch "$UNIT_DIR/$SERVICE.service.d/.no-hardening"
        systemctl daemon-reload
        systemctl restart "$SERVICE"
        healthy "$expected" && return 0
    fi
    journalctl -u "$SERVICE" -n 30 --no-pager || true
    return 1
}

deploy() {
    deploy_code && install_units && restart_service
}

# Second phase, run by the *new* version of this script after git moved HEAD.
deploy_phase() {
    local prev="$1" target
    target="$(git -C "$APP_DIR" rev-parse HEAD)"
    if deploy; then
        rm -f "$SKIP_FILE"
        write_status ok "Déployé : $(git -C "$APP_DIR" log -1 --format='%h %s')"
        log "Mise à jour terminée."
        return 0
    fi
    if [[ -z "$prev" || "$prev" == "$target" ]]; then
        write_status failed "Le déploiement a échoué (voir le journal)."
        die "Déploiement en échec, pas de version précédente vers laquelle revenir."
    fi
    log "Échec : retour à ${prev:0:7}"
    echo "$target" >"$SKIP_FILE"   # the timer will not retry this commit automatically
    git -C "$APP_DIR" reset --quiet --hard "$prev"
    if deploy; then
        write_status rolled_back "Échec de la mise à jour vers ${target:0:7}, retour à ${prev:0:7}."
    else
        write_status failed "Échec de la mise à jour ET du retour arrière : intervention nécessaire."
    fi
    exit 1
}

main() {
    [[ $EUID -eq 0 ]] || die "Lance ce script en root."
    local mode="update" prev=""
    case "${1:-}" in
        "") ;;
        --check) mode=check ;;
        --force) mode=force ;;
        --auto) mode=auto ;;
        --service) mode=service ;;
        --deploy) mode=deploy; prev="${2:-}" ;;
        *) die "option inconnue : $1" ;;
    esac

    if [[ "$mode" != "deploy" ]]; then
        exec 9>"$LOCK_FILE"
        if ! flock -n 9; then
            log "Une mise à jour est déjà en cours."
            exit 0
        fi
        # Keep the last ~1000 lines of history, and log both to the terminal/journal and the file.
        if [[ -f "$LOG_FILE" ]]; then tail -n 1000 "$LOG_FILE" >"$LOG_FILE.tmp" && mv -f "$LOG_FILE.tmp" "$LOG_FILE"; fi
        touch "$LOG_FILE" && chown root:"$SERVICE_USER" "$LOG_FILE" && chmod 0640 "$LOG_FILE"
        exec > >(tee -a "$LOG_FILE") 2>&1
    fi

    if [[ "$mode" == "deploy" ]]; then
        deploy_phase "$prev"
        return
    fi

    if [[ "$mode" == "service" ]]; then
        mode=auto
        if [[ -f "$REQUEST_FILE" ]]; then
            [[ "$(head -c 16 "$REQUEST_FILE")" == check* ]] && mode=check || mode=update
            rm -f "$REQUEST_FILE"
            log "Demande depuis l'admin : $mode"
        fi
    fi

    local b local_head remote_head
    b="$(branch)"
    write_status checking "Recherche de mises à jour…"
    if ! git -C "$APP_DIR" fetch --quiet origin "$b"; then
        write_status failed "Impossible de contacter le dépôt git."
        die "git fetch a échoué."
    fi
    local_head="$(git -C "$APP_DIR" rev-parse HEAD)"
    remote_head="$(git -C "$APP_DIR" rev-parse "origin/$b")"

    if [[ "$local_head" == "$remote_head" && "$mode" != "force" ]]; then
        write_status up_to_date "À jour."
        return
    fi
    if [[ "$mode" == "check" ]]; then
        write_status available "Mise à jour disponible."
        return
    fi
    if [[ "$mode" == "auto" ]]; then
        if [[ "$(env_value CARDBRAIN_AUTO_UPDATE | tr '[:upper:]' '[:lower:]')" =~ ^(false|0|no)$ ]]; then
            write_status available "Mise à jour disponible (mise à jour automatique désactivée)."
            return
        fi
        if [[ "$(cat "$SKIP_FILE" 2>/dev/null || true)" == "$remote_head" ]]; then
            write_status rolled_back "Le commit ${remote_head:0:7} a déjà échoué : relance la mise à jour depuis l'admin pour réessayer."
            return
        fi
        # Only a commit the test suite passed on GitHub is deployed by itself (the admin button still can).
        case "$(ci_state "$remote_head")" in
            success | disabled) ;;
            pending)
                write_status available "Mise à jour disponible : en attente des tests sur GitHub (${remote_head:0:7})."
                return ;;
            failure)
                write_status failed "Tests en échec sur GitHub pour ${remote_head:0:7} : pas de mise à jour automatique (« Mettre à jour » la force)."
                return ;;
            *)
                log "Tests GitHub de ${remote_head:0:7} invérifiables (GitHub injoignable ?) : nouvel essai au prochain passage."
                write_status available "Mise à jour disponible, mais les tests GitHub n'ont pas pu être vérifiés : nouvel essai dans 10 min."
                return ;;
        esac
    fi

    if [[ "$local_head" == "$remote_head" ]]; then
        log "Redéploiement de ${local_head:0:7}"
    else
        log "Mise à jour ${local_head:0:7} -> ${remote_head:0:7}"
    fi
    write_status running "Mise à jour vers ${remote_head:0:7}…"
    if ! git -C "$APP_DIR" merge --ff-only --quiet "origin/$b"; then
        write_status failed "Le code local a divergé du dépôt : mise à jour manuelle nécessaire."
        die "git merge --ff-only a échoué."
    fi
    # Hand over to the freshly pulled script so new deployment steps apply immediately.
    exec "$APP_DIR/scripts/update.sh" --deploy "$local_head"
}

main "$@"
exit 0
