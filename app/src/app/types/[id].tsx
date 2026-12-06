// A storage type: forme, ordre, then the scan, chosen by hand (the one that fits is marked « conseillé »).

import { Stack, useLocalSearchParams } from 'expo-router';
import { useState } from 'react';
import { ScrollView, StyleSheet, TextInput, View } from 'react-native';

import { Button, Chip, ErrorBox, Icon, Loading, Txt, styles as ui } from '@/components/ui';
import { ApiError, type Forme, type Options, type StorageType } from '@/lib/api';
import { confirm } from '@/lib/confirm';
import { leave } from '@/lib/nav';
import { ORDRE_LABEL, SCAN_LABEL } from '@/lib/labels';
import { useApi, useSession } from '@/lib/session';
import { C, R } from '@/lib/theme';

const DECOUPE: Record<Forme, string> = {
  boite: 'Rangées séparées par des intercalaires',
  classeur: 'Pages de 9 cases (3 × 3), recto verso',
  vrac: 'Aucun : tout est ensemble',
  deck: 'Un deck par boîte',
};

const SCAN_TEXT: Record<string, string> = {
  piles: 'Chaque carte scannée dit sur quelle pile la poser, puis où l’insérer.',
  page: 'Une photo par page, les 9 cases reconnues d’un coup.',
  rafale: 'Les cartes passent à la suite, CardBrain les compte dans ce contenant.',
  verif: 'Tout le contenant passe au scan, CardBrain dit ce qui manque et ce qui est en trop par rapport à Mythic.',
  aucun: 'Tu ranges en suivant le plan, rien à scanner.',
};

function derivedName(forme: Forme, ordre: string) {
  if (forme === 'deck') return 'Deck box';
  if (forme === 'vrac') return 'Vrac';
  if (forme === 'classeur') return ordre === 'cases_fixes' ? 'Classeur libre' : 'Classeur trié';
  return ordre === 'aucun' ? 'Boîte sans ordre' : 'Boîte triée';
}

function placeText(forme: Forme, ordre: string, scan: string) {
  if (forme === 'deck') return ['Deck box Aerid', 'Le deck : sa liste vient de Mythic.'];
  if (forme === 'vrac' || ordre === 'aucun') return ['Tiroir', 'Le contenant seulement : sans ordre, pas de place plus précise.'];
  if (forme === 'classeur' && ordre === 'cases_fixes') {
    return scan === 'page'
      ? ['Collection Deluxe › p. 1 › case 6', 'Page + case, relevée à la photo : chaque carte garde sa case.']
      : ['Collection Deluxe', 'Le classeur seulement : sans photo des pages, la case n’est pas relevée.'];
  }
  if (forme === 'classeur') return ['Classeur › p. 2 › case 4', 'Page + case, calculée. Une carte ajoutée décale les suivantes.'];
  return ['Boîte 2 › Vert › après Puppet Crafting', 'Rangée + voisines, calculée : rien à saisir.'];
}

export default function TypeScreen() {
  const { id } = useLocalSearchParams<{ id: string }>();
  const isNew = id === 'new';
  const options = useApi<Options>('/options');
  const types = useApi<{ types: StorageType[] }>(isNew ? null : '/types');
  const existing = types.data?.types.find((t) => String(t.id) === id) ?? null;

  const error = options.error ?? types.error;
  if (error) return <View style={styles.page}><ErrorBox message={error.message} /></View>;
  if (!options.data || (!isNew && !existing)) return <Loading />;
  return <TypeForm id={isNew ? null : id} initial={existing} opts={options.data} />;
}

function TypeForm({ id, initial, opts }: { id: string | null; initial: StorageType | null; opts: Options }) {
  const isNew = id === null;
  const { call } = useSession();
  const [forme, setForme] = useState<Forme>(initial?.forme ?? 'boite');
  const [ordre, setOrdre] = useState(initial?.ordre ?? 'couleur_nom');
  // null: the suggested scan, which follows the forme and the ordre until the user picks another one.
  const [scan, setScan] = useState<string | null>(initial && initial.scan !== initial.suggested_scan ? initial.scan : null);
  const [name, setName] = useState(initial?.name ?? '');
  const [nameEdited, setNameEdited] = useState(!!initial);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const formeOpt = opts.formes.find((f) => f.key === forme);
  const suggested = opts.suggested[`${forme}:${ordre}`] ?? 'aucun';
  const chosen = scan && formeOpt?.scans.includes(scan) ? scan : suggested;
  const shownName = nameEdited ? name : derivedName(forme, ordre);
  const [place, precision] = placeText(forme, ordre, chosen);

  const pickForme = (f: Forme) => {
    const next = opts.formes.find((o) => o.key === f);
    setForme(f);
    setOrdre(next?.ordres[0] ?? 'aucun');
    setScan(null);
  };

  const save = async () => {
    setSaving(true);
    setError(null);
    try {
      await call(isNew ? '/types' : `/types/${id}`, { method: isNew ? 'POST' : 'PUT', body: { name: shownName, forme, ordre, scan: chosen } });
      leave('/types');
    } catch (e) {
      setError(e instanceof ApiError ? e.message : String(e));
    } finally {
      setSaving(false);
    }
  };

  const remove = async () => {
    if (!(await confirm(`Supprimer « ${shownName} » ?`, 'Ce type ne sert à aucun contenant.', 'Supprimer'))) return;
    try {
      await call(`/types/${id}`, { method: 'DELETE' });
      leave('/types');
    } catch (e) {
      setError(e instanceof ApiError ? e.message : String(e));
    }
  };

  return (
    <ScrollView contentInsetAdjustmentBehavior="automatic" keyboardShouldPersistTaps="handled" contentContainerStyle={styles.page}>
      <Stack.Screen options={{ title: isNew ? 'Nouveau type' : shownName }} />
      <Txt variant="small">Décris-le une fois : CardBrain en déduit la place des cartes et te conseille un scan.</Txt>

      <View style={{ gap: 8 }}>
        <Txt variant="overline">Nom</Txt>
        <TextInput value={shownName} onChangeText={(t) => { setName(t); setNameEdited(true); }} style={ui.input} maxLength={60}
          placeholderTextColor={C.muted} />
      </View>

      <Step label="1 · Forme">
        {opts.formes.map((f) => <Chip key={f.key} label={f.label} active={f.key === forme} onPress={() => pickForme(f.key)} />)}
      </Step>

      <View style={{ gap: 8 }}>
        <Txt variant="overline">2 · Découpage</Txt>
        <View style={styles.static}><Txt variant="body">{DECOUPE[forme]}</Txt></View>
      </View>

      <Step label="3 · Ordre">
        {formeOpt?.ordres.map((o) => (
          <Chip key={o} label={ORDRE_LABEL[o] ?? o} active={o === ordre} onPress={() => { setOrdre(o); setScan(null); }} />
        ))}
      </Step>

      <Step label="4 · Scan, au choix">
        {formeOpt?.scans.map((s) => (
          <Chip key={s} label={s === suggested ? `${SCAN_LABEL[s]} · conseillé` : SCAN_LABEL[s]} active={s === chosen} onPress={() => setScan(s)} />
        ))}
      </Step>

      <View style={styles.result}>
        <Txt variant="overline">Ce que ça donne</Txt>
        <View style={styles.line}>
          <View style={styles.badge}><Icon name="pin" size={16} color={C.accent} /></View>
          <View style={{ flex: 1, gap: 2 }}>
            <Txt variant="small">Place d’une carte</Txt>
            <Txt variant="strong" style={{ color: C.accent }}>{place}</Txt>
            <Txt variant="small">{precision}</Txt>
          </View>
        </View>
        <View style={styles.line}>
          <View style={styles.badge}><Icon name="scan" size={16} color={C.accent} /></View>
          <View style={{ flex: 1, gap: 2 }}>
            <Txt variant="small">Scan</Txt>
            <Txt variant="strong">{SCAN_LABEL[chosen]}</Txt>
            <Txt variant="small">{SCAN_TEXT[chosen]}</Txt>
            {chosen !== suggested ? <Txt variant="small" style={{ color: C.accent }}>Conseillé pour ce type : {SCAN_LABEL[suggested]}</Txt> : null}
            {chosen !== 'aucun' ? <Txt variant="small">Le scan arrive dans une prochaine version de l’app.</Txt> : null}
          </View>
        </View>
      </View>

      {error ? <ErrorBox message={error} /> : null}
      <Button label="Enregistrer le type" onPress={save} loading={saving} disabled={!shownName.trim()} />
      {initial && !initial.builtin && !initial.used ? (
        <Button label="Supprimer ce type" variant="danger" icon="trash" onPress={remove} />
      ) : null}
    </ScrollView>
  );
}

function Step({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <View style={{ gap: 8 }}>
      <Txt variant="overline">{label}</Txt>
      <View style={{ flexDirection: 'row', flexWrap: 'wrap', gap: 8 }}>{children}</View>
    </View>
  );
}

const styles = StyleSheet.create({
  page: { padding: 16, paddingBottom: 48, gap: 20 },
  static: { padding: 14, borderRadius: R.lg, backgroundColor: C.surface2, borderWidth: 1, borderColor: C.border },
  result: { padding: 14, borderRadius: R.xl, backgroundColor: C.surface, borderWidth: 1, borderColor: C.accent, gap: 12 },
  line: { flexDirection: 'row', gap: 12 },
  badge: { width: 32, height: 32, borderRadius: R.sm, backgroundColor: C.accentSoft, alignItems: 'center', justifyContent: 'center' },
});
