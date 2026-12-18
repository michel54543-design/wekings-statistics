const assert = require('node:assert/strict');
const {test} = require('node:test');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(require('node:path').join(__dirname, '../static/app.js'), 'utf8');
const context = vm.createContext({});
vm.runInContext(source.slice(source.indexOf('const metricNames ='), source.indexOf('const dateText =')) + source.slice(source.indexOf('function organizationMemberStats('), source.indexOf('async function loadOrganizations(')), context);
test('organization cards show all five attributes, including zero and missing values', () => {
  const result = context.organizationMemberStats({power:120,defense:0,agility:85,mastery:60,vitality:null});
  for (const [label,value] of [['Сила',120],['Защита',0],['Ловкость',85],['Мастерство',60],['Живучесть','—']]) {
    assert.ok(result.includes(label+': '+value), result);
  }
  assert.equal((result.match(/<abbr /g)||[]).length,5);
});
test('member rendering retains the statistics button', () => {
  const renderer = source.slice(source.indexOf('async function loadOrganizations('),source.indexOf('// Авточерновик распределения удачи'));
  assert.ok(renderer.includes('organizationMemberStats(member)'));
  assert.ok(renderer.includes('class="show-stats"'));
  assert.ok(renderer.includes('gameProfileUrl(member.id)'));
});
