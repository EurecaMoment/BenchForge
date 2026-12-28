// Stable response families shared by the service, with room for its evidence
// and operation-specific fields. Do not require fields an endpoint omits.
import {DEFAULT_REPORT_MAX_CHARS,projectReport,ReportSelectionError} from './report_view.mjs';
import {preflightOverview} from './preflight_overview.mjs';
/** Serialize structured tool results into model-readable text. */
const textRender=(_args,value)=>[{type:'text',text:JSON.stringify(value)}];
/** Establish a lenient output structure and unified text renderer for object-shaped tool results. */
const object=(properties)=>({schema:{type:'object',additionalProperties:true,properties},render:textRender});
const string={type:'string',required:true};

/** Preserve admission status and artifact paths at the top level; large diagnostics provide explicit pagination entries without duplicating geometry previews. */
export function renderPreflight(args,value,maxChars=DEFAULT_REPORT_MAX_CHARS) {
  const {geometry_preview,checked,...diagnostics}=value;
  const selection=args.json_pointer==='/' && !Object.hasOwn(value,'')
    ? {...args,json_pointer:''} : args;
  let projected,selectionError;
  try {
    // Explicit pointers address the original report, including large fields
    // omitted from the default summary.
    projected=projectReport(selection.json_pointer ? value : diagnostics,selection,maxChars);
  } catch(error) {
    if(!(error instanceof ReportSelectionError))throw error;
    selectionError={json_pointer:args.json_pointer??'',detail:error.message.slice(0,700)};
    maxChars-=JSON.stringify({selection_error:selectionError}).length;
    projected=projectReport(diagnostics,{},maxChars);
  }
  const {schema,passed,status,report_path,program_snapshot_path}=diagnostics;
  const overview=projected.report_view && (!selection.json_pointer || selectionError);
  let rendered=projected;
  if(overview) {
    rendered=Array.isArray(diagnostics.issues)
      ? preflightOverview(diagnostics,projected.report_view,maxChars)
      : {...projected.data,schema,passed,status,report_path,program_snapshot_path,report_view:projected.report_view};
  }
  if(selectionError)rendered={...rendered,selection_error:selectionError};
  return textRender(args,rendered);
}

/** Evidence data maintains a single-layer data wrapper, with reading status and image attachment metadata always remaining at the top level. */
export function renderEvidence(args,value,maxChars=DEFAULT_REPORT_MAX_CHARS) {
  const {image,...result}=value;
  if(value.data!==undefined) {
    const projected=projectReport(value.data,args,maxChars);
    if(projected?.report_view)Object.assign(result,{data:projected.data,report_view:projected.report_view});
  }
  return [{type:'text',text:JSON.stringify(result)},...(image?[{type:'image',attachment:image}]:[])];
}

export const objectOutput=object({});
export const preflightOutput = {
  ...object({
    schema: string, passed: {type:'boolean', required:true}, status: string,
    report_path: string, program_snapshot_path: string,
    issues: {type:'array', required:true, items:{type:'object', additionalProperties:true}},
    repair_groups: {type:'array', required:true, items:{type:'object', additionalProperties:true}},
    skipped_checks: {type:'array', required:true, items:{type:'object', additionalProperties:true}},
  }),
  /** Preserve full diagnostics and grouping information while omitting saved large-volume geometry previews from model return content. */
  render: renderPreflight,
};
export const runOutput=object({run_id:string,state:string});
export const taskRunOutput=object({run_id:string,task_id:string,state:string});
export const observationOutput=object({run_id:string,state:string,tasks:{type:'array',required:true,items:{type:'object',additionalProperties:true}}});
export const taskOutput=object({task_id:string});
export const cancellationOutput=object({cancel_requested:{type:'boolean',required:true}});
