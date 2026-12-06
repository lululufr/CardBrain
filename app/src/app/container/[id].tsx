// Describe a container once: name, place, capacity, storage type, the Mythic list it holds, its rows.

import { router, Stack, useLocalSearchParams } from 'expo-router';
import { useState } from 'react';
import { KeyboardAvoidingView, Platform, Pressable, ScrollView, StyleSheet, TextInput, View } from 'react-native';

import { FORME_ICON } from '@/components/storage';
import { Button, Card, Chip, ErrorBox, Icon, IconButton, Loading, ManaDot, Pill, Txt, styles as ui } from '@/components/ui';
import { ApiError, type Container, type Plan, type StorageType } from '@/lib/api';
import { confirm } from '@/lib/confirm';
import { leave } from '@/lib/nav';
import { useApi, useSession } from '@/lib/session';
import { typeSummary } from '@/lib/labels';
import { C, CATEGORY_LABEL, CATEGORY_ORDER, MANA, R } from '@/lib/theme';

type RowDraft = { category: string; from_letter: string; label: string };

const BY_COLOUR = ['W', 'U', 'B', 'R', 'G', 'M', 'C', 'L'];

export default function ContainerScreen() {
  const params = useLocalSearchParams<{ id: string; source?: string; name?: string }>();
  const isNew = params.id === 'new';
  const existing = useApi<Container>(isNew ? null : `/containers/${params.id}`);
  const types = useApi<{ types: StorageType[] }>('/types');
  const plan = useApi<Plan>('/plan');

  if (!isNew && existing.error) {
    return <View style={styles.page}><ErrorBox message={existing.error.message} onRetry={existing.reload} /></View>;
  }
  if ((!isNew && !existing.data) || !types.data) return <Loading />;
  return (
    <ContainerForm
      id={isNew ? null : params.id}
      initial={existing.data}
      newSource={params.source ? Number(params.source) : null}
      newName={params.name ?? ''}
      types={types.data.types}
      plan={plan.data}
    />
  );
}

function ContainerForm({ id, initial, newSource, newName, types, plan }: {
  id: string | null;
  initial: Container | null;
  newSource: number | null;
  newName: string;
  types: StorageType[];
  plan: Plan | null;
}) {
  const isNew = id === null;
  const { call, me } = useSession();
  const [name, setName] = useState(initial?.name ?? newName);
  const [place, setPlace] = useState(initial?.place ?? '');
  const [capacity, setCapacity] = useState(initial?.capacity ? String(initial.capacity) : '');
  const [chosenType, setTypeId] = useState<number | null>(initial?.type.id ?? null);
  const [sourceId, setSourceId] = useState<number | null>(initial ? initial.source?.id ?? null : newSource);
  const [rows, setRows] = useState<RowDraft[]>(
    () => initial?.rows.map((r) => ({ category: r.category, from_letter: r.from_letter ?? '', label: r.label ?? '' })) ?? [],
  );
  const [open, setOpen] = useState<number | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const usable = types.filter((t) => t.forme !== 'deck');
  const typeId = chosenType ?? usable[0]?.id ?? null;
  const type = usable.find((t) => t.id === typeId);
  const hasRows = type?.forme !== 'vrac';
  const places = [...new Set((plan?.containers ?? []).map((c) => c.place).filter(Boolean))] as string[];
  // Rows the other containers of the same list already take: a card goes to the first row of its colour.
  const elsewhere = new Map<string, string>();
  for (const c of plan?.containers ?? []) {
    if (c.id === initial?.id || sourceId === null || c.source?.id !== sourceId) continue;
    for (const r of c.rows) {
      const key = `${r.category}|${r.from_letter ?? ''}`;
      if (!elsewhere.has(key)) elsewhere.set(key, c.name);
    }
  }
  const alsoIn = (r: RowDraft) => elsewhere.get(`${r.category}|${r.from_letter.toUpperCase()}`);

  const save = async () => {
    setSaving(true);
    setError(null);
    try {
      const body = {
        name,
        place: place || null,
        capacity: capacity || null,
        type_id: typeId,
        source_id: sourceId,
        rows: hasRows ? rows.map((r) => ({ category: r.category, from_letter: r.from_letter || null, label: r.label || null })) : [],
      };
      await call(isNew ? '/containers' : `/containers/${id}`, { method: isNew ? 'POST' : 'PUT', body });
      leave('/');
    } catch (e) {
      setError(e instanceof ApiError ? e.message : String(e));
    } finally {
      setSaving(false);
    }
  };

  const remove = async () => {
    if (!(await confirm(`Supprimer « ${name} » ?`, 'Ses cartes restent dans Mythic ; seule sa description disparaît.', 'Supprimer'))) return;
    try {
      await call(`/containers/${id}`, { method: 'DELETE' });
      leave('/');
    } catch (e) {
      setError(e instanceof ApiError ? e.message : String(e));
    }
  };

  const updateRow = (i: number, patch: Partial<RowDraft>) => setRows(rows.map((r, n) => (n === i ? { ...r, ...patch } : r)));
  const moveRow = (i: number, delta: number) => {
    const j = i + delta;
    if (j < 0 || j >= rows.length) return;
    const next = [...rows];
    [next[i], next[j]] = [next[j], next[i]];
    setRows(next);
    setOpen(j);
  };
  const addRow = () => {
    const used = new Set([...rows.map((r) => r.category), ...[...elsewhere.keys()].map((k) => k.split('|')[0])]);
    const category = BY_COLOUR.find((c) => !used.has(c)) ?? '*';
    setRows([...rows, { category, from_letter: '', label: '' }]);
    setOpen(rows.length);
  };

  return (
    <KeyboardAvoidingView style={{ flex: 1 }} behavior={Platform.OS === 'ios' ? 'padding' : undefined}>
      <Stack.Screen options={{ title: isNew ? 'Nouveau contenant' : name || 'Contenant' }} />
      <ScrollView contentInsetAdjustmentBehavior="automatic" keyboardShouldPersistTaps="handled" contentContainerStyle={styles.page}>
        {me && !me.can_edit ? <ErrorBox message="Ce jeton lit seulement : reconnecte l'app avec « Connecter l'app iPhone »." /> : null}

        <View style={{ flexDirection: 'row', gap: 10 }}>
          <Field label="Nom" style={{ flex: 1 }}>
            <TextInput value={name} onChangeText={setName} placeholder="Boîte 1" placeholderTextColor={C.muted} style={ui.input} maxLength={60} />
          </Field>
          <Field label="Capacité" style={{ width: 110 }}>
            <TextInput value={capacity} onChangeText={(t) => setCapacity(t.replace(/\D/g, ''))} placeholder="500"
              placeholderTextColor={C.muted} keyboardType="number-pad" style={ui.input} maxLength={6} />
          </Field>
        </View>

        <Field label="Lieu">
          <TextInput value={place} onChangeText={setPlace} placeholder="Étagère, bureau…" placeholderTextColor={C.muted} style={ui.input} maxLength={60} />
          {places.length ? (
            <View style={styles.chips}>
              {places.map((p) => <Chip key={p} label={p} active={p === place} onPress={() => setPlace(p)} />)}
            </View>
          ) : null}
        </Field>

        <Field label="Type de rangement" action={<Button label="Gérer" variant="ghost" onPress={() => router.push('/types')} />}>
          {usable.map((t) => (
            <Pressable key={t.id} onPress={() => setTypeId(t.id)} accessibilityRole="radio" accessibilityState={{ checked: t.id === typeId }}
              style={[styles.typeCard, t.id === typeId && styles.typeCardOn]}>
              <View style={styles.badge}><Icon name={FORME_ICON[t.forme]} size={18} color={C.accent} /></View>
              <View style={{ flex: 1 }}>
                <Txt variant="strong">{t.name}</Txt>
                <Txt variant="small">{typeSummary(t)}</Txt>
              </View>
            </Pressable>
          ))}
          <Button label="Créer un type" variant="ghost" icon="plus" onPress={() => router.push({ pathname: '/types/[id]', params: { id: 'new' } })} />
        </Field>

        <Field label="Liste Mythic">
          <View style={styles.chips}>
            {(plan?.lists ?? []).map((l) => (
              <Chip key={l.id} label={`${l.name} · ${l.copies.toLocaleString('fr-FR')}`} active={l.id === sourceId}
                onPress={() => setSourceId(l.id === sourceId ? null : l.id)} />
            ))}
          </View>
          <Txt variant="small">Une liste peut remplir plusieurs contenants : chaque rangée prend sa part (une couleur, ou une couleur à partir d’une lettre).</Txt>
        </Field>

        {hasRows ? (
          <Field label={type?.forme === 'classeur' ? 'Sections, dans l’ordre des pages' : 'Rangées, de l’avant vers le fond'}>
            {rows.length === 0 ? (
              <Txt variant="small">Sans rangée, tout le contenant suit un seul ordre. Une rangée par couleur aide à trouver vite.</Txt>
            ) : null}
            {rows.map((r, i) => (
              <View key={i} style={styles.row}>
                <Pressable onPress={() => setOpen(open === i ? null : i)} style={styles.rowHead} accessibilityRole="button">
                  <Txt variant="small" style={{ width: 18 }}>{i + 1}</Txt>
                  <ManaDot category={r.category} size={12} />
                  <Txt variant="strong" style={{ flex: 1 }}>
                    {r.label || CATEGORY_LABEL[r.category]}
                    {r.from_letter ? <Txt variant="small"> · à partir de {r.from_letter.toUpperCase()}</Txt> : null}
                  </Txt>
                  {alsoIn(r) ? <Txt variant="small" style={{ color: C.warning }}>aussi dans {alsoIn(r)}</Txt> : null}
                  {initial?.rows[i] && initial.rows[i].category === r.category ? <Pill value={initial.rows[i].count} muted /> : null}
                  <Icon name={open === i ? 'up' : 'down'} size={14} color={C.muted} />
                </Pressable>
                {open === i ? (
                  <View style={{ gap: 10, paddingTop: 4 }}>
                    <View style={styles.chips}>
                      {CATEGORY_ORDER.map((cat) => (
                        <Chip key={cat} label={CATEGORY_LABEL[cat]} dot={cat === '*' ? undefined : MANA[cat]} active={cat === r.category}
                          onPress={() => updateRow(i, { category: cat })} />
                      ))}
                    </View>
                    <View style={{ flexDirection: 'row', gap: 10 }}>
                      <Field label="À partir de la lettre" style={{ width: 150 }}>
                        <TextInput value={r.from_letter} onChangeText={(t) => updateRow(i, { from_letter: t.slice(-1).toUpperCase() })}
                          placeholder="A" placeholderTextColor={C.muted} autoCapitalize="characters" style={ui.input} maxLength={2} />
                      </Field>
                      <Field label="Nom (facultatif)" style={{ flex: 1 }}>
                        <TextInput value={r.label} onChangeText={(t) => updateRow(i, { label: t })} placeholder={CATEGORY_LABEL[r.category]}
                          placeholderTextColor={C.muted} style={ui.input} maxLength={40} />
                      </Field>
                    </View>
                    <View style={{ flexDirection: 'row', gap: 8 }}>
                      <IconButton icon="up" label="Monter la rangée" onPress={() => moveRow(i, -1)} />
                      <IconButton icon="down" label="Descendre la rangée" onPress={() => moveRow(i, 1)} />
                      <View style={{ flex: 1 }} />
                      <IconButton icon="trash" label="Supprimer la rangée" color={C.danger} onPress={() => { setRows(rows.filter((_, n) => n !== i)); setOpen(null); }} />
                    </View>
                  </View>
                ) : null}
              </View>
            ))}
            <View style={{ flexDirection: 'row', gap: 8 }}>
              <Button label="Ajouter une rangée" variant="secondary" icon="plus" onPress={addRow} style={{ flex: 1 }} />
              {rows.length === 0 ? (
                <Button label="Une par couleur" variant="secondary" style={{ flex: 1 }}
                  onPress={() => setRows(BY_COLOUR.filter((c) => !elsewhere.has(`${c}|`)).map((category) => ({ category, from_letter: '', label: '' })))} />
              ) : null}
            </View>
          </Field>
        ) : null}

        {initial?.preview?.some((p) => p.first) ? (
          <Field label="Aperçu (enregistré)">
            <Card style={{ gap: 8, backgroundColor: C.surface }}>
              {initial.preview.map((p, i) => (
                <View key={i} style={{ gap: 1 }}>
                  <Txt variant="strong">{p.title} · {p.count}</Txt>
                  {p.first ? <Txt variant="small">de {p.first.printed ?? p.first.name} à {p.last?.printed ?? p.last?.name}</Txt> : <Txt variant="small">vide</Txt>}
                </View>
              ))}
              {initial.unplaced ? <Txt variant="small" style={{ color: C.warning }}>{initial.unplaced} cartes de la liste n’ont pas de rangée.</Txt> : null}
            </Card>
          </Field>
        ) : null}

        {error ? <ErrorBox message={error} /> : null}
        <Button label="Enregistrer" onPress={save} loading={saving} disabled={!name.trim() || typeId === null} />
        {!isNew ? <Button label="Supprimer ce contenant" variant="danger" icon="trash" onPress={remove} /> : null}
      </ScrollView>
    </KeyboardAvoidingView>
  );
}

function Field({ label, children, style, action }: { label: string; children: React.ReactNode; style?: object; action?: React.ReactNode }) {
  return (
    <View style={[{ gap: 8 }, style]}>
      <View style={{ flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between', minHeight: 20 }}>
        <Txt variant="overline">{label}</Txt>
        {action}
      </View>
      {children}
    </View>
  );
}

const styles = StyleSheet.create({
  page: { padding: 16, paddingBottom: 48, gap: 20 },
  chips: { flexDirection: 'row', flexWrap: 'wrap', gap: 8 },
  typeCard: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 12,
    padding: 10,
    borderRadius: R.lg,
    backgroundColor: C.surface,
    borderWidth: 1,
    borderColor: C.surface,
  },
  typeCardOn: { borderColor: C.accent },
  badge: { width: 36, height: 36, borderRadius: R.md, backgroundColor: C.accentSoft, alignItems: 'center', justifyContent: 'center' },
  row: { padding: 10, borderRadius: R.lg, backgroundColor: C.surface, gap: 6 },
  rowHead: { flexDirection: 'row', alignItems: 'center', gap: 10, minHeight: 32 },
});
