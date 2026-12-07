// 回归：R-17（V4）移除右下角浮动任务提示；进度由顶栏 .runchip 表达，多任务经「任务」页可达。
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';

const read = name => readFileSync(new URL(`../static/${name}`, import.meta.url), 'utf8');

test('页面没有 #task-fab，顶栏任务胶囊仍在', () => {
  const html = read('index.html');
  assert.doesNotMatch(html, /id="task-fab/);
  assert.match(html, /id="running-job"/);
});

test('运行时不再调用浮动提示；顶栏胶囊渲染保留', () => {
  const app = read('app.js');
  const calls = [...app.matchAll(/renderTaskFab\(/g)].length;
  assert.equal(calls, 1, '只剩函数定义本身');
  assert.match(app, /renderRunningJob\(/);
  assert.doesNotMatch(app, /\$\("task-fab-btn"\)/);
  assert.doesNotMatch(read('processing-view.js'), /byId\('task-fab'\)/);
});
