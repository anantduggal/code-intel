import { Component, type ReactNode } from "react";

/** Says why a page could not be drawn, in place of an empty window. The next address is drawn anew. */
export class Failed extends Component<{ children: ReactNode }, { error: Error | null }> {
  state: { error: Error | null } = { error: null };
  static getDerivedStateFromError = (error: Error) => ({ error });
  again = () => this.setState({ error: null });

  componentDidMount() {
    window.addEventListener("hashchange", this.again);
  }

  componentWillUnmount() {
    window.removeEventListener("hashchange", this.again);
  }

  render() {
    if (!this.state.error) return this.props.children;
    return (
      <main className="alone claims">
        <p className="error">This page could not be drawn: {this.state.error.message}</p>
        <p className="links"><button onClick={this.again}>Try again</button> <a href="#/">The whole project</a></p>
      </main>
    );
  }
}
