import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
const context=vm.createContext({});
vm.runInContext(fs.readFileSync(new URL('../static/statistics-tree.js',import.meta.url),'utf8'),context);
const build=jobs => context.StatisticsTree.build(jobs, s => s || '历史记录');
const job=(id,extra={}) => ({job_id:id,date_key:'2026-11-03',started:100,settings:{folder:'/a/photos'},...extra});

test('tree has all/date/folder/part; projects and physical tasks are not repeated', () => {
  const jobs=[job('all'),job('date:2026-11-03'),job('project:p',{settings:{folder:'/a/photos',project_id:'p'}})];
  for(const index of [11,2,1]) jobs.push(job('p'+index,{settings:{project_id:'p',part_index:index}}));
  jobs.push(job('single'));
  const {root,indexed}=build(jobs);
  assert.equal(root.children.length,1);
  assert.equal(root.children[0].children.length,2);
  assert.equal(indexed.size,7);
  assert.deepEqual(Array.from(indexed.get('project:p').children,n=>n.label),['第1部分','第2部分','第11部分']);
  assert.equal(indexed.get('single').children.length,0);
  assert.equal(indexed.get('p2').level,4);
});
test('same folder repeated runs remain separate, missing dates sort last, names are plain text', () => {
  const {root,indexed}=build([job('first-id'),job('second-id'),job('unknown',{date_key:'unknown',settings:{folder:'/<img onerror=alert(1)>'}})]);
  assert.equal(root.children.at(-1).label,'日期未记录');
  assert.notEqual(indexed.get('first-id').label,indexed.get('second-id').label);
  assert.ok(indexed.get('unknown').label.includes('<img'));
});
test('ten thousand tasks preserve all identities and retain a shallow tree', () => {
  const {root,indexed}=build(Array.from({length:10000},(_,i)=>job('id-'+i)));
  assert.equal(indexed.size,10002);
  assert.equal(root.children[0].children.length,10000);
});
