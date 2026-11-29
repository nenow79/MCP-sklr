const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

test('research approval displays the mode, approved root, workdir and multiline brief as text', () => {
  const app = fs.readFileSync(path.join(__dirname, '../panel/static/app.js'), 'utf8');
  const start = app.indexOf('  function renderDetails(task) {');
  const end = app.indexOf('    var isSkill =', start);
  assert.ok(start >= 0 && end > start);
  const rows = [];
  const blocks = [];
  const brief = 'Odczytaj README.\n<em>Tekst, nie HTML.</em>';
  const box = {textContent: '', appendChild() {}};
  const context = {
    task: {kind: 'worker_start', status: 'awaiting_approval', payload: {
      root: 'project', workdir: 'C:\\project\\docs\\plan', brief, model_label: 'DeepSeek Pro', mode: 'research'
    }},
    $: () => box, detailsHead() {}, flushRows() {}, visibleText: String,
    el: () => ({}), row: (_, label, text) => rows.push([label, text]),
    block: (_, label, text) => blocks.push([label, text]),
    detailPres: [], wideRows: [],
  };
  vm.runInNewContext(app.slice(start, end) + '\n}\nrenderDetails(task);', context);
  assert.ok(rows.some(([, value]) => value === 'project'));
  assert.ok(rows.some(([, value]) => value === 'C:\\project\\docs\\plan'));
  assert.ok(rows.some(([label, value]) => label === 'Tryb' && value === 'Research · tylko odczyt'));
  assert.ok(rows.some(([label, value]) => label === 'Model' && value === 'DeepSeek Pro'));
  assert.ok(blocks.some(([, value]) => value === brief));
});
