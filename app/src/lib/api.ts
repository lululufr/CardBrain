// Client of CardBrain's app API (/app/v1 on the public server), authenticated by the app's token.

export type Forme = 'boite' | 'classeur' | 'vrac' | 'deck';

export type Connection = { server: string; token: string };

export type StorageType = {
  id: number;
  name: string;
  forme: Forme;
  ordre: string;
  scan: string;
  suggested_scan: string;
  builtin: boolean;
  used?: number;
};

export type ContainerRow = {
  id: number;
  label: string | null;
  title: string;
  category: string;
  from_letter: string | null;
  count: number;
};

export type Container = {
  id: number;
  name: string;
  place: string | null;
  capacity: number | null;
  position: number;
  type: StorageType;
  count: number;
  unplaced: number;
  source: { id: number; name: string | null } | null;
  rows: ContainerRow[];
  preview?: { row_id: number | null; title: string; count: number; first: Neighbour | null; last: Neighbour | null }[];
};

export type DeckTodo = { take: number; elsewhere: number; buy: number; complete: boolean };

export type Plan = {
  containers: Container[];
  lists: { id: number; name: string; copies: number; described: boolean; unplaced: number }[];
  decks: { id: number; name: string; colors: string | null; cards: number; image_url: string | null; todo: DeckTodo | null }[];
  described: boolean;
};

export type Neighbour = { name: string; printed: string | null };

export type Spot = {
  after?: Neighbour | null;
  before?: Neighbour | null;
  position?: number;
  page?: number;
  slot?: number;
};

export type RouteItem = Spot & {
  name: string;
  printed: string | null;
  name_fr: string | null;
  qty: number;
  printing: string | null;
  image_url: string | null;
  category: string;
  other_printing?: boolean;
  list?: string;
};

export type Stop = {
  kind: 'row' | 'no_row' | 'list' | 'unknown';
  container_id?: number;
  container?: string;
  place?: string | null;
  row_id?: number | null;
  row?: string | null;
  category?: string;
  forme?: Forme;
  precision?: string;
  message?: string;
  list?: string;
  items: RouteItem[];
  count: number;
};

export type OtherCard = { name: string; name_fr: string | null; qty: number; image_url: string | null; decks?: string[]; price_eur?: number | null };

export type DeckRoute = {
  deck: { id: number; name: string };
  stops: Stop[];
  take: number;
  elsewhere: OtherCard[];
  to_buy: OtherCard[];
  unknown?: number | null;
  message?: string | null;
};

export type PutAway = { deck: { id: number; name: string }; stops: Stop[]; count: number; proxies?: number | null };

export type Place = Spot & {
  kind: 'container' | 'deck' | 'list';
  qty: number;
  printing: string | null;
  printed: string | null;
  container_id?: number;
  container?: string;
  place?: string | null;
  row?: string | null;
  category?: string;
  precision?: string;
  message?: string;
  deck_id?: number;
  deck?: string;
  board?: string | null;
  list?: string;
};

export type FoundCard = {
  oracle_id: string | null;
  name: string;
  name_fr: string | null;
  image_url: string | null;
  category: string;
  total: number;
  places: Place[];
};

export type Options = {
  formes: { key: Forme; label: string; ordres: string[]; scans: string[] }[];
  ordres: Record<string, string>;
  scans: Record<string, string>;
  categories: Record<string, string>;
  suggested: Record<string, string>;
};

export type Me = { server: string; api: number; version: string | null; can_edit: boolean; last_sync: string | null };

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

/** Reads the connection code the admin shows: cardbrain://connect?server=…&token=… (or « server token »). */
export function parseConnectionCode(text: string): Connection | null {
  const raw = text.trim();
  let server: string | undefined;
  let token: string | undefined;
  const q = raw.indexOf('?');
  if (q >= 0) {
    for (const part of raw.slice(q + 1).split('&')) {
      const [key, value = ''] = part.split('=');
      if (key === 'server') server = safeDecode(value);
      if (key === 'token') token = safeDecode(value);
    }
  } else {
    const parts = raw.split(/\s+/);
    if (parts.length === 2) [server, token] = parts;
  }
  if (!server || !token || !/^cb_[\w-]{20,}$/.test(token)) return null;
  if (!/^https?:\/\//.test(server)) server = `https://${server}`;
  return { server: server.replace(/\/+$/, ''), token };
}

function safeDecode(value: string): string | undefined {
  try {
    return decodeURIComponent(value.trim());
  } catch {
    return undefined;
  }
}

export async function request<T>(conn: Connection, path: string, init?: { method?: string; body?: unknown }): Promise<T> {
  let resp: Response;
  try {
    resp = await fetch(`${conn.server}/app/v1${path}`, {
      method: init?.method ?? 'GET',
      headers: {
        Authorization: `Bearer ${conn.token}`,
        Accept: 'application/json',
        ...(init?.body !== undefined ? { 'Content-Type': 'application/json' } : {}),
      },
      body: init?.body !== undefined ? JSON.stringify(init.body) : undefined,
    });
  } catch {
    throw new ApiError(0, 'Serveur injoignable : vérifie ta connexion.');
  }
  let data: any = null;
  try {
    data = await resp.json();
  } catch {
    // not JSON (proxy error page…)
  }
  if (!resp.ok) {
    throw new ApiError(resp.status, data?.message ?? `Erreur ${resp.status} du serveur.`);
  }
  return data as T;
}
