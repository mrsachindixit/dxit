// Independent outline gold: TypeScript's compiler API, never tree-sitter.
// Usage: node ts_outline.mjs file.ts [more-files...]
// One file prints its tuple list; several print an object keyed by the given paths.
import { readFileSync } from "node:fs";
import { extname } from "node:path";
import ts from "typescript";

const TYPE_KINDS = new Map([
  [ts.SyntaxKind.ClassDeclaration, "class"],
  [ts.SyntaxKind.InterfaceDeclaration, "interface"],
  [ts.SyntaxKind.EnumDeclaration, "enum"],
  [ts.SyntaxKind.TypeAliasDeclaration, "type"],
  [ts.SyntaxKind.ModuleDeclaration, "type"],
]);

function scriptKind(fileName) {
  switch (extname(fileName).toLowerCase()) {
    case ".ts": return ts.ScriptKind.TS;
    case ".tsx": return ts.ScriptKind.TSX;
    case ".jsx": return ts.ScriptKind.JSX;
    case ".js": case ".mjs": case ".cjs": return ts.ScriptKind.JS;
    default: return ts.ScriptKind.Unknown;
  }
}

function isDefaultExport(node) {
  return node.modifiers?.some(modifier => modifier.kind === ts.SyntaxKind.DefaultKeyword) ?? false;
}

function declarationName(node) {
  if (node.name) return node.name.getText();
  return isDefaultExport(node) ? "default" : null;
}

function isDirectTypeMember(node, context) {
  if (node.parent === context.typeNode) return true;
  // The object literal type directly owned by a type alias is its body.
  return ts.isTypeLiteralNode(node.parent) && node.parent.parent === context.typeNode;
}

function isTopLevelVariable(node) {
  const statement = node.parent?.parent;
  return ts.isVariableStatement(statement)
    && (ts.isSourceFile(statement.parent) || ts.isModuleBlock(statement.parent));
}

function childContext(context, name) {
  return {
    depth: context.depth + 1,
    parent: context.parent ? `${context.parent}.${name}` : name,
    typeNode: context.typeNode,
  };
}

function outline(fileName) {
  const source = readFileSync(fileName, "utf8");
  const sourceFile = ts.createSourceFile(
    fileName, source, ts.ScriptTarget.Latest, true, scriptKind(fileName),
  );
  const rows = [];

  function line(position) {
    return sourceFile.getLineAndCharacterOfPosition(position).line + 1;
  }

  function add(node, outer, kind, name, context) {
    let start = outer.getStart(sourceFile);
    if (ts.canHaveDecorators(outer)) {
      for (const decorator of ts.getDecorators(outer) ?? []) {
        start = Math.min(start, decorator.getStart(sourceFile));
      }
    }
    const end = Math.max(start, outer.end - 1);
    rows.push([kind, name, line(start), line(end), context.depth, context.parent]);
  }

  function visit(node, context) {
    let next = context;
    const typeKind = TYPE_KINDS.get(node.kind);
    if (typeKind !== undefined) {
      const name = declarationName(node);
      if (name !== null) {
        add(node, node, typeKind, name, context);
        next = childContext(context, name);
        next.typeNode = node;
      }
    } else if (ts.isFunctionDeclaration(node)) {
      const name = declarationName(node);
      if (name !== null) {
        add(node, node, "function", name, context);
        next = childContext(context, name);
      }
    } else if (ts.isMethodDeclaration(node) || ts.isMethodSignature(node)) {
      const name = declarationName(node);
      if (name !== null && isDirectTypeMember(node, context)) {
        add(node, node, "method", name, context);
        next = childContext(context, name);
      }
    } else if (ts.isConstructorDeclaration(node) && isDirectTypeMember(node, context)) {
      const name = declarationName(node.parent);
      if (name !== null) {
        add(node, node, "constructor", name, context);
        next = childContext(context, name);
      }
    } else if ((ts.isGetAccessorDeclaration(node) || ts.isSetAccessorDeclaration(node))
               && isDirectTypeMember(node, context)) {
      const name = declarationName(node);
      if (name !== null) {
        add(node, node, "property", name, context);
        next = childContext(context, name);
      }
    } else if (ts.isPropertyDeclaration(node) && isDirectTypeMember(node, context)) {
      const name = declarationName(node);
      if (name !== null) add(node, node, "field", name, context);
    } else if (ts.isPropertySignature(node) && isDirectTypeMember(node, context)) {
      const name = declarationName(node);
      if (name !== null) add(node, node, "property", name, context);
    } else if (ts.isEnumMember(node) && isDirectTypeMember(node, context)) {
      const name = declarationName(node);
      if (name !== null) add(node, node, "enum_constant", name, context);
    } else if (ts.isVariableDeclaration(node) && isTopLevelVariable(node)) {
      const name = declarationName(node);
      if (name !== null) add(node, node.parent.parent, "field", name, context);
    }

    ts.forEachChild(node, child => visit(child, next));
  }

  visit(sourceFile, { depth: 0, parent: "", typeNode: null });
  return rows;
}

const files = process.argv.slice(2);
if (files.length === 0) {
  console.error("usage: node ts_outline.mjs file.ts [more-files...]");
  process.exit(2);
}
const result = files.length === 1
  ? outline(files[0])
  : Object.fromEntries(files.map(fileName => [fileName, outline(fileName)]));
console.log(JSON.stringify(result));
