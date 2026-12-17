import type { ReactNode } from "react";

/** Properties for the component. */
export interface PanelProps<T> {
  title: string;
  items: T[];
  children?: ReactNode;
}

/** A generic TSX function. */
export function Panel<T>({ title, items, children }: PanelProps<T>) {
  return <section><h1>{title}</h1>{items.map(item => <span>{String(item)}</span>)}{children}</section>;
}

export const makeTag = <T,>(value: T): string => <>{String(value)}</>;
