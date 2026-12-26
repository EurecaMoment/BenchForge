import assert from 'node:assert/strict';
import test from 'node:test';
import {createProductComponents} from './components/products.js';

/** Convert component render calls into assertable plain node structures. */
const h=(type,props,...children)=>({type,props,children});
const React={createElement:h,/** Provide deterministic time state and empty updaters to prevent component tests from depending on the real React renderer. */ useState:()=>[Date.now()-1000,()=>{}],/** Ignore lifecycle side effects in static rendering tests. */ useEffect:()=>{},/** Provide a writable reference container for static component rendering to save received time. */ useRef:()=>({current:{}})};
const {StageReviewPanel}=createProductComponents({React,components:{},helpers:{
  STAGES:[{id:'S1',key:'plan'}],/** Convert review action buttons into searchable test nodes. */ button:(label,click,props)=>h('button',props,label),
}});
/** Render the review panel with a minimal React adapter and serialize results for status text assertions. */
const render=value=>JSON.stringify(StageReviewPanel({value,/** Preserve localization keys to facilitate test assertions that the component selected the correct text. */ t:key=>key,/** Provide placeholder functions for review actions required for static rendering. */ act:()=>{},/** Provide placeholder functions for modification requirements required for static rendering. */ change:()=>{}}));
const value={review_id:1,stage:'S1',state:'waiting_user',server_time:100,deadline:160,
  policy_version:1,checks_completed:2,waits_completed:1,round_number:2,rounds_required:3};

test('review panel displays backend check/wait counts without inferring release',/** Verify specific boundaries of workspace data reading, production configuration, and stage display in this use case, completing preparation, invocation, and result assertions. Use case: review panel displays backend check/wait counts without inferring release. */ ()=>{
  const view=render(value);
  assert.match(view,/reviewChecks.*2\/3.*reviewWaits.*1\/3/);
  const expired=render({...value,deadline:100});
  assert.match(expired,/reviewChecking/);assert.doesNotMatch(expired,/reviewFinished/);
});

test('failed checks expose a repair action and do not offer early continuation',/** Verify specific boundaries of workspace data reading, production configuration, and stage display in this use case, completing preparation, invocation, and result assertions. Use case: failed checks expose a repair action and do not offer early continuation. */ ()=>{
  const view=render({...value,state:'check_failed',check_failure:{error:'Source changed'}});
  assert.match(view,/Source changed/);assert.match(view,/data-review-retry/);
  assert.doesNotMatch(view,/data-review-continue/);
});
