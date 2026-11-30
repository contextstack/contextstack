const assert = require('assert');
const kleur = require('kleur');

kleur.enabled = false;
assert.strictEqual(kleur.green('web'), 'web');
console.log('web: PASS');
