/** Properties are documented at the function. */
export function Panel({ title, items, children }) {
  return <section><h1>{title}</h1>{items.map(item => <span>{String(item)}</span>)}{children}</section>;
}

export class Boundary {
  render() {
    return <main><Panel title="Example" items={[]} /></main>;
  }
}
