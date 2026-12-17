/** Module defaults. */
const LIMIT = 10, LABEL = "items";
let counter = 0;

/** A generic-looking JavaScript class. */
class Container {
  static instances = 0;
  value;

  /** Build a container. */
  constructor(value) {
    this.value = value;
  }

  get current() {
    return this.value;
  }

  set current(value) {
    this.value = value;
  }

  /** Replace the value. */
  update(value, notify = false) {
    this.value = value;
    class Audit {
      record() {
        return notify;
      }
    }
    return new Audit();
  }
}

/** Top-level function with a local type. */
function parse(input) {
  class Parsed {
    constructor(value) {
      this.value = value;
    }
  }
  return new Parsed(input);
}

async function fetchBox(url) {
  return fetch(url).then(response => response.json());
}

export { Container, parse };
