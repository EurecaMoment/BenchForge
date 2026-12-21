import {createCaptureLayers} from './capture-layers.js';

export function createCaptureEvidence({React, helpers}) {
  const h = React.createElement;
  const {button, empty} = helpers;
  const {CaptureLayers, scopedFile} = createCaptureLayers({React,helpers});

  function valueText(value) {
    if (typeof value === 'number') return Number.isInteger(value) ? String(value) : String(Number(value.toPrecision(7)));
    if (typeof value === 'boolean') return String(value);
    if (Array.isArray(value)) return value.map(valueText).join(' · ');
    return String(value ?? '');
  }

  function Fields({fields}) {
    return h('dl',{className:'bfw-evidence-fields'},fields
      .filter(([,value])=>value !== undefined && value !== null && value !== '')
      .map(([label,value])=>h('div',{key:label},h('dt',null,label),h('dd',null,valueText(value)))));
  }

  function DataTree({value, t, exact = false}) {
    if (Array.isArray(value) && value.every(x=>x == null || typeof x !== 'object')) return h('span',null,exact ? value.map(item=>String(item ?? '')).join(' · ') : valueText(value));
    if (!value || typeof value !== 'object') return h('span',null,exact ? String(value ?? '') : valueText(value));
    return h('dl',{className:'bfw-structured-data'},Object.entries(value).map(([key,item])=>
      h('div',{key},h('dt',null,Array.isArray(value) ? Number(key)+1 : key),
        h('dd',null,item && typeof item === 'object' && Object.keys(item).length > 0 ?
          h('details',null,h('summary',null,t ? t('structuredFields',{count:Object.keys(item).length}) : String(Object.keys(item).length)),h(DataTree,{value:item,t,exact})) :
          h(DataTree,{value:item,t,exact})))));
  }

  function Camera({camera = {}, t}) {
    const K = camera.K || camera.intrinsics?.K;
    return h(React.Fragment,null,
      h(Fields,{fields:[[t('capturePosition'),camera.position || camera.position_world_m],
        [t('captureTarget'),camera.target],[t('captureUp'),camera.up],[t('captureProjection'),camera.projection],
        [t('captureFov'),camera.fov_degrees],[t('captureNativeCamera'),camera.native_camera],
        [t('captureConvention'),camera.convention],[t('captureCalibration'),camera.calibration_source]]}),
      K && h(Matrix,{title:t('captureIntrinsics'),value:K}),
      (camera.T_world_camera_usd || camera.camera_world) &&
        h(Matrix,{title:t('captureExtrinsics'),value:camera.T_world_camera_usd || camera.camera_world,
          description:camera.matrix_layout}));
  }

  function Matrix({title, value, description}) {
    if (!Array.isArray(value) || !value.length) return null;
    const rows = Array.isArray(value[0]) ? value : value.length === 16 ? [0,4,8,12].map(offset=>value.slice(offset,offset+4)) : [value];
    return h('figure',{className:'bfw-evidence-matrix'},h('figcaption',null,title,description && h('small',null,description)),
      h('table',{'aria-label':title},h('tbody',null,rows.map((row,index)=>
        h('tr',{key:index},row.map((entry,column)=>h('td',{key:column},valueText(entry))))))));
  }

  function CaptureObjects({data, t}) {
    const objects=data.visible_objects || [];
    return objects.length ? h('ul',{className:'bfw-observed-objects'},objects.map((obj,index)=>
      h('li',{key:obj.object_id || index},
        h('strong',null,obj.label || obj.object_id),
        h(Fields,{fields:[[t('captureObjectId'),obj.label && obj.object_id],
          [t('captureBBox'),obj.bbox_2d?.xyxy],[t('captureMaskArea'),obj.mask?.area_px],
          [t('captureMedianDepth'),obj.depth_z_median]]})))) :
      empty(t('captureUnavailable'));
  }

  function ObjectState({entities, bodies, t}) {
    const rows = bodies.length ? bodies.map(body=>[body.prim_path || body.id, body]) : Object.entries(entities || {});
    const [id, setId] = React.useState('');
    const [active, value] = rows.find(([key])=>key === id) || rows[0] || [];
    if (!value) return empty(t('captureUnavailable'));
    const name = (key, object) => object.label || key?.split('/').at(-1) || object.id;
    return h(React.Fragment,null,
      h('label',{className:'bfw-evidence-select'},t('captureInspectObject'),
        h('select',{className:'bfw-select',value:active,onChange:event=>setId(event.currentTarget.value)},
          rows.map(([key,object])=>h('option',{key,value:key},name(key,object))))),
      h(Fields,{fields:[[t('captureObjectId'),value.prim_path || active],
        [t('capturePosition'),value.position_world_m],[t('captureOrientation'),value.orientation_xyzw],
        [t('captureLinearVelocity'),value.linear_velocity_world_m_s],[t('captureAngularVelocity'),value.angular_velocity_world_rad_s],
        [t('captureColliders'),value.collision?.paths?.length]]}),
      value.world_transform && h(Matrix,{title:t('captureWorldTransform'),value:value.world_transform,description:value.world_transform_convention}),
      (value.current_center || value.world_aabb) && h('section',{className:'bfw-evidence-derived'},
        h('p',{className:'bfw-layer-origin'},t('captureDerived')),
        h(Fields,{fields:[[t('captureCenter'),value.current_center],
          [t('captureBoundsMin'),value.world_aabb?.min],[t('captureBoundsMax'),value.world_aabb?.max]]})),
      (value.support || typeof value.dynamic === 'boolean') && h('section',{className:'bfw-evidence-derived'},
        h('p',{className:'bfw-layer-origin'},t('captureSceneProperties')),
        h(Fields,{fields:[[t('captureSupport'),value.support?.id || (typeof value.support === 'string' ? value.support : null)],
          [t('captureDynamic'),typeof value.dynamic === 'boolean' ? t(value.dynamic ? 'captureYes' : 'captureNo') : null]]})));
  }

  function SensorReading({sensors,name,t}) {
    const readings = sensors?.[name];
    const rows = Object.entries(readings || {});
    const [body, setBody] = React.useState('');
    const [active, reading] = rows.find(([path])=>path === body) || rows[0] || [];
    if (readings == null) return empty(t('captureSensorNotRecorded'));
    if (!rows.length) return empty(t(name === 'contacts' ? 'captureSensorNoReport' : 'captureUnavailable'));
    return h(React.Fragment,null,
      h('label',{className:'bfw-evidence-select'},t('captureInspectObject'),
        h('select',{className:'bfw-select',value:active,onChange:event=>setBody(event.currentTarget.value)},
          rows.map(([path])=>h('option',{key:path,value:path},path.split('/').at(-1))))),
      name === 'imu' ? h(Fields,{fields:[
        [t('captureSpecificForce'),reading.specific_force_body_m_s2],
        [t('captureBodyAngularVelocity'),reading.angular_velocity_body_rad_s],
        [t('captureOrientation'),reading.orientation_world_xyzw],
        [t('captureSensorModel'),sensors.imu_model === 'ideal_body_frame_specific_force' ?
          t('captureImuModelIdeal') : sensors.imu_model]]}) :
        h(React.Fragment,null,
          h(Fields,{fields:[[t('captureSensorModel'),sensors.contact_model === 'ovphysx_cpu_last_tick' ?
            t('captureContactModelPhysx') : sensors.contact_model]]}),
          reading.length ? h('ul',{className:'bfw-observed-objects bfw-contact-points',
            'aria-label':t('captureContactCount',{count:reading.length})},reading.map((contact,index)=>
          h('li',{key:index},h('strong',null,contact.other_prim_path?.split('/').at(-1)),
            h(Fields,{fields:[[t('captureContactPosition'),contact.position_world_m],
              [t('captureContactNormal'),contact.normal_world],[t('captureContactForce'),contact.normal_force_n],
              [t('captureContactSeparation'),contact.separation_m]]})))) : empty(t('captureSensorNoReport'))));
  }

  function CaptureFields({data,t,bodies=[],trajectory=false}) {
    const [selected, select] = React.useState('camera');
    const size=data.image_size;
    const width = Array.isArray(size) ? size[0] : size?.width;
    const height = Array.isArray(size) ? size[1] : size?.height;
    const resolution = width > 0 && height > 0 ? width+' × '+height : '';
    const camera=data.camera;
    const objects=data.visible_objects;
    const sensors=data.sensors;
    const groups = [
      {key:'camera', title:t('captureCamera'), origin:t('captureRawTruth'), summary:resolution,
        body:camera && typeof camera === 'object' ? h(Camera,{camera,t}) :
          typeof camera === 'string' && camera ? h('p',null,camera) : empty(t('captureUnavailable'))},
      {key:'objects', title:t('captureLayerBoxes'), origin:t('captureDerived'),
        summary:Array.isArray(objects) ? t('captureObjectCount',{count:objects.length}) : '',
        body:h(React.Fragment,null,
          h(Fields,{fields:[[t('captureFrame'),data.frame_id],[t('captureScene'),data.scene_revision]]}),
          h(CaptureObjects,{data,t}))},
      {key:'sensors', title:t('captureSensors'), summary:data.depth_kind ? t('captureRgbDepth') : resolution ? 'RGB' : '',
        body:h(React.Fragment,null,
          h(Fields,{fields:[[t('captureResolution'),resolution],[t('captureDepthType'),data.depth_kind],
            [t('captureDepthUnit'),data.depth_unit],[t('captureAnnotation'),data.annotation_backend],
            [t('captureRenderer'),data.render_settings?.renderer],[t('captureSamples'),data.render_settings?.samples_per_pixel ?? data.render_settings?.spp ?? data.render_settings?.rt_subframes]]}),
          !trajectory && sensors && h(DataTree,{value:sensors,t}),
          !resolution && !sensors && !data.depth_kind && empty(t('captureUnavailable')))},
    ];
    const count = bodies.length || Object.keys(data.objects_3d || {}).length;
    if (count) groups.splice(1,0,{
      key:'bodies', title:t('captureObjectState'), origin:t('captureRawTruth'), summary:t('captureObjectCount',{count}),
      body:h(ObjectState,{entities:data.objects_3d,bodies,t}),
    });
    if (trajectory) {
      groups.push({key:'contacts',title:t('captureContacts'),origin:t('captureRawTruth'),
        body:h(SensorReading,{sensors,name:'contacts',t})});
      groups.push({key:'imu',title:t('captureIdealImu'),origin:t('captureDerived'),
        body:h(SensorReading,{sensors,name:'imu',t})});
    }
    const active = groups.find(group => group.key === selected) || groups[0];
    return h('div',{className:'bfw-capture-data'},
      h('nav',{className:'bfw-annotation-navigation','aria-label':t('captureViewAnnotation')},
        groups.map(({key,title})=>button(title,()=>select(key),{key,'aria-pressed':key === active.key}))),
      h('section',{className:'bfw-annotation-section','aria-label':active.title},
        (active.origin || active.summary) && h('p',{className:'bfw-layer-origin'},active.origin,
          active.origin && active.summary && ' · ',active.summary), active.body));
  }

  function captureTime(data,t) {
    if (data.capture_type !== 'trajectory') return t('captureSnapshot');
    return Number.isFinite(data.timestamp_sim) ?
      t('captureClock',{seconds:valueText(data.timestamp_sim),step:data.step_id ?? '—'}) : t('captureMissingTime');
  }

  function CaptureView({item,preview,t}) {
    const image = item.image_url || (item.kind === 'image' ? item.url : null);
    const title = item.title;
    return h('article',{className:'bfw-capture-card bfw-observed-frame'},
      image && h('button',{type:'button',className:'bfw-preview-open',onClick:()=>preview({...item,url:image,kind:'image'}),'aria-label':t('preview')+' '+title},
        h('img',{src:image,loading:'lazy',alt:title})),
      h('header',null,h('strong',null,title)),
      item.kind === 'json' && h('footer',null,button(t('captureViewAnnotation'),()=>preview(item),{
        className:'bfw-button','aria-label':t('captureViewAnnotation')+' · '+title,
      })));
  }

  function SensorPointPreview({value, t}) {
    const x = value.columns.findIndex(column=>column.name === 'x_m');
    const y = value.columns.findIndex(column=>column.name === 'y_m');
    const z = value.columns.findIndex(column=>column.name === 'z_m');
    const rgb = ['r','g','b'].map(channel=>value.columns.findIndex(column=>column.name === channel+'_uint8'));
    const bounds = value.rows.reduce((current,row)=>[
      Math.min(current[0],row[x]),Math.max(current[1],row[x]),Math.min(current[2],row[y]),Math.max(current[3],row[y]),
    ],[Infinity,-Infinity,Infinity,-Infinity]);
    const [minX,maxX,minY,maxY] = bounds;
    const scale = Math.max(maxX-minX,maxY-minY,1e-9);
    return h('figure',{className:'bfw-evidence-matrix'},
      h('figcaption',null,t('capturePointXy'), ' · ', t('captureSensorPreviewCount',{shown:value.rows.length,total:value.row_count})),
      h('svg',{viewBox:'0 0 320 280',width:'100%',role:'img','aria-label':t('capturePointXy')},
        h('rect',{x:30,y:15,width:250,height:230,fill:'none',stroke:'currentColor',strokeOpacity:.35}),
        value.rows.map((row,index)=>h('circle',{key:index,cx:30+(row[x]-minX)/scale*225,cy:15+(row[y]-minY)/scale*225,
          r:2,fill:rgb.every(i=>i>=0) ? 'rgb('+rgb.map(i=>row[i]).join(',')+')' : 'currentColor',
          opacity:.65},h('title',null,[x,y,z].map(i=>valueText(row[i])).join(', ')+' m'))),
        h('text',{x:30,y:265,fill:'currentColor',fontSize:11},'X '+valueText(minX)+' … '+valueText(maxX)+' m'),
        h('text',{x:170,y:265,fill:'currentColor',fontSize:11},'Y '+valueText(minY)+' … '+valueText(maxY)+' m')));
  }

  function PublishedSensorPreview({item,bundles,physicsTick,t}) {
    const [choice,select] = React.useState(null);
    const [record,setRecord] = React.useState(null);
    const selected = choice?.bundle ?? bundles.findIndex(bundle=>bundle.time_index.some(index=>index.physics_tick === physicsTick));
    const bundleIndex = selected < 0 ? 0 : selected;
    const bundle = bundles[bundleIndex];
    const matchingTick = bundle.time_index.findIndex(index=>index.physics_tick === physicsTick);
    const sampleIndex = choice?.tick === physicsTick && choice.sample !== undefined
      ? choice.sample : Math.max(0,matchingTick);
    const source = scopedFile(item.url,item.file.replace('episode.json','sensor_'+bundleIndex+'_'+sampleIndex+'.json'));
    React.useEffect(()=>{
      const controller = new AbortController();
      fetch(source,{signal:controller.signal}).then(response=>{
        if (!response.ok) throw new Error(String(response.status));
        return response.json();
      }).then(value=>{
        if (!controller.signal.aborted) setRecord({source,value});
      }).catch(()=>{
        if (!controller.signal.aborted) setRecord({source,error:true});
      });
      return ()=>controller.abort();
    },[source]);
    const current = record?.source === source ? record : null;
    const value = current?.value;
    const labels = {imu:'captureIdealImu',contact:'captureContacts',rgbd_point_cloud:'captureRgbdPoints'};
    return h('section',{className:'bfw-annotation-section'},
      h('h4',null,t('capturePublishedSensors')),
      h('label',{className:'bfw-evidence-select'},t('captureSensors'),
        h('select',{className:'bfw-select',value:bundleIndex,onChange:event=>select({bundle:Number(event.currentTarget.value)})},
          bundles.map((entry,index)=>h('option',{value:index,key:index},
            t(labels[entry.sensor])+(entry.time_index.length === 1 ? ' · '+entry.time_index[0].physics_tick : ''))))),
      h('label',{className:'bfw-evidence-select'},t('captureTimeSelect'),
        h('input',{type:'range',min:0,max:bundle.time_index.length-1,value:sampleIndex,
          'aria-valuetext':t('captureClock',{seconds:valueText(bundle.time_index[sampleIndex].timestamp_s),
            step:bundle.time_index[sampleIndex].physics_tick}),
          onChange:event=>select({bundle:bundleIndex,tick:physicsTick,sample:Number(event.currentTarget.value)})})),
      h(Fields,{fields:[[t('captureTimeSelect'),t('captureClock',{seconds:valueText(bundle.time_index[sampleIndex].timestamp_s),
        step:bundle.time_index[sampleIndex].physics_tick})],[t('captureSensorModel'),bundle.source_kind]]}),
      current?.error ? h('p',{role:'alert'},t('captureLayerFailed')) :
        !value ? h('p',{role:'status'},t('loading')) :
          value.sensor === 'rgbd_point_cloud' && value.rows.length ? h(SensorPointPreview,{value,t}) :
            !value.rows.length ? empty(value.status === 'empty' ? t('captureSensorNoReport') : t('captureSensorNotRecorded')) :
              h('figure',{className:'bfw-evidence-matrix'},
                h('figcaption',null,t('captureSensorPreviewCount',{shown:value.rows.length,total:value.row_count})),
                h('table',null,
                  h('thead',null,h('tr',null,value.columns.map(({name,unit})=>h('th',{key:name,scope:'col'},name+' ('+unit+')')))),
                  h('tbody',null,value.rows.map((row,index)=>h('tr',{key:index},
                    row.map((entry,i)=>h('td',{key:i},
                      ['body_id','other_body_id'].includes(value.columns[i].name) ? value.object_labels[entry] : valueText(entry)))))))));
  }

  function TrajectoryDetails({item,data,t}) {
    const [index,select]=React.useState(0);
    const samples = Array.isArray(data?.samples) ? data.samples : [];
    const selected = Math.min(index, Math.max(0, samples.length - 1));
    const sample=samples[selected];
    const timepoints = samples.flatMap((row, i)=>Number.isFinite(row.timestamp_sim) ? [[row,i]] : []);
    const clock = (row, i) => Number.isFinite(row.timestamp_sim) ?
      t('captureClock',{seconds:valueText(row.timestamp_sim),step:row.step ?? '—'}) :
      t('captureNoTimestamp',{number:i+1});
    const registered=item.file?.startsWith('registered_trajectories/');
    const frameIndex = sample?.frame_index ?? selected;
    const frameFile=registered && sample ? item.file.replace('episode.json','frame_'+frameIndex) : null;
    const frame=frameFile && sample.has_rgb !== false ? scopedFile(item.url,frameFile+'.png') : null;
    const hasLayers=Boolean(frame || sample?.layers?.length);
    return h('div',{className:'bfw-trajectory-details'},
      h('p',{className:'bfw-muted'},t('captureTrajectoryCount',{count:samples.length,dt:valueText(data.dt) || '—'})),
      !samples.length && empty(t('captureUnavailable')),
      sample && h(React.Fragment,null,
        h('div',{className:'bfw-trajectory-controls'},
          button(t('capturePreviousSample'),()=>select(selected-1),{disabled:selected === 0}),
          h('label',{className:'bfw-trajectory-picker'},t('captureTimeSelect'),
            h('select',{className:'bfw-select',value:selected,onChange:event=>select(Number(event.currentTarget.value))},
              samples.map((row,i)=>h('option',{key:i,value:i},clock(row,i))))),
          button(t('captureNextSample'),()=>select(selected+1),{disabled:selected === samples.length-1})),
        timepoints.length > 1 && h('label',{className:'bfw-trajectory-scrub'},
          h('span',null,clock(...timepoints[0]),h('strong',null,clock(sample,selected)),clock(...timepoints.at(-1))),
          h('input',{type:'range',min:0,max:samples.length-1,value:selected,'aria-label':t('captureTimeSelect'),
            'aria-valuetext':clock(sample,selected),onChange:event=>select(Number(event.currentTarget.value))})),
        sample.timestamp_source === 'step_dt' && h('p',{className:'bfw-layer-origin'},t('captureDerivedTime')),
        h('div',{className:'bfw-annotation-layout','data-has-image':hasLayers},
          hasLayers && h(CaptureLayers,{data:{...sample.annotation,layers:sample.layers},item,frameFile,image:frame,t}),
          h(CaptureFields,{data:{...sample.annotation,camera:sample.annotation?.camera || sample.camera,
            sensors:sample.sensors || sample.annotation?.sensors},bodies:sample.bodies,trajectory:true,t})),
        data.public_sensors?.length > 0 && h(PublishedSensorPreview,{item,bundles:data.public_sensors,physicsTick:sample.step,t}),
        data.public_sensor_error && h('p',{role:'alert'},t('captureLayerFailed'))));
  }

  function CaptureGallery({items,preview,t}) {
    const trajectories=items.filter(row=>row.purpose === 'trajectory');
    const annotated = new Set(items.flatMap(row=>row.image_url ? [row.image_url] : []));
    const views=items.filter(row=>row.purpose !== 'trajectory' && row.kind !== 'video' && !annotated.has(row.url)).map((row,index)=>{
      const match=(row.file || '').match(/view[_-](\d+)/);
      return {...row,title:t('workbenchViewNumber',{number:match ? Number(match[1])+1 : index+1})};
    });
    return h(React.Fragment,null,
      views.length > 0 && h('div',{className:'bfw-capture-evidence-grid'},
        views.map(item=>h(CaptureView,{key:item.url,item,preview,t}))),
      trajectories.length > 0 && h('section',{className:'bfw-trajectory-section'},h('h3',null,t('captureTrajectory')),
        trajectories.map(item=>h('article',{key:item.url,className:'bfw-trajectory'},
          h('strong',null,item.title),button(t('captureViewAnnotation'),()=>preview(item),{
            'aria-label':t('captureViewAnnotation')+' · '+item.title,
          })))));
  }

  return {CaptureGallery,CaptureFields,CaptureLayers,DataTree,TrajectoryDetails,captureTime};
}
