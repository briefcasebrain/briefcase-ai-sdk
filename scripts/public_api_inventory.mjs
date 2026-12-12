// Resolve declarations from built packages, including re-exports and overloads.
import { createRequire } from 'node:module';
import { resolve, relative } from 'node:path';
import { readFileSync, writeFileSync } from 'node:fs';
const sdk = resolve(import.meta.dirname, '..');
const ts = createRequire(resolve(sdk, 'js/auto/package.json'))('typescript');
const root = process.argv[3] || sdk;
const rows = [];
for (const id of ['auto','controls','native','runtime']) {
  const base = resolve(root, process.argv[3] ? '@briefcase-ai/' + id : id === 'native' ? 'bindings/node' : 'js/' + id);
  const pkg = JSON.parse(readFileSync(resolve(base,'package.json')));
  const points = Object.entries(pkg.exports ?? {'.':{types:pkg.types}});
  for (const [key,target] of points) {
    const entry = pkg.name + key.slice(1);
    const common = {package:pkg.name, entry, url:'/api/typescript/' + id + '/'};
    if (!target.types) {
      rows.push({...common, symbol:key, kind:'metadata', location:'package.json', signature:'', summary:'Package metadata.'});
      continue;
    }
    const file = resolve(base,target.types);
    const program = ts.createProgram([file], {module:ts.ModuleKind.NodeNext, skipLibCheck:true, types:[], target:ts.ScriptTarget.ES2023});
    const checker = program.getTypeChecker();
    const source = program.getSourceFile(file);
    const exports = checker.getExportsOfModule(checker.getSymbolAtLocation(source));
    if (!exports.length) rows.push({...common, symbol:key, kind:'preload', location:target.types, signature:'', summary:'Load before the application starts.'});
    function add(label,symbol,method=false) {
      const decls = symbol.getDeclarations() ?? [];
      const first = decls[0];
      if (!first) throw new Error('Unresolved export ' + entry + ' ' + label);
      const doc = ts.displayPartsToString(symbol.getDocumentationComment(checker));
      const signature = decls.map(d => {
        if (!ts.isClassDeclaration(d) && !ts.isInterfaceDeclaration(d)) return d.getText();
        const fields = d.members.filter(member =>
          !ts.isMethodDeclaration(member) && !ts.isMethodSignature(member) &&
          !(member.name && ts.isPrivateIdentifier(member.name)) &&
          !member.modifiers?.some(m => [ts.SyntaxKind.PrivateKeyword, ts.SyntaxKind.ProtectedKeyword].includes(m.kind)));
        return d.getText().slice(0, d.members.pos - d.getStart()) + '\n' +
          fields.map(field => '  ' + field.getText()).join('\n') + '\n}';
      }).join('\n');
      const sf = first.getSourceFile();
      const loc = relative(base,sf.fileName) + '#' + (sf.getLineAndCharacterOfPosition(first.getStart()).line + 1);
      rows.push({...common, symbol:label, kind:method ? 'method' : ts.SyntaxKind[first.kind],
        location:loc, signature, summary:doc});
      if (ts.isClassDeclaration(first) || ts.isInterfaceDeclaration(first)) {
        const seen = new Set();
        for (const member of first.members) {
          if (!member.name || (!ts.isMethodDeclaration(member) && !ts.isMethodSignature(member))) continue;
          if (member.modifiers?.some(m => [ts.SyntaxKind.PrivateKeyword,ts.SyntaxKind.ProtectedKeyword].includes(m.kind))) continue;
          const name = member.name.getText();
          if (seen.has(name)) continue;
          seen.add(name);
          add(label + '.' + name, checker.getSymbolAtLocation(member.name), true);
        }
      }
    }
    for (const sym of exports) add(sym.name, sym.flags & ts.SymbolFlags.Alias ? checker.getAliasedSymbol(sym) : sym);
  }
}
for (const row of rows) {
  row.example = row.url.split('/').slice(2,4).join('/');
  row.status = row.summary ? 'documented' : 'signature-only';
}
rows.sort((a,b) => (a.entry+' '+a.symbol).localeCompare(b.entry+' '+b.symbol,'en'));
writeFileSync(process.argv[2],JSON.stringify(rows,null,2)+'\n');
console.log('npm:',rows.length,'entries');
