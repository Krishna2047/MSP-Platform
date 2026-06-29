import React, { Suspense, lazy } from 'react';
import { BrowserRouter, Routes, Route, Navigate } from 'react-router-dom';
import { AuthProvider } from './components/auth/AuthProvider';
import { ProtectedRoute } from './components/auth/ProtectedRoute';
import { BillingReportNotifier } from './components/BillingReportNotifier';
const SignInPage = lazy(() => import('./pages/SignInPage'));
const CostsPage = lazy(() => import('./pages/CostsPage'));
const ChatPage = lazy(() => import('./pages/ChatPage'));
const ReportsPage = lazy(() => import('./pages/ReportsPage'));
const AlertsPage = lazy(() => import('./pages/AlertsPage'));
const SecurityPage = lazy(() => import('./pages/SecurityPage'));
const AdminPage = lazy(() => import('./pages/AdminPage'));
const InfracostPage = lazy(() => import('./pages/InfracostPage'));

/**
 * Root application component.
 *
 * Sets up the React Router tree with all pages for the MSP Assistant platform.
 */
function App() {
  return (
    <BrowserRouter>
      <AuthProvider>
        <BillingReportNotifier />
        <Suspense
          fallback={
            <div className="platform-loading-shell">
              <div className="platform-loading-card">
                <p className="platform-page__eyebrow">Launching Workspace</p>
                <h1 className="platform-page__title" style={{ fontSize: '34px' }}>
                  Preparing your AWS operations console
                </h1>
                <p className="platform-page__description">
                  Restoring account context, analytics, and automation services so the experience loads cleanly.
                </p>
                <div className="platform-loading-pulse" />
              </div>
            </div>
          }
        >
          <Routes>
            {/* Public routes */}
            <Route path="/login" element={<SignInPage />} />

            {/* Protected routes - all pages */}
            <Route
              path="/dashboard"
              element={
                <ProtectedRoute>
                  <Navigate to="/costs" replace />
                </ProtectedRoute>
              }
            />
            <Route
              path="/costs"
              element={
                <ProtectedRoute>
                  <CostsPage />
                </ProtectedRoute>
              }
            />
            <Route
              path="/chat"
              element={
                <ProtectedRoute>
                  <ChatPage />
                </ProtectedRoute>
              }
            />
            <Route
              path="/reports"
              element={
                <ProtectedRoute>
                  <ReportsPage />
                </ProtectedRoute>
              }
            />
            <Route
              path="/alerts"
              element={
                <ProtectedRoute>
                  <AlertsPage />
                </ProtectedRoute>
              }
            />
            <Route
              path="/security"
              element={
                <ProtectedRoute>
                  <SecurityPage />
                </ProtectedRoute>
              }
            />
            <Route
              path="/admin"
              element={
                <ProtectedRoute>
                  <AdminPage />
                </ProtectedRoute>
              }
            />
            <Route
              path="/infracost"
              element={
                <ProtectedRoute>
                  <InfracostPage />
                </ProtectedRoute>
              }
            />

            {/* Default redirect to costs (will redirect to login if not authenticated) */}
            <Route path="/" element={<Navigate to="/costs" replace />} />
            <Route path="/app" element={<Navigate to="/costs" replace />} />
            <Route path="*" element={<Navigate to="/costs" replace />} />
          </Routes>
        </Suspense>
      </AuthProvider>
    </BrowserRouter>
  );
}

export default App;
