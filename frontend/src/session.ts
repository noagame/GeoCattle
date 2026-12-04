import { useCallback, useEffect, useRef, useState } from 'react';
import { api, ApiError, createFarmDataCache, message, setApiSession, subscribeApi, write } from './api';
import type { Session } from './types';

type Credentials = { username: string; password: string };
type LoginAttempt = Credentials | (Credentials & { recovery_code: string }) | { challenge_token: string; code: string };
export type MfaChallenge = { mfa_required: true; challenge_token: string; setup_required: boolean; secret?: string; otpauth_uri?: string };

function dataScope(session: Session | null) {
  if (!session) return '';
  const { id, farm_id, role, capabilities } = session.user;
  return JSON.stringify([id, farm_id, role, capabilities]);
}

function unauthorized(error: unknown) {
  return error instanceof ApiError && error.status === 401;
}

const expiredMessage = 'La sesión ha caducado. Ingresa nuevamente.';

export function useSession(notify: (message: string) => void) {
  const [current, setCurrent] = useState(() => ({ session: null as Session | null, cache: createFarmDataCache() }));
  const active = useRef(current);
  const read = useRef<{ controller: AbortController; result: Promise<void> } | null>(null);
  const transitioning = useRef(false);
  const [checking, setChecking] = useState(true);
  const [connected, setConnected] = useState(true);
  const [authError, setAuthError] = useState('');
  const [authNotice, setAuthNotice] = useState('');
  const [contextBusy, setContextBusy] = useState(false);
  const [contextError, setContextError] = useState('');

  const applySession = useCallback((session: Session | null) => {
    const previous = active.current;
    const changedScope = dataScope(previous.session) !== dataScope(session);
    if (changedScope || previous.session?.csrf_token !== session?.csrf_token) {
      setApiSession(session?.csrf_token ?? '');
    }
    const next = { session, cache: changedScope ? createFarmDataCache() : previous.cache };
    active.current = next;
    setCurrent(next);
    if (changedScope) previous.cache.dispose();
  }, []);

  const cancelRead = useCallback(() => {
    read.current?.controller.abort();
    read.current = null;
  }, []);

  const clearSession = useCallback((notice = '', error = '') => {
    cancelRead();
    applySession(null);
    setAuthNotice(notice);
    setAuthError(error);
  }, [applySession, cancelRead]);

  const expire = useCallback(() => {
    clearSession('', expiredMessage);
    notify('');
  }, [clearSession, notify]);

  const readSession = useCallback(() => {
    if (read.current) return read.current.result;
    const controller = new AbortController();
    const result = api<Session>('/auth/me', { signal: controller.signal })
      .then(session => { if (!controller.signal.aborted) applySession(session); })
      .catch(error => { if (!controller.signal.aborted) throw error; })
      .finally(() => { if (read.current?.controller === controller) read.current = null; });
    read.current = { controller, result };
    return result;
  }, [applySession]);

  useEffect(() => {
    let mounted = true;
    const unsubscribe = subscribeApi(notice => {
      if (notice.type === 'connectivity') setConnected(notice.connected);
      else if (notice.type === 'queued') notify(notice.message);
      else expire();
    });
    queueMicrotask(async () => {
      if (!mounted) return;
      try { await readSession(); }
      catch (error) { if (mounted && !unauthorized(error)) setAuthError(message(error)); }
      finally { if (mounted) setChecking(false); }
    });
    return () => {
      mounted = false;
      unsubscribe();
      cancelRead();
    };
  }, [cancelRead, expire, notify, readSession]);

  async function refreshSession() {
    if (transitioning.current || active.current.cache !== current.cache) return;
    try { await readSession(); }
    catch (error) {
      if (unauthorized(error)) expire();
      else notify(message(error));
    }
  }

  function acceptSession(session: Session) {
    if (transitioning.current || active.current.cache !== current.cache) return;
    cancelRead();
    applySession(session);
    setAuthError('');
    setAuthNotice('');
  }

  async function login(attempt: LoginAttempt) {
    const path = 'challenge_token' in attempt ? '/auth/mfa/verify'
      : 'recovery_code' in attempt ? '/auth/mfa/recovery-login' : '/auth/login';
    const result = await write<Session | MfaChallenge>(path, attempt);
    if (!('mfa_required' in result)) acceptSession(result);
    return result;
  }

  async function switchFarm(farmId: string) {
    const previous = active.current;
    if (!previous.session || transitioning.current) return false;
    const { user, csrf_token } = previous.session;
    if ((!farmId && user.role !== 'admin') || farmId === (user.farm_id ?? '')) return false;
    transitioning.current = true;
    setContextBusy(true);
    setContextError('');
    cancelRead();
    setApiSession(csrf_token);
    previous.cache.setPaused(true);
    try {
      const session = await write<Session>('/auth/context', { farm_id: farmId || null });
      if (active.current.cache !== previous.cache) return false;
      applySession(session);
      return true;
    } catch (error) {
      if (unauthorized(error)) expire();
      else setContextError(message(error));
      return false;
    } finally {
      transitioning.current = false;
      if (active.current.cache === previous.cache) previous.cache.setPaused(false);
      setContextBusy(false);
    }
  }

  async function logout() {
    if (!active.current.session || transitioning.current) return false;
    transitioning.current = true;
    cancelRead();
    try {
      await api('/auth/logout', { method: 'POST' });
      clearSession(authNotice);
      notify('');
      return true;
    } catch (error) {
      if (unauthorized(error)) expire();
      else notify(message(error));
      return false;
    } finally {
      transitioning.current = false;
    }
  }

  return { ...current, checking, connected, authError, authNotice, contextBusy, contextError,
    refreshSession, switchFarm, logout, login, acceptSession, clearSession };
}
