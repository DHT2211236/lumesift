import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';
import test from 'node:test';
const source=readFileSync(new URL('../static/app.js',import.meta.url),'utf8');
const ctx=vm.createContext({Number,Array,escapeHtml:x=>String(x)});
vm.runInContext(source.slice(source.indexOf('function _validStars('),source.indexOf('const SCORE_DIM_LABELS =')),ctx);
for (const p of [0,1,2]) test(`paper ${p} displays and completes without total_score`,()=>{
  const score={scoring_protocol:'paper-giaa-single-v1',experiment_id:'baseline',score_status:'scored',
    ordinal_result:{prediction:p,reason:'Visible',confidence:.5},prediction:p,stars:p+1,evaluation_id:'id',total_score:null};
  assert.equal(ctx.ordinalValid(score),true);
  assert.equal(ctx.scoreComplete(score),true);
  assert.equal(ctx.scoreDisplay(score),`${p+1}星 · ${['低','中','高'][p]}`);
  assert.equal(ctx.starMini(score.stars, score),'★'.repeat(p+1)+'☆'.repeat(2-p));
  assert.match(ctx.photoScoreContent(score),new RegExp(`${p+1}星`));
  assert.doesNotMatch(ctx.photoScoreContent(score),/题材待确认|未分类/);
  assert.equal(ctx.ordinalValid({...score,stars:null}),false);
  assert.equal(ctx.ordinalValid({...score,review_required:true}),false);
});
test('five stars no longer imply backup',()=>{
  assert.equal(ctx.starMini(2),'★★☆☆');
  assert.equal(ctx.starMini(5),'★★★★★');
});
test('failed result and prediction false never become one star',()=>{
  assert.equal(ctx.ordinalValid({scoring_protocol:'paper-giaa-single-v1',score_status:'scored',ordinal_result:{prediction:false},stars:1,evaluation_id:'id'}),false);
  assert.equal(ctx.scoreDisplay({score_status:'failed',stars:null}), '未评分');
});
test('unrated paper output does not imply missing classification or dimensions',()=>{
  const score={scoring_protocol:'paper-giaa-single-v1',experiment_id:'baseline',score_status:'failed',stars:null};
  assert.equal(ctx.genreLabel(score),'整体美学评级');
  assert.match(ctx.photoScoreContent(score),/未评级/);
  assert.doesNotMatch(ctx.photoScoreContent(score),/题材待确认|未分类|1星/);
  assert.match(ctx.photoScoreContent(null,true),/未送评/);
  assert.doesNotMatch(ctx.photoScoreContent(null,true),/题材待确认|未分类/);
  assert.match(ctx.photoScoreContent(null,false,'未评级'), /未评级/);
  assert.match(ctx.photoScoreContent(null), /识别中/); // live processing still uses its pending placeholder
});

test('B2 presents Chinese while retaining the original English and three-star rating',()=>{
  const score={scoring_protocol:'ordinal-experiment-v1:bilingual_reason',experiment_id:'bilingual_reason',
    score_status:'scored',evaluation_id:'b2',stars:2,confidence:.7,reason:'Original English',
    ordinal_result:{prediction:1,reason:'Original English',confidence:.7,reason_zh:'中文理由'}};
  assert.equal(ctx.ordinalValid(score),true);
  assert.equal(ctx.scoreDisplay(score),'2星 · 中');
  assert.equal(ctx.scoreReason(score),'中文理由');
  assert.equal(ctx.starMini(2,score),'★★☆');
  assert.equal(ctx.scoreReason({...score,ordinal_result:{prediction:1}}),'Original English');
  assert.equal(ctx.scoreReason({...score,experiment_id:'baseline'}),'Original English');
  assert.equal(ctx.scoreReason({...score,experiment_id:'baseline',reason:' '}),'Original English');
  assert.equal(score.reason,'Original English');
});
