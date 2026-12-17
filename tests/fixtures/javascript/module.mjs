export const VERSION = "1";

/** Named ES-module export. */
export function identity(value) {
  return value;
}

export default class DefaultExport {
  method() {
    return VERSION;
  }
}
