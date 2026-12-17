"""Deterministic local fixture builders for the HR1 benchmark suite.

Builds three reproducible, zero-network workspaces inside any caller-provided temp directory:
1. ``java_semantic``: multi-package Java project compiled with ``javac`` (overloads, interface/abstract
   hierarchies, ``var``/generic references, unrelated same-named decoy methods, and test suites).
2. ``xrepo_network``: three linked sibling repositories (``core-lib`` v1.1, ``service-a`` declaring
   ``core-lib`` 1.0 [version skew], and ``app-b``) plus exported metadata for ``import`` testing.
3. ``evolution_scip``: real git history with >=60% hidden coupling (zero import edges), an inactive-owner
   hotspot (knowledge loss), a branch commit range, and a TypeScript SCIP index (``index.scip``).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

from dxit import scip


def _write(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8", newline="\n")


def _git(repo: Path, *args: str, author: str = "Active Dev", email: str = "active@example.com",
         date: str = "2026-12-01T10:00:00+00:00") -> None:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": author,
        "GIT_AUTHOR_EMAIL": email,
        "GIT_AUTHOR_DATE": date,
        "GIT_COMMITTER_NAME": author,
        "GIT_COMMITTER_EMAIL": email,
        "GIT_COMMITTER_DATE": date,
    }
    subprocess.run(
        [
            "git", "-c", f"user.name={author}", "-c", f"user.email={email}",
            "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args,
        ],
        cwd=repo, check=True, capture_output=True, env=env,
    )


def build_java_semantic_workspace(base: Path) -> Path:
    """Build and compile the Java semantic fixture (overloads, hierarchy, decoys, var/generics)."""
    root = base / "java_semantic"
    _write(root, "pom.xml", """\
<project>
  <modelVersion>4.0.0</modelVersion>
  <groupId>com.bench</groupId>
  <artifactId>sem</artifactId>
  <version>1.0.0</version>
</project>
""")
    _write(root, ".gitignore", "target/\n.dixit/\n")
    _write(root, "src/main/java/com/bench/model/Pricer.java", """\
package com.bench.model;

public interface Pricer {
    long price(String sku);
    long price(String sku, int qty);
}
""")
    _write(root, "src/main/java/com/bench/model/BasePricer.java", """\
package com.bench.model;

public abstract class BasePricer implements Pricer {
    @Override
    public long price(String sku) {
        return price(sku, 1);
    }
}
""")
    _write(root, "src/main/java/com/bench/impl/RetailPricer.java", """\
package com.bench.impl;

import com.bench.model.BasePricer;

public class RetailPricer extends BasePricer {
    @Override
    public long price(String sku, int qty) {
        return 100L * qty;
    }
}
""")
    _write(root, "src/main/java/com/bench/impl/BulkPricer.java", """\
package com.bench.impl;

import com.bench.model.Pricer;

public class BulkPricer implements Pricer {
    @Override
    public long price(String sku) {
        return 80L;
    }
    @Override
    public long price(String sku, int qty) {
        return 80L * qty;
    }
}
""")
    # Unrelated decoy class with the exact same method name `price` (traps plain-text grep!).
    _write(root, "src/main/java/com/bench/decoy/StockQuote.java", """\
package com.bench.decoy;

public class StockQuote {
    public long price(String ticker) {
        return 42L;
    }
    public long callDecoy() {
        return price("ACME");
    }
}
""")
    _write(root, "src/main/java/com/bench/app/Checkout.java", """\
package com.bench.app;

import com.bench.impl.RetailPricer;
import com.bench.model.Pricer;

public class Checkout {
    public long single(Pricer p) {
        return p.price("A1");
    }
    public long multi(Pricer p) {
        return p.price("A1", 3);
    }
    public long retailDirect(RetailPricer r) {
        return r.price("B2");
    }
}
""")
    # Uses `var` + return type from Checkout without directly importing Pricer (bytecode catches it).
    _write(root, "src/main/java/com/bench/app/Factory.java", """\
package com.bench.app;

import com.bench.impl.RetailPricer;
import com.bench.model.Pricer;

public class Factory {
    public static Pricer defaultPricer() {
        return new RetailPricer();
    }
}
""")
    _write(root, "src/main/java/com/bench/app/VarUser.java", """\
package com.bench.app;

public class VarUser {
    public long compute() {
        var pricer = Factory.defaultPricer();
        return pricer.price("C3");
    }
}
""")
    _write(root, "src/test/java/com/bench/app/CheckoutTest.java", """\
package com.bench.app;

import com.bench.impl.RetailPricer;

public class CheckoutTest {
    public void testCheckout() {
        new Checkout().single(new RetailPricer());
    }
}
""")
    _git(root, "init", "-q")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "initial java semantic fixture")

    if shutil.which("javac"):
        classes = root / "target" / "classes"
        classes.mkdir(parents=True)
        sources = sorted(str(p) for p in (root / "src" / "main").rglob("*.java"))
        subprocess.run(["javac", "-d", str(classes), *sources], check=True, capture_output=True)

    # Modify Pricer.price(String) public signature in working tree (compiled classes reflect pre-edit callers).
    _write(root, "src/main/java/com/bench/model/Pricer.java", """\
package com.bench.model;

public interface Pricer {
    long price(String sku, String currency);
    long price(String sku, int qty);
}
""")
    return root


def build_xrepo_workspace(base: Path) -> dict[str, Path]:
    """Build three linked sibling repositories (core-lib 1.1, service-a declaring 1.0 skew, app-b)."""
    ws = base / "xrepo_network"
    ws.mkdir(parents=True, exist_ok=True)

    core = ws / "core-lib"
    _write(core, "pom.xml", """\
<project>
  <modelVersion>4.0.0</modelVersion>
  <groupId>com.bench</groupId>
  <artifactId>core-lib</artifactId>
  <version>1.1.0</version>
</project>
""")
    _write(core, ".gitignore", ".dixit/\n")
    _write(core, "src/main/java/com/bench/core/Token.java", """\
package com.bench.core;

public class Token {
    public String value() {
        return "tok";
    }
}
""")
    _git(core, "init", "-q")
    _git(core, "add", ".")
    _git(core, "commit", "-q", "-m", "core-lib 1.1.0")

    svc = ws / "service-a"
    _write(svc, "pom.xml", """\
<project>
  <modelVersion>4.0.0</modelVersion>
  <groupId>com.bench</groupId>
  <artifactId>service-a</artifactId>
  <version>2.0.0</version>
  <dependencies>
    <dependency>
      <groupId>com.bench</groupId>
      <artifactId>core-lib</artifactId>
      <version>1.0.0</version>
    </dependency>
  </dependencies>
</project>
""")
    _write(svc, ".gitignore", ".dixit/\n")
    _write(svc, "src/main/java/com/bench/svc/AuthService.java", """\
package com.bench.svc;

import com.bench.core.Token;

public class AuthService {
    public String read(Token t) {
        return t.value();
    }
}
""")
    _git(svc, "init", "-q")
    _git(svc, "add", ".")
    _git(svc, "commit", "-q", "-m", "service-a")

    app = ws / "app-b"
    _write(app, "pom.xml", """\
<project>
  <modelVersion>4.0.0</modelVersion>
  <groupId>com.bench</groupId>
  <artifactId>app-b</artifactId>
  <version>3.0.0</version>
  <dependencies>
    <dependency>
      <groupId>com.bench</groupId>
      <artifactId>core-lib</artifactId>
      <version>1.1.0</version>
    </dependency>
  </dependencies>
</project>
""")
    _write(app, ".gitignore", ".dixit/\n")
    _write(app, "src/main/java/com/bench/app/Gateway.java", """\
package com.bench.app;

import com.bench.core.Token;

public class Gateway {
    public boolean check(Token t) {
        return !t.value().isEmpty();
    }
}
""")
    _git(app, "init", "-q")
    _git(app, "add", ".")
    _git(app, "commit", "-q", "-m", "app-b")

    # Link siblings from core-lib via `dx link --discover ..` and export service-a metadata.
    import io
    from contextlib import redirect_stdout
    from dxit.cli import main

    old_cwd = Path.cwd()
    try:
        os.chdir(core)
        with redirect_stdout(io.StringIO()):
            assert main(["link", "--discover", ".."]) == 0
        os.chdir(svc)
        with redirect_stdout(io.StringIO()):
            assert main(["export"]) == 0
    finally:
        os.chdir(old_cwd)

    # Break Token.value() signature in core-lib working tree.
    _write(core, "src/main/java/com/bench/core/Token.java", """\
package com.bench.core;

public class Token {
    public String value(boolean strict) {
        return strict ? "strict-tok" : "tok";
    }
}
""")
    return {"root": ws, "core": core, "svc": svc, "app": app,
            "svc_export": svc / ".dixit" / "export" / "dixit-metadata.json"}


def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _fb(fnum: int, data: bytes) -> bytes:
    return _varint((fnum << 3) | 2) + _varint(len(data)) + data


def _fs(fnum: int, text: str) -> bytes:
    return _fb(fnum, text.encode("utf-8"))


def _fv(fnum: int, val: int) -> bytes:
    return _varint((fnum << 3) | 0) + _varint(val)


def _fp(fnum: int, vals: list[int]) -> bytes:
    return _fb(fnum, b"".join(_varint(v) for v in vals))


def build_evolution_scip_workspace(base: Path) -> Path:
    """Build real-git repo with >=60% hidden coupling, inactive-owner hotspot, branch diff, and TS SCIP index."""
    root = base / "evolution_scip"
    _write(root, ".gitignore", ".dixit/\n")
    _write(root, "pkg/__init__.py", "")
    _write(root, "pkg/billing.py", "def charge(amount: int) -> int:\n    if amount > 0:\n        return amount\n    return 0\n")
    _write(root, "config/tax_rules.yaml", "version: 1\nrate: 0.1\n")
    _write(root, "pkg/active_util.py", "def ok() -> bool:\n    return True\n")
    _write(root, "web/codec.ts", "export interface Codec {\n  encode(v: string): string;\n}\nexport class JsonCodec implements Codec {\n  encode(v: string): string { return v; }\n}\n")
    _write(root, "web/client.ts", "import { Codec } from './codec';\nexport function send(c: Codec, msg: string): string {\n  return c.encode(msg);\n}\n")

    _git(root, "init", "-q", author="Former Owner", email="former@example.com", date="2025-01-01T10:00:00+00:00")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "init", author="Former Owner", email="former@example.com", date="2025-01-01T10:00:00+00:00")

    # 5 historical commits coupling pkg/billing.py <-> config/tax_rules.yaml (100% hidden coupling, no import edge!)
    # authored by Former Owner (>180 days before 2026-12-09 -> knowledge loss!).
    for i in range(1, 6):
        _write(root, "pkg/billing.py",
               f"def charge(amount: int) -> int:\n    if amount > {i}:\n        return amount + {i}\n    return 0\n")
        _write(root, "config/tax_rules.yaml", f"version: {i + 1}\nrate: 0.{i}\n")
        _git(root, "commit", "-q", "-a", "-m", f"billing+tax {i}",
             author="Former Owner", email="former@example.com", date=f"2025-02-0{i}T10:00:00+00:00")

    # Recent commit by Active Dev so Former Owner is inactive while Active Dev is active.
    _write(root, "pkg/active_util.py", "def ok() -> bool:\n    return True  # recent\n")
    _git(root, "commit", "-q", "-a", "-m", "active touch",
         author="Active Dev", email="active@example.com", date="2026-12-01T10:00:00+00:00")

    # Branch commit touching ONLY pkg/billing.py (omitting coupled config/tax_rules.yaml, breaking signature).
    _write(root, "pkg/billing.py",
           "def charge(amount: int, currency: str) -> int:\n    if amount > 5:\n        return amount + 5\n    return 0\n")
    _git(root, "commit", "-q", "-a", "-m", "branch billing signature change without tax rules",
         author="Active Dev", email="active@example.com", date="2026-12-05T10:00:00+00:00")

    # Also leave a working-tree edit on pkg/billing.py for working-tree tests.
    _write(root, "pkg/billing.py",
           "def charge(amount: int, currency: str, region: str) -> int:\n    if amount > 5:\n        return amount + 6\n    return 0\n")

    # Write a fresh SCIP index for web/codec.ts and web/client.ts.
    sym_codec = "scip-typescript npm evo 1.0 web/`codec.ts`/Codec#"
    sym_encode = "scip-typescript npm evo 1.0 web/`codec.ts`/Codec#encode()."
    sym_json = "scip-typescript npm evo 1.0 web/`codec.ts`/JsonCodec#"
    sym_send = "scip-typescript npm evo 1.0 web/`client.ts`/send()."

    def occ(rng, sym, roles=0, enc=None):
        b = _fp(1, rng) + _fs(2, sym)
        if roles:
            b += _fv(3, roles)
        if enc:
            b += _fp(7, enc)
        return b

    def sinfo(sym, impls=None):
        b = _fs(1, sym)
        for t in impls or []:
            b += _fb(3, _fs(1, t) + _fv(3, 1))
        return b

    doc1 = _fs(1, "web/codec.ts") + _fs(4, "typescript") + _fb(2, occ([0, 17, 22], sym_codec, scip.ROLE_DEFINITION, [0, 0, 2, 1]))
    doc1 += _fb(2, occ([1, 2, 8], sym_encode, scip.ROLE_DEFINITION, [1, 2, 1, 26]))
    doc1 += _fb(2, occ([3, 13, 22], sym_json, scip.ROLE_DEFINITION, [3, 0, 5, 1]))
    doc1 += _fb(3, sinfo(sym_codec)) + _fb(3, sinfo(sym_json, [sym_codec]))

    doc2 = _fs(1, "web/client.ts") + _fs(4, "typescript") + _fb(2, occ([0, 9, 14], sym_codec, scip.ROLE_IMPORT))
    doc2 += _fb(2, occ([1, 16, 20], sym_send, scip.ROLE_DEFINITION, [1, 0, 3, 1]))
    doc2 += _fb(2, occ([2, 11, 17], sym_encode, scip.ROLE_READ_ACCESS))
    doc2 += _fb(3, sinfo(sym_send))

    meta = _fb(2, _fs(1, "scip-typescript") + _fs(2, "0.4.0"))
    raw = _fb(1, meta) + _fb(2, doc1) + _fb(2, doc2)
    scip_path = root / "index.scip"
    scip_path.write_bytes(raw)
    t = time.time() + 2.0
    os.utime(scip_path, (t, t))
    return root
