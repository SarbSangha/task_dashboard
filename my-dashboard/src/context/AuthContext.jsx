// src/context/AuthContext.jsx - ADD useAuth HOOK

import React, { createContext, useState, useEffect, useContext, useCallback, useMemo, useRef } from 'react';
import { activityAPI, authAPI, clearLocalTaskDraft, endSessionIfLost, subscribeRealtimeNotifications } from '../services/api';
import useActivityTracker from '../hooks/useActivityTracker';
import { cleanupWebPushSubscription } from '../utils/webPush';
import { queryClient } from '../lib/queryClient';

export const AuthContext = createContext();
// PERF-004: the activity clock ticks every second. It lives in its own
// context so that tick re-renders only components that show it
// (useActivity), not every component that reads the user (useAuth).
export const ActivityContext = createContext(null);
export const useActivity = () => useContext(ActivityContext);
const AUTH_BOOTSTRAP_CACHE_MS = 10000;
const AUTH_BOOTSTRAP_RETRY_COUNT = 2;
const AUTH_BOOTSTRAP_RETRY_DELAY_MS = 900;
let authBootstrapPromise = null;
// Round 11 (BUG-R11-F1-03): only the newest checkAuth() applies its answer (see checkAuth).
let authCheckSeq = 0;
let authBootstrapGeneration = 0;
let authBootstrapCachedResult = null;
let authBootstrapCachedAt = 0;

const isNetworkLikeError = (error) =>
  !error?.response && (
    error?.code === 'ECONNABORTED'
    || error?.code === 'ERR_NETWORK'
    || error?.message?.toLowerCase?.().includes('timeout')
  );

const isAuthServiceUnavailable = (error) =>
  isNetworkLikeError(error) || error?.response?.status === 503;

const resetAuthBootstrapCache = () => {
  authBootstrapPromise = null;
  authBootstrapCachedResult = null;
  authBootstrapCachedAt = 0;
};

const wait = (ms) => new Promise((resolve) => window.setTimeout(resolve, ms));

const getCurrentUserWithRetry = async ({ fresh = false } = {}) => {
  let attempt = 0;
  let lastError = null;

  while (attempt < AUTH_BOOTSTRAP_RETRY_COUNT) {
    try {
      return await authAPI.getCurrentUser({ fresh });
    } catch (error) {
      lastError = error;
      if (!isAuthServiceUnavailable(error) || attempt === AUTH_BOOTSTRAP_RETRY_COUNT - 1) {
        throw error;
      }
      await wait(AUTH_BOOTSTRAP_RETRY_DELAY_MS);
      attempt += 1;
    }
  }

  throw lastError;
};

// ✅ ADD THIS: Custom hook to use auth context
export const useAuth = () => {
  const context = useContext(AuthContext);
  if (!context) {
    throw new Error('useAuth must be used within an AuthProvider');
  }
  return context;
};

export const AuthProvider = ({ children }) => {
  const [user, setUser] = useState(null);
  // Round 9 (BUG-F1-03): read inside checkAuth's error path without re-creating it.
  const userRef = useRef(null);
  useEffect(() => { userRef.current = user; }, [user]);
  const [loading, setLoading] = useState(true);
  const [authIssue, setAuthIssue] = useState(null);
  const noAvatarUserIdsRef = useRef(new Set());
  const handleActivityAuthFailure = useCallback(async () => {
    // Round 11 (BUG-R11-F1-01): a 401 on an activity call (usually the 40 s heartbeat - an idle
    // tab makes no other calls) signed the user out through a side door that skipped
    // endLostSession: on a shared PC the previous user's push subscription, task draft and
    // token survived. Now the session is confirmed gone first, then ended the full way; if it
    // is still valid nobody is signed out (activity calls just pause, as before).
    let lost = false;
    try {
      lost = await endSessionIfLost('401 on an activity call');
    } catch {
      lost = false;
    }
    if (!lost) return;
    noAvatarUserIdsRef.current.clear();
    setUser(null);
    queryClient.clear(); // fix-check (LEAK-F1-02): this sign-out path clears cached data too
  }, []);
  const activity = useActivityTracker({
    enabled: !!user,
    onAuthFailure: handleActivityAuthFailure,
    userId: user?.id,
  });

  // Check authentication on mount
  useEffect(() => {
    checkAuth();
  }, []);

  // Keep `checkAuth` reachable from the subscription effect below without
  // making that effect re-subscribe on every render (checkAuth is a new
  // function each time).
  //
  // The assignment MUST stay inside an effect. `checkAuth` is a `const`
  // arrow function declared further down this component, so touching it
  // during render hits the temporal dead zone and throws
  // "Cannot access 'checkAuth' before initialization" — which, thrown from
  // the provider, blanks the entire app. Effects run after render, by which
  // point the binding is initialized. (The mount effect above can call
  // checkAuth() for the same reason.)
  const checkAuthRef = useRef(null);
  useEffect(() => {
    checkAuthRef.current = checkAuth;
  });

  /* ---- Live permission changes ----------------------------------------
     checkAuth() otherwise runs only on mount, so an admin granting or
     revoking a gated section (RMW Data, Buffer) would not reach a
     logged-in user until they reloaded the page - leaving a revoked user
     looking at a sidebar entry whose API calls now 403. The server sends
     `user_feature_access_changed` to exactly the affected users, and the
     refetch is `fresh` so it cannot be answered from the /me cache that
     was populated before the change. */
  useEffect(() => {
    if (!user?.id) return undefined;

    const unsubscribe = subscribeRealtimeNotifications({
      onMessage: (event) => {
        if (event?.eventType !== 'user_feature_access_changed') return;
        void checkAuthRef.current?.({ fresh: true });
      },
    });

    return unsubscribe;
  }, [user?.id]);

  const fetchAndPatchAvatar = useCallback(async (currentUser) => {
    if (!currentUser?.id) return;
    if (currentUser.avatar) return;
    if (noAvatarUserIdsRef.current.has(currentUser.id)) return;

    try {
      const response = await authAPI.getAvatar();
      if (response?.userId !== currentUser.id) return;

      if (!response?.hasAvatar || !response?.avatar) {
        noAvatarUserIdsRef.current.add(currentUser.id);
        return;
      }

      setUser((prev) => {
        if (!prev || prev.id !== currentUser.id) return prev;
        return { ...prev, avatar: response.avatar };
      });
    } catch {
      // Non-fatal. The app can continue with initials/avatar fallback.
    }
  }, []);

  const checkAuth = async ({ fresh = false } = {}) => {
    console.log('🔍 Checking authentication...');
    const seq = ++authCheckSeq;   // round 11 (BUG-R11-F1-03)
    try {
      const now = Date.now();
      let response = null;

      // `fresh` bypasses both this client-side bootstrap cache and the
      // server's /me cache — see refreshPermissions below.
      if (fresh) {
        resetAuthBootstrapCache();
      }

      if (authBootstrapCachedResult && (now - authBootstrapCachedAt) < AUTH_BOOTSTRAP_CACHE_MS) {
        response = authBootstrapCachedResult;
      } else {
        if (!authBootstrapPromise) {
          // A fresh check resets the cache and starts its own request; an older request still
          // in flight must neither refill the cache nor clear the newer request when it ends.
          const generation = ++authBootstrapGeneration;
          const request = getCurrentUserWithRetry({ fresh })
            .then((result) => {
              if (generation === authBootstrapGeneration) {
                authBootstrapCachedResult = result;
                authBootstrapCachedAt = Date.now();
              }
              return result;
            })
            .finally(() => {
              if (authBootstrapPromise === request) authBootstrapPromise = null;
            });
          authBootstrapPromise = request;
        }
        response = await authBootstrapPromise;
      }

      // Round 11 (BUG-R11-F1-03): two overlapping checks (two permission changes a second apart)
      // used to apply in the order their answers ARRIVED - an older /me landing last put the
      // older permissions back. A check that has been overtaken leaves the user to the newer one.
      if (seq !== authCheckSeq) return;

      if (response.success && response.user) {
        setUser(response.user);
        setAuthIssue(null);
        void fetchAndPatchAvatar(response.user);
        console.log('✅ User authenticated:', response.user.email);
      } else {
        console.log('ℹ️ No active session');
        noAvatarUserIdsRef.current.clear();
        setUser(null);
        setAuthIssue(null);
      }
    } catch (error) {
      if (seq !== authCheckSeq) return;   // overtaken by a newer check - it decides
      // Round 9 (BUG-F1-03): a BACKGROUND re-check (permission-change push) that
      // times out / gets a 5xx or 429 used to set user=null and unmount the whole
      // dashboard of someone whose session is still valid. Only a 401 ends it.
      if (userRef.current && error?.response?.status !== 401) {
        console.warn('⚠️ Background auth refresh failed; keeping the current session.');
        return;
      }
      if (isAuthServiceUnavailable(error)) {
        console.warn('⚠️ Auth check failed because the auth service is unreachable or timed out.');
        setAuthIssue({
          code: 'AUTH_UNREACHABLE',
          message: 'Cannot reach the login service right now.',
        });
      } else {
        console.log('ℹ️ No active session');
        setAuthIssue(null);
      }
      noAvatarUserIdsRef.current.clear();
      setUser(null);
    } finally {
      setLoading(false);
    }
  };

  const normalizeApiError = (detail, fallbackMessage = 'Request failed') => {
    if (Array.isArray(detail)) {
      return {
        message: detail.map((err) => err.msg).join(', '),
        code: null,
        reason: null,
        nextAction: null,
      };
    }

    if (typeof detail === 'string') {
      return {
        message: detail,
        code: null,
        reason: null,
        nextAction: null,
      };
    }

    if (detail && typeof detail === 'object') {
      return {
        message: detail.message || detail.msg || fallbackMessage,
        code: detail.code || null,
        reason: detail.reason || null,
        nextAction: detail.nextAction || null,
      };
    }

    return {
      message: fallbackMessage,
      code: null,
      reason: null,
      nextAction: null,
    };
  };

  const login = async (email, password, rememberMe = false) => {
    console.log('🔐 Logging in:', email);
    try {
      const response = await authAPI.login(email, password, rememberMe);
      
      if (response.success && response.user) {
        resetAuthBootstrapCache();
        setUser(response.user);
        void fetchAndPatchAvatar(response.user);
        try {
          localStorage.removeItem('rmw_activity_auth_block_until_v1');
        } catch {
          // no-op
        }
        setAuthIssue(null);
        console.log('✅ Login successful:', response.user.email);
        return { success: true };
      } else {
        console.error('❌ Login failed: Invalid response format');
        return { 
          success: false, 
          error: 'Invalid response from server' 
        };
      }
    } catch (error) {
      console.error('❌ Login error:', error);
      if (!error.response) {
        return {
          success: false,
          error: 'Network error',
          errorDetails: {
            message: 'Cannot reach the login service right now. Check the API URL, CORS, worker route, and backend health.',
            code: 'NETWORK_ERROR',
            reason: null,
            nextAction: 'Try again in a moment. If it keeps failing, inspect the browser Network tab for the /api/auth/login request.',
          },
        };
      }
      const errorInfo = normalizeApiError(
        error.response?.data?.detail,
        error.message || 'Login failed'
      );

      return { 
        success: false, 
        error: errorInfo.message,
        errorDetails: errorInfo,
      };
    }
  };

  const register = async (email, password, name, position, department) => {
    console.log('📝 Registering:', email);
    try {
      const response = await authAPI.register(email, password, name, position, department);
      
      if (response.success) {
        console.log('✅ Registration successful');
        return { success: true, pendingApproval: true, message: response.message };
      } else {
        return { 
          success: false, 
          error: 'Registration failed' 
        };
      }
    } catch (error) {
      console.error('❌ Registration error:', error);
      
      let errorMessage = 'Registration failed';
      
      if (error.response?.data?.detail) {
        const detail = error.response.data.detail;
        
        if (Array.isArray(detail)) {
          errorMessage = detail.map(err => err.msg).join(', ');
        } else if (typeof detail === 'string') {
          errorMessage = detail;
        } else if (typeof detail === 'object' && detail.msg) {
          errorMessage = detail.msg;
        }
      } else if (error.message) {
        errorMessage = error.message;
      }
      
      return { 
        success: false, 
        error: errorMessage 
      };
    }
  };

  const logout = async () => {
    console.log('👋 Logging out...');
    clearLocalTaskDraft();
    const finishLocally = () => {
      resetAuthBootstrapCache();
      noAvatarUserIdsRef.current.clear();
      setUser(null);
      // Round 9 (LEAK-F1-02): the next user on this tab must not see this user's cached data.
      queryClient.clear();
      setAuthIssue(null);
    };
    // Round 9 (SEC-F1-05): the best-effort clean-ups run together and are capped at
    // 4 s, so the real logout isn't stuck behind 23 s of timeouts. If the server
    // can't end the session, the person stays signed in and is told - showing the
    // login page while the HttpOnly session cookie still worked left a shared PC
    // logged in.
    const capped = (promise) => Promise.race([
      Promise.resolve(promise).catch(() => {}),
      new Promise((resolve) => { setTimeout(resolve, 4000); }),
    ]);
    await Promise.all([
      capped(cleanupWebPushSubscription({ removeServerSubscription: true, removeBrowserSubscription: true })),
      capped(activityAPI.endSession({ status: 'OFFLINE', timestamp: new Date().toISOString() })),
    ]);
    try {
      await authAPI.logout();
      finishLocally();
      console.log('✅ Logout successful');
      return { success: true };
    } catch (error) {
      if (error?.response?.status === 401) { // the session was already gone
        finishLocally();
        return { success: true };
      }
      console.error('❌ Logout error:', error);
      return { success: false, message: 'Could not log out - check your connection and try again. You are still signed in.' };
    }
  };

  const updateUser = useCallback((patch) => {
    setUser((currentUser) => {
      if (!currentUser) {
        return currentUser;
      }

      const nextPatch = typeof patch === 'function' ? patch(currentUser) : patch;
      if (!nextPatch || typeof nextPatch !== 'object') {
        return currentUser;
      }

      return {
        ...currentUser,
        ...nextPatch,
      };
    });
  }, []);

  const clearAvatarCache = useCallback((userId = null) => {
    if (userId) {
      noAvatarUserIdsRef.current.delete(userId);
      return;
    }
    if (user?.id) {
      noAvatarUserIdsRef.current.delete(user.id);
    }
  }, [user?.id]);

  // Stable wrappers that always call the latest implementation, so the
  // memoized context value below doesn't change on every render (PERF-004).
  const latestFns = useRef({});
  latestFns.current = { login, logout, register, checkAuth };
  const stableLogin = useCallback((...args) => latestFns.current.login(...args), []);
  const stableLogout = useCallback((...args) => latestFns.current.logout(...args), []);
  const stableRegister = useCallback((...args) => latestFns.current.register(...args), []);
  const stableCheckAuth = useCallback((...args) => latestFns.current.checkAuth(...args), []);

  const value = useMemo(() => ({
    user,
    loading,
    authIssue,
    login: stableLogin,
    logout: stableLogout,
    register: stableRegister,
    checkAuth: stableCheckAuth,
    updateUser,
    clearAvatarCache,
  }), [user, loading, authIssue, stableLogin, stableLogout, stableRegister, stableCheckAuth, updateUser, clearAvatarCache]);

  return (
    <AuthContext.Provider value={value}>
      <ActivityContext.Provider value={activity}>
        {children}
      </ActivityContext.Provider>
    </AuthContext.Provider>
  );
};
