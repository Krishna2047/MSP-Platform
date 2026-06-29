import React from 'react'
import ReactDOM from 'react-dom/client'
import '@cloudscape-design/global-styles/index.css'
import './styles/enterprise.css'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import App from './App'

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      staleTime: 60_000,
      gcTime: 5 * 60_000,
      refetchOnWindowFocus: false,
      retry: 1,
    },
  },
})

/**
 * Top-level error boundary.
 *
 * Catches any unhandled React render errors beneath it and replaces the
 * blank/broken screen with a minimal fallback UI that shows the error
 * message and a reload button. This prevents silent white-screens in
 * production while still surfacing enough detail for debugging.
 *
 * Intentionally kept simple — no external logging SDK — because this fires
 * only for catastrophic failures that escape all component-level handling.
 */
// Add error boundary
class ErrorBoundary extends React.Component<{children: React.ReactNode}, {hasError: boolean, error: any}> {
  constructor(props: {children: React.ReactNode}) {
    super(props);
    this.state = { hasError: false, error: null };
  }

  static getDerivedStateFromError(error: any) {
    return { hasError: true, error };
  }

  componentDidCatch(error: any, errorInfo: any) {
    console.error('React Error:', error, errorInfo);
  }

  render() {
    if (this.state.hasError) {
      return (
        <div className="platform-error-shell">
          <div className="platform-error-card">
            <p className="platform-page__eyebrow">Workspace Error</p>
            <h1 className="platform-page__title" style={{ fontSize: '36px' }}>Something went wrong</h1>
            <p className="platform-page__description">
              The frontend hit an unexpected state. Reload the workspace to restore the app shell.
            </p>
            <pre style={{ background: '#f7f9fc', padding: '16px', overflow: 'auto', borderRadius: '16px', border: '1px solid rgba(15, 23, 42, 0.08)' }}>
            {this.state.error?.toString()}
            </pre>
            <button
              onClick={() => window.location.reload()}
              style={{
                marginTop: '16px',
                padding: '12px 18px',
                borderRadius: '14px',
                border: 'none',
                background: 'linear-gradient(135deg, #1466d6, #0f4faa)',
                color: '#fff',
                fontWeight: 700,
                cursor: 'pointer',
              }}
            >
              Reload workspace
            </button>
          </div>
        </div>
      );
    }

    return this.props.children;
  }
}

ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    <QueryClientProvider client={queryClient}>
      <ErrorBoundary>
        <App />
      </ErrorBoundary>
    </QueryClientProvider>
  </React.StrictMode>,
)
