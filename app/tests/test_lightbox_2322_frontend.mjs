import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const source = readFileSync(new URL('../static/app.js', import.meta.url), 'utf8');
function harness() {
  const nodes = new Map(), requested = [];
  let document;
  function node(id) {
    if (!nodes.has(id)) {
      const classes = new Set(id === 'lightbox' ? ['hidden'] : []);
      nodes.set(id, {id, hidden:false, disabled:false, isConnected:true, textContent:'',
        classList:{add:k=>classes.add(k), remove:k=>classes.delete(k), contains:k=>classes.has(k)},
        focus(){document.activeElement=this;}, removeAttribute(){}, setAttribute(){}, children:[], append(){},
        querySelectorAll:()=>['lb-close','lb-prev','lb-next','lb-original'].map(node)});
    }
    return nodes.get(id);
  }
  document = {activeElement:node('opener'), body:{dataset:{view:'arena'},classList:{add(){},remove(){}}}, querySelectorAll:()=>[]};
  const ctx = vm.createContext({document, $:node, aiReviewData:null, AbortController, basename:p=>p,
    imgUrl:path=>path, toast(){}, window:{scrollX:0,scrollY:0,scrollTo() {}}, ProcessingView:{total:()=>400,
      previewPhoto:(index,signal)=>new Promise(resolve=>requested.push({index,signal,resolve}))}});
  const start=source.indexOf('let lbItem = null;');
  vm.runInContext(source.slice(start,source.indexOf('$("lightbox-content").content.getElementById("lb-close")',start)),ctx);
  const press = key => ctx.handleLightboxKey({key, preventDefault() {}});
  return {ctx,node,document,requested,press};
}

test('group preview holds the shown list and returns keyboard focus', () => {
  const {ctx,node,document,press}=harness();
  ctx.openLightbox({path:'b',items:[{path:'a'},{path:'b'},{path:'c'}]});
  assert.equal(node('lb-name').textContent, 'b');
  assert.equal(node('lb-count').textContent, '2 / 3');
  assert.equal(document.activeElement.id, 'lb-close');
  press('End'); assert.equal(node('lb-name').textContent,'c'); assert.equal(node('lb-count').textContent,'3 / 3');
  assert.equal(node('lb-next').disabled,true);
  press('Home'); assert.equal(node('lb-name').textContent,'a'); assert.equal(node('lb-count').textContent,'1 / 3');
  press('Escape'); assert.equal(document.activeElement.id,'opener');
});

test('virtual preview jumps outside the screen and ignores stale and closed requests', async () => {
  const {ctx,node,requested,press}=harness();
  ctx.openLightbox({path:'100',virtual:true,index:99});
  press('ArrowRight'); press('ArrowRight');
  assert.deepEqual(requested.map(r=>r.index),[100,101]);
  assert.equal(requested[0].signal.aborted,true);
  requested[1].resolve({path:'102'}); await new Promise(resolve=>setImmediate(resolve));
  requested[0].resolve({path:'101'}); await new Promise(resolve=>setImmediate(resolve));
  assert.equal(node('lb-name').textContent,'102');
  assert.equal(node('lb-count').textContent,'102 / 400');
  press('End'); assert.equal(requested[2].index,399);
  press('Escape'); assert.equal(requested[2].signal.aborted,true);
  requested[2].resolve({path:'400'}); await new Promise(resolve=>setImmediate(resolve));
  assert.equal(node('lightbox').classList.contains('hidden'),true);
  assert.equal(node('lb-name').textContent,'102');
  assert.equal(node('lb-count').textContent,'102 / 400');
});
