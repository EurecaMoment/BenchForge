/** Display one registered pixel channel at a time within the evidence dialog. */
export function createCaptureLayers({React, helpers}) {
  const h = React.createElement;
  const {button, DownloadLink} = helpers;
  const titles = {
    rgb: 'captureLayerRgb', boxes: 'captureLayerBoxes', depth: 'captureLayerDepth',
    range: 'captureLayerRange', normal: 'captureLayerNormal', instance: 'captureLayerInstance',
    semantic: 'captureLayerSemantic', valid: 'captureLayerValid',
  };

  function scopedFile(url, file) {
    const target = new URL(url, window.location.href);
    target.searchParams.set('file', file);
    return target.pathname + target.search;
  }

  function Overlay({data, t}) {
    const size = data.image_size;
    if (!size || !(size.width > 0 && size.height > 0)) return null;
    const rows = data.visible_objects.filter(row => row.bbox_2d?.xyxy?.length === 4);
    return h('svg',{viewBox:'0 0 '+size.width+' '+size.height,role:'img','aria-label':t('captureLayerBoxes')},
      rows.map(row => {
        const [x1,y1,x2,y2] = row.bbox_2d.xyxy;
        return h('g',{key:row.object_id},
          h('rect',{x:x1,y:y1,width:x2-x1,height:y2-y1,fill:'none',stroke:'#4ade80',strokeWidth:2}),
          h('text',{x:x1+4,y:Math.max(18,y1-5),fill:'#4ade80',stroke:'#102020',strokeWidth:.5,
            fontSize:Math.max(14,size.width/65)},row.label || row.object_id));
      }));
  }

  function LayerKey({layer, record, t}) {
    if (record.scale) {
      const [near, far] = record.scale;
      return h('div',{className:'bfw-layer-scale'},
        h('span',null,near.toFixed(3)+' m'),h('span',{'aria-hidden':true}),h('span',null,far.toFixed(3)+' m'));
    }
    if (layer === 'normal') return h('p',{className:'bfw-muted'},t('captureNormalKey'));
    if (layer === 'valid') return h('p',{className:'bfw-muted'},t('captureValidKey'));
    if (!record.legend?.length) return null;
    return h('ul',{className:'bfw-layer-legend','aria-label':t('captureLayerLegend')},
      record.legend.map(entry => {
        const label = entry.label.startsWith('/') ? entry.label.split('/').slice(-2).join(' / ') : entry.label;
        return h('li',{key:entry.id},h('i',{style:{backgroundColor:'rgb('+entry.rgb.join(',')+')'},'aria-hidden':true}),
          h('span',{title:entry.label || undefined},label || t('captureLayerId',{id:entry.id})), label && h('small',null,'#'+entry.id));
      }));
  }

  function CaptureLayers({data, item, frameFile, image, t, download = false}) {
    const available = data.layers || [];
    const boxes = data.visible_objects?.some(row => row.bbox_2d?.xyxy?.length === 4);
    const options = [...(image ? ['rgb'] : []), ...available, ...(image && boxes ? ['boxes'] : [])];
    const [selected, select] = React.useState(options[0]);
    const [record, setRecord] = React.useState(null);
    const [attempt, retry] = React.useState(0);
    const layer = options.includes(selected) ? selected : options[0];
    const source = available.includes(layer) && frameFile ? scopedFile(item.url, frameFile+'.layer-'+layer+'.json') : null;
    React.useEffect(() => {
      if (!source) return;
      const controller = new AbortController();
      fetch(source,{signal:controller.signal})
        .then(response=>{
          if (!response.ok) throw new Error(String(response.status));
          return response.json();
        })
        .then(value=>{if (!controller.signal.aborted) setRecord({source,attempt,value});})
        .catch(()=>{if (!controller.signal.aborted) setRecord({source,attempt,error:true});});
      return ()=>controller.abort();
    }, [source,attempt]);
    if (!options.length) return null;
    const current = record?.source === source && record?.attempt === attempt ? record : null;
    const raw = source && download ? scopedFile(item.url, frameFile+'.raw-'+layer+'.json') : null;
    return h('section',{className:'bfw-capture-layers','aria-label':t('captureLayers')},
      h('nav',{className:'bfw-layer-tabs','aria-label':t('captureLayers')},
        options.map(key=>button(t(titles[key]),()=>select(key),{key,'aria-pressed':key === layer}))),
      h('div',{className:'bfw-layer-origin'},t(layer === 'boxes' ? 'captureDerived' : 'captureRawTruth'),
        source && h('span',null,t('captureLayerDisplay'))),
      source ? current?.value ?
        h(React.Fragment,null,h('div',{className:'bfw-annotation-image'},h('img',{src:current.value.image,alt:t(titles[layer])})),
          h(LayerKey,{layer,record:current.value,t}),
          raw && h(DownloadLink,{href:raw,name:t(titles[layer])+(data.layer_formats?.[layer] || '.npy'),
            label:t('captureDownloadLayer')},t('captureDownloadLayer'))) :
        current?.error ? h('p',{role:'alert'},t('captureLayerFailed'),button(t('retry'),()=>retry(value=>value+1))) :
          h('p',{role:'status',className:'bfw-muted'},t('loading')) :
        h('div',{className:'bfw-annotation-image'},h('img',{src:image,alt:item.title}),
          layer === 'boxes' && h(Overlay,{data,t})));
  }

  return {CaptureLayers, scopedFile};
}
