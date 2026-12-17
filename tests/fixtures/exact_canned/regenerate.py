"""Rebuild tests/fixtures/exact_canned from tests/fixtures/exact (needs a JDK).

    uv run python tests/fixtures/exact_canned/regenerate.py

classes/<name>.class holds the compiled classes and javap/<name with / as __>.txt holds
`javap -v -p` output for each, so that tests/test_exact_canned.py can run `dx callers` and
`dx implementers` without starting javap. The checksum inside each text ties it to its class file,
so regenerate both together.
"""

import shutil
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).parent
SOURCES = HERE.parent / "exact"


def main() -> None:
    from dxit.bytecode import find_javap

    javap = find_javap()
    assert javap, "javap not found"
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp)
        sources = sorted(str(p) for p in SOURCES.rglob("*.java"))
        subprocess.run(["javac", "-d", str(out), *sources], check=True)
        for sub in ("classes", "javap"):
            shutil.rmtree(HERE / sub, ignore_errors=True)
            (HERE / sub).mkdir()
        for cls in sorted(out.rglob("*.class")):
            rel = cls.relative_to(out).as_posix()
            name = rel[: -len(".class")]
            target = HERE / "classes" / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(cls, target)
            text = subprocess.run(
                [javap, "-J-Duser.language=en", "-J-Duser.country=US", "-J-Dstdout.encoding=UTF-8",
                 "-v", "-p", "-cp", str(out), name],
                check=True, capture_output=True,
            ).stdout.decode("utf-8")
            (HERE / "javap" / (name.replace("/", "__") + ".txt")).write_text(text, encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
