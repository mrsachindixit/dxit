/** Kept before the error. */
export function good(value: number): number {
  return value;
}

export class After {
  method(): string {
    return "after";
  }
}

/** The missing closing brace is the syntax error. */
export function broken(value: number): number {
  return value;
