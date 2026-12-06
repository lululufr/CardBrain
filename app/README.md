# CardBrain sur iPhone

L’app Rangement de CardBrain : le plan de tes boîtes et classeurs, monter et démonter un deck arrêt par arrêt, retrouver une carte.
Expo (React Native), elle parle au serveur CardBrain par `/app/v1` avec un jeton créé dans l’admin.

## L’installer sur l’iPhone (app web)

Le serveur CardBrain sert l’app à l’adresse `https://<ton serveur>/app/`. Pas de compte Apple, pas de PC allumé :

1. Dans l’admin : **Réglages › Claude › App iPhone**. Scanne le QR code de l’adresse avec l’appareil photo de l’iPhone (ou ouvre l’adresse dans Safari).
2. Dans Safari : Partager › **Sur l’écran d’accueil**. Ouvre CardBrain depuis son icône : elle s’ouvre en plein écran.
3. Dans l’admin, **Connecter l’app iPhone** ; dans l’app, **Scanner le QR code**.

La connexion se fait dans l’app ouverte depuis l’icône : elle ne partage pas le stockage de Safari.

## Mettre à jour l’app web

Le serveur n’a pas Node.js : la version web est construite ici et commitée dans `cardbrain/webapp/`.

```bash
npm --prefix app run build:web
```

Après chaque changement dans `app/`, relance-le et commite `cardbrain/webapp/` avec le changement : un test (`tests/test_webapp.py`) compare l’export aux sources et bloque le déploiement s’il est en retard.

## Développer

```bash
npm install
npx expo start          # Expo Go sur l’iPhone (même Wi-Fi), ou w pour le navigateur
npx expo lint
npx tsc --noEmit
```

Ajouter un module : `npx expo install <module>` (jamais `npm install <module>`), pour garder des versions compatibles avec le SDK.
