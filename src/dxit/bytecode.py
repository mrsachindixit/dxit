"""Facts from compiled Java classes, read with the JDK's javap and cached per class file.

javap is run once per batch of classes as
`javap -J-Duser.language=en -J-Duser.country=US -J-Dstdout.encoding=UTF-8 -v -p -cp <folder or jar> <name>...`.
`-v` is needed for the method descriptors and access flags, the `SourceFile` and `LineNumberTable`
attributes, and the `BootstrapMethods` table that names the target of a lambda or method reference;
`-p` includes private members.

The javap output shapes this module relies on, per class (anything else is ignored; a class whose
block does not fit is skipped, never guessed):

- The block starts with `Classfile <location>`. Indented header lines follow, among them
  `  SHA-256 checksum <hex>` (JDK 18 and later) or `  MD5 checksum <hex>` (older), which ties
  the block back to the class file that was asked for.
- The first line that starts in column 0 after `Classfile` is the declaration, such as
  `public abstract class a.B<T> extends a.C<T> implements a.D, a.E<T>` or
  `public interface a.F extends a.G`. Type arguments are stripped (they may contain spaces);
  the names after `implements` (after `extends` for an interface) are the interfaces. Each is
  matched to a `Class` entry of the constant pool, and their number must equal the `interfaces: N`
  header line.
- `  flags: (0x....) ...` (the first one) gives the class access flags;
  `  this_class: #n  // a/B` and `  super_class: #n  // a/C` (or `#0`) give the exact names.
- `Constant pool:` lists `#n = Class  #m  // a/B` and `#n = Utf8  text` entries.
- Members sit between a `{` line and a `}` line. A member starts at indent 2 with a declaration
  ending in `;`, followed by `    descriptor: <descriptor>` (a method when it starts with `(`) and
  `    flags: (0x....)`. The method name is the last word before the first `(` of the declaration,
  after type arguments are stripped; a dotted word there (or the class's own simple name after
  modifiers only) is a constructor, `<init>`, and `static {};` is `<clinit>`. Other names must
  appear as `Utf8` entries of the constant pool.
- Call instructions: `<pc>: invoke<kind> #n[, k]  // Method a/B.m:(I)V`, `// InterfaceMethod ...`,
  with the owner omitted when it is the class itself and `"<init>"` (or an array owner) quoted;
  `<pc>: invokedynamic #n, 0  // InvokeDynamic #<bootstrap>:...`.
- `      LineNumberTable:` followed by `        line <line>: <pc>` lines; the line at the lowest pc is
  the method's first line.
- After `}`: `SourceFile: "<file>"`, and `BootstrapMethods:` with entries `  <i>: #n REF_<kind> <method>`
  then `    Method arguments:` and `      #n <constant>` lines. For a `LambdaMetafactory` bootstrap the
  first `REF_<kind> <owner>.<name>:<descriptor>` argument is the method the lambda or method
  reference runs.

The classes a class file refers to (`refs`, for `dx dependents --classes`) are its `Class` constant
pool entries and the classes in every other `Utf8` entry that parses as a descriptor or generic
signature (`signature_refs`), except those that a `String` entry points at (string constants).

A synthetic `lambda$<enclosing>$<n>` method of the class is folded into the method whose
invokedynamic creates it (following nested lambdas outward): its calls count as calls of that method
and are marked as made in a lambda. A method reference (or a lambda body that javac compiled to
another method) is recorded as an `invokedynamic` call to that method.

Cache: `<root>/.dixit/bytecode.<key8>.sqlite`, one file per dx version (outside a repository, with `--classes`, a folder of the
per-user cache named by a hash of the given paths), one row per class file keyed by its path (a jar entry is
`<jar>!/<entry>`), holding size and modified time (for a jar entry its CRC-32 instead, since
reproducible jars give every entry the same time), the SHA-256 of the content and the facts as JSON.
A row is reused when size and time (or CRC) match, or else when the content hash matches. A class
javap could not read is stored without facts, with the path and `JAVA_VERSION` (from the JDK's
`release` file) of that javap, and counted as skipped; it is read again when another javap is found.
Rows of a scanned folder or jar whose class file is gone are deleted. A cache that cannot be read is
deleted and rebuilt; cache trouble never makes a command fail.

javap is looked for on PATH, then in `$JAVA_HOME/bin`, then in the `java.home` that
`javac -J-XshowSettings:properties -version` and then `java -XshowSettings:properties -version` print
(PATH may hold stand-alone launcher stubs without javap). A probe's answer is kept in the per-user
file `<user cache>/dixit/javap.json` (see `dxit.common.user_cache_dir`), keyed on the resolved path
of the launcher asked, so it runs once. Nothing in a repository decides which program runs: a javap
from any source is used only when it is named javap or javap.exe, exists, and lies outside the
repository root and the current folder; the probes and javap run in a neutral folder; a class whose
name could be read as an option (`-...`, `@...`) or a pattern (`*`, `?`) is not passed to javap and
counts as skipped.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import zipfile
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .common import DxError, find_program, neutral_folder, trusted_program, user_cache_dir

SCHEMA_VERSION = "1"
OLD_STORE_SECONDS = 7 * 24 * 3600  # another dx version's cache is kept this long after its last write

ACC_PUBLIC = 0x0001
ACC_PRIVATE = 0x0002
ACC_PROTECTED = 0x0004
ACC_STATIC = 0x0008
ACC_BRIDGE = 0x0040
ACC_INTERFACE = 0x0200
ACC_ABSTRACT = 0x0400
ACC_SYNTHETIC = 0x1000

INVOKE_KINDS = ("invokevirtual", "invokespecial", "invokestatic", "invokeinterface", "invokedynamic")

_COMMAND_CHARS = 24000  # per javap command line; Windows allows about 32,000

# --------------------------------------------------------------------------- names and descriptors

_PRIMITIVES = {
    "B": "byte", "C": "char", "D": "double", "F": "float", "I": "int",
    "J": "long", "S": "short", "Z": "boolean", "V": "void",
}  # fmt: skip


def display_class(internal: str) -> str:
    """`a/b/Outer$Inner` -> `a.b.Outer.Inner`; a `$` before a digit stays (`a.b.Outer$1`)."""
    return re.sub(r"\$(?=[A-Za-z_])", ".", internal.replace("/", "."))


def simple_class(internal: str) -> str:
    return display_class(internal.rsplit("/", 1)[-1])


def _field_types(desc: str) -> list[str]:
    """Split a run of field descriptors, such as `ILjava/lang/String;[J`."""
    out, i = [], 0
    while i < len(desc):
        j = i
        while desc[j] == "[":
            j += 1
        if desc[j] == "L":
            j = desc.index(";", j)
        elif desc[j] not in _PRIMITIVES:
            raise ValueError(f"bad descriptor {desc!r}")
        out.append(desc[i : j + 1])
        i = j + 1
    return out


def readable_type(fd: str) -> str:
    dims = len(fd) - len(fd.lstrip("["))
    base = fd[dims:]
    name = _PRIMITIVES[base] if base in _PRIMITIVES else simple_class(base[1:-1])
    return name + "[]" * dims


def readable_params(desc: str) -> str:
    """`(Ljava/lang/String;I)V` -> `(String, int)`."""
    params = desc[1 : desc.index(")")]
    return "(" + ", ".join(readable_type(t) for t in _field_types(params)) + ")"


def readable_return(desc: str) -> str:
    return readable_type(desc[desc.index(")") + 1 :])


# --------------------------------------------------------------------------- javap

JAVAP_TRIED = "PATH, JAVA_HOME, java.home of javac, java.home of java"
JAVAP_NAMES = ("javap.exe", "javap")
MEMORY_FILE = "javap.json"  # in dxit.common.user_cache_dir(), never in a repository
_probed_in_process: dict[str, str | None] = {}  # resolved launcher path -> javap


def _javap_in(home: str | Path, root: Path | None) -> str | None:
    for name in JAVAP_NAMES:
        candidate = Path(home) / "bin" / name
        if trusted_program(candidate, JAVAP_NAMES, root):
            return str(candidate)
    return None


def _java_home_of(exe: str, args: list[str]) -> str | None:
    """`java.home` as printed by `<exe> <args> -version` (the settings go to stderr)."""
    try:
        proc = subprocess.run([exe, *args, "-version"], capture_output=True, stdin=subprocess.DEVNULL, timeout=60,
                              cwd=neutral_folder())
    except (OSError, subprocess.SubprocessError):
        return None
    text = (proc.stderr + proc.stdout).decode("utf-8", errors="replace")
    for line in text.splitlines():
        key, sep, value = line.strip().partition(" = ")
        if sep and key == "java.home":
            return value.strip()
    return None


def _memory_file() -> Path:
    return user_cache_dir() / MEMORY_FILE


def _read_memory(memory: Path) -> dict[str, str]:
    try:
        data = json.loads(memory.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {}
        # launcher path -> javap path; anything else (an older layout) is dropped
        return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str) and Path(k).is_absolute()}
    except (OSError, ValueError):
        return {}


def _write_memory(memory: Path, data: dict[str, str]) -> None:
    tmp = memory.with_name(f"{memory.name}.{os.getpid()}.tmp")
    try:
        memory.parent.mkdir(parents=True, exist_ok=True)
        with open(tmp, "xb") as f:
            f.write(json.dumps(data, sort_keys=True).encode("utf-8"))
        os.replace(tmp, memory)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def find_javap(root: Path | None = None) -> str | None:
    """Path of javap: PATH, then JAVA_HOME, then the java.home that javac or java report.

    The launchers on PATH may be stand-alone stubs (Oracle's javapath), so they are asked where their
    JDK is; javac first, since only a JDK has it. Each probe starts a JVM, so its answer is remembered
    in this process and in the per-user file `<user cache>/dixit/javap.json` (never in a repository),
    keyed on the resolved path of the launcher that was asked.

    Whatever the source, a candidate is used only when `dxit.common.trusted_program` accepts it:
    named javap or javap.exe, an existing file, not inside `root` or the current folder."""
    found = find_program("javap", root, JAVAP_NAMES)
    if found:
        return found
    home = os.environ.get("JAVA_HOME")
    if home and (found := _javap_in(home, root)):
        return found
    memory = _memory_file()
    remembered = _read_memory(memory)
    for launcher, args in (("javac", ["-J-XshowSettings:properties"]), ("java", ["-XshowSettings:properties"])):
        exe = find_program(launcher, root)
        if exe is None:
            continue
        key = str(Path(exe).resolve())
        found = remembered.get(key)
        if found is not None and trusted_program(found, JAVAP_NAMES, root):
            return found
        if key in _probed_in_process:
            found = _probed_in_process[key]
        else:
            java_home = _java_home_of(exe, args)
            found = _javap_in(java_home, root) if java_home else None
            _probed_in_process[key] = found
        if found is not None and trusted_program(found, JAVAP_NAMES, root):
            if remembered.get(key) != found:
                _write_memory(memory, {**remembered, key: found})
            return found
    return None


def javap_identity(javap: str) -> str:
    """Path and version of a javap, so a class it could not read is retried with another JDK."""
    home = Path(javap).resolve().parent.parent
    version = ""
    try:
        for line in (home / "release").read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("JAVA_VERSION="):
                version = line.split("=", 1)[1].strip().strip('"')
    except OSError:
        pass
    if not version:
        try:
            st = Path(javap).stat()
            version = f"size {st.st_size} mtime {st.st_mtime_ns}"
        except OSError:
            pass
    return f"{javap}|{version}"


def _javap_command(javap: str, classpath: str, names: list[str]) -> list[str]:
    return [
        javap, "-J-Duser.language=en", "-J-Duser.country=US", "-J-Dstdout.encoding=UTF-8",
        "-v", "-p", "-cp", classpath, *names,
    ]  # fmt: skip


def _run_javap(javap: str, classpath: str, names: list[str]) -> str:
    try:
        proc = subprocess.run(_javap_command(javap, classpath, names), capture_output=True, stdin=subprocess.DEVNULL,
                              cwd=neutral_folder(), timeout=JAVAP_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise DxError(f"javap did not finish within {JAVAP_TIMEOUT} s; try a smaller --classes folder") from None
    return proc.stdout.decode("utf-8", errors="replace")


# --------------------------------------------------------------------------- parsing

JAVAP_TIMEOUT = 300  # seconds for one javap batch


class _Unparsed(Exception):
    """This class block does not have the expected shape."""


_CALL = re.compile(r"^\s+\d+: (invoke(?:virtual|special|static|interface|dynamic))\s+#\d+(?:,\s*\d+)?\s*// (.*)$")
_INDY = re.compile(r"^InvokeDynamic #(\d+):")
_FLAGS = re.compile(r"^\s+flags: \((0x[0-9a-fA-F]+)\)")
_CP_CLASS = re.compile(r"^\s*#\d+ = Class\s+#\d+\s+// (.+)$")
_CP_UTF8 = re.compile(r"^\s*#(\d+) = Utf8\s+(.*)$")
_CP_STRING = re.compile(r"^\s*#\d+ = String\s+#(\d+)")
_LINE = re.compile(r"^\s+line (\d+): (\d+)$")
_BSM = re.compile(r"^  (\d+): #\d+ REF_\w+ (.+)$")
_BSM_ARG = re.compile(r"^      #\d+ (REF_\w+) (.+)$")
_MODIFIERS = {
    "public", "protected", "private", "static", "final", "synchronized", "native",
    "abstract", "strictfp", "default", "transient", "volatile",
}  # fmt: skip


def _strip_generics(text: str) -> str:
    out, depth = [], 0
    for ch in text:
        if ch == "<":
            depth += 1
        elif ch == ">":
            depth -= 1
            if depth < 0:
                raise _Unparsed("unbalanced type arguments")
        elif depth == 0:
            out.append(ch)
    if depth:
        raise _Unparsed("unbalanced type arguments")
    return "".join(out)


def _parse_ref(text: str) -> tuple[str | None, str, str]:
    """`a/B.m:(I)V`, `"<init>":()V`, `"[I".clone:()Ljava/lang/Object;` -> (owner or None, name, desc)."""
    i = text.find(":(")
    if i < 0:
        raise _Unparsed(f"bad member reference {text!r}")
    head, desc = text[:i], text[i + 1 :].strip()
    owner: str | None = None
    if head.startswith('"') and head.endswith('"') and head.count('"') == 2:
        name = head
    elif "." in head:
        owner, name = head.rsplit(".", 1)
        owner = owner.strip('"')
    else:
        name = head
    return owner, name.strip('"'), desc


def _method_name(decl: str, this_class: str) -> str:
    text = decl.strip().removesuffix(";").strip()
    if text == "static {}":
        return "<clinit>"
    if "(" not in text:
        raise _Unparsed(f"no parameter list in {decl!r}")
    words = _strip_generics(text.split("(", 1)[0]).split()
    if not words:
        raise _Unparsed(f"no method name in {decl!r}")
    name = words[-1]
    simple = this_class.rsplit("/", 1)[-1]
    if "." in name or (name == simple and all(w in _MODIFIERS for w in words[:-1])):
        return "<init>"
    return name


@dataclass
class _Method:
    name: str
    desc: str
    flags: int
    first: tuple[int, int] | None = None  # (pc, line) with the lowest pc
    calls: list[list] = field(default_factory=list)  # [kind, owner, name, desc, ref kind, in lambda]
    indy: list[int] = field(default_factory=list)  # bootstrap indexes, one per invokedynamic


def _parse_class(lines: list[str]) -> tuple[list[str], dict | None]:
    """One `Classfile` block -> (checksums found, facts or None when the block does not parse)."""
    checksums = [ln.split()[-1].lower() for ln in lines[:6] if ln.startswith(("  SHA-256 checksum ", "  MD5 checksum "))]
    try:
        return checksums, _parse_class_facts(lines)
    except (_Unparsed, ValueError, IndexError, KeyError):
        return checksums, None


def _parse_class_facts(lines: list[str]) -> dict:
    i, n = 1, len(lines)
    header = this_class = None
    super_class: str | None = None
    class_flags = interface_count = None
    while i < n and lines[i] != "Constant pool:":
        ln = lines[i]
        if header is None and ln and not ln[0].isspace():
            header = ln
        elif class_flags is None and (m := _FLAGS.match(ln)):
            class_flags = int(m.group(1), 16)
        elif ln.startswith("  this_class: "):
            this_class = ln.split("// ", 1)[1].strip()
        elif ln.startswith("  super_class: "):
            super_class = ln.split("// ", 1)[1].strip() if "// " in ln else None
        elif ln.startswith("  interfaces: "):
            interface_count = int(ln.split(":", 1)[1].split(",", 1)[0])
        i += 1
    if header is None or this_class is None or class_flags is None or interface_count is None:
        raise _Unparsed("incomplete class header")

    cp_classes: set[str] = set()
    utf8_at: dict[str, str] = {}
    strings: set[str] = set()  # indexes of the Utf8 entries that are string constants
    i += 1
    while i < n and lines[i] != "{":
        if m := _CP_CLASS.match(lines[i]):
            cp_classes.add(m.group(1).strip())
        elif m := _CP_UTF8.match(lines[i]):
            utf8_at[m.group(1)] = m.group(2)
        elif m := _CP_STRING.match(lines[i]):
            strings.add(m.group(1))
        i += 1
    utf8 = set(utf8_at.values())
    if i >= n:
        raise _Unparsed("no member section")

    interfaces = _header_interfaces(header, bool(class_flags & ACC_INTERFACE), cp_classes)
    if len(interfaces) != interface_count:
        raise _Unparsed("interface count mismatch")

    methods: list[_Method] = []
    current: _Method | None = None
    decl: str | None = None
    i += 1
    while i < n and lines[i] != "}":
        ln = lines[i]
        if ln.startswith("  ") and not ln.startswith("   ") and ln.rstrip().endswith(";"):
            decl, current = ln, None
        elif decl is not None and ln.startswith("    descriptor: "):
            desc = ln.split(":", 1)[1].strip()
            if desc.startswith("("):
                name = _method_name(decl, this_class)
                if name not in ("<init>", "<clinit>") and name not in utf8:
                    raise _Unparsed(f"method name {name!r} not in the constant pool")
                readable_params(desc)  # validates the descriptor
                current = _Method(name, desc, -1)
                methods.append(current)
            else:
                current = None  # a field
            decl = None
        elif current is not None:
            if current.flags < 0 and (m := _FLAGS.match(ln)):
                current.flags = int(m.group(1), 16)
            elif m := _CALL.match(ln):
                kind, comment = m.group(1), m.group(2).strip()
                if kind == "invokedynamic":
                    im = _INDY.match(comment)
                    if im is None:
                        raise _Unparsed(f"bad invokedynamic comment {comment!r}")
                    current.indy.append(int(im.group(1)))
                else:
                    if not comment.startswith(("Method ", "InterfaceMethod ")):
                        raise _Unparsed(f"bad call comment {comment!r}")
                    owner, name, desc = _parse_ref(comment.split(" ", 1)[1])
                    owner = owner or this_class
                    if not owner.startswith("["):  # calls on arrays (clone) are not method links
                        current.calls.append([kind, owner, name, desc, "", False])
            elif m := _LINE.match(ln):
                line, pc = int(m.group(1)), int(m.group(2))
                if current.first is None or pc < current.first[0]:
                    current.first = (pc, line)
        i += 1
    if i >= n or any(m.flags < 0 for m in methods):
        raise _Unparsed("incomplete member section")

    source = None
    bootstraps: dict[int, tuple[str, str | None, str, str] | None] = {}
    i += 1
    in_bsm = False
    entry: int | None = None
    entry_is_lambda = False
    lambda_entries: set[int] = set()
    while i < n:
        ln = lines[i]
        if ln.startswith("SourceFile: "):
            source = ln.split(":", 1)[1].strip().strip('"')
        if ln and not ln[0].isspace():
            in_bsm = ln == "BootstrapMethods:"
            entry = None
        elif in_bsm:
            if m := _BSM.match(ln):
                entry = int(m.group(1))
                target = m.group(2)
                entry_is_lambda = target.startswith("java/lang/invoke/LambdaMetafactory.")
                bootstraps[entry] = None
                if entry_is_lambda:
                    lambda_entries.add(entry)
            elif entry is not None and entry_is_lambda and bootstraps[entry] is None and (m := _BSM_ARG.match(ln)):
                owner, name, desc = _parse_ref(m.group(2))
                bootstraps[entry] = (m.group(1), owner or this_class, name, desc)
        i += 1
    if any(bootstraps[e] is None for e in lambda_entries):
        raise _Unparsed("lambda bootstrap without a method handle")

    facts = _fold(this_class, super_class, interfaces, class_flags, source, methods, bootstraps)
    facts["refs"] = _class_refs(this_class, cp_classes, [v for k, v in utf8_at.items() if k not in strings])
    return facts


def _class_refs(this_class: str, cp_classes: set[str], texts: list[str]) -> list[str]:
    """The classes a class file names: its `Class` constant pool entries (an array's element class),
    and every class in a constant pool text that reads as a descriptor or generic signature (member
    descriptors, NameAndType and MethodType descriptors, Signature attributes, annotation types).
    Texts that are string constants are left out by the caller."""
    found: set[str] = set()
    for name in cp_classes:
        name = name.strip('"')
        if name.startswith("["):
            found |= signature_refs(name) or set()
        elif name:
            found.add(name)
    for text in texts:
        found |= signature_refs(text) or set()
    found.discard(this_class)
    return sorted(found)


_PRIMITIVE_CHARS = frozenset("BCDFIJSZ")
_NOT_IN_NAME = frozenset(".;[<>:")


def signature_refs(text: str) -> set[str] | None:
    """The class names in a field or method descriptor or a generic signature (JVMS 4.3, 4.7.9.1):
    `(Ljava/util/List<La/B;>;)La/C<TT;>.D;` -> {java/util/List, a/B, a/C, a/C$D}. None when the
    text is not one (a member name, an attribute name, any other constant pool text)."""
    out: set[str] = set()
    n = len(text)

    def name_until(i: int, stops: str) -> int:
        j = i
        while j < n and text[j] not in stops:
            if text[j] in _NOT_IN_NAME:
                raise ValueError
            j += 1
        if j == i or j >= n:
            raise ValueError
        return j

    def type_args(i: int) -> int:  # at '<'
        i += 1
        if text[i] == ">":
            raise ValueError
        while text[i] != ">":
            if text[i] == "*":
                i += 1
            elif text[i] in "+-":
                i = reference(i + 1)
            else:
                i = reference(i)
        return i + 1

    def reference(i: int) -> int:
        c = text[i]
        if c == "[":
            return any_type(i + 1)
        if c == "T":
            return name_until(i + 1, ";") + 1
        if c != "L":
            raise ValueError
        j = name_until(i + 1, ";<.")
        name = text[i + 1 : j]
        if name.startswith("/") or name.endswith("/") or "//" in name:
            raise ValueError
        while True:
            out.add(name)
            if text[j] == "<":
                j = type_args(j)
            if text[j] == ";":
                return j + 1
            if text[j] != ".":
                raise ValueError
            k = name_until(j + 1, ";<.")
            inner = text[j + 1 : k]
            if "/" in inner:
                raise ValueError
            name, j = f"{name}${inner}", k

    def any_type(i: int) -> int:
        return i + 1 if text[i] in _PRIMITIVE_CHARS else reference(i)

    try:
        i = 0
        if text.startswith("<"):  # type parameters
            i = 1
            if text[i] == ">":
                raise ValueError
            while text[i] != ">":
                i = name_until(i, ":")
                i += 1
                if text[i] not in ":>":
                    if text[i] in "LT[":
                        i = reference(i)
                    else:
                        raise ValueError
                while text[i] == ":":
                    i = reference(i + 1)
            i += 1
        if i < n and text[i] == "(":
            i += 1
            while text[i] != ")":
                i = any_type(i)
            i += 1
            i = i + 1 if text[i] == "V" else any_type(i)
            while i < n and text[i] == "^":
                i = reference(i + 1)
        else:
            if i >= n:
                raise ValueError
            while i < n:
                i = any_type(i)
        if i != n:
            raise ValueError
    except (ValueError, IndexError):
        return None
    return out


def _header_interfaces(header: str, is_interface: bool, cp_classes: set[str]) -> list[str]:
    text = _strip_generics(header).split(" permits ", 1)[0]
    implements: list[str] = []
    extends: list[str] = []
    if " implements " in text:
        text, rest = text.split(" implements ", 1)
        implements = [s.strip() for s in rest.split(",")]
    if " extends " in text:
        text, rest = text.split(" extends ", 1)
        extends = [s.strip() for s in rest.split(",")]
    named = extends if is_interface else implements

    def loose(name: str) -> str:
        return name.replace("/", ".").replace("$", ".")

    out = []
    for name in named:
        found = {c for c in cp_classes if loose(c) == loose(name)}
        if len(found) != 1:
            raise _Unparsed(f"cannot match interface {name!r} to the constant pool")
        out.append(found.pop())
    return out


def _fold(this_class, super_class, interfaces, class_flags, source, methods, bootstraps) -> dict:
    """Turn invokedynamic sites into calls or lambda links, fold lambda bodies into their enclosing method."""
    by_key = {(m.name, m.desc): m for m in methods}
    encloser: dict[tuple[str, str], _Method] = {}
    for m in methods:
        for index in m.indy:
            if index not in bootstraps:
                raise _Unparsed(f"no bootstrap method {index}")
            target = bootstraps[index]
            if target is None:
                continue  # not a lambda or method reference (string concatenation, records, switches)
            ref_kind, owner, name, desc = target
            if owner == this_class and name.startswith("lambda$") and (name, desc) in by_key:
                encloser[(name, desc)] = m
            elif not owner.startswith("["):
                m.calls.append(["invokedynamic", owner, name, desc, ref_kind, False])

    def outermost(m: _Method) -> _Method:
        seen = {id(m)}
        while (m.name, m.desc) in encloser:
            m = encloser[(m.name, m.desc)]
            if id(m) in seen:
                raise _Unparsed("lambda cycle")
            seen.add(id(m))
        return m

    kept = []
    for m in methods:
        if (m.name, m.desc) in encloser:
            root = outermost(m)
            root.calls.extend([*c[:5], True] for c in m.calls)
        else:
            kept.append(m)
    return {
        "name": this_class,
        "super": super_class,
        "interfaces": interfaces,
        "flags": class_flags,
        "source": source,
        "methods": [
            {"name": m.name, "desc": m.desc, "flags": m.flags, "line": m.first[1] if m.first else None, "calls": m.calls}
            for m in kept
        ],
    }


def parse_javap_output(text: str) -> list[tuple[list[str], dict | None]]:
    """Split javap -v output into class blocks and parse each one."""
    blocks: list[list[str]] = []
    for ln in text.replace("\r\n", "\n").split("\n"):
        if ln.startswith("Classfile "):
            blocks.append([ln])
        elif blocks:
            blocks[-1].append(ln)
    return [_parse_class(b) for b in blocks]


# --------------------------------------------------------------------------- class files and cache

@dataclass
class _Entry:
    key: str
    source: str
    name: str  # for javap: the path inside the folder or jar without `.class`
    size: int
    mtime: int  # modified time in ns for a file; the CRC-32 for a jar entry
    read: Callable[[], bytes]


@dataclass
class Loaded:
    classes: dict[str, dict]  # internal name -> facts
    origin: str
    skipped: int  # class files javap could not read
    duplicates: int  # class files whose class was already read from an earlier source
    where: dict[str, str] = field(default_factory=dict)  # internal name -> the folder or jar it was read from


def _folder_entries(folder: Path) -> list[_Entry]:
    out = []
    for f in sorted(folder.rglob("*.class")):
        rel = f.relative_to(folder).as_posix()
        if rel.endswith("module-info.class"):
            continue
        try:
            st = f.stat()
        except OSError:  # a broken link or a file that vanished: not a class we can read
            continue
        out.append(_Entry(str(f), str(folder), rel[: -len(".class")], st.st_size, st.st_mtime_ns, f.read_bytes))
    return out


def _jar_entries(jar: Path, z: zipfile.ZipFile) -> list[_Entry]:
    out = []
    for info in sorted(z.infolist(), key=lambda i: i.filename):
        name = info.filename
        if not name.endswith(".class") or name.startswith("META-INF/") or name.endswith("module-info.class"):
            continue
        # CRC, not the entry time: reproducible builds (Gradle's default) give every entry the same time.
        out.append(_Entry(f"{jar}!/{name}", str(jar), name[: -len(".class")], info.file_size, info.CRC,
                          lambda z=z, name=name: z.read(name)))  # fmt: skip
    return out


def _read_entry(e: "_Entry") -> bytes | None:
    import zlib

    try:
        return e.read()
    except (OSError, zipfile.BadZipFile, zlib.error, RuntimeError, ValueError):
        return None


def _version() -> str:
    return SCHEMA_VERSION + ":" + hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def cache_path(folder: Path) -> Path:
    """The compiled-class cache file of this dx version in `folder`. Each version writes its own
    file, so two dx versions never rebuild each other's cache on every call."""
    return Path(folder) / f"bytecode.{_version().rsplit(':', 1)[-1][:8]}.sqlite"


def _is_store_file(name: str) -> bool:
    import re

    return re.fullmatch(r"bytecode(?:\.[0-9a-f]{8})?\.sqlite(?:-(?:journal|wal|shm))?", name) is not None


def _prune_old_stores(folder: Path, keep: str) -> None:
    """Remove cache files of other dx versions older than OLD_STORE_SECONDS; never fail a command."""
    import time

    now = time.time()
    try:
        candidates = list(Path(folder).glob("bytecode*.sqlite*"))
    except OSError:
        return
    for path in candidates:
        if path.name == keep or path.name.startswith(keep + "-") or not _is_store_file(path.name):
            continue
        try:
            if now - path.stat().st_mtime > OLD_STORE_SECONDS:
                path.unlink(missing_ok=True)
        except OSError:
            pass


class _Cache:
    """sqlite rows per class file; every method swallows database trouble."""

    def __init__(self, folder: Path):
        self.db = cache_path(folder)
        self.con: sqlite3.Connection | None = None

    def open(self) -> None:
        for _attempt in range(2):
            con = None
            try:
                self.db.parent.mkdir(parents=self.db.parent.name != ".dixit", exist_ok=True)
                ignore = self.db.parent / ".gitignore"
                if not ignore.exists():
                    ignore.write_bytes(b"*\n")
                con = sqlite3.connect(self.db, timeout=2)
                con.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
                row = con.execute("SELECT v FROM meta WHERE k = 'version'").fetchone()
                if row is None or row[0] != _version():
                    con.execute("DROP TABLE IF EXISTS classes")
                    con.execute("INSERT OR REPLACE INTO meta (k, v) VALUES ('version', ?)", (_version(),))
                # facts is NULL for a class javap could not read; javap then names the javap that tried.
                con.execute(
                    "CREATE TABLE IF NOT EXISTS classes (key TEXT PRIMARY KEY, source TEXT NOT NULL,"
                    " size INTEGER NOT NULL, mtime INTEGER NOT NULL, sha TEXT NOT NULL, facts TEXT, javap TEXT)"
                )
                con.commit()
                self.con = con
                _prune_old_stores(self.db.parent, self.db.name)
                return
            except (sqlite3.DatabaseError, OSError) as e:
                if con is not None:
                    con.close()
                if isinstance(e, sqlite3.OperationalError) and ("locked" in str(e) or "busy" in str(e)):
                    return  # another dx is writing; run without the cache
                self._remove()  # corrupt or foreign: start a new cache

    def _remove(self) -> None:
        for path in (self.db, Path(f"{self.db}-journal"), Path(f"{self.db}-wal"), Path(f"{self.db}-shm")):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass

    def _discard(self, error: Exception) -> None:
        """Drop a cache that turned out to be corrupt. A lock is another dx at work: leave it."""
        if isinstance(error, sqlite3.OperationalError) and ("locked" in str(error) or "busy" in str(error)):
            return
        self.close()
        self.con = None
        self._remove()
        self.open()

    def rows(self, sources: list[str]) -> dict[str, tuple[int, int, str, str | None, str | None]]:
        if self.con is None:
            return {}
        try:
            marks = ",".join("?" * len(sources))
            cur = self.con.execute(
                f"SELECT key, size, mtime, sha, facts, javap FROM classes WHERE source IN ({marks})", sources
            )
            return {k: tuple(rest) for k, *rest in cur}
        except (sqlite3.DatabaseError, OSError) as e:
            self._discard(e)
            return {}

    def save(self, upserts: list[tuple], removed: list[str]) -> None:
        if self.con is None:
            return
        try:
            self.con.executemany(
                "INSERT OR REPLACE INTO classes (key, source, size, mtime, sha, facts, javap)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                upserts,
            )
            self.con.executemany("DELETE FROM classes WHERE key = ?", [(k,) for k in removed])
            self.con.commit()
        except (sqlite3.DatabaseError, OSError) as e:
            self._discard(e)

    def close(self) -> None:
        if self.con is not None:
            try:
                self.con.close()
            except sqlite3.Error:
                pass


def _passable_name(name: str) -> bool:
    """Whether a class file's name can go on javap's command line as a class name: one starting
    with `-` or `@` would be read as an option or an argument file, and the Windows launcher
    expands `*` and `?`."""
    return bool(name) and not name.startswith(("-", "@")) and not any(c in name for c in "*?")


def _batches(classpath: str, names: list[str]) -> list[list[str]]:
    """Split names so each javap command line stays under the Windows limit (javap takes no @argfile)."""
    out: list[list[str]] = []
    size = _COMMAND_CHARS + 1
    for name in names:
        if size + len(name) + 3 > _COMMAND_CHARS:
            out.append([])
            size = len(classpath) + 300
        out[-1].append(name)
        size += len(name) + 3
    return out


def _javap_all(javap: str, jobs: list[tuple[str, list[str]]]) -> list[tuple[list[str], dict | None]]:
    # One process at a time: on the test machine parallel javap processes were slower in total.
    return [
        parsed
        for cp, names in jobs
        for batch in _batches(cp, names)
        for parsed in parse_javap_output(_run_javap(javap, cp, batch))
    ]


def load_classes(root: Path | None, sources: list[Path], cache_folder: Path | None = None) -> Loaded:
    """Facts for every class file in `sources` (folders or jars), re-reading only what changed.
    The cache is `<cache_folder>/bytecode.<key8>.sqlite` (default `<root>/.dixit`); `root` is None outside
    a repository, and then only the current folder is refused as a place for javap."""
    jars: list[zipfile.ZipFile] = []
    cache = _Cache(cache_folder if cache_folder is not None else root / ".dixit")
    try:
        entries: list[_Entry] = []
        for src in sources:
            if src.is_dir():
                entries += _folder_entries(src)
            else:
                try:
                    z = zipfile.ZipFile(src)
                except (zipfile.BadZipFile, OSError) as e:
                    raise DxError(f"cannot read {src.as_posix()}: {e}") from None
                jars.append(z)
                entries += _jar_entries(src, z)
        refused = [e for e in entries if not _passable_name(e.name)]
        entries = [e for e in entries if _passable_name(e.name)]

        cache.open()
        rows = cache.rows([str(s) for s in sources])
        javap_found: list[str | None] = []  # looked up once, only when needed

        def javap_now() -> str | None:
            if not javap_found:
                javap_found.append(find_javap(root))
            return javap_found[0]

        facts_by_key: dict[str, str | None] = {}
        upserts: list[tuple] = []
        to_parse: dict[str, list[tuple[_Entry, str]]] = {}  # checksum -> entries
        jobs: dict[str, list[str]] = {}
        for e in entries:
            row = rows.get(e.key)
            data = sha = None
            reuse = row is not None and row[0] == e.size and row[1] == e.mtime
            if not reuse:
                data = _read_entry(e)
                if data is None:  # unreadable (locked, broken link, bad jar entry): skipped, counted below
                    facts_by_key[e.key] = None
                    continue
                sha = hashlib.sha256(data).hexdigest()
                reuse = row is not None and row[2] == sha
            if reuse and row[3] is None:  # javap could not read it before: retry with another JDK
                javap = javap_now()
                reuse = javap is None or row[4] == javap_identity(javap)
            if reuse:
                facts_by_key[e.key] = row[3]
                if sha is not None:
                    upserts.append((e.key, e.source, e.size, e.mtime, sha, row[3], row[4]))
                continue
            if data is None:
                data = _read_entry(e)
                if data is None:
                    facts_by_key[e.key] = None
                    continue
                sha = hashlib.sha256(data).hexdigest()
            to_parse.setdefault(sha, []).append((e, sha))
            to_parse.setdefault(hashlib.md5(data).hexdigest(), []).append((e, sha))
            jobs.setdefault(e.source, []).append(e.name)

        parsed_count = len({e.key for group in to_parse.values() for e, _ in group})
        if parsed_count:
            javap = javap_now()
            if javap is None:
                raise DxError(f"javap not found (tried {JAVAP_TRIED}); it comes with the JDK")
            identity = javap_identity(javap)
            got: dict[str, str | None] = {}
            for checksums, facts in _javap_all(javap, list(jobs.items())):
                for checksum in checksums:
                    for e, _sha in to_parse.get(checksum, []):
                        got[e.key] = json.dumps(facts, separators=(",", ":")) if facts is not None else None
            for group in to_parse.values():
                for e, sha in group:
                    if e.key not in facts_by_key:
                        facts_by_key[e.key] = got.get(e.key)
                        upserts.append((e.key, e.source, e.size, e.mtime, sha, facts_by_key[e.key], identity))

        present = {e.key for e in entries}
        try:
            cache.save(upserts, [k for k in rows if k not in present])
        except (sqlite3.Error, OSError):
            pass  # the cache is an optimisation: a full disk must not fail the answer

        classes: dict[str, dict] = {}
        where: dict[str, str] = {}
        skipped, duplicates = len(refused), 0
        for e in entries:
            text = facts_by_key.get(e.key)
            if text is None:
                skipped += 1
                continue
            facts = json.loads(text)
            if facts["name"] in classes:
                duplicates += 1
            else:
                classes[facts["name"]] = facts
                where[facts["name"]] = e.source
        if parsed_count == 0:
            origin = "cached"
        elif parsed_count == len(entries):
            origin = "fresh"
        else:
            origin = f"refreshed {parsed_count}"
        return Loaded(classes, origin, skipped, duplicates, where)
    finally:
        cache.close()
        for z in jars:
            z.close()
