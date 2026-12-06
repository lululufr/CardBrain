# CardBrain sur iPhone

L’app Rangement de CardBrain : le plan de tes boîtes et classeurs, monter et démonter un deck arrêt par arrêt, retrouver une carte.
Expo (React Native), elle parle au serveur CardBrain par `/app/v1` avec un jeton créé dans l’admin.

## Essayer sur l’iPhone

1. Dans l’admin CardBrain, page **Accès**, bouton **Connecter l’app iPhone** : un QR code et un code à copier.
2. Sur le PC, depuis ce dossier :

   ```bash
   npm install
   npx expo start
   ```

3. Sur l’iPhone, installe **Expo Go** (App Store), puis scanne avec l’appareil photo le QR code affiché par `expo start` (pas celui de l’admin) : l’app s’ouvre dans Expo Go.
4. Dans l’app : **Coller le code** (copié depuis l’admin) ou **Scanner le QR code** de l’admin.

L’iPhone et le PC doivent être sur le même réseau ; sinon `npx expo start --tunnel`.

## Vérifier avant de livrer

```bash
npx expo lint
npx tsc --noEmit
```

Ajouter un module : `npx expo install <module>` (jamais `npm install <module>`), pour garder des versions compatibles avec le SDK.
