import assert from 'node:assert/strict';
import test from 'node:test';
import {createGalleryComponents} from './components/gallery.js';

function mediaHarness() {
  const values=[];
  let cursor=0;
  const h=(type,props,...children)=>({type,props:props || {},children});
  const React={
    createElement:h,
    useState(initial) {
      const index=cursor++;
      if(!(index in values))values[index]=initial;
      return [values[index],next=>{values[index]=typeof next==='function' ? next(values[index]) : next;}];
    },
    useEffect(){},
  };
  const {PublicObservation}=createGalleryComponents({React,evidence:{},helpers:{
    button:(label,onClick)=>h('button',{onClick},label),
  }});
  function render(type) {
    cursor=0;
    return PublicObservation({src:'/fixture',type,label:'Media',t:key=>key});
  }
  function find(node,predicate) {
    if(!node || typeof node!=='object')return null;
    if(predicate(node))return node;
    return node.children?.flat(Infinity).map(child=>find(child,predicate)).find(Boolean);
  }
  return {render,find,values};
}

for(const [type,tag] of [['image/png','img'],['video/webm','video']]) {
  test('public '+tag+' failure reports a retry action and advances its media attempt',()=>{
    const fixture=mediaHarness();
    const media=fixture.find(fixture.render(type),node=>node.type===tag);
    assert.equal(typeof media.props.onError,'function');
    media.props.onError();
    const failed=fixture.render(type);
    assert.ok(fixture.find(failed,node=>node.props.role==='alert'));
    fixture.find(failed,node=>node.type==='button').props.onClick();
    assert.equal(fixture.values[1],1);
  });
}
