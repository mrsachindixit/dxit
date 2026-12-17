"""Real-repository HR1 task suite (12 tasks across all 7 README feature rows).

Unlike the tiny synthetic fixtures in ``bench/hr1/fixtures.py`` (used for fast offline CI checks),
these tasks run on pinned real OSS repositories (``jsoup`` 1.24.1, ``commons-lang`` 3.22.0,
``commons-text`` 1.15.0, ``commons-configuration`` 2.13.1-SNAPSHOT, ``gson`` 2.15.0) plus a
realistic 30-file multi-package TypeScript workspace with a real ``index.scip``.

Every gold answer is independently verified without ``dx``:
- Bytecode callers, implementers, and class-file dependents: verified via raw ``javap -p -c -v``.
- Cross-repo dependents and version skew: verified via Java ``import`` scan + ``pom.xml``.
- Hidden git coupling (>=60%, >=3 shared commits): verified via raw ``git log --no-merges --name-only``.
- TypeScript SCIP callers/implementers: verified directly from the generated multi-file TS + SCIP graph.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from dxit import scip

from .fixtures import _fb, _fp, _fs, _fv
from .tasks import Hr1Score, score_set


@dataclass(frozen=True)
class RealHr1Task:
    id: str
    readme_row: str
    category: str
    workspace_kind: str  # "jsoup" | "commons-lang" | "xrepo-commons" | "gson" | "ts-scip"
    work_subdir: str     # relative path inside workspace where the agent starts
    question: str
    gold: tuple[str, ...]
    gold_source: str
    item_kind: str       # "method" | "class" | "file" | "mixed" | "xrepo"
    working_tree_edit: tuple[str, str, str] | None = None  # (rel_path, old_snippet, new_snippet)


# --------------------------------------------------------------------------- canonicalizers (fair to both arms)


def canonicalize_item(value: str, item_kind: str) -> str:
    """Normalize harmless formatting differences (inner-class `$` vs `.`, backslashes, whitespace)
    identically for both baseline and dx arms."""
    s = value.strip().replace("\\", "/")
    s = re.sub(r"\s+", " ", s)
    if item_kind == "class":
        # Treat Outer$Inner and Outer.Inner identically, except anonymous numeric $1 stays normalized
        s = re.sub(r"\$(?=[A-Za-z_])", ".", s)
        return s
    if item_kind == "method":
        # Normalize inner-class `$` -> `.`, strip generic params inside (), normalize spaces around `,`
        s = re.sub(r"\$(?=[A-Za-z_])", ".", s)
        s = re.sub(r"\s*,\s*", ", ", s)
        s = re.sub(r"\(\s+", "(", s)
        s = re.sub(r"\s+\)", ")", s)
        # Normalize fully-qualified param types inside (...) to simple names so both java.lang.String and String match
        m = re.match(r"^(.+?)\(([^)]*)\)$", s)
        if m:
            head, params = m.group(1).strip(), m.group(2).strip()
            if params:
                parts = []
                for p in params.split(","):
                    p = re.sub(r"<[^>]*>", "", p.strip())
                    # Drop parameter name if present ("String key" -> "String")
                    tok = p.split()[0] if p else ""
                    tok = tok.split(".")[-1]
                    parts.append(tok)
                s = f"{head}({', '.join(parts)})"
            else:
                s = f"{head}()"
        return s
    if item_kind == "file":
        return s.lstrip("./")
    if item_kind == "xrepo":
        # Normalize repo:path or skew:src->dst:old!=new
        s = s.replace(" -> ", "->").replace(" != ", "!=")
        if ":" in s and not s.startswith("skew:"):
            repo, rest = s.split(":", 1)
            return f"{repo.strip()}:{rest.strip().lstrip('./')}"
        return s
    if item_kind == "mixed":
        if ":" in s:
            prefix, rest = s.split(":", 1)
            p = prefix.strip().lower()
            r = rest.strip()
            if p in ("caller", "call"):
                return f"caller:{canonicalize_item(r, 'method')}"
            if p in ("impl", "implementer", "class"):
                return f"impl:{canonicalize_item(r, 'class')}"
            if p in ("test", "file", "dep", "coupling"):
                return f"{p}:{canonicalize_item(r, 'file')}"
            if p == "sig":
                return f"sig:{r.split('(')[0].strip()}"
            return f"{p}:{r}"
        return s
    return s


def score_real_task(task: RealHr1Task, predicted_items: list[str] | set[str]) -> Hr1Score:
    gold_norm = {canonicalize_item(g, task.item_kind) for g in task.gold}
    pred_norm = {canonicalize_item(str(p), task.item_kind) for p in predicted_items if str(p).strip()}
    return score_set(task.id, task.category, gold_norm, pred_norm)


# --------------------------------------------------------------------------- 12 real-repo tasks

HR1_REAL_TASKS: tuple[RealHr1Task, ...] = (
    # --- Row 1: Change impact (dx impact)
    RealHr1Task(
        id="hr1r-impact-01-doctype-sig",
        readme_row="Change impact (`dx impact`)",
        category="change-impact",
        workspace_kind="jsoup",
        work_subdir=".",
        question=(
            "A working-tree edit in `src/main/java/org/jsoup/nodes/DocumentType.java` changed a public method signature. "
            "Report: (1) the changed public method as `sig:Class.method`, "
            "(2) every exact caller method of the old signature in compiled bytecode (`target/classes/`) as "
            "`caller:fqn.Class.method(ParamTypes)`, and "
            "(3) every affected test file (by direct import or naming convention) as `test:src/test/java/...`."
        ),
        gold=(
            "sig:DocumentType.setPubSysKey",
            "caller:org.jsoup.parser.HtmlTreeBuilderState$1.process(Token, HtmlTreeBuilder)",
            "caller:org.jsoup.parser.XmlTreeBuilder.insertDoctypeFor(Token.Doctype)",
            "test:src/test/java/org/jsoup/nodes/DocumentTest.java",
            "test:src/test/java/org/jsoup/nodes/DocumentTypeTest.java",
            "test:src/test/java/org/jsoup/parser/PositionTest.java",
            "test:src/test/java/org/jsoup/parser/XmlTreeBuilderTest.java",
        ),
        gold_source="javap -p -c -s on jsoup-1.24.1.jar + Java import/convention test scan",
        item_kind="mixed",
        working_tree_edit=(
            "src/main/java/org/jsoup/nodes/DocumentType.java",
            "public void setPubSysKey(@Nullable String value) {",
            "public void setPubSysKey(@Nullable String value, boolean strict) {",
        ),
    ),
    # --- Row 2: Exact callers (dx callers)
    RealHr1Task(
        id="hr1r-callers-01-element-attr",
        readme_row="Exact callers (`dx callers`)",
        category="exact-callers",
        workspace_kind="jsoup",
        work_subdir=".",
        question=(
            "In this jsoup repository (compiled classes in `target/classes/`), list every exact caller method "
            "that invokes the 2-argument `org.jsoup.nodes.Element.attr(String, String)` overload "
            "(descriptor `(Ljava/lang/String;Ljava/lang/String;)Lorg/jsoup/nodes/Element;`), excluding other `attr` "
            "overloads, `Node.attr`, and synthetic bridge methods. "
            "Format each item as `fqn.Class.method(SimpleParamTypes)` (e.g. `org.jsoup.nodes.Foo.bar(String)`)."
        ),
        gold=(
            "org.jsoup.nodes.Document.ensureMetaCharsetElement()",
            "org.jsoup.nodes.Element.id(String)",
            "org.jsoup.nodes.Element.val(String)",
            "org.jsoup.select.Elements.attr(String, String)",
        ),
        gold_source="javap -p -c -s on jsoup-1.24.1.jar (non-bridge invoke instructions)",
        item_kind="method",
    ),
    RealHr1Task(
        id="hr1r-callers-02-attributes-put",
        readme_row="Exact callers (`dx callers`)",
        category="exact-callers",
        workspace_kind="jsoup",
        work_subdir=".",
        question=(
            "In this jsoup repository (compiled classes in `target/classes/`), list every exact caller method "
            "that invokes `org.jsoup.nodes.Attributes.put(String, String)` "
            "(descriptor `(Ljava/lang/String;Ljava/lang/String;)Lorg/jsoup/nodes/Attributes;`), excluding other "
            "`Attributes.put` overloads and unrelated `Map.put` calls. "
            "Format each item as `fqn.Class.method(SimpleParamTypes)`."
        ),
        gold=(
            "org.jsoup.nodes.Attributes.put(Attribute)",
            "org.jsoup.nodes.Attributes.Dataset.put(String, String)",
            "org.jsoup.nodes.DocumentType.setInternalSubset(String)",
            "org.jsoup.nodes.Element.classNames(Set)",
            "org.jsoup.nodes.Element.doSetBaseUri(String)",
            "org.jsoup.nodes.LeafNode.coreValue(String)",
            "org.jsoup.nodes.LeafNode.newAttributes(String)",
            "org.jsoup.safety.Cleaner.createSafeElement(Element)",
            "org.jsoup.safety.Safelist.getEnforcedAttributes(String)",
        ),
        gold_source="javap -p -c -s on jsoup-1.24.1.jar",
        item_kind="method",
    ),
    # --- Row 3: Exact implementers (dx implementers)
    RealHr1Task(
        id="hr1r-impl-01-jsoup-node",
        readme_row="Exact implementers (`dx implementers`)",
        category="exact-implementers",
        workspace_kind="jsoup",
        work_subdir=".",
        question=(
            "In this jsoup repository (compiled classes in `target/classes/`), list every class "
            "(direct and indirect, abstract and concrete) that extends `org.jsoup.nodes.Node`. "
            "Format each item as a fully-qualified class name (e.g. `org.jsoup.nodes.Element`)."
        ),
        gold=(
            "org.jsoup.nodes.CDataNode",
            "org.jsoup.nodes.Comment",
            "org.jsoup.nodes.DataNode",
            "org.jsoup.nodes.Document",
            "org.jsoup.nodes.DocumentType",
            "org.jsoup.nodes.Element",
            "org.jsoup.nodes.FormElement",
            "org.jsoup.nodes.LeafNode",
            "org.jsoup.nodes.ProcessingInstruction",
            "org.jsoup.nodes.TextNode",
            "org.jsoup.nodes.XmlDeclaration",
        ),
        gold_source="javap -p transitive hierarchy closure on jsoup-1.24.1.jar",
        item_kind="class",
    ),
    RealHr1Task(
        id="hr1r-impl-02-lang-tostringstyle",
        readme_row="Exact implementers (`dx implementers`)",
        category="exact-implementers",
        workspace_kind="commons-lang",
        work_subdir=".",
        question=(
            "In this Apache Commons Lang repository (compiled classes in `target/classes/`), list every "
            "class (direct, indirect, nested, and anonymous) that extends "
            "`org.apache.commons.lang3.builder.ToStringStyle`. "
            "Format each item as a fully-qualified class name (e.g. `org.apache.commons.lang3.builder.StandardToStringStyle`)."
        ),
        gold=(
            "org.apache.commons.lang3.AnnotationUtils$1",
            "org.apache.commons.lang3.builder.MultilineRecursiveToStringStyle",
            "org.apache.commons.lang3.builder.RecursiveToStringStyle",
            "org.apache.commons.lang3.builder.StandardToStringStyle",
            "org.apache.commons.lang3.builder.ToStringStyle.DefaultToStringStyle",
            "org.apache.commons.lang3.builder.ToStringStyle.JsonToStringStyle",
            "org.apache.commons.lang3.builder.ToStringStyle.MultiLineToStringStyle",
            "org.apache.commons.lang3.builder.ToStringStyle.NoClassNameToStringStyle",
            "org.apache.commons.lang3.builder.ToStringStyle.NoFieldNameToStringStyle",
            "org.apache.commons.lang3.builder.ToStringStyle.ShortPrefixToStringStyle",
            "org.apache.commons.lang3.builder.ToStringStyle.SimpleToStringStyle",
        ),
        gold_source="javap -p transitive hierarchy closure on commons-lang3-3.22.0.jar",
        item_kind="class",
    ),
    # --- Row 4: Bytecode dependents (dx dependents --classes)
    RealHr1Task(
        id="hr1r-bcdeps-01-jsoup-tag",
        readme_row="Bytecode dependents (`dx dependents --classes`)",
        category="bytecode-dependents",
        workspace_kind="jsoup",
        work_subdir=".",
        question=(
            "In this jsoup repository (compiled classes in `target/classes/`), list every source file under "
            "`src/main/java/` whose compiled bytecode references `org.jsoup.parser.Tag` "
            "(including files that reference `Tag` only through compiled descriptors/return types without naming it in source, "
            "and excluding files that only mention `Tag` in comments/strings or unrelated names). "
            "Format each item as a repo-relative path (`src/main/java/...`)."
        ),
        gold=(
            "src/main/java/org/jsoup/helper/W3CDom.java",
            "src/main/java/org/jsoup/internal/CssMatching.java",
            "src/main/java/org/jsoup/nodes/Document.java",
            "src/main/java/org/jsoup/nodes/Element.java",
            "src/main/java/org/jsoup/nodes/FormElement.java",
            "src/main/java/org/jsoup/nodes/Printer.java",
            "src/main/java/org/jsoup/parser/HtmlTreeBuilder.java",
            "src/main/java/org/jsoup/parser/HtmlTreeBuilderState.java",
            "src/main/java/org/jsoup/parser/TagSet.java",
            "src/main/java/org/jsoup/parser/TreeBuilder.java",
            "src/main/java/org/jsoup/parser/XmlTreeBuilder.java",
        ),
        gold_source="javap -p -v constant pool & descriptor scan on jsoup-1.24.1.jar",
        item_kind="file",
    ),
    RealHr1Task(
        id="hr1r-bcdeps-02-jsoup-attributes",
        readme_row="Bytecode dependents (`dx dependents --classes`)",
        category="bytecode-dependents",
        workspace_kind="jsoup",
        work_subdir=".",
        question=(
            "In this jsoup repository (compiled classes in `target/classes/`), list every source file under "
            "`src/main/java/` whose compiled bytecode references `org.jsoup.nodes.Attributes` "
            "(including files whose bytecode uses `Attributes` without naming it in source text). "
            "Format each item as a repo-relative path (`src/main/java/...`)."
        ),
        gold=(
            "src/main/java/org/jsoup/helper/W3CDom.java",
            "src/main/java/org/jsoup/internal/CssMatching.java",
            "src/main/java/org/jsoup/internal/LegacyMatching.java",
            "src/main/java/org/jsoup/internal/NamespaceBindings.java",
            "src/main/java/org/jsoup/nodes/Attribute.java",
            "src/main/java/org/jsoup/nodes/Document.java",
            "src/main/java/org/jsoup/nodes/DocumentType.java",
            "src/main/java/org/jsoup/nodes/Element.java",
            "src/main/java/org/jsoup/nodes/FormElement.java",
            "src/main/java/org/jsoup/nodes/LeafNode.java",
            "src/main/java/org/jsoup/nodes/Node.java",
            "src/main/java/org/jsoup/nodes/NodeInternals.java",
            "src/main/java/org/jsoup/nodes/ProcessingInstruction.java",
            "src/main/java/org/jsoup/nodes/XmlDeclaration.java",
            "src/main/java/org/jsoup/parser/ForeignNames.java",
            "src/main/java/org/jsoup/parser/HtmlTreeBuilder.java",
            "src/main/java/org/jsoup/parser/HtmlTreeBuilderState.java",
            "src/main/java/org/jsoup/parser/ParseSettings.java",
            "src/main/java/org/jsoup/parser/Parser.java",
            "src/main/java/org/jsoup/parser/Token.java",
            "src/main/java/org/jsoup/parser/TreeBuilder.java",
            "src/main/java/org/jsoup/parser/XmlTreeBuilder.java",
            "src/main/java/org/jsoup/safety/Cleaner.java",
            "src/main/java/org/jsoup/safety/Safelist.java",
            "src/main/java/org/jsoup/select/Evaluator.java",
        ),
        gold_source="javap -p -v constant pool & descriptor scan on jsoup-1.24.1.jar",
        item_kind="file",
    ),
    # --- Row 5: Cross-repo (dx impact, dx repos, dx dependents --repo all)
    RealHr1Task(
        id="hr1r-xrepo-01-classutils",
        readme_row="Cross-repo (`dx impact`, `dx repos`)",
        category="cross-repo",
        workspace_kind="xrepo-commons",
        work_subdir="commons-lang",
        question=(
            "This workspace contains sibling Apache Commons repositories (`commons-lang`, `commons-text`, "
            "`commons-configuration`) checked out side by side under `..`. From `commons-lang`, list: "
            "(1) every downstream Java file in sibling repositories that depends on "
            "`src/main/java/org/apache/commons/lang3/ClassUtils.java` as `<repo>:<path>`, and "
            "(2) any version skew where a sibling repository declares a different `commons-lang3` version than "
            "`commons-lang`'s `pom.xml`, formatted as `skew:<downstream>->commons-lang:<declared>!=<actual>`."
        ),
        gold=(
            "commons-text:src/main/java/org/apache/commons/text/lookup/ConstantStringLookup.java",
            "commons-configuration:src/main/java/org/apache/commons/configuration2/AbstractConfiguration.java",
            "commons-configuration:src/main/java/org/apache/commons/configuration2/beanutils/BeanHelper.java",
            "commons-configuration:src/main/java/org/apache/commons/configuration2/builder/FileBasedConfigurationBuilder.java",
            "commons-configuration:src/main/java/org/apache/commons/configuration2/convert/DefaultConversionHandler.java",
            "commons-configuration:src/main/java/org/apache/commons/configuration2/interpol/ConstantLookup.java",
            "commons-configuration:src/main/java/org/apache/commons/configuration2/interpol/ExprLookup.java",
            "skew:commons-text->commons-lang:3.20.0!=3.22.0",
        ),
        gold_source="Java import scan across commons-text & commons-configuration + pom.xml version comparison",
        item_kind="xrepo",
    ),
    RealHr1Task(
        id="hr1r-xrepo-02-strings",
        readme_row="Cross-repo (`dx impact`, `dx repos`)",
        category="cross-repo",
        workspace_kind="xrepo-commons",
        work_subdir="commons-lang",
        question=(
            "This workspace contains sibling Apache Commons repositories (`commons-lang`, `commons-text`, "
            "`commons-configuration`) checked out side by side under `..`. From `commons-lang`, list: "
            "(1) every downstream Java file in sibling repositories that depends on "
            "`src/main/java/org/apache/commons/lang3/Strings.java` as `<repo>:<path>`, and "
            "(2) any version skew where a sibling repository declares a different `commons-lang3` version than "
            "`commons-lang`'s `pom.xml`, formatted as `skew:<downstream>->commons-lang:<declared>!=<actual>`."
        ),
        gold=(
            "commons-text:src/main/java/org/apache/commons/text/WordUtils.java",
            "commons-text:src/main/java/org/apache/commons/text/translate/CsvTranslators.java",
            "commons-configuration:src/main/java/org/apache/commons/configuration2/PropertiesConfigurationLayout.java",
            "commons-configuration:src/main/java/org/apache/commons/configuration2/XMLListReference.java",
            "commons-configuration:src/main/java/org/apache/commons/configuration2/convert/LegacyListDelimiterHandler.java",
            "commons-configuration:src/main/java/org/apache/commons/configuration2/convert/PropertyConverter.java",
            "commons-configuration:src/main/java/org/apache/commons/configuration2/interpol/ExprLookup.java",
            "commons-configuration:src/main/java/org/apache/commons/configuration2/tree/DefaultConfigurationKey.java",
            "commons-configuration:src/main/java/org/apache/commons/configuration2/tree/NodeNameMatchers.java",
            "commons-configuration:src/main/java/org/apache/commons/configuration2/tree/xpath/ConfigurationNodeIteratorAttribute.java",
            "commons-configuration:src/main/java/org/apache/commons/configuration2/tree/xpath/ConfigurationNodeIteratorChildren.java",
            "skew:commons-text->commons-lang:3.20.0!=3.22.0",
        ),
        gold_source="Java import scan across commons-text & commons-configuration + pom.xml version comparison",
        item_kind="xrepo",
    ),
    # --- Row 6: Hidden coupling (dx insights review / dx impact)
    RealHr1Task(
        id="hr1r-coupling-01-gson-adapter",
        readme_row="Hidden coupling (`dx insights review`)",
        category="hidden-coupling",
        workspace_kind="gson",
        work_subdir=".",
        question=(
            "There is a working-tree edit to `gson/src/main/java/com/google/gson/internal/bind/CollectionTypeAdapterFactory.java`. "
            "Using git history (non-merge commits touching <=30 files), list every existing file missing from the "
            "working-tree diff that has strong evolutionary coupling (>=60% co-change across >=3 shared commits) with "
            "the edited file. Format each item as a repo-relative path."
        ),
        gold=(
            "gson/src/main/java/com/google/gson/internal/bind/ArrayTypeAdapter.java",
            "gson/src/main/java/com/google/gson/internal/bind/MapTypeAdapterFactory.java",
            "gson/src/main/java/com/google/gson/internal/bind/ReflectiveTypeAdapterFactory.java",
        ),
        gold_source="raw git log --no-merges --name-only on gson (commits <=30 files, >=60% co-change, >=3 shared)",
        item_kind="file",
        working_tree_edit=(
            "gson/src/main/java/com/google/gson/internal/bind/CollectionTypeAdapterFactory.java",
            "public final class CollectionTypeAdapterFactory implements TypeAdapterFactory {",
            "public final class CollectionTypeAdapterFactory implements TypeAdapterFactory { // review check",
        ),
    ),
    RealHr1Task(
        id="hr1r-coupling-02-lang-mutable",
        readme_row="Hidden coupling (`dx insights review`)",
        category="hidden-coupling",
        workspace_kind="commons-lang",
        work_subdir=".",
        question=(
            "There is a working-tree edit to `src/main/java/org/apache/commons/lang3/mutable/MutableFloat.java`. "
            "Using git history (non-merge commits touching <=30 files), list every existing file missing from the "
            "working-tree diff that has strong evolutionary coupling (>=60% co-change across >=3 shared commits) with "
            "the edited file. Format each item as a repo-relative path."
        ),
        gold=(
            "src/main/java/org/apache/commons/lang3/mutable/MutableByte.java",
            "src/main/java/org/apache/commons/lang3/mutable/MutableDouble.java",
            "src/main/java/org/apache/commons/lang3/mutable/MutableInt.java",
            "src/main/java/org/apache/commons/lang3/mutable/MutableLong.java",
            "src/main/java/org/apache/commons/lang3/mutable/MutableShort.java",
        ),
        gold_source="raw git log --no-merges --name-only on commons-lang (commits <=30 files, >=60% co-change, >=3 shared)",
        item_kind="file",
        working_tree_edit=(
            "src/main/java/org/apache/commons/lang3/mutable/MutableFloat.java",
            "public class MutableFloat extends Number implements Comparable<MutableFloat>, Mutable<Number> {",
            "public class MutableFloat extends Number implements Comparable<MutableFloat>, Mutable<Number> { // review check",
        ),
    ),
    # --- Row 7: SCIP (dx callers --scip)
    RealHr1Task(
        id="hr1r-scip-01-ts-codec",
        readme_row="SCIP (`dx callers --scip`)",
        category="scip",
        workspace_kind="ts-scip",
        work_subdir=".",
        question=(
            "In this multi-package TypeScript repository (with `index.scip` at the root), find: "
            "(1) every exact caller function of `Codec.encode` (from `packages/core/codec.ts`) — excluding unrelated "
            "`encode` methods on decoy classes like `MediaEncoder`, `UrlHelper`, `LegacyPacker`, and `TelemetryCodec` — "
            "formatted as `caller:<module>.<func>()`, and "
            "(2) every class implementing `Codec` formatted as `impl:<module>.<Class>`."
        ),
        gold=(
            "caller:packages.api.gateway.dispatchRequest()",
            "caller:packages.api.batch.flushBatch()",
            "caller:packages.worker.pipeline.processJob()",
            "impl:packages.core.json_codec.JsonCodec",
            "impl:packages.core.msgpack_codec.MsgPackCodec",
            "impl:packages.core.signed_codec.SignedCodec",
        ),
        gold_source="generated 30-file multi-package TypeScript workspace + independent SCIP index graph",
        item_kind="mixed",
    ),
)


# --------------------------------------------------------------------------- realistic 30-file TS + SCIP builder


def _force_remove(func, path, _exc):
    import stat

    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        func(path)
    except OSError:
        pass


def build_realistic_ts_scip_workspace(dst: Path) -> Path:
    """Build a realistic 30-file multi-package TypeScript repository with decoys and a fresh index.scip."""
    if dst.exists():
        for _ in range(5):
            shutil.rmtree(dst, onexc=_force_remove, ignore_errors=True)
            if not dst.exists():
                break
            time.sleep(0.3)
    dst.mkdir(parents=True, exist_ok=True)

    def write(rel: str, text: str) -> None:
        p = dst / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8", newline="\n")

    write("package.json", '{"name": "ts-bench-monorepo", "private": true, "workspaces": ["packages/*"]}\n')
    write(".gitignore", ".dixit/\nnode_modules/\n")

    # Core interface + 3 implementers (2 direct, 1 indirect via BaseCodec)
    write(
        "packages/core/codec.ts",
        "export interface Codec {\n"
        "  encode(payload: string): string;\n"
        "  decode(wire: string): string;\n"
        "}\n"
        "export abstract class BaseCodec implements Codec {\n"
        "  abstract encode(payload: string): string;\n"
        "  decode(wire: string): string { return wire; }\n"
        "}\n",
    )
    write(
        "packages/core/json_codec.ts",
        "import { Codec } from './codec';\n"
        "export class JsonCodec implements Codec {\n"
        "  encode(payload: string): string { return JSON.stringify({ data: payload }); }\n"
        "  decode(wire: string): string { return wire; }\n"
        "}\n",
    )
    write(
        "packages/core/msgpack_codec.ts",
        "import { Codec } from './codec';\n"
        "export class MsgPackCodec implements Codec {\n"
        "  encode(payload: string): string { return 'mp:' + payload; }\n"
        "  decode(wire: string): string { return wire.slice(3); }\n"
        "}\n",
    )
    write(
        "packages/core/signed_codec.ts",
        "import { BaseCodec } from './codec';\n"
        "export class SignedCodec extends BaseCodec {\n"
        "  encode(payload: string): string { return 'sig:' + payload; }\n"
        "}\n",
    )

    # 3 real callers across packages/api and packages/worker (including aliased/typed params)
    write(
        "packages/api/gateway.ts",
        "import { Codec } from '../core/codec';\n"
        "export function dispatchRequest(wireCodec: Codec, body: string): string {\n"
        "  return wireCodec.encode(body);\n"
        "}\n",
    )
    write(
        "packages/api/batch.ts",
        "import { Codec } from '../core/codec';\n"
        "export function flushBatch(serializer: Codec, items: string[]): string[] {\n"
        "  return items.map((item) => serializer.encode(item));\n"
        "}\n",
    )
    write(
        "packages/worker/pipeline.ts",
        "import { SignedCodec } from '../core/signed_codec';\n"
        "export function processJob(job: string): string {\n"
        "  const c = new SignedCodec();\n"
        "  return c.encode(job);\n"
        "}\n",
    )

    # 22 realistic decoy / noise files across packages/decoy, packages/legacy, packages/telemetry, packages/utils
    # Many define or call unrelated `.encode(...)` methods to defeat plain-text grep!
    decoys = [
        ("packages/decoy/media_encoder.ts", "MediaEncoder"),
        ("packages/decoy/url_helper.ts", "UrlHelper"),
        ("packages/decoy/legacy_packer.ts", "LegacyPacker"),
        ("packages/decoy/telemetry_codec.ts", "TelemetryCodec"),
        ("packages/decoy/frame_packer.ts", "FramePacker"),
        ("packages/decoy/header_encoder.ts", "HeaderEncoder"),
        ("packages/decoy/cookie_encoder.ts", "CookieEncoder"),
        ("packages/decoy/token_encoder.ts", "TokenEncoder"),
        ("packages/decoy/metrics_encoder.ts", "MetricsEncoder"),
        ("packages/decoy/log_encoder.ts", "LogEncoder"),
    ]
    for rel, cls in decoys:
        write(
            rel,
            f"export class {cls} {{\n"
            f"  encode(input: string): string {{ return '{cls}:' + input; }}\n"
            f"}}\n"
            f"export function run{cls}(x: string): string {{\n"
            f"  const enc = new {cls}();\n"
            f"  return enc.encode(x);\n"
            f"}}\n",
        )

    for i in range(1, 14):
        write(
            f"packages/utils/service_{i:02d}.ts",
            f"import {{ MediaEncoder }} from '../decoy/media_encoder';\n"
            f"export function handleService{i:02d}(input: string): string {{\n"
            f"  const helper = new MediaEncoder();\n"
            f"  return helper.encode(input + ':{i}');\n"
            f"}}\n",
        )

    # Build SCIP protobuf index for the core + caller + decoy files
    sym_codec = "scip-typescript npm ts-bench 1.0 packages/core/`codec.ts`/Codec#"
    sym_encode = "scip-typescript npm ts-bench 1.0 packages/core/`codec.ts`/Codec#encode()."
    sym_json = "scip-typescript npm ts-bench 1.0 packages/core/`json_codec.ts`/JsonCodec#"
    sym_mp = "scip-typescript npm ts-bench 1.0 packages/core/`msgpack_codec.ts`/MsgPackCodec#"
    sym_signed = "scip-typescript npm ts-bench 1.0 packages/core/`signed_codec.ts`/SignedCodec#"
    sym_dispatch = "scip-typescript npm ts-bench 1.0 packages/api/`gateway.ts`/dispatchRequest()."
    sym_flush = "scip-typescript npm ts-bench 1.0 packages/api/`batch.ts`/flushBatch()."
    sym_process = "scip-typescript npm ts-bench 1.0 packages/worker/`pipeline.ts`/processJob()."

    def occ(rng: list[int], sym: str, roles: int = 0, enc: list[int] | None = None) -> bytes:
        b = _fp(1, rng) + _fs(2, sym)
        if roles:
            b += _fv(3, roles)
        if enc:
            b += _fp(7, enc)
        return b

    def sinfo(sym: str, impls: list[str] | None = None) -> bytes:
        b = _fs(1, sym)
        for t in impls or []:
            b += _fb(3, _fs(1, t) + _fv(3, 1))
        return b

    docs = []
    # codec.ts
    docs.append(
        _fs(1, "packages/core/codec.ts") + _fs(4, "typescript")
        + _fb(2, occ([0, 17, 22], sym_codec, scip.ROLE_DEFINITION, [0, 0, 3, 1]))
        + _fb(2, occ([1, 2, 8], sym_encode, scip.ROLE_DEFINITION, [1, 2, 1, 34]))
        + _fb(3, sinfo(sym_codec))
    )
    # implementers
    for rel, sym, rng in [
        ("packages/core/json_codec.ts", sym_json, [1, 13, 22]),
        ("packages/core/msgpack_codec.ts", sym_mp, [1, 13, 25]),
        ("packages/core/signed_codec.ts", sym_signed, [1, 13, 24]),
    ]:
        docs.append(
            _fs(1, rel) + _fs(4, "typescript")
            + _fb(2, occ(rng, sym, scip.ROLE_DEFINITION, [1, 0, 4, 1]))
            + _fb(3, sinfo(sym, [sym_codec]))
        )
    # callers
    for rel, fn_sym, fn_rng, call_rng in [
        ("packages/api/gateway.ts", sym_dispatch, [1, 16, 31], [2, 19, 25]),
        ("packages/api/batch.ts", sym_flush, [1, 16, 26], [2, 38, 44]),
        ("packages/worker/pipeline.ts", sym_process, [1, 16, 26], [3, 11, 17]),
    ]:
        docs.append(
            _fs(1, rel) + _fs(4, "typescript")
            + _fb(2, occ(fn_rng, fn_sym, scip.ROLE_DEFINITION, [1, 0, 4, 1]))
            + _fb(2, occ(call_rng, sym_encode, scip.ROLE_READ_ACCESS))
            + _fb(3, sinfo(fn_sym))
        )

    meta = _fb(2, _fs(1, "scip-typescript") + _fs(2, "0.4.0"))
    raw = _fb(1, meta) + b"".join(_fb(2, d) for d in docs)
    scip_path = dst / "index.scip"
    scip_path.write_bytes(raw)

    # Init a 1-commit git repo so find_root / dx impact work cleanly
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Bench",
        "GIT_AUTHOR_EMAIL": "bench@example.com",
        "GIT_COMMITTER_NAME": "Bench",
        "GIT_COMMITTER_EMAIL": "bench@example.com",
    }
    for args in (["init", "-q"], ["add", "."], ["commit", "-q", "-m", "init"]):
        subprocess.run(["git", "-c", "commit.gpgsign=false", *args], cwd=dst, env=env, check=True, capture_output=True)

    t = time.time() + 2.0
    os.utime(scip_path, (t, t))
    return dst


# --------------------------------------------------------------------------- workspace prep from cache


_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}


def _remove_reserved_names(repo: Path) -> None:
    safe = f"safe.directory={repo.resolve().as_posix()}"
    listed = subprocess.run(["git", "-c", safe, "clean", "-n", "-ffdx"], cwd=repo, capture_output=True, text=True).stdout
    for line in listed.splitlines():
        rel = line.removeprefix("Would remove ").rstrip("/")
        if Path(rel).name.split(".")[0].lower() in _RESERVED:
            try:
                os.remove("\\\\?\\" + str(repo.resolve() / rel))
            except OSError:
                pass


def _git_clean_reset(repo: Path) -> None:
    safe = f"safe.directory={repo.resolve().as_posix()}"
    subprocess.run(["git", "-c", safe, "checkout", "-q", "-f", "HEAD"], cwd=repo, check=True, capture_output=True)
    for attempt in range(4):
        _remove_reserved_names(repo)
        res = subprocess.run(["git", "-c", safe, "clean", "-q", "-ffdx"], cwd=repo, capture_output=True)
        if res.returncode == 0:
            return
        # On Windows a lingering process can briefly lock .dixit/ or target/
        for folder in (".dixit", "target", ".opencode", ".claude"):
            shutil.rmtree(repo / folder, ignore_errors=True)
        if attempt < 3:
            time.sleep(2.0)
    # Final best-effort: ensure no dx setup/instruction files can leak across arms
    for artifact in (".dixit", ".claude", ".opencode", ".github/prompts", "CLAUDE.md", "AGENTS.md", "opencode.json"):
        p = repo / artifact
        if p.is_dir():
            shutil.rmtree(p, ignore_errors=True)
        elif p.is_file():
            try:
                p.unlink()
            except OSError:
                pass
    subprocess.run(["git", "-c", safe, "clean", "-q", "-ffdx", "src"], cwd=repo, capture_output=True)


def _clone_fresh(src: Path, dst: Path) -> None:
    """Clone a cached OSS checkout cleanly so every working-tree file is writable (avoids copied Windows ACLs)."""
    safe_src = f"safe.directory={src.resolve().as_posix()}"
    subprocess.run(
        ["git", "-c", safe_src, "clone", "-q", "--no-hardlinks", str(src), str(dst)],
        check=True, capture_output=True,
    )


def prepare_workspace(task: RealHr1Task, cache_dir: Path, work_dir: Path) -> Path:
    """Prepare an isolated workspace for ``task`` and return the agent's working directory."""
    repos_src = cache_dir / "repos"
    jars_src = cache_dir / "jars"
    ws_root = work_dir / f"ws_{task.workspace_kind}"

    if task.workspace_kind == "ts-scip":
        build_realistic_ts_scip_workspace(ws_root)
        return ws_root

    if task.workspace_kind == "xrepo-commons":
        ws_root.mkdir(parents=True, exist_ok=True)
        for name in ("commons-lang", "commons-text", "commons-configuration"):
            dst = ws_root / name
            if not dst.exists():
                _clone_fresh(repos_src / name, dst)
            _git_clean_reset(dst)
        return ws_root / task.work_subdir

    # Single OSS repo (jsoup, commons-lang, gson)
    if not ws_root.exists():
        _clone_fresh(repos_src / task.workspace_kind, ws_root)
    _git_clean_reset(ws_root)

    # Extract compiled release classes into standard Maven target/classes/ so both baseline and dx see them automatically
    jar_map = {
        "jsoup": "jsoup-1.24.1.jar",
        "commons-lang": "commons-lang3-3.22.0.jar",
    }
    if task.workspace_kind in jar_map:
        import zipfile

        classes_dir = ws_root / "target" / "classes"
        classes_dir.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(jars_src / jar_map[task.workspace_kind]) as zf:
            for member in zf.namelist():
                if member.endswith(".class"):
                    zf.extract(member, classes_dir)

    # Apply working-tree edit if specified by the task
    if task.working_tree_edit is not None:
        rel, old_snip, new_snip = task.working_tree_edit
        target = ws_root / rel
        text = target.read_text(encoding="utf-8")
        assert old_snip in text, f"expected snippet not found in {rel}"
        target.write_text(text.replace(old_snip, new_snip, 1), encoding="utf-8", newline="\n")

    return ws_root / task.work_subdir if task.work_subdir != "." else ws_root
