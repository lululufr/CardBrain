// CardCave building blocks: text, buttons, chips, tags, card thumbnails, icons.

import { Image } from 'expo-image';
import { SymbolView } from 'expo-symbols';
import type { ReactNode } from 'react';
import {
  ActivityIndicator,
  Platform,
  Pressable,
  StyleSheet,
  Text,
  View,
  type StyleProp,
  type TextProps,
  type TextStyle,
  type ViewStyle,
} from 'react-native';
import type { SFSymbol } from 'sf-symbols-typescript';

import { C, F, MANA, R } from '@/lib/theme';

/** Space above a tab screen's title: the tab bar sits at the bottom on the iPhone, at the top on the web preview. */
export const TAB_TOP = Platform.OS === 'web' ? 64 : 12;

// --- icons: SF Symbols on the iPhone, Material Symbols on the web preview -------------------------------------

const ICONS = {
  plan: ['square.grid.2x2', 'grid_view'],
  search: ['magnifyingglass', 'search'],
  settings: ['gearshape', 'settings'],
  plus: ['plus', 'add'],
  chevR: ['chevron.right', 'chevron_right'],
  check: ['checkmark', 'check'],
  box: ['shippingbox', 'inventory_2'],
  binder: ['book.closed', 'menu_book'],
  drawer: ['tray', 'inbox'],
  deck: ['rectangle.stack', 'stacks'],
  pin: ['mappin', 'location_on'],
  scan: ['qrcode.viewfinder', 'qr_code_scanner'],
  paste: ['doc.on.clipboard', 'content_paste'],
  trash: ['trash', 'delete'],
  up: ['arrow.up', 'arrow_upward'],
  down: ['arrow.down', 'arrow_downward'],
  warning: ['exclamationmark.triangle', 'warning'],
  cart: ['cart', 'shopping_cart'],
  close: ['xmark', 'close'],
  logout: ['rectangle.portrait.and.arrow.right', 'logout'],
  sliders: ['slider.horizontal.3', 'tune'],
  undo: ['arrow.uturn.backward', 'undo'],
} as const;

export type IconName = keyof typeof ICONS;

export function Icon({ name, size = 20, color = C.text }: { name: IconName; size?: number; color?: string }) {
  const [ios, web] = ICONS[name];
  return (
    <SymbolView
      name={{ ios: ios as SFSymbol, android: web as never, web: web as never }}
      size={size}
      tintColor={color}
      fallback={<View style={{ width: size, height: size }} />}
    />
  );
}

// --- text -----------------------------------------------------------------------------------------------------

type Variant = 'title' | 'h2' | 'h3' | 'body' | 'strong' | 'small' | 'overline' | 'number';

const TEXT: Record<Variant, TextStyle> = {
  title: { fontFamily: F.displayBold, fontSize: 28, lineHeight: 34, color: C.text },
  h2: { fontFamily: F.displayBold, fontSize: 20, lineHeight: 26, color: C.text },
  h3: { fontFamily: F.semibold, fontSize: 16, lineHeight: 22, color: C.text },
  body: { fontFamily: F.body, fontSize: 15, lineHeight: 21, color: C.text },
  strong: { fontFamily: F.semibold, fontSize: 15, lineHeight: 20, color: C.text },
  small: { fontFamily: F.body, fontSize: 13, lineHeight: 18, color: C.muted },
  overline: { fontFamily: F.semibold, fontSize: 11, lineHeight: 14, letterSpacing: 0.7, textTransform: 'uppercase', color: C.muted },
  number: { fontFamily: F.display, fontSize: 18, lineHeight: 24, color: C.text, fontVariant: ['tabular-nums'] },
};

export function Txt({ variant = 'body', style, ...props }: TextProps & { variant?: Variant }) {
  return <Text {...props} style={[TEXT[variant], style]} />;
}

// --- actions --------------------------------------------------------------------------------------------------

export function Button({
  label,
  onPress,
  variant = 'primary',
  icon,
  disabled,
  loading,
  style,
}: {
  label: string;
  onPress?: () => void;
  variant?: 'primary' | 'secondary' | 'ghost' | 'danger';
  icon?: IconName;
  disabled?: boolean;
  loading?: boolean;
  style?: StyleProp<ViewStyle>;
}) {
  const fg = variant === 'primary' ? C.onAccent : variant === 'danger' ? C.danger : variant === 'ghost' ? C.accent : C.text;
  return (
    <Pressable
      accessibilityRole="button"
      onPress={onPress}
      disabled={disabled || loading}
      style={({ pressed }) => [
        styles.button,
        variant === 'primary' && { backgroundColor: C.accent },
        variant === 'secondary' && { backgroundColor: C.surface2, borderColor: C.border, borderWidth: 1 },
        variant === 'danger' && { backgroundColor: C.dangerSoft },
        variant === 'ghost' && { backgroundColor: 'transparent', height: 40, paddingHorizontal: 8 },
        (disabled || loading) && { opacity: 0.5 },
        pressed && { opacity: 0.8 },
        style,
      ]}>
      {loading ? <ActivityIndicator color={fg} /> : icon ? <Icon name={icon} size={18} color={fg} /> : null}
      <Text style={[styles.buttonLabel, { color: fg }]}>{label}</Text>
    </Pressable>
  );
}

export function Chip({ label, active, onPress, dot }: { label: string; active?: boolean; onPress?: () => void; dot?: string }) {
  return (
    <Pressable
      accessibilityRole="button"
      accessibilityState={{ selected: !!active }}
      onPress={onPress}
      style={({ pressed }) => [styles.chip, active && styles.chipActive, pressed && { opacity: 0.8 }]}>
      {dot ? <View style={[styles.dot, { backgroundColor: dot }]} /> : null}
      <Text style={[styles.chipLabel, active && { color: C.accent }]}>{label}</Text>
    </Pressable>
  );
}

export function IconButton({ icon, onPress, label, color = C.text }: { icon: IconName; onPress: () => void; label: string; color?: string }) {
  return (
    <Pressable accessibilityRole="button" accessibilityLabel={label} onPress={onPress} hitSlop={8}
      style={({ pressed }) => [styles.round, pressed && { opacity: 0.7 }]}>
      <Icon name={icon} size={18} color={color} />
    </Pressable>
  );
}

// --- display --------------------------------------------------------------------------------------------------

export function Tag({ label, tone = 'neutral' }: { label: string; tone?: 'neutral' | 'success' | 'warning' | 'info' | 'accent' }) {
  const colors = {
    neutral: [C.surface2, C.muted],
    success: [C.successSoft, C.success],
    warning: [C.warningSoft, C.warning],
    info: [C.infoSoft, C.info],
    accent: [C.accentSoft, C.accent],
  }[tone];
  return (
    <View style={[styles.tag, { backgroundColor: colors[0] }]}>
      <Text style={[styles.tagLabel, { color: colors[1] }]}>{label}</Text>
    </View>
  );
}

export function Pill({ value, muted }: { value: number | string; muted?: boolean }) {
  return (
    <View style={[styles.pill, muted && { backgroundColor: C.surface2 }]}>
      <Text style={[styles.pillLabel, muted && { color: C.muted }]}>{value}</Text>
    </View>
  );
}

export function ManaDot({ category, size = 10 }: { category?: string | null; size?: number }) {
  return <View style={{ width: size, height: size, borderRadius: 3, backgroundColor: MANA[category ?? '*'] ?? C.muted }} />;
}

export function Card({ children, style, onPress }: { children: ReactNode; style?: StyleProp<ViewStyle>; onPress?: () => void }) {
  if (!onPress) return <View style={[styles.card, style]}>{children}</View>;
  return (
    <Pressable accessibilityRole="button" onPress={onPress} style={({ pressed }) => [styles.card, style, pressed && { opacity: 0.85 }]}>
      {children}
    </Pressable>
  );
}

/** A card picture (art at the top, name readable), or a mana-coloured placeholder while it loads. */
export function CardThumb({ uri, category, width = 44 }: { uri?: string | null; category?: string; width?: number }) {
  const height = Math.round(width * 1.395);
  return (
    <View style={{ width, height, borderRadius: Math.max(3, width / 14), overflow: 'hidden', backgroundColor: C.cave }}>
      <View style={[StyleSheet.absoluteFill, { backgroundColor: MANA[category ?? '*'] ?? C.cave, opacity: 0.35 }]} />
      {uri ? <Image source={{ uri }} style={{ width, height }} contentFit="cover" transition={150} recyclingKey={uri} /> : null}
    </View>
  );
}

export function Loading() {
  return (
    <View style={{ padding: 32, alignItems: 'center' }}>
      <ActivityIndicator color={C.accent} />
    </View>
  );
}

export function ErrorBox({ message, onRetry }: { message: string; onRetry?: () => void }) {
  return (
    <View style={[styles.card, { backgroundColor: C.dangerSoft, gap: 10 }]}>
      <View style={{ flexDirection: 'row', gap: 8, alignItems: 'center' }}>
        <Icon name="warning" size={18} color={C.danger} />
        <Txt variant="strong" style={{ flex: 1 }}>{message}</Txt>
      </View>
      {onRetry ? <Button label="Réessayer" variant="secondary" onPress={onRetry} /> : null}
    </View>
  );
}

/** « après X · avant Y », « p. 2 · case 4 », or the first / last place in the row. */
export function spotText(spot: { after?: { name: string; printed: string | null } | null; before?: { name: string; printed: string | null } | null; page?: number; slot?: number }) {
  const n = (c: { name: string; printed: string | null }) => c.printed ?? c.name;
  if (spot.page) return `p. ${spot.page} · case ${spot.slot}`;
  if (spot.after && spot.before) return `après ${n(spot.after)} · avant ${n(spot.before)}`;
  if (spot.after) return `après ${n(spot.after)} · en dernier`;
  if (spot.before) return `en tête · avant ${n(spot.before)}`;
  if (spot.after === null && spot.before === null) return 'seule dans sa rangée';
  return null;
}

export const styles = StyleSheet.create({
  button: {
    height: 48,
    borderRadius: R.lg,
    paddingHorizontal: 18,
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'center',
    gap: 8,
  },
  buttonLabel: { fontFamily: F.semibold, fontSize: 15 },
  chip: {
    minHeight: 36,
    paddingHorizontal: 14,
    borderRadius: R.full,
    backgroundColor: C.surface2,
    borderWidth: 1,
    borderColor: C.border,
    flexDirection: 'row',
    alignItems: 'center',
    gap: 6,
  },
  chipActive: { backgroundColor: C.accentSoft, borderColor: C.accent },
  chipLabel: { fontFamily: F.medium, fontSize: 14, color: C.text },
  dot: { width: 10, height: 10, borderRadius: 3 },
  round: {
    width: 40,
    height: 40,
    borderRadius: R.full,
    backgroundColor: C.surface2,
    borderWidth: 1,
    borderColor: C.border,
    alignItems: 'center',
    justifyContent: 'center',
  },
  tag: { alignSelf: 'flex-start', paddingHorizontal: 8, paddingVertical: 3, borderRadius: R.sm },
  tagLabel: { fontFamily: F.semibold, fontSize: 12 },
  pill: {
    minWidth: 22,
    height: 20,
    paddingHorizontal: 6,
    borderRadius: R.full,
    backgroundColor: C.accent,
    alignItems: 'center',
    justifyContent: 'center',
  },
  pillLabel: { fontFamily: F.bold, fontSize: 11, color: C.onAccent, fontVariant: ['tabular-nums'] },
  card: { backgroundColor: C.surface, borderRadius: R.xl, padding: 14 },
  input: {
    height: 48,
    borderRadius: R.lg,
    backgroundColor: C.surface2,
    borderWidth: 1,
    borderColor: C.border,
    paddingHorizontal: 14,
    color: C.text,
    fontFamily: F.body,
    fontSize: 15,
  },
});
