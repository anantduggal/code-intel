import { Component, type ErrorInfo, type ReactNode } from "react";

interface State {
  error: Error | null;
}

/** Keeps a WebGL or render failure from blanking the whole app. */
export class ErrorBoundary extends Component<{ children: ReactNode; onRetry?: () => void }, State> {
  state: State = { error: null };

  static getDerivedStateFromError(error: Error): State {
    return { error };
  }

  componentDidCatch(error: Error, info: ErrorInfo) {
    console.error("explorer render error", error, info.componentStack);
  }

  render() {
    if (!this.state.error) return this.props.children;
    return (
      <div className="flex h-full items-center justify-center">
        <div className="glass max-w-md rounded-xl p-5 text-sm">
          <div className="font-medium">The scene failed to render</div>
          <div className="mt-1 font-mono text-xs text-muted-foreground">{this.state.error.message}</div>
          <button
            className="mt-4 rounded-md bg-primary px-3 py-1.5 text-xs font-medium text-primary-foreground"
            onClick={() => {
              this.setState({ error: null });
              this.props.onRetry?.();
            }}
          >
            Retry
          </button>
        </div>
      </div>
    );
  }
}
