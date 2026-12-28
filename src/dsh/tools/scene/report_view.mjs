// Reserve space for result metadata and pagination guidance within the native 8192-character truncation threshold.
export const DEFAULT_REPORT_MAX_CHARS=6000;
export const reportViewParameters={
  json_pointer:{type:'string',description:'Optional RFC 6901 pointer into the original JSON (evidence: relative to data). Omit or pass an empty string for the whole report. For preflight diagnostics use /issues.'},
  offset:{type:'integer',description:'Zero-based array offset. Use 0 or omit for an object or a single value.'},
  limit:{type:'integer',description:'Array page size, 1..100; default 20. Only applies to arrays.'},
  detail:{type:'boolean',description:'Return the full selected JSON instead of a bounded overview. Original reports are always retained.'},
};

/** Separate presentation parameters from original service requests to avoid forwarding new reading options to strict business interfaces. */
export function splitReportRequest(args) {
  const {json_pointer,offset,limit,detail,...request}=args;
  if(json_pointer!==undefined && (typeof json_pointer!=='string' || json_pointer!==''&&!json_pointer.startsWith('/')))
    throw new Error('json_pointer must be empty or start with /');
  if(offset!==undefined && (!Number.isInteger(offset)||offset<0))throw new Error('offset must be a nonnegative integer');
  if(limit!==undefined && (!Number.isInteger(limit)||limit<1||limit>100))throw new Error('limit must be between 1 and 100');
  return {request,selection:{json_pointer,offset,limit,detail}};
}

/** Escape JSON pointer fragments; slashes and tildes in object names remain precisely queryable. */
const childPointer=(pointer,key)=>pointer+'/'+String(key).replaceAll('~','~0').replaceAll('/','~1');

export class ReportSelectionError extends Error {}

/** Read raw reports only via own properties and preserve the requested field in selection diagnostics. */
function select(value,pointer) {
  if(!pointer)return value;
  let parent='';
  for(const part of pointer.slice(1).split('/')) {
    if(/~(?:[^01]|$)/.test(part))throw new ReportSelectionError('Invalid JSON pointer escape');
    const key=part.replaceAll('~1','/').replaceAll('~0','~');
    const array=Array.isArray(value);
    const object=value!==null && typeof value==='object';
    if(!object || (array && !/^(0|[1-9][0-9]*)$/.test(key)) || !Object.hasOwn(value,key)) {
      const location=parent || '(root)';
      const available=array ? `Array length: ${value.length}`
        : object ? `Available fields: ${Object.keys(value).slice(0,12).map(k=>childPointer(parent,k)).join(', ') || '(none)'}`
        : 'This value has no child fields';
      throw new ReportSelectionError(`JSON pointer does not exist: ${pointer}. Failed at ${location}: ${JSON.stringify(key)}. ${available}`);
    }
    value=value[key];
    parent=childPointer(parent,key);
  }
  return value;
}

/** Provide counts, precise pointers, and limited samples for large fields, explicitly marking omissions and never altering raw evidence. */
function overview(value,pointer,depth=0) {
  if(value===null || typeof value!=='object') {
    return typeof value==='string'&&value.length>700
      ? {json_pointer:pointer,characters:value.length,preview:value.slice(0,700),truncated:true} : value;
  }
  if(Array.isArray(value))return {json_pointer:pointer,total:value.length,
    sample:depth<2?value.slice(0,3).map((row,i)=>overview(row,childPointer(pointer,i),depth+1)):[],
    next_offset:0,complete:value.length===0};
  const keys=Object.keys(value);
  if(depth>=2)return {json_pointer:pointer,keys:keys.slice(0,30),total_keys:keys.length,complete:false};
  return Object.fromEntries(keys.slice(0,30).map(key=>[key,overview(value[key],childPointer(pointer,key),depth+1)]));
}

/** Compress only model presentation: raw tool values, service contracts, and artifacts remain complete, with pagination handled via the same tool. */
export function projectReport(value,args={},maxChars=DEFAULT_REPORT_MAX_CHARS) {
  const {selection}=splitReportRequest(args);
  const pointer=selection.json_pointer || '';
  const selected=select(value,pointer);
  const offset=selection.offset ?? 0,limit=selection.limit ?? 20;
  const array=Array.isArray(selected);
  if(!array && offset>0)throw new Error('A positive offset requires an array json_pointer. Use offset 0 to read this value.');
  const explicit=Boolean(pointer) || (array && (selection.json_pointer!==undefined || selection.offset!==undefined || selection.limit!==undefined));
  if(!explicit && (selection.detail===true || JSON.stringify(selected).length<=maxChars))return selected;
  const page=array?selected.slice(offset,offset+limit):selected;
  const summarized=selection.detail!==true && JSON.stringify(page).length>maxChars;
  let data=summarized?overview(page,pointer):page,returned=array?page.length:0;
  // Sample pointers in pagination must reference absolute indices in the original array, not indices within the current page.
  if(summarized&&array) {
    data=page.map((row,i)=>overview(row,childPointer(pointer,offset+i),1));
    while(data.length>1 && JSON.stringify(data).length>maxChars)data.pop();
    returned=data.length;
  }
  if(summarized && JSON.stringify(data).length>maxChars)
    data={json_pointer:pointer,keys:array?undefined:Object.keys(selected).slice(0,100),total:array?selected.length:undefined,complete:false};
  return {report_view:{json_pointer:pointer,complete:!summarized&&(!array||offset===0&&page.length===selected.length),
    summarized, ...(array?{total:selected.length,offset,returned,
      next_offset:offset+returned<selected.length?offset+returned:null}:{}),
    instruction:'Read json_pointer fields or remaining array pages with this same tool. Overview samples are incomplete; they do not establish acceptance. detail=true retrieves full selected JSON.'},data};
}
