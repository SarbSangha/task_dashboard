// Round 9 (BUG-F1-01): there was no error boundary anywhere, so any render error
// (or a lazy chunk that failed to load after a deploy) unmounted the whole React
// tree and left a blank white page. This catches it and shows a recovery panel.
import React from 'react';
import './AppErrorBoundary.css';

function isChunkLoadError(error) {
  const text = `${error?.name || ''} ${error?.message || ''}`;
  return /ChunkLoadError|Failed to fetch dynamically imported module|Importing a module script failed|error loading dynamically imported module/i.test(text);
}

export default class AppErrorBoundary extends React.Component {
  constructor(props) {
    super(props);
    this.state = { error: null };
    this.handleRetry = this.handleRetry.bind(this);
  }

  static getDerivedStateFromError(error) {
    return { error };
  }

  componentDidCatch(error, info) {
    // Visible in the browser console for support; no user data is sent anywhere.
    console.error('[RMW] Screen crashed', error, info?.componentStack);
  }

  componentDidUpdate(prevProps) {
    // A different screen (e.g. route change) gets a fresh start.
    if (this.state.error && prevProps.resetKey !== this.props.resetKey) {
      this.setState({ error: null });
    }
  }

  handleRetry() {
    this.setState({ error: null });
  }

  render() {
    const { error } = this.state;
    if (!error) return this.props.children;
    const chunk = isChunkLoadError(error);
    return (
      <div className={`app-error-boundary${this.props.compact ? ' app-error-boundary--compact' : ''}`} role="alert">
        <div className="app-error-boundary__card">
          <h2 className="app-error-boundary__title">
            {chunk ? 'A new version of the dashboard is available' : 'Something went wrong on this screen'}
          </h2>
          <p className="app-error-boundary__text">
            {chunk
              ? 'Reload to load the latest version. Your saved work is not affected.'
              : 'The rest of your work is safe. Try again, or reload the page if the problem stays.'}
          </p>
          <div className="app-error-boundary__actions">
            {!chunk && (
              <button type="button" className="app-error-boundary__btn" onClick={this.handleRetry}>
                Try again
              </button>
            )}
            <button
              type="button"
              className="app-error-boundary__btn app-error-boundary__btn--primary"
              onClick={() => window.location.reload()}
            >
              Reload page
            </button>
            {/* fix-check: a screen that crashes every time would reopen on Try again /
                Reload - this always gets the user back to a working page. */}
            <button
              type="button"
              className="app-error-boundary__btn"
              onClick={() => window.location.assign('/dashboard')}
            >
              Go to dashboard home
            </button>
          </div>
        </div>
      </div>
    );
  }
}
