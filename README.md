# CardBrain

Pont auto-hébergé entre **Mythic Tools** (tes decks et classeurs Magic) et **Claude**.

- Une **interface web** (derrière ton bastion) pour coller des liens de decks / classeurs Mythic Tools.
- Une **synchronisation** (Chromium headless via Playwright) qui charge chaque lien comme le ferait
  ton navigateur et enregistre les cartes dans une base SQLite locale : 1×/jour, à la demande, et à
  chaque ajout de lien.
- Un **serveur MCP distant** (HTTPS public, OAuth 2.1) que Claude utilise pour interroger ta
  bibliothèque et construire des decks avec tes cartes.

```
 Ton navigateur ──(bastion)──► Admin UI :8080 ──┐   (liens, synchro, tokens, page de consentement OAuth)
                                                ├── SQLite (/data)
 claude.ai ──(HTTPS public)──► MCP + OAuth :8000┘
                                                └── Playwright ─► mythic.tools
```

## Ce que Claude peut faire (v1)

| Outil MCP | Rôle |
|---|---|
| `library_stats` | Vue d'ensemble : cartes uniques, exemplaires, valeur, répartition par couleur/type, dernière synchro |
| `list_sources` | Decks et classeurs synchronisés (format, commandant, couleurs, état) |
| `search_library` | Recherche dans tes cartes : texte de règles (EN + FR), nom, type, identité couleur (règle Commander), CMC, légalité, rareté… avec l'emplacement de chaque exemplaire |
| `get_card` | Fiche complète d'une carte possédée (texte EN/FR, faces, légalités, impressions, emplacements) |
| `get_deck` | Contenu d'un deck / classeur, par board et par type |
| `check_cards` | Vérifie une decklist : possédé / manquant / ambigu |
| `trigger_sync` | Relance une synchronisation |

Exemple de demande : *« Construis-moi un deck Commander autour de Niv-Mizzet avec uniquement des cartes
que je possède, et dis-moi ce qu'il faudrait acheter pour l'améliorer. »*

**Limite actuelle** : seuls les liens **partagés** (visibilité « non répertorié » ou « public ») sont lisibles,
car le service n'est pas connecté à ton compte. La collection complète, les decks privés et l'écriture
dans Mythic Tools viendront avec ta session (v2/v3, voir la feuille de route).

## Installation sans Docker (LXC, VM, bare metal)

Testé pour Debian 12+ et Ubuntu 22.04+ avec systemd. Dans le conteneur LXC, en root :

```bash
curl -fsSL https://raw.githubusercontent.com/lululufr/CardBrain/main/scripts/install.sh | bash
```

Le script :
- installe `git`, `curl`, [uv](https://docs.astral.sh/uv/) puis Python 3.12 et les dépendances dans `/opt/cardbrain` ;
- installe Chromium headless et ses bibliothèques système (Playwright) ;
- crée l'utilisateur système `cardbrain`, les données dans `/var/lib/cardbrain` ;
- crée `/etc/cardbrain/cardbrain.env` avec les URLs `cardbrain.lululu.fr` / `adm-cardbrain.lululu.fr`
  et un **mot de passe admin aléatoire** (affiché à la fin) ;
- installe et démarre le service systemd `cardbrain`, avec sandboxing (désactivé automatiquement si le
  conteneur LXC ne le permet pas) ;
- active les **mises à jour automatiques** (voir ci-dessous).

| Action | Commande |
|---|---|
| Mettre à jour tout de suite | bouton *Système → Mettre à jour maintenant* de l'admin, ou `/opt/cardbrain/scripts/update.sh` |
| Réinstaller / réparer | relancer la commande `curl … \| bash` (config et données conservées) |
| Modifier la config | éditer `/etc/cardbrain/cardbrain.env` puis `systemctl restart cardbrain` |
| Logs | `journalctl -u cardbrain -f` |
| Sauvegarder | copier `/var/lib/cardbrain` (base SQLite + clé secrète) |

Le code dans `/opt/cardbrain` appartient à root : le service n'a le droit d'écrire que dans `/var/lib/cardbrain`.

### Mises à jour automatiques

`cardbrain-update.timer` vérifie la branche `main` de GitHub **toutes les 10 minutes**. S'il y a un
nouveau commit, `scripts/update.sh` :

1. récupère le code (`git merge --ff-only`) ;
2. met à jour les dépendances Python, et Chromium + ses bibliothèques si la version de Playwright a changé ;
3. réinstalle les unités systemd et redémarre `cardbrain` ;
4. vérifie que **la nouvelle version** répond sur `/healthz` ;
5. sinon **revient automatiquement à la version précédente** et ne retente plus ce commit tout seul
   (le bouton de l'admin permet de réessayer).

La page **Système** de l'admin affiche la version en cours, l'état (à jour, mise à jour disponible,
échec / retour arrière), les commits en attente et le journal des mises à jour, avec les boutons
*Vérifier* et *Mettre à jour maintenant*. L'admin tourne sans privilèges : ces boutons déposent
seulement un fichier de demande que `cardbrain-update.path` (root) surveille.

Pour désactiver l'automatisme et garder seulement la notification : `CARDBRAIN_AUTO_UPDATE=false`
dans `/etc/cardbrain/cardbrain.env`. Pour changer la fréquence : `systemctl edit cardbrain-update.timer`.

> Tout commit poussé sur `main` est déployé sur le serveur en quelques minutes : protège l'accès en
> écriture au dépôt GitHub (2FA).

## Installation avec Docker

```bash
cp .env.example .env
docker compose up -d --build
```

`docker-compose.yml` publie les deux ports sur `127.0.0.1` uniquement : c'est ton reverse proxy
qui les expose.

## Exposition réseau

| Port | Contenu | Exposition |
|---|---|---|
| 8000 | `/mcp`, `/authorize`, `/token`, `/register`, `/revoke`, `/.well-known/*`, `/healthz` | **Public** : `https://cardbrain.lululu.fr` |
| 8080 | Interface d'admin + page de consentement OAuth `/oauth/consent` | **Bastion uniquement** : `https://adm-cardbrain.lululu.fr` |

Dans le LXC, le service écoute sur `0.0.0.0` (le reverse proxy est en général ailleurs) : n'autorise
ces deux ports que depuis ton reverse proxy (pare-feu Proxmox ou de l'hôte).

### Reverse proxy (exemple Caddy)

Les appels MCP de claude.ai viennent des serveurs d'Anthropic (`160.79.104.0/21`, voir
[la doc des IP](https://platform.claude.com/docs/en/api/ip-addresses)). Seul `/authorize` est ouvert
à ton navigateur, et il ne fait que te rediriger vers la page de consentement derrière le bastion.
Remplace `10.0.0.42` par l'IP du conteneur.

```caddyfile
cardbrain.lululu.fr {
    @outsider {
        not remote_ip 160.79.104.0/21   # ajoute ton IP si tu utilises aussi Claude Code
        not path /authorize
    }
    respond @outsider 403
    reverse_proxy 10.0.0.42:8000
}

adm-cardbrain.lululu.fr {
    # À servir uniquement derrière ton bastion.
    reverse_proxy 10.0.0.42:8080
}
```

## Connecter Claude

### claude.ai (web, bureau, mobile)
1. *Paramètres → Connecteurs → Ajouter un connecteur personnalisé*.
2. URL : `https://cardbrain.lululu.fr/mcp`.
3. Authentification : connexion OAuth avec enregistrement automatique (« Register automatically »).
4. claude.ai ouvre la page de consentement sur `adm-cardbrain.lululu.fr` (via ton bastion, avec le
   mot de passe admin) : clique sur **Autoriser**.

### Claude Code
Crée un token dans *Accès Claude* de l'interface, puis :
```bash
claude mcp add --transport http cardbrain https://cardbrain.lululu.fr/mcp   --header "Authorization: Bearer cb_xxx"
```

## Sécurité

- **Deux écoutes séparées** : rien de l'admin n'est servi sur le port public.
- **OAuth 2.1** : PKCE obligatoire (S256), codes à usage unique valables 5 min, access tokens de
  1 h, refresh tokens tournants (30 j). L'enregistrement dynamique n'accepte que les redirect URIs
  de claude.ai/claude.com (`CARDBRAIN_ALLOWED_REDIRECT_URIS`), avec un nombre limité de clients.
- **Consentement derrière le bastion** : même si quelqu'un enregistre un client, il ne peut obtenir
  de token qu'avec ton approbation sur l'admin.
- **Tokens stockés hachés** (SHA-256), révocables depuis l'interface (tokens statiques et clients OAuth).
- **Scopes** : `cardbrain:read` toujours accordé ; `cardbrain:write` (pour la future écriture) seulement
  si tu coches la case au consentement.
- **Admin** : CSRF sur tous les formulaires, CSP stricte, `X-Frame-Options: DENY`, Basic Auth optionnelle.
- **Public** : contrôle des en-têtes Host/Origin (protection DNS rebinding), limitation de débit par IP.
- **Mythic Tools** : une page à la fois, uniquement les liens que tu as ajoutés, 1×/jour par défaut.

## Développement

```bash
uv sync
uv run playwright install chromium
uv run pytest
uv run cardbrain          # public :8000, admin :8080, données dans ./data
```

Variables : voir `.env.example` (préfixe `CARDBRAIN_`).

### Comment marche la synchro
mythic.tools est une application Nuxt qui charge ses données depuis `api.mythic.tools`. Cette API
refuse les appels qui ne viennent pas de l'application web, et les liens de partage utilisent des codes
courts (`/user/5V7gN6/deck/3yHBEL`) que seule l'application convertit en identifiants numériques.
CardBrain ouvre donc la page dans Chromium headless et lit la réponse JSON que l'application reçoit
(`/user/{id}/deck/{id}` ou `/user/{id}/list/{id}`), en lui demandant au passage toutes les cartes d'un coup.

## Feuille de route

- **v2** – Connexion de ta session Mythic Tools (Google) : collection complète, decks privés.
- **v3** – Écriture : création et mise à jour de decks dans Mythic Tools, avec aperçu, confirmation
  et sauvegarde avant modification.
