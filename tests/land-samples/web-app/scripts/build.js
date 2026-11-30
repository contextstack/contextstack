const fs = require('fs');
const kleur = require('kleur');

kleur.enabled = false;
fs.mkdirSync('dist', { recursive: true });
fs.writeFileSync('dist/index.txt', kleur.green('hello-land') + '\n');
