import React from 'react';
import {createRoot} from 'react-dom/client';
import {createApiHooks} from '../../src/ui/workbench/api.js';
import {createPrimitives} from '../../src/ui/workbench/primitives.js';
import {createCaptureEvidence} from '../../src/ui/workbench/components/capture-evidence.js';
import {createGalleryComponents} from '../../src/ui/workbench/components/gallery.js';
import {dictionaries} from '../../src/ui/workbench/i18n.js';
import {styles,workbenchPolish} from '../../src/ui/workbench/styles.js';

const h=React.createElement;
const ui={IconDownloadOutlineRegular:()=>null};
const helpers={...createPrimitives({React,PLAN_FIELDS:{},PLAN_SECTIONS:[],ui})};
const evidence=createCaptureEvidence({React,helpers});
const gallery=createGalleryComponents({React,helpers,evidence});
const {useRecord,usePanelVisible}=createApiHooks({React});
const t=(key,values={})=>Object.entries(values).reduce((text,[name,value])=>
  text.replaceAll('{'+name+'}',String(value)),String(dictionaries.zh[key] || key));
const style=document.createElement('style');
style.textContent=styles+workbenchPolish;
document.head.append(style);
const host=document.getElementById('root');
let root;
function render(node) {
  root ??=createRoot(host);
  root.render(node);
}
function reset() {
  root?.unmount();
  root=null;
  host.replaceChildren();
}
const sleep=ms=>new Promise(resolve=>setTimeout(resolve,ms));
async function waitFor(predicate,label,timeout=5000) {
  const deadline=performance.now()+timeout;
  while(performance.now()<deadline) {
    if(predicate())return;
    await sleep(15);
  }
  throw new Error('Timed out: '+label);
}
function assert(condition,label) {
  if(!condition)throw new Error(label);
}
function clickLabel(label) {
  const element=[...host.querySelectorAll('button')].find(button=>button.textContent===label);
  assert(element,'Missing button '+label);
  element.click();
}
const image=path=>new URL(path,location.href).href;
const sample={
  row_index:0,item_id:'fixture-question',template_id:'C01-T01',split:'test',question:'Which side is the table?',
  media:[image('/related.png'),image('/required.png')],media_types:['image/png','image/png'],
  assets:[image('/sensor.json')],asset_names:['sensor.json'],asset_types:['application/json'],
  question_presentation:{
    stem:'Combine image and sensor records to determine the table’s position.',response:'Select left or right.',
    observation_inputs:[
      {source:'media',index:1,label:'Answer Image',representation:'image'},
      {source:'assets',index:0,label:'Sensor records',representation:'sensor_table'},
    ],
    image_display:{related:[{source:'media',index:0,label:'Related Image'}]},
  },
};
window.runWorkbenchTests=async()=>{
  const results=[];
  async function check(name,body) {
    const start=performance.now();
    reset();
    try {await body();results.push({name,passed:true,milliseconds:performance.now()-start});}
    catch(error){results.push({name,passed:false,error:error.stack || String(error)});}
    finally{reset();}
  }
  await check('unchanged snapshots commit no repeated DOM changes; updates and errors recover',async()=>{
    let calls=0,version=1,failure=false,commits=0,latest;
    const request=async()=>{
      calls++;
      if(failure)throw new Error('synthetic read failure');
      return {value:version};
    };
    function Probe({active=true}) {
      latest=useRecord(request,{view:'stage_review'},0,35,active);
      React.useLayoutEffect(()=>{commits++;});
      return h('output',null,JSON.stringify({value:latest.value,error:latest.error,loading:latest.loading}));
    }
    render(h(Probe));
    await waitFor(()=>calls>=3,'first polls');
    const settledCommits=commits;
    await waitFor(()=>calls>=6,'unchanged polls');
    assert(commits===settledCommits,'Unchanged snapshots committed extra renders');
    version=2;
    await waitFor(()=>latest.value?.value===2,'changed data');
    assert(host.textContent.includes('"value":2'),'Changed response not displayed');
    failure=true;
    await waitFor(()=>latest.error==='synthetic read failure','read failure');
    assert(latest.value?.value===2,'Transient failure discarded accepted data');
    failure=false;
    await waitFor(()=>latest.error===null,'read recovery');
    assert(latest.value?.value===2,'Recovery changed accepted data');
    render(h(Probe,{active:false}));
    await sleep(40);
    const inactiveCalls=calls;
    await sleep(150);
    assert(calls===inactiveCalls,'Inactive panel continued polling');
  });
  await check('hidden document stops polling and visible restoration resumes once',async()=>{
    let calls=0,visibility='visible';
    Object.defineProperty(document,'visibilityState',{configurable:true,get:()=>visibility});
    const request=async()=>{calls++;return {value:1};};
    function Probe(){const value=useRecord(request,{view:'stage_artifacts'},0,35,true);
      return h('output',null,value.value?.value);}
    try{
      render(h(Probe));
      await waitFor(()=>calls>=2,'active polling');
      visibility='hidden';
      document.dispatchEvent(new Event('visibilitychange'));
      await sleep(50);
      const hiddenCalls=calls;
      await sleep(150);
      assert(calls===hiddenCalls,'Hidden document continued polling');
      visibility='visible';
      document.dispatchEvent(new Event('visibilitychange'));
      await waitFor(()=>calls>hiddenCalls,'visible restoration');
    }finally{delete document.visibilityState;}
  });
  await check('old query responses and unmounted requests cannot overwrite the new record',async()=>{
    let resolveOld,aborted=false,latest;
    const request=async(key,{signal})=>{
      const name=new URLSearchParams(key).get('item');
      if(name==='old')return new Promise(resolve=>{
        resolveOld=resolve;signal.addEventListener('abort',()=>{aborted=true;});
      });
      return {name};
    };
    function Probe({item}){
      latest=useRecord(request,{view:'dataset',item},0,0,true);
      return h('output',null,latest.value?.name);
    }
    render(h(Probe,{item:'old'}));
    await waitFor(()=>resolveOld,'pending old query');
    render(h(Probe,{item:'new'}));
    await waitFor(()=>latest.value?.name==='new','new query');
    resolveOld({name:'old'});
    await sleep(80);
    assert(aborted,'Old query was not aborted');
    assert(latest.value?.name==='new','Late response replaced the current query');
  });
  await check('real viewport visibility tracks entry and exit',async()=>{
    let visible;
    function Panel(){
      const ref=React.useRef(null);visible=usePanelVisible(ref);
      return h('div',null,h('div',{style:{height:2000}}),
        h('section',{ref,id:'visible-panel',style:{height:120}},String(visible)));
    }
    render(h(Panel));
    await waitFor(()=>document.getElementById('visible-panel'),'panel mount');
    await sleep(60);
    assert(visible===false,'Offscreen panel reported visible');
    document.getElementById('visible-panel').scrollIntoView();
    await waitFor(()=>visible===true,'viewport entry');
    window.scrollTo(0,0);
    await waitFor(()=>visible===false,'viewport exit');
  });
  await check('question dialog prioritizes declared evidence and keeps related images and answers in their tabs',async()=>{
    render(h(gallery.QuestionDialog,{item:sample,t,close:reset,templateTitle:'Spatial Relationship',
      answer:{value:{available:true,answer:{label:'PRIVATE-ANSWER'}}},retryAnswer:()=>{}}));
    await waitFor(()=>host.querySelector('dialog')?.open,'question dialog');
    await waitFor(()=>host.textContent.includes('fixture-imu'),'sensor evidence');
    const sources=()=>[...host.querySelectorAll('img')].map(img=>img.src);
    assert(sources().includes(image('/required.png')),'Required image missing');
    assert(!sources().includes(image('/related.png')),'Related image appeared as answer evidence');
    assert(!host.textContent.includes('PRIVATE-ANSWER'),'Answer appeared in question tab');
    clickLabel(t('questionReferenceImages'));
    await waitFor(()=>sources().includes(image('/related.png')),'related image tab');
    assert(!sources().includes(image('/required.png')),'Required image leaked across selected page');
    clickLabel(t('questionAnswerDerivation'));
    await waitFor(()=>host.textContent.includes('PRIVATE-ANSWER'),'answer evidence tab');
  });
  await check('failed public image can be retried successfully',async()=>{
    render(h(gallery.PublicObservation,{src:image('/retry.png'),type:'image/png',label:'Retry image',t}));
    await waitFor(()=>host.querySelector('[role=alert]'),'image read failure');
    clickLabel(t('retry'));
    await waitFor(()=>{const img=host.querySelector('img');return img?.complete && img.naturalWidth>0;},'image retry');
    assert(!host.querySelector('[role=alert]'),'Recovered image retained its error');
  });
  await check('failed public video reports an actionable error and retries playback metadata',async()=>{
    render(h(gallery.PublicObservation,{src:image('/retry.webm'),type:'video/webm',label:'Retry video',t}));
    await waitFor(()=>host.querySelector('[role=alert]'),'video read failure',2000);
    clickLabel(t('retry'));
    await waitFor(()=>host.querySelector('video')?.readyState>=1,'video metadata retry');
    assert(!host.querySelector('[role=alert]'),'Recovered video retained its error');
  });
  await check('capture dialog loads current native annotations and displays its paired RGB',async()=>{
    render(h(gallery.PreviewDialog,{
      item:{kind:'json',file:'capture/view_0.json',url:image('/frame.json'),image_url:image('/required.png'),
        title:'View 1',data:{camera:{calibration_source:'STALE-CAMERA'}}},
      close:reset,t}));
    await waitFor(()=>host.textContent.includes('current-native-camera'),'native camera annotation');
    assert(!host.textContent.includes('STALE-CAMERA'),'Snapshot reused stale inline annotation');
    const rgb=host.querySelector('img');
    assert(rgb?.src===image('/required.png'),'Capture RGB is not paired with its annotation');
    await waitFor(()=>rgb.complete && rgb.naturalWidth>0,'paired RGB load');
  });
  window.scrollTo(0,0);
  const result={browser:navigator.userAgent,react:React.version,results,
    passed:results.filter(row=>row.passed).length,failed:results.filter(row=>!row.passed).length};
  document.getElementById('results').textContent=JSON.stringify(result,null,2);
  return result;
};
