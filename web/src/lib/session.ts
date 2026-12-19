import { createContext, useContext } from 'react';
import type { MeOut } from '../api/types';

export interface Session {
  me: MeOut;
  updateMe: (me: MeOut) => void;
  logout: () => Promise<void>;
}

export function profileName(me: MeOut): string {
  return me.display_name || (/^google-[0-9a-f]{16}$/.test(me.username) ? 'Слушатель' : me.username);
}

export const SessionContext = createContext<Session | null>(null);

export function useSession(): Session {
  const s = useContext(SessionContext);
  if (!s) throw new Error('useSession outside of a session');
  return s;
}
