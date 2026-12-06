// CardCave tokens (theme Cave, dark): the same values as the « Rangement » design canvas.

export const C = {
  bg: '#0e0d12',
  surface: '#17151d',
  surface2: '#221f2a',
  border: '#2f2b38',
  text: '#f5f1e8',
  muted: '#9c97a8',
  accent: '#f4b544',
  accentSoft: '#f4b54424',
  onAccent: '#1a1306',
  success: '#43d39e',
  successSoft: '#43d39e29',
  warning: '#ff9f43',
  warningSoft: '#ff9f4329',
  danger: '#f0616d',
  dangerSoft: '#f0616d24',
  info: '#6ea8fe',
  infoSoft: '#6ea8fe1f',
  cave: '#2a2633',
  caveLine: '#3d3849',
} as const;

// Mana colours: only for card identity (rows, dots), never for UI chrome.
export const MANA: Record<string, string> = {
  W: '#efe3bc',
  U: '#4a9fe0',
  B: '#9a8aa6',
  R: '#e2603f',
  G: '#3fae6b',
  M: '#d9b44a',
  C: '#b9b4ae',
  L: '#a08a64',
  '*': '#9c97a8',
};

export const CATEGORY_LABEL: Record<string, string> = {
  W: 'Blanc',
  U: 'Bleu',
  B: 'Noir',
  R: 'Rouge',
  G: 'Vert',
  M: 'Multicolore',
  C: 'Incolore',
  L: 'Terrains',
  '*': 'Tout',
};

export const CATEGORY_ORDER = ['W', 'U', 'B', 'R', 'G', 'M', 'C', 'L', '*'];

export const F = {
  body: 'Inter_400Regular',
  medium: 'Inter_500Medium',
  semibold: 'Inter_600SemiBold',
  bold: 'Inter_700Bold',
  display: 'SpaceGrotesk_500Medium',
  displayBold: 'SpaceGrotesk_700Bold',
} as const;

export const R = { xs: 3, sm: 8, md: 12, lg: 14, xl: 18, sheet: 28, full: 9999 } as const;
export const S = { 1: 4, 2: 8, 3: 12, 4: 16, 5: 20, 6: 24, 8: 32 } as const;
