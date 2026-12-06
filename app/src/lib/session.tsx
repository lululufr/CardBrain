// The connection to the user's CardBrain server (address + token), kept in the iPhone's keychain.

import { useFocusEffect } from 'expo-router';
import * as SecureStore from 'expo-secure-store';
import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { Platform } from 'react-native';

import { ApiError, request, type Connection, type Me } from './api';

const KEY = 'cardbrain.connection';

// Web (development preview only): no keychain, the browser's storage stands in.
const store = {
  get: (): Promise<string | null> =>
    Platform.OS === 'web' ? Promise.resolve(globalThis.localStorage?.getItem(KEY) ?? null) : SecureStore.getItemAsync(KEY),
  set: (value: string): Promise<void> =>
    Platform.OS === 'web' ? Promise.resolve(globalThis.localStorage?.setItem(KEY, value)) : SecureStore.setItemAsync(KEY, value),
  clear: (): Promise<void> =>
    Platform.OS === 'web' ? Promise.resolve(globalThis.localStorage?.removeItem(KEY)) : SecureStore.deleteItemAsync(KEY),
};

type Session = {
  ready: boolean;
  connection: Connection | null;
  me: Me | null;
  connect: (conn: Connection) => Promise<void>;
  disconnect: () => Promise<void>;
  call: <T>(path: string, init?: { method?: string; body?: unknown }) => Promise<T>;
};

const SessionContext = createContext<Session | null>(null);

export function SessionProvider({ children }: { children: ReactNode }) {
  const [ready, setReady] = useState(false);
  const [connection, setConnection] = useState<Connection | null>(null);
  const [me, setMe] = useState<Me | null>(null);

  useEffect(() => {
    store
      .get()
      .then((raw) => {
        if (raw) setConnection(JSON.parse(raw));
      })
      .catch(() => undefined)
      .finally(() => setReady(true));
  }, []);

  const connect = useCallback(async (conn: Connection) => {
    const info = await request<Me>(conn, '/me'); // refuses a wrong address or a revoked token
    await store.set(JSON.stringify(conn));
    setConnection(conn);
    setMe(info);
  }, []);

  const disconnect = useCallback(async () => {
    await store.clear();
    setConnection(null);
    setMe(null);
  }, []);

  const call = useCallback(
    async <T,>(path: string, init?: { method?: string; body?: unknown }): Promise<T> => {
      if (!connection) throw new ApiError(401, 'App non connectée.');
      return request<T>(connection, path, init);
    },
    [connection],
  );

  useEffect(() => {
    if (connection && !me) request<Me>(connection, '/me').then(setMe).catch(() => undefined);
  }, [connection, me]);

  const value = useMemo(() => ({ ready, connection, me, connect, disconnect, call }), [ready, connection, me, connect, disconnect, call]);
  return <SessionContext.Provider value={value}>{children}</SessionContext.Provider>;
}

export function useSession(): Session {
  const ctx = useContext(SessionContext);
  if (!ctx) throw new Error('useSession outside SessionProvider');
  return ctx;
}

/** GET `path` when the screen comes into view (fresh data after an edit elsewhere); null path = nothing to load. */
export function useApi<T>(path: string | null) {
  const { call } = useSession();
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<ApiError | null>(null);
  const [loading, setLoading] = useState(false);
  const seq = useRef(0);

  const reload = useCallback(async () => {
    if (!path) return;
    const id = ++seq.current;
    setLoading(true);
    try {
      const result = await call<T>(path);
      if (id === seq.current) {
        setData(result);
        setError(null);
      }
    } catch (e) {
      if (id === seq.current) setError(e instanceof ApiError ? e : new ApiError(0, String(e)));
    } finally {
      if (id === seq.current) setLoading(false);
    }
  }, [call, path]);

  useFocusEffect(
    useCallback(() => {
      reload();
    }, [reload]),
  );

  return { data, error, loading, reload, setData };
}
