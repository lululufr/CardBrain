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

## Ce que Claude peut faire

| Outil MCP | Rôle |
|---|---|
| `library_stats` | Vue d'ensemble : cartes uniques, exemplaires, valeur, répartition par couleur, type et **rôle** (ramp, removal…) |
| `list_sources` | Decks et classeurs synchronisés (format, commandant, couleurs, état) |
| `search_library` | Recherche dans **tes** cartes avec la **syntaxe Scryfall** (voir ci-dessous) : texte, types, couleurs, identité, mots-clés, **rôles fonctionnels**, prix, popularité EDHREC, emplacement des exemplaires |
| `get_card` | Fiche complète d'une carte (possédée ou non) : texte EN/FR, tags, rang EDHREC, prix, où sont tes exemplaires |
| `get_deck` | Contenu d'un deck / classeur, par board et par type |
| `check_cards` | Vérifie rapidement une liste : possédé / manquant / ambigu |
| `analyze_deck` | Analyse complète d'un deck synchronisé ou d'une decklist : légalité, courbe, symboles vs sources de mana, rôles vs fourchettes Commander, **bracket officiel** (game changers, MLD, tours supplémentaires, combos à 2 cartes), combos, valeur et coût des cartes manquantes |
| `find_combos` | Combos Commander Spellbook présents, et **à une carte près** (en indiquant si tu possèdes la pièce manquante) ; aussi sur **toute ta bibliothèque** pour un commandant |
| `scryfall_search` | Recherche dans **toutes** les cartes Magic (syntaxe Scryfall complète), avec ce que tu possèdes déjà |
| `edhrec_commander` | Thèmes, commandants similaires et cartes recommandées (synergie, taux d'inclusion) pour un commandant, marquées possédées ou non |
| `edhrec_average_deck` | Deck moyen EDHREC d'un commandant et la part que tu possèdes déjà |
| `simulate_deck` | Simulation (goldfish) : mulligans, terrains à chaque tour, ramp en main de départ, tour où le commandant arrive, plus conseils de base de mana (nombre de terrains, sources par couleur façon Karsten) |
| `sample_hands` | Mains de départ et pioches suivantes, pour te coacher sur les mulligans et les premiers tours |
| `compare_with_edhrec` | Recouvrement avec le deck moyen, cartes à forte synergie manquantes (possédées ou à acheter, avec prix), choix atypiques |
| `suggest_upgrades` | Plan d'amélioration : d'abord tes cartes, puis les meilleurs achats synergie/prix dans un budget, avec les coupes |
| `suggest_commanders` | Les commandants que tu possèdes et que ta collection permet le mieux de construire |
| `save_draft` / `list_drafts` / `get_draft` / `delete_draft` | Les decks que Claude te construit, conservés (avec versions) dans CardBrain |
| `plan_deck_build` | Où prendre chaque carte d'un deck : classeurs d'abord, puis autres decks (nommés), le reste à acheter (avec prix) |
| `card_availability` | Exemplaires libres dans les classeurs ou déjà engagés dans des decks |
| `deck_changes` / `collection_changes` | Ce qui a changé dans un deck ou dans la collection entre deux synchronisations |
| `deck_game_stats` | Parties, victoires et défaites enregistrées dans Mythic Tools |
| `wishlist_add` / `wishlist` / `wishlist_remove` | Liste de souhaits avec prix cible (notification quand il est atteint) |
| `price_alerts` / `set_alert_thresholds` | Alertes de prix récentes et seuils |
| `mythic_status` | Connexion de CardBrain à ton compte Mythic Tools et dernières modifications faites |
| `mythic_create_deck` | Crée un brouillon comme vrai deck dans Mythic Tools (aperçu d'abord, puis confirmation) |
| `mythic_add_cards` | Ajoute des cartes à un deck existant de Mythic Tools (aperçu, puis confirmation) |
| `mythic_update_deck` | Applique un brouillon modifié (ajouts **et retraits**) au deck que CardBrain en a créé |
| `mythic_link_collection` | Prend dans tes classeurs les cartes libres qui manquent à un deck existant |
| `mythic_discover` | Trouve tous tes decks et classeurs (même privés) et les ajoute, plus besoin de coller les liens |
| `mythic_delete_deck` | Supprime un deck que CardBrain a lui-même créé (jamais un autre) ; ses cartes retournent dans leurs classeurs |
| `arena_export` | Texte d'import MTG Arena d'un deck (Brawl historique pour un Commander), cartes absentes d'Arena mises de côté |
| `shopping_list` | Cartes à acheter pour un deck, avec prix et total, prête à coller dans Cardmarket |
| `price_report` | Valeur de la collection dans le temps, plus fortes hausses / baisses (pondérées par tes quantités, foil compris), cartes les plus chères, valeur qui dort dans les classeurs |
| `price_history` | Historique quotidien du prix de chaque impression possédée d'une carte |
| `trigger_sync` | Relance une synchronisation : tout, ou **un seul deck / classeur** (une vingtaine de secondes) |

Exemple : *« Construis-moi un deck Commander autour de Niv-Mizzet avec mes cartes, vise le bracket 3, et
dis-moi ce qu'il faudrait acheter pour moins de 30 €. »*

### Recherche façon Scryfall (dans ta bibliothèque)

Claude ne lit jamais toute ta collection : il cherche directement ce qu'il lui faut.

| Exemple | Signification |
|---|---|
| `otag:removal id<=ur f:commander` | removal jouable sous un commandant izzet |
| `(otag:ramp or otag:mana-rock) -t:land order:edhrec` | ramp hors terrains, par popularité |
| `o:"whenever you cast" t:creature mv<=3` | texte de règles (EN ; aussi `o:/regex/`) |
| `kw:flying pow>=4 r>=rare` | mot-clé, force, rareté |
| `is:commander` `is:gamechanger` `is:partner` | propriétés |
| `in:binder qty>=2` `deck:Jace board:main` | où sont les exemplaires |
| `eur<2` `edhrec<1000` | prix, popularité |

Rôles disponibles (`otag:`, tags de Scryfall Tagger) : ramp, mana-rock, mana-dork, land-ramp, cost-reducer,
mana-doubler, draw, card-advantage, cantrip, loot, wheel, tutor, removal, creature-removal, artifact-removal,
enchantment-removal, board-wipe, counterspell, bounce, graveyard-hate, protection, recursion, reanimate,
sac-outlet, blink, clone, copy, anthem, lord, gives-haste, untapper, discard, mill, self-mill, burn, lifegain,
fog, extra-turn, mass-land-denial, alternate-win-condition.

La même recherche est disponible dans l'onglet **Cartes** de l'interface.

### Brouillons et entraînement

Chaque deck que Claude construit est enregistré comme **brouillon** : tu le retrouves dans l'onglet Decks avec
les cartes possédées / à acheter, un bouton **Copier pour Mythic Tools** (import par collage) et un bouton
**S'entraîner**. Le mode entraînement (pour les brouillons comme pour tes decks synchronisés) est un goldfish :
main de départ, mulligan (le premier gratuit), pioche, tours, jouer / engager / défausser, points de vie.

### Application mobile

L'interface s'installe sur l'écran d'accueil du téléphone (« Ajouter à l'écran d'accueil ») et fonctionne comme
une application : navigation sans rechargement, recherche instantanée, chargement continu des résultats,
mise à jour automatique pendant les synchronisations, graphiques de prix interactifs.

### Suivi des prix

Chaque jour (et après chaque synchronisation), CardBrain relève le prix Cardmarket de chaque impression que
tu possèdes, via Scryfall, et la valeur totale de la collection. Claude s'en sert avec `price_report` pour te
conseiller : ce qui monte, ce qui baisse, ce qui vaut la peine d'être échangé ou revendu, ce qu'il faut acheter
maintenant. L'historique commence au premier relevé : les variations apparaissent dès le deuxième jour.
L'onglet **Prix** de l'interface montre la courbe de valeur, les variations sur 1, 7, 30 ou 90 jours et les
cartes les plus chères.

### Écrire dans Mythic Tools

Mythic Tools n'a pas d'API publique d'écriture et signe ses requêtes côté application : CardBrain ne les imite
pas. Il **pilote le vrai site** dans un navigateur sans interface, connecté avec ta session, et clique comme tu
le ferais (créer le deck, importer la liste). Pour connecter ton compte : onglet **Claude** → « Mythic Tools
(écriture) », puis suis les trois étapes (un code à coller dans la console de mythic.tools copie ta session, que
tu colles dans CardBrain). La session reste dans un profil de navigateur privé sur ton serveur ; le bouton
« Déconnecter » l'efface.

Garde-fous : Claude montre toujours un aperçu et n'écrit qu'après ton accord ; il faut avoir coché « Créer et
modifier des decks dans Mythic Tools » en autorisant le connecteur ; chaque écriture est journalisée ; CardBrain
ne supprime que les decks qu'il a créés. Les decks créés sont aussitôt synchronisés (même privés, grâce à la
session).

**La collection est physique.** Chaque deck créé ou complété par CardBrain prend ses cartes dans tes boîtes et
classeurs (« Update to Match Collection » de Mythic : exemplaires libres uniquement, n'importe quelle impression).
Une carte déjà dans un autre deck n'est jamais déplacée : elle est **à acheter**, et la liste d'achat (page du
brouillon ou du deck, outil `shopping_list`) la compte comme telle. Supprimer un deck remet chaque carte dans la
boîte ou le classeur d'où elle venait. CardBrain lit ces liens à chaque synchronisation : un exemplaire de
classeur pris par un deck n'est plus compté comme libre.

**Modifier un deck** créé par CardBrain : modifie son brouillon, puis « Mettre à jour dans Mythic Tools ». Comme
l'import de Mythic ne sait pas retirer de cartes, le deck est supprimé (cartes rendues aux classeurs) puis recréé
et relié à la collection : son lien change et les parties enregistrées dessus dans Mythic sont perdues.

**Découverte automatique** : bouton « Trouver tous mes decks et classeurs » sur l'accueil (ou outil
`mythic_discover`). Ensuite la découverte tourne chaque jour avant la synchronisation ; un élément retiré de
CardBrain n'est pas réajouté.

### Alertes et liste de souhaits

Après chaque relevé de prix, CardBrain vérifie : les cartes que tu possèdes qui bougent fortement en un jour
(15 % et 2 € par défaut), les cartes de ta liste de souhaits qui passent sous ton prix cible, et les variations de
la collection entière. Après chaque synchronisation, il signale aussi la carte qui manquait à un deck ou à un
brouillon et qui vient d'arriver, libre, dans une boîte ou un classeur (achetée, ou retirée d'un autre deck) :
« Anneau solaire est libre pour Jace », avec le classeur où la prendre. Les alertes apparaissent dans l'onglet Prix
et arrivent en **notification** sur ton téléphone (bouton « Activer les notifications » ; sur iPhone, installe
d'abord l'application sur l'écran d'accueil). Au premier passage nocturne, CardBrain importe aussi **90 jours d'historique** depuis
[MTGJSON](https://mtgjson.com/) pour que les courbes soient utiles tout de suite.

### En français

Les noms, types et textes français de tes cartes sont récupérés sur Scryfall (une fois par carte) : l'interface
les affiche, la recherche les comprend (`Anneau solaire`, `o:"piochez une carte"`) et Claude les reçoit.

### Sources de données

- **Mythic Tools** : tes decks et classeurs (liens partagés).
- **[Scryfall](https://scryfall.com/docs/api)** : mots-clés, prix EUR, rang EDHREC, game changers, noms et textes
  français, recherche globale, et tags fonctionnels ([Tagger](https://tagger.scryfall.com/)). Cartes et prix
  chaque jour, tags chaque semaine (~15 min en arrière-plan). Une seule requête à la fois, en respectant les
  limites de débit de Scryfall.
- **[Commander Spellbook](https://commanderspellbook.com/)** : combos et estimation de bracket.
- **[EDHREC](https://edhrec.com/)** : recommandations par commandant (pages JSON publiques, non officielles).

Les réponses externes sont mises en cache (6 à 24 h) et les appels espacés pour rester polis avec ces services.

**Limite actuelle de la synchro** : seuls les liens **partagés** (visibilité « non répertorié » ou « public ») sont lisibles,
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
 ;
- installe et démarre le service systemd `cardbrain`, avec sandboxing (désactivé automatiquement si le
  conteneur LXC ne le permet pas) ;
- active les **mises à jour automatiques** (voir ci-dessous).

| Action | Commande |
|---|---|
| Mettre à jour tout de suite | bouton *Système → Mettre à jour maintenant* de l'admin, ou `/opt/cardbrain/scripts/update.sh` |
| Réinstaller / réparer | relancer la commande `curl … \| bash` (config et données conservées) |
| Modifier la config | éditer `/etc/cardbrain/cardbrain.env` puis `systemctl restart cardbrain` |
| Logs | `journalctl -u cardbrain -f` |
| Sauvegarder | automatique pour la base (voir *Sauvegardes*) ; tout `/var/lib/cardbrain` pour la session Mythic et les clés |

Le code dans `/opt/cardbrain` appartient à root : le service n'a le droit d'écrire que dans `/var/lib/cardbrain`.

### Mises à jour automatiques

`cardbrain-update.timer` vérifie la branche `main` de GitHub **toutes les 10 minutes**. S'il y a un
nouveau commit **dont les tests sont passés sur GitHub** (GitHub Actions, `.github/workflows/tests.yml`, à chaque
push), `scripts/update.sh` :

1. récupère le code (`git merge --ff-only`) ;
2. met à jour les dépendances Python, et Chromium + ses bibliothèques si la version de Playwright a changé ;
3. réinstalle les unités systemd et redémarre `cardbrain` ;
4. vérifie que **la nouvelle version** répond sur `/healthz` ;
5. sinon **revient automatiquement à la version précédente** et ne retente plus ce commit tout seul
   (le bouton de l'admin permet de réessayer).

Un commit dont les tests tournent encore attend le passage suivant ; un commit dont les tests échouent n'est
pas déployé tout seul (la page Système le signale, et *Mettre à jour maintenant* force le déploiement). Sans
dépôt GitHub, ou avec `CARDBRAIN_REQUIRE_CI=false`, cette vérification est sautée.

La page **Système** de l'admin affiche la version en cours, l'état (à jour, mise à jour disponible,
échec / retour arrière), les commits en attente et le journal des mises à jour, avec les boutons
*Vérifier* et *Mettre à jour maintenant*. L'admin tourne sans privilèges : ces boutons déposent
seulement un fichier de demande que `cardbrain-update.path` (root) surveille.

Pour désactiver l'automatisme et garder seulement la notification : `CARDBRAIN_AUTO_UPDATE=false`
dans `/etc/cardbrain/cardbrain.env`. Pour changer la fréquence : `systemctl edit cardbrain-update.timer`.

> Tout commit poussé sur `main` et testé est déployé sur le serveur en quelques minutes : protège l'accès en
> écriture au dépôt GitHub (2FA).

### Sauvegardes

CardBrain copie sa base SQLite **chaque nuit** (avant la synchronisation) et **à chaque démarrage d'une nouvelle
version**, avant ses migrations, dans `/var/lib/cardbrain/backups` (compressée, sans le cache des services
externes). Il garde les 3 dernières copies, la dernière de chacun des 7 derniers jours et celle de chacune des
8 dernières semaines. La page **Système** les liste, permet d'en faire une tout de suite et de les télécharger ;
un échec de la copie nocturne arrive en notification.

Les copies restent sur le même disque que la base : télécharges-en une de temps en temps, ou inclus
`/var/lib/cardbrain` dans les sauvegardes du serveur (Proxmox…). La base ne contient ni la session Mythic Tools
(`mythic-profile/`) ni les clés (`secret.key`, `vapid_private.pem`).

Restaurer une copie (en root) :

```bash
systemctl stop cardbrain
cd /var/lib/cardbrain
cp cardbrain.db cardbrain.db.avant-restauration
rm -f cardbrain.db-wal cardbrain.db-shm
gunzip -c backups/cardbrain-AAAAMMJJ-HHMMSS-daily.db.gz > cardbrain.db
chown cardbrain:cardbrain cardbrain.db
systemctl start cardbrain
```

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
4. claude.ai ouvre la page de consentement sur `adm-cardbrain.lululu.fr` (via ton bastion) :
   clique sur **Autoriser**.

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
- **Admin** : protégé par le bastion (pas de login propre), CSRF sur tous les formulaires, CSP stricte,
  `X-Frame-Options: DENY`.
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
