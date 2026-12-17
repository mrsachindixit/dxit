declare namespace Config {
  type Mode = "fast" | "safe";

  interface Options {
    mode: Mode;
    [key: string]: unknown;
  }

  const DEFAULTS: Options;
  function define(options: Options): Readonly<Options>;
}

export enum Colour {
  Red = "red",
  Green = "green",
}

export abstract class Store<K extends string, V> {
  abstract get(key: K): V | undefined;
  protected abstract put(key: K, value: V): void;
}

export default class {
  ready = true;
}
