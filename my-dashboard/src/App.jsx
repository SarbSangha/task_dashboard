// src/App.jsx - FIXED WITH ROUTES

import React, { Suspense, lazy } from 'react';
import { QueryClientProvider } from '@tanstack/react-query';
import { ReactQueryDevtools } from '@tanstack/react-query-devtools';
import { BrowserRouter, Routes, Route, Navigate, useLocation } from 'react-router-dom';
import './App.css';

// Auth Components
import Login from './components/auth/Login';
import Register from './components/auth/Register';
import { ForgotPassword } from './components/auth/ForgotPassword';
import { ResetPassword } from './components/auth/ResetPassword';

// Protected Components
// PERF-006: the dashboard (and everything under it) is its own chunk, so the
// login / reset pages don't download the whole app first.
const Dashboard = lazy(() => import('./pages/Dashboard'));
import ProtectedRoute from './components/ProtectedRoute';
import AppErrorBoundary from './components/common/AppErrorBoundary';
import OpenOutputPage from './components/reports/OpenOutputPage';

// Context
import { AuthProvider } from './context/AuthContext';
import { CustomDialogProvider } from './components/common/CustomDialogs';
import { queryClient } from './lib/queryClient';

function normalizeLegacyHashRoute() {
  if (typeof window === 'undefined') return;
  const hashRoute = window.location.hash || '';
  if (!hashRoute.startsWith('#/')) return;

  const nextPath = hashRoute.slice(1);
  const nextUrl = `${nextPath}${window.location.search || ''}`;
  window.history.replaceState(null, '', nextUrl);
}

// The dashboard's error boundary resets when the user moves to another page, so
// one crashed panel doesn't keep the whole dashboard on the error screen.
function DashboardErrorBoundary({ children }) {
  const location = useLocation();
  return (
    <AppErrorBoundary compact resetKey={`${location.pathname}${location.search}`}>
      {children}
    </AppErrorBoundary>
  );
}

function App() {
  normalizeLegacyHashRoute();

  return (
    <QueryClientProvider client={queryClient}>
      <BrowserRouter>
        <AuthProvider>
          <CustomDialogProvider>
            <Routes>
              {/* Public Routes */}
              <Route path="/login" element={<Login />} />
              <Route path="/register" element={<Register />} />
              <Route path="/forgot-password" element={<ForgotPassword />} />
              {/* BUG-006: the reset email links here (FRONTEND_URL/reset-password?token=...) */}
              <Route path="/reset-password" element={<ResetPassword />} />
              {/* Credit Report "Open output" links; handles signed-out visitors itself */}
              <Route path="/open-output" element={<OpenOutputPage />} />
              
              {/* Protected Routes */}
              <Route 
                path="/dashboard/*" 
                element={
                  <ProtectedRoute>
                    {/* Round 9 (BUG-F1-01): a crash inside the dashboard keeps
                        the providers (auth, dialogs) alive and offers Try again. */}
                    <DashboardErrorBoundary>
                      <Suspense fallback={<div className="app-route-loading" role="status">Loading…</div>}>
                        <Dashboard />
                      </Suspense>
                    </DashboardErrorBoundary>
                  </ProtectedRoute>
                } 
              />
              
              {/* Default Route */}
              <Route path="/" element={<Navigate to="/dashboard" replace />} />
              
              {/* 404 Route */}
              <Route path="*" element={<Navigate to="/dashboard" replace />} />
            </Routes>
          </CustomDialogProvider>
        </AuthProvider>
      </BrowserRouter>
      {import.meta.env.DEV ? <ReactQueryDevtools initialIsOpen={false} /> : null}
    </QueryClientProvider>
  );
}

export default App;
