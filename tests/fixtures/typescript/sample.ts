/** Shared limits. */
export const LIMIT = 10, LABEL = "items";

/** A generic box. */
export interface Box<T extends object = object> {
  /** Current value. */
  value: T;
  readonly id?: string;
  map<U>(fn: (value: T) => U): Box<U>;
}

/** A container with overloads. */
@sealed
export class Container<T> {
  static instances = 0;
  private value: T;

  /** Build a container. */
  constructor(value: T) {
    this.value = value;
  }

  get current(): T {
    return this.value;
  }

  set current(value: T) {
    this.value = value;
  }

  /** Replace the value. */
  update(value: T): void;
  update(value: T, notify: boolean): void;
  update(value: T, notify = false): void {
    this.value = value;
  }
}

export namespace Container {
  /** Nested options. */
  export interface Options {
    verbose: boolean;
  }

  export class Inner {
    constructor(readonly options: Options) {}

    describe(): string {
      return this.options.verbose ? "verbose" : "quiet";
    }
  }
}

/** Object type members are declarations too. */
export type Result<T> = {
  value: T;
  map<U>(fn: (value: T) => U): Result<U>;
};

/** Overloaded top-level function. */
export function parse(input: string): Container<string>;
export function parse<T>(input: T): Container<T>;
export function parse<T>(input: T): Container<T> {
  return new Container(input);
}

export async function fetchBox<T extends object>(url: string): Promise<Box<T>> {
  return fetch(url).then(response => response.json());
}
