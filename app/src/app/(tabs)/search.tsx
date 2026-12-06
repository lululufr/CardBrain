// Où est ma carte ? Search by French or English name: every place a copy is in, with its neighbours.

import { router } from 'expo-router';
import { useEffect, useRef, useState } from 'react';
import { Pressable, ScrollView, StyleSheet, TextInput, View } from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';

import { RowBar } from '@/components/storage';
import { Card, CardThumb, ErrorBox, Icon, Loading, ManaDot, Pill, Txt, spotText, styles as ui, TAB_TOP } from '@/components/ui';
import { ApiError, type FoundCard, type Place } from '@/lib/api';
import { useSession } from '@/lib/session';
import { C } from '@/lib/theme';

export default function SearchScreen() {
  const insets = useSafeAreaInsets();
  const { call } = useSession();
  const [query, setQuery] = useState('');
  const [cards, setCards] = useState<FoundCard[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const seq = useRef(0);
  const active = query.trim().length >= 2;

  useEffect(() => {
    const q = query.trim();
    const id = ++seq.current;
    if (q.length < 2) return;
    const timer = setTimeout(async () => {
      setLoading(true);
      try {
        const result = await call<{ cards: FoundCard[] }>(`/cards?q=${encodeURIComponent(q)}`);
        if (id === seq.current) {
          setCards(result.cards);
          setError(null);
        }
      } catch (e) {
        if (id === seq.current) setError(e instanceof ApiError ? e.message : String(e));
      } finally {
        if (id === seq.current) setLoading(false);
      }
    }, 250);
    return () => clearTimeout(timer);
  }, [query, call]);

  return (
    <ScrollView
      keyboardShouldPersistTaps="handled"
      keyboardDismissMode="on-drag"
      contentInsetAdjustmentBehavior="automatic"
      contentContainerStyle={[styles.page, { paddingTop: insets.top + TAB_TOP }]}>
      <Txt variant="title">Où est ma carte ?</Txt>
      <View style={styles.searchBox}>
        <Icon name="search" size={18} color={C.muted} />
        <TextInput
          value={query}
          onChangeText={setQuery}
          placeholder="Nom en français ou en anglais"
          placeholderTextColor={C.muted}
          autoCorrect={false}
          autoCapitalize="none"
          returnKeyType="search"
          clearButtonMode="while-editing"
          style={[ui.input, styles.input]}
        />
      </View>

      {active && error ? <ErrorBox message={error} /> : null}
      {active && loading && !cards ? <Loading /> : null}
      {active && cards && !cards.length ? <Txt variant="small">Aucune carte possédée ne porte ce nom.</Txt> : null}

      {(active ? cards ?? [] : []).map((card) => (
        <Card key={card.oracle_id ?? card.name} style={{ gap: 12 }}>
          <View style={styles.line}>
            <CardThumb uri={card.image_url} category={card.category} width={52} />
            <View style={{ flex: 1, gap: 2 }}>
              <Txt variant="h3">{card.name_fr ?? card.name}</Txt>
              {card.name_fr ? <Txt variant="small">{card.name}</Txt> : null}
            </View>
            <Pill value={`×${card.total}`} muted />
          </View>
          {card.places.map((place, i) => (
            <PlaceLine key={i} place={place} category={card.category} />
          ))}
        </Card>
      ))}
    </ScrollView>
  );
}

function PlaceLine({ place, category }: { place: Place; category: string }) {
  if (place.kind === 'deck') {
    return (
      <Pressable onPress={() => router.push({ pathname: '/deck/[id]', params: { id: String(place.deck_id), mode: 'ranger' } })}
        style={({ pressed }) => [styles.place, pressed && { opacity: 0.8 }]}>
        <Icon name="deck" size={18} color={C.muted} />
        <View style={{ flex: 1 }}>
          <Txt variant="strong">Dans le deck {place.deck}</Txt>
          <Txt variant="small">{[place.board === 'sideboard' ? 'réserve' : place.board, place.printing].filter(Boolean).join(' · ')}</Txt>
        </View>
        {place.qty > 1 ? <Pill value={`×${place.qty}`} muted /> : null}
        <Icon name="chevR" size={14} color={C.muted} />
      </Pressable>
    );
  }
  if (place.kind === 'list') {
    return (
      <View style={styles.place}>
        <Icon name="box" size={18} color={C.muted} />
        <View style={{ flex: 1 }}>
          <Txt variant="strong">{place.list}</Txt>
          <Txt variant="small">Liste sans contenant décrit{place.printing ? ` · ${place.printing}` : ''}</Txt>
        </View>
        {place.qty > 1 ? <Pill value={`×${place.qty}`} muted /> : null}
      </View>
    );
  }
  const spot = spotText(place);
  return (
    <View style={[styles.place, { flexDirection: 'column', alignItems: 'stretch', gap: 6 }]}>
      <View style={styles.line}>
        <Icon name="pin" size={18} color={C.accent} />
        <View style={{ flex: 1 }}>
          <Txt variant="strong" style={{ color: C.accent }}>
            {[place.place, place.container, place.row].filter(Boolean).join(' › ')}
          </Txt>
          {place.precision === 'aucune' ? <Txt variant="small">{place.message}</Txt> : null}
          {spot ? <Txt variant="body">{spot.charAt(0).toUpperCase() + spot.slice(1)}</Txt> : null}
          {place.precision === 'contenant' || place.precision === 'rangee' ? <Txt variant="small">Sans ordre : cherche dans le contenant</Txt> : null}
          <Txt variant="small">{[place.printed, place.printing].filter(Boolean).join(' · ')}</Txt>
        </View>
        {place.qty > 1 ? <Pill value={`×${place.qty}`} muted /> : null}
      </View>
      {place.precision === 'voisines' && place.position !== undefined ? (
        <View style={styles.line}>
          <ManaDot category={place.category ?? category} />
          <View style={{ flex: 1 }}>
            <RowBar category={place.category ?? category} markers={[{ position: place.position, label: '' }]} />
          </View>
        </View>
      ) : null}
    </View>
  );
}

const styles = StyleSheet.create({
  page: { padding: 16, paddingBottom: 40, gap: 16 },
  line: { flexDirection: 'row', alignItems: 'center', gap: 10 },
  searchBox: { flexDirection: 'row', alignItems: 'center' },
  input: { flex: 1, paddingLeft: 40, marginLeft: -28 },
  place: { flexDirection: 'row', alignItems: 'center', gap: 10, padding: 10, borderRadius: 12, backgroundColor: C.surface2 },
});
