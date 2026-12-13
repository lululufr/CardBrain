---
name: modif-deck
description: "Modifier un deck Magic : récap des cartes qui entrent et sortent au format git diff, puis application dans Mythic Tools après « oui ». Pour tout ajout, retrait, échange ou upgrade."
---

# Modifier un deck : récap diff → « oui » → Mythic Tools

Avant de changer un deck, l'utilisateur veut voir exactement quelles cartes entrent et sortent, deck par
deck, toujours dans le même format visuel, pour décider d'un coup d'œil. Mythic Tools est la source de vérité,
et la collection est physique : une carte qui entre est prise dans un classeur (ou un autre deck), une carte qui
sort retourne dans son classeur. C'est pour ça que rien ne s'écrit dans Mythic avant son « oui », et que le
récap dit d'où vient et où va chaque carte, et ce que le changement fait à l'équilibre du deck.

Les outils cités sont ceux du connecteur CardBrain.

## Quand l'utiliser

Toute demande qui change le contenu d'un deck : ajouter, retirer, remplacer, améliorer (upgrades, budget,
EDHREC), couper à 100, déplacer une carte d'un deck à un autre, changer de commandant, créer ou supprimer un
deck, appliquer des suggestions faites plus tôt dans la conversation. Même si la demande dit « fais-le », le
récap passe d'abord : c'est lui que l'utilisateur valide.

Une simple question (analyse, stats, prix, « qu'est-ce que tu changerais ? ») n'écrit rien. Mais dès que tu
proposes des changements précis pour un deck, présente-les dans ce format, pour que l'utilisateur puisse
répondre « oui ».

## Déroulé

1. **Lire le deck tel qu'il est dans Mythic.** `list_drafts` donne le brouillon du deck (`in_mythic` = son
   lien Mythic), `get_draft` sa liste en texte, prête à modifier, et `get_deck` le deck synchronisé avec, pour
   chaque carte, son coût (`mana_cost`) et son marqueur (`collection`, `from`). Si l'utilisateur vient de
   modifier le deck dans Mythic, lance d'abord `trigger_sync deck=<nom>`.
2. **Écrire la nouvelle liste dans le brouillon du deck** : `save_draft` avec le `draft_id` de ce brouillon.
   Un deck Mythic a un seul brouillon : ne crée pas de nouveau brouillon pour lui. S'il n'en a pas, crées-en un
   à partir de la liste de `get_deck`, modifiée.
3. **Demander l'aperçu** : `mythic_update_deck(draft_id, confirm=false)`, avec `deck=<nom ou lien>` seulement
   si le brouillon n'est pas encore relié à ce deck. Construis le récap à partir de ses `added` / `removed` :
   ils sont calculés sur le deck relu dans Mythic, et la confirmation n'appliquera que ces changements-là. S'ils
   contiennent un changement que l'utilisateur n'a pas demandé (deck modifié dans Mythic entre-temps, ou ancien
   changement resté dans le brouillon), corrige le brouillon et redemande l'aperçu, ou signale-le dans le bilan.
   Si `problems` n'est pas vide, mets-les dans le bilan et ne propose pas d'appliquer avant qu'ils soient réglés.
4. **Réunir ce que montre le récap** :
   - provenance des entrées : `plan_deck_build(decklist=<les cartes ajoutées>)` dit pour chacune si elle est
     libre dans un classeur (`from_binders`), dans un autre deck (`from_other_decks`) ou à acheter (`to_buy`,
     avec prix). Les terrains de base n'y figurent pas. Le nom du classeur n'y est pas : prends-le dans les
     `locations` de `search_library(query='!"Carte A" or !"Carte B"')`.
   - destination des sorties : dans `get_deck`, une carte `owned` retourne dans son classeur (`from`) ; une
     carte `proxy`, ou pas prise dans la collection (tout autre marqueur), sort simplement du deck sans que
     rien ne bouge dans les classeurs.
   - coût : `mana_cost` de `get_deck` pour les sorties ; pour les entrées, `get_card` si tu n'es pas certain.
   - compteurs par catégorie : `analyze_deck(deck=<deck>, include_combos=false)` pour l'avant et
     `analyze_deck(draft_id=<brouillon>, include_combos=false)` pour l'après (voir « Catégories et
     compteurs »). Ce sont les chiffres de CardBrain : ils restent cohérents avec ses autres analyses.
5. **Envoyer le récap** (format ci-dessous) et s'arrêter là : aucune écriture dans Mythic dans ce message.
6. **Attendre la réponse.**
   - « oui » (ou ok, vas-y, go, valide…) → `mythic_update_deck(..., confirm=true)` avec les mêmes paramètres.
     Plusieurs decks : un appel par deck, dans l'ordre des blocs du récap.
   - Une modification (« oui mais garde X », « mets plutôt Y ») → refais les étapes 2 à 5 et renvoie un récap
     complet : le « oui » vaut pour un récap précis, pas pour une version que l'utilisateur n'a pas vue.
   - « non » ou abandon → remets dans le brouillon la liste d'avant l'étape 2 (`save_draft`). Sinon le
     brouillon garde des changements refusés, et le prochain aperçu les reproposerait.
7. **Montrer le résultat dans le même format** (voir « Après application »). Si Mythic répond que le deck a
   changé depuis l'aperçu, rien n'a été fait : renvoie le nouveau récap et redemande.


### Cas particuliers

- **Déplacer une carte d'un deck A vers un deck B** : deux blocs, A d'abord (`- … ➡️B`), puis B (`+ … 🔁A`).
  Applique A avant B : la carte revient dans son classeur, puis B la prend.
- **Carte ajoutée qui n'est que dans un autre deck** : par défaut, l'autre deck ne bouge pas, et la carte reste
  à acheter (`🛒42€ (Lyra)`). Dis sous le bloc qu'elle peut être déplacée (cas précédent) si l'utilisateur le
  veut.
- **Changement de commandant** : catégorie `👑 Commandant`. Mythic ne peut pas le faire sur place, l'aperçu le
  signale : le deck est supprimé puis recréé, son lien et ses parties enregistrées sont perdus. Mets-le en ⚠️
  sous le bloc ; au « oui », `recreate=true` (plus `deck_name` si l'aperçu le demande).
- **Nouveau deck** : même format, toutes les lignes en `+`, première ligne `@@ 🆕 <nom> · 0→100 @@`, et les
  compteurs ne montrent que l'après (`@@ 🌱 Rampe 11 @@`). Aperçu avec `mythic_create_deck(draft_id,
  confirm=false)`, puis `confirm=true` au « oui ».
- **Supprimer un deck** : un bloc avec une seule ligne `- Deck entier · <n> cartes · <p> parties`, d'après
  l'aperçu de `mythic_delete_deck`, et sous le bloc : les cartes reliées retournent dans leurs classeurs,
  c'est définitif.
- **Écriture impossible** (`mythic_status` : pas connecté, ou `can_write` faux) : envoie quand même le récap
  et dis en ⚠️ ce qui bloque et comment le régler.

## Catégories et compteurs

Les cartes du diff sont groupées par catégorie, dans cet ordre. Les compteurs viennent des `roles` et
`counts` de `analyze_deck` :

| Catégorie | Compteur (analyze_deck) | Plage conseillée |
|---|---|---|
| 👑 Commandant | — | — |
| 🌱 Rampe | `roles.ramp.count` | `typical_commander_range` |
| 💰 Ressources | `roles.card_draw.count` | `typical_commander_range` |
| ⚔️ Removal | `roles.removal.count` | `typical_commander_range` |
| 💥 Wipes | `roles.board_wipes.count` | `typical_commander_range` |
| 🛡️ Protection | cartes distinctes de `roles.protection` + `roles.counterspells` | — |
| 🎯 Synergie | — (le plan de jeu du deck, ses créatures de thème, ses conditions de victoire) | — |
| 🏔️ Terrains | `counts.lands` | `mana_base.recommended_lands` |
| 🧩 Autres | — | — |

Puis, s'ils changent, 🗂️ Sideboard et 💭 Maybeboard (sans compteur).

- **Où ranger une carte** : dans une catégorie où CardBrain la compte (elle figure dans les `cards` de ce rôle,
  avant ou après) ; sinon 🎯 Synergie, 🏔️ Terrains ou 🧩 Autres. Si elle compte dans plusieurs, range-la
  dans celle qui décrit le mieux son usage dans ce deck (Path to Exile → ⚔️ Removal, même si elle compte aussi
  en Rampe), et ajoute en fin de ligne l'icône des autres : `+🌱`. Ainsi chaque compteur s'explique par les
  lignes du bloc.
- **En-tête de catégorie** : `@@ 🌱 Rampe 11→10 @@` quand le compteur change, `@@ 🌱 Rampe 11 @@` quand il ne
  change pas, `@@ 🎯 Synergie @@` pour une catégorie sans compteur.
- **Plage conseillée** : quand un compteur qui a une plage change, dis dans quel sens va le changement :
  - il s'en éloigne ou en sort : `@@ 🏔️ Terrains 36→35 ⚠️41 @@`
  - il s'en rapproche sans l'atteindre : `@@ ⚔️ Removal 16→14 👍8-12 @@`
  - il y entre : `@@ 🌱 Rampe 9→10 ✅ @@`
  - il y était et y reste : rien.
  Un compteur qui ne change pas n'a pas de mention : le récap parle du changement, pas de tout le deck.
- **Catégorie touchée seulement par une carte rangée ailleurs** (son `+💰`) : son en-tête apparaît quand même,
  sans ligne dessous, pour que son compteur soit visible.

## Format du récap

L'utilisateur lit souvent sur téléphone : le récap doit tenir en largeur sans défiler. Vise 36 caractères au
plus par ligne de bloc ; s'il faut raccourcir, raccourcis le détail (nom de classeur ou de deck), jamais le nom
de la carte.

Toujours ce gabarit : un bloc ```` ```diff ```` par deck (dans l'ordre où on les appliquera), le bilan, une
remarque, puis la question. Le bloc `diff` colore les entrées en vert et les sorties en rouge, comme un git
diff ; les icônes disent d'où vient et où va chaque carte, et les compteurs ce que devient l'équilibre du
deck. Pas de titre ni de légende : la première ligne du bloc nomme le deck, et les icônes sont toujours les
mêmes.

Exemple :

````markdown
```diff
@@ Lyra · 100→100 @@
@@ ⚔️ Removal 9 @@
+ Generous Gift 2W 📦Deluxe
- Swords to Plowshares W ➡️Eirdu
```

```diff
@@ Eirdu · 100→100 @@
@@ 🌱 Rampe 11 @@
+ Arcane Signet 2 📦Deluxe
+ Smothering Tithe 3W 🛒42€
- Mind Stone 2 ↩️bulk +💰
- Prismatic Lens 2 ↩️Classeur
@@ 💰 Ressources 20→19 @@
@@ ⚔️ Removal 16 @@
+ Swords to Plowshares W 🔁Lyra
- Pacifism 1W 🎭
```

🟩+4 🟥−4 · 🛒42€ · 📊 Lyra 100 · Eirdu 100

💡 Eirdu : rampe de meilleure qualité, removal à 1 mana.

**On applique dans Mythic ?**
````

Règles du bloc :
- Première ligne : `@@ <deck> · <avant>→<après> @@`, avec le nom court du deck (son premier mot : Eirdu,
  Lyra, Kozilek) et le nombre de cartes commandant + deck principal (sans sideboard ni maybeboard).
- Puis les catégories qui changent (voir « Catégories et compteurs »), dans l'ordre du tableau. Les
  catégories que le changement ne touche pas n'apparaissent pas.
- Dans chaque catégorie, les entrées `+` d'abord, puis les sorties `-`, chacune par ordre alphabétique.
- Ligne de carte : `± <nom> <coût> <icône><détail>`, séparés par une seule espace (aligner en colonnes
  élargirait les lignes).
  - nom tel que Mythic l'écrit (anglais), pour que l'utilisateur le retrouve dans Mythic ; pour une carte à
    deux faces, la première face seulement. Quantité seulement au-delà de 1 : `+ Swamp ×2`.
  - coût sans accolades : `{2}{W}` → `2W`, `{W}{B}` → `WB`, `{X}{R}` → `XR` ; rien pour un terrain.
  - icônes des entrées, collées au détail : `📦<classeur>` (exemplaire libre) · `🔁<deck>` (vient d'un autre
    deck) · `🛒<prix>€` (à acheter) · `🛒<prix>€ (<deck>)` (seul exemplaire dans un autre deck, qui le garde).
  - icônes des sorties : `↩️<classeur>` (y retourne) · `➡️<deck>` (part dans un autre deck) · `🎭` (proxy) ·
    `🚫` (pas prise dans la collection : rien ne bouge dans les classeurs).
  - noms courts pour les classeurs et les decks (Deluxe, bulk, Classeur, Lyra) ; prix arrondi à l'euro, ou à
    0,1 € sous 10 € (`🛒42€`, `🛒2,4€`).
  - en dernier, `+🌱` etc. si la carte compte aussi dans d'autres catégories.
- Rien d'autre dans le bloc.

Sous les blocs, chaque élément dans son propre paragraphe (séparé par une ligne vide, sinon le chat les
colle sur une seule ligne) :
- **Bilan** : `🟩+n 🟥−n`, puis `· 🛒<total>€` s'il y a des achats, puis `· 📊` avec la taille finale
  (`📊100` pour un deck, `📊 Lyra 100 · Eirdu 100` pour plusieurs). En Commander, une taille différente de 100
  s'écrit `📊⚠️99`.
- **Remarque** : une ligne `💡` pour le pourquoi des changements, et une ligne `⚠️` par problème (taille,
  commandant, carte non reconnue, `problems` de l'aperçu, écriture impossible).
- **Question**, seule sur la dernière ligne : `**On applique dans Mythic ?**`

## Après application

Même format, pour que l'utilisateur compare d'un coup d'œil avec ce qu'il a validé :

````markdown
**✅ Appliqué dans Mythic**

```diff
@@ Eirdu · 100 @@
@@ 🌱 Rampe 11 @@
+ Arcane Signet 2 📦Deluxe
+ Smothering Tithe 3W 🛒42€
- Mind Stone 2 ↩️bulk +💰
- Prismatic Lens 2 ↩️Classeur
@@ 💰 Ressources 20→19 @@
@@ ⚔️ Removal 16 @@
+ Swords to Plowshares W 🔁Lyra
- Pacifism 1W 🎭
```

🟩+3 🟥−3 · 📊100 · 🔄

⚠️ Smothering Tithe n'est pas possédée : elle est dans ta liste d'achat.
````

- Le bloc reprend ce qui a été réellement fait (`added` / `removed` du résultat), avec les mêmes compteurs.
- `🔄` quand le résultat dit que CardBrain a relu le deck (`synced_in_cardbrain`).
- Ensuite, les `warnings` du résultat, chacun en ⚠️ avec ce qu'il reste à faire. Ce qui n'a pas été appliqué
  est dit clairement et n'apparaît pas comme fait dans le bloc.
