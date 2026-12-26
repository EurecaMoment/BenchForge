import {historic} from '../../dsh/production/legacy_input.mjs';

import {toolName} from '../../dsh/tools/benchmark/names.mjs';
import {stageName} from '../../dsh/production/stages.mjs';

/** Create helper functions for workbench common state, forms, plans, and table rendering. */
export function createPrimitives({React, PLAN_FIELDS, PLAN_SECTIONS, ui}) {
  const h = React.createElement;
  /** Return status badges with localized text based on business status. */
  function status(value, t) { return h('span', {className: 'bfw-pill ' + (value || 'unknown')}, t(value || 'unknown')); }
  /** Generate workbench action buttons with unified styling and disabled states. */
  function button(label, onClick, props = {}) { return h('button', {type: 'button', className: 'bfw-button', onClick, ...props}, label); }
  /** Use native links for file downloads, preserving keyboard navigation and browser download behavior. */
  function DownloadLink({href, name, label, description, children, primary = false}) {
    const {IconDownloadOutlineRegular} = ui;
    return h('a', {className:'bfw-download', href, download:name, 'aria-label':label,
      'data-primary':primary || undefined},
      h(IconDownloadOutlineRegular, {size:18, 'aria-hidden':true}),
      h('span', null, children || label),
      description && h('small', null, description));
  }
  /** Wrap title and content into a unified workbench card block. */
  function card(title, children) { return h('section', {className: 'bfw-card'}, h('h2', null, title), h('div', {className: 'bfw-body'}, children)); }
  /** Generate a unified empty content or waiting prompt. */
  function empty(text) { return h('div', {className: 'bfw-empty'}, text); }
  /** Display structured read-only content in indented JSON format. */
  function json(value) { return h('pre', {className: 'bfw-json'}, JSON.stringify(value, null, 2)); }
  const PLAN_TECHNICAL=new Set(['id','objective_id','task_id','run_id','scene_id','scene_design_id','object_ids','object_id','source','target','evidence_directory','previous_attempt','selection_path','source_directory','program_path','path','artifact','revision','evidence']);
  /** Prefer preserving existing scene names; otherwise, generate readable English names based on known scene terms and indices. */
  function sceneName(name,index=0) {
    const label=String(name || '');
    if(/\p{Script=Han}/u.test(label))return label;
    const rooms={living_room:'Living Room',living:'Living Room',dining:'Dining Room',storage:'Storage Room',corridor:'Corridor',study:'Study',kitchen:'Kitchen/Dining',office:'Office',garden:'Garden',yard:'Courtyard',plaza:'Plaza',warehouse:'Warehouse'};
    const matched=Object.keys(rooms).find(key=>new RegExp('(?:^|_)'+key+'(?:_|$)').test(label));
    if(!matched)return /^(?:sf_|[a-f0-9]{12,})/.test(label) ? 'Scene '+(index+1) : label.replace(/_/g,' ');
    const version=label.match(/(?:^|_)v(\d+)(?:_|$)/);
    return rooms[matched]+(/probe/.test(label) ? ' · Calibrated version' : /archive/.test(label) ? ' · Archived version' : '')+(version ? ' · Version '+version[1] : '');
  }
  /** Replace scene references in questions with recognizable names. */
  function questionText(text) {
    return String(text || '').replace(new RegExp(String.raw`(?:${historic.scene}${historic.openQuote}([^${historic.closeQuote}]+)${historic.closeQuote}|\bScene "([\w.-]+)")`, 'g'),(match,legacyName,name)=>{
      const label=sceneName(legacyName || name);return label.startsWith('Scene ') ? match : 'Scene "'+label+'"';});
  }
  /** Recursively display plan fields; generate edit controls only for allowed scalar modifications, keeping identity and source fields fixed. */
  function planValue(value, edit, path = [], labels = {}) {
    const key = path[path.length - 1];
    if(key==='template_id') return labels[value] || 'Question Type';
    if(key==='stage') return stageName(value);
    const fixed = ['schema','id','objective_id','template_id','stage','selection_path','selected_scenes','allow_new_scenes'].includes(key);
    const next = fixed ? null : edit;
    if (next && (typeof value === 'number' || (value === null && ['count','seed','target_items','target_scene_count'].includes(key)))) {
      return h('input', {className:'bfw-input bfw-plan-number', type:'number', step:1, min:key === 'seed' ? undefined : 1,
        'aria-label':path.join('.'), 'data-plan-field':path.join('.'), value:value ?? '',
        /** Write numeric edit results back to plan path; empty input corresponds to null value. */
        onChange:(event)=>next(path,event.target.value === '' ? null : Number(event.target.value))});
    }
    if (next && typeof value === 'string') return h('span', {className:'bfw-plan-editable', contentEditable:true,
      suppressContentEditableWarning:true, role:'textbox', 'aria-multiline':true, 'aria-label':path.join('.'),
      'data-plan-field':path.join('.'), /** Write back the body of editable text nodes to the corresponding plan path. */ onInput:(event)=>next(path,event.currentTarget.textContent)}, value);
    if (value === null || value === undefined || value === '') return h('span', {className: 'bfw-muted'}, '—');
    if (typeof value === 'boolean') return value ? 'Yes' : 'No';
    if (Array.isArray(value)) {
      if (!value.length) return h('span', {className: 'bfw-muted'}, 'None');
      if (value.every((row) => row && typeof row === 'object' && !Array.isArray(row))) {
        const keys = [...new Set(value.flatMap((row) => Object.keys(row)))].filter((key)=>!PLAN_TECHNICAL.has(key));
        if (keys.length <= 7 && key!=='designs') return table(keys.map((key) => PLAN_FIELDS[key] || key), value.map((row,index) => keys.map((key) => planValue(row[key],next,[...path,index,key],labels))));
        return h('div', {className: 'bfw-plan-records'}, value.map((row, index) => h('div', {key: index}, planValue(row,next,[...path,index],labels))));
      }
      return h('ul', null, value.map((row, index) => h('li', {key: index}, planValue(row,next,[...path,index],labels))));
    }
    if (typeof value === 'object') return h('dl', {className: 'bfw-plan-fields'}, Object.entries(value).filter(([key])=>!PLAN_TECHNICAL.has(key)).map(([key, child]) =>
      h('div', {key}, h('dt', null, PLAN_FIELDS[key] || key), h('dd', null, planValue(child,next,[...path,key],labels)))));
    if(key==='name')return sceneName(value);
    return String(value).replace(/\b(?:C\d{2}|P\d{3})-T\d{2}\b/g,(id)=>labels[id] || id);
  }
  /** Convert structured plans into Markdown bodies for user readability and modification. */
  function planMarkdown(plan) {
    /** Format plan values by object hierarchy and list structure, replacing known field names with English titles. */
    const format = (value, depth = 0) => Array.isArray(value) ? value.map((row, index) => '- ' + (typeof row === 'object' ? '\n' : '') + format(row, depth + 1)).join('\n')
      : value && typeof value === 'object' ? Object.entries(value).map(([key, child]) => '  '.repeat(depth) + (PLAN_FIELDS[key] || key) + ': ' +
        (typeof child === 'object' && child !== null ? '\n' + format(child, depth + 1) : child === true ? 'Yes' : child === false ? 'No' : child ?? '—')).join('\n') : String(value ?? '—');
    const document = plan.assessment;
    if (typeof plan.user_markdown === 'string') return plan.user_markdown;
    if (!document) return '# ' + (plan.objective || 'Evaluation Plan') + '\n\nExecutive summary\n\n```json\n' + JSON.stringify(plan, null, 2) + '\n```\n';
    return '# ' + document.title + '\n\n' + document.summary + '\n\n' + PLAN_SECTIONS.filter(([key]) => document[key]).map(([key, title]) =>
      '## ' + title + '\n\n' + format(document[key])).join('\n\n') + '\n';
  }
  /** Render supported Markdown syntax into React nodes, restricting link and image address protocols. */
  function planMarkdownView(markdown) {
    /** Parse inline links, images, code, and bold text, accepting only explicitly allowed link address formats. */
    const inline = (value) => value.split(/(!?\[[^\]]*\]\([^\s)]+\)|`[^`]+`|\*\*[^*]+\*\*)/g).map((part,index) => {
      const link = part.match(/^(!?)\[([^\]]*)\]\(([^\s)]+)\)$/);
      if (link && /^(?:https?:\/\/|\/[^/]|\.\.?\/)/i.test(link[3])) return link[1]
        ? h('img',{key:index,src:link[3],alt:link[2],loading:'lazy',style:{maxWidth:'100%'}})
        : h('a',{key:index,href:link[3],target:'_blank',rel:'noreferrer'},link[2]);
      if (part.startsWith('`') && part.endsWith('`')) return h('code',{key:index},part.slice(1,-1));
      if (part.startsWith('**') && part.endsWith('**')) return h('strong',{key:index},part.slice(2,-2));
      return part;
    });
    const rows = String(markdown).replace(/\r\n?/g,'\n').split('\n'), blocks=[];
    let index=0;
    /** Determine if the current line starts an independent Markdown block for paragraph aggregation. */
    const isBlock = (line) => /^(?:#{1,6}\s|```|\s*[-*+]\s|\s*\d+[.)]\s|>\s|\s*$)/.test(line);
    while (index<rows.length) {
      const line=rows[index++];
      if (!line.trim()) continue;
      const heading=line.match(/^(#{1,6})\s+(.+)$/), fence=line.match(/^```([^\s]*)\s*$/);
      if (heading) {blocks.push(h('h'+heading[1].length,{key:blocks.length},inline(heading[2])));continue;}
      if (fence) {
        const code=[];while(index<rows.length && !/^```\s*$/.test(rows[index]))code.push(rows[index++]);index++;
        const content=h('pre',{style:{whiteSpace:'pre-wrap',overflowWrap:'anywhere'}},h('code',null,code.join('\n')));
        blocks.push(fence[1]==='assessment-yaml' ? h('details',{key:blocks.length},h('summary',null,'Executable Plan Data'),content)
          : h('div',{key:blocks.length},content));continue;
      }
      const list=line.match(/^\s*([-*+]|\d+[.)])\s+(.+)$/);
      if (list) {
        const ordered=/^\d/.test(list[1]),items=[list[2]];
        while(index<rows.length) {const next=rows[index].match(/^\s*([-*+]|\d+[.)])\s+(.+)$/);
          if(!next || /^\d/.test(next[1])!==ordered)break;items.push(next[2]);index++;}
        blocks.push(h(ordered?'ol':'ul',{key:blocks.length},items.map((value,item)=>h('li',{key:item},inline(value)))));continue;
      }
      if (/^>\s/.test(line)) {blocks.push(h('blockquote',{key:blocks.length},inline(line.replace(/^>\s/,''))));continue;}
      if (/^\s*(?:---+|\*\*\*+)\s*$/.test(line)) {blocks.push(h('hr',{key:blocks.length}));continue;}
      if (line.includes('|') && index<rows.length && /^\s*\|?\s*:?-{3,}/.test(rows[index])) {
        /** Split Markdown table cells and render inline formatting within them. */
        const cells=(value)=>value.trim().replace(/^\||\|$/g,'').split('|').map(cell=>inline(cell.trim()));
        const headers=cells(line),body=[];index++;
        while(index<rows.length && rows[index].includes('|') && rows[index].trim())body.push(cells(rows[index++]));
        blocks.push(h('div',{key:blocks.length},table(headers,body)));continue;
      }
      const paragraph=[line];while(index<rows.length && !isBlock(rows[index]))paragraph.push(rows[index++]);
      blocks.push(h('p',{key:blocks.length,style:{whiteSpace:'pre-wrap',overflowWrap:'anywhere'}},inline(paragraph.join('\n'))));
    }
    return h('div',{className:'bfw-plan-markdown-view','data-plan-markdown-view':true},blocks);
  }
  /** Generate instructions applying saved plan revisions, requiring reading the original plan and accurately implementing body and structural changes. */
  function planEditInstruction(path) {
    return 'The user edited the Markdown plan. Read the saved revision at '+path+
      '\nRead both the Markdown and the original plan at edit_revision.base_plan. Apply each change. When edit_revision.markdown_normalization=false, explicit YAML edits have already been saved. Preserve assessment, selections, inputs and the complete user_markdown. No new markdown_resolution is required. Only when edit_revision.markdown_normalization=true, synchronize the changes and provide markdown_resolution entries with {path, before, after, instruction}. Use a dotted path relative to assessment, exact old and new values, and quote the new or deleted sentence verbatim in instruction. Keep split and scene selection locked.'+
      '\nSave the request as a JSON file with applies_edit="'+path+'". Submit it with '+toolName('pipeline_plan')+'(request_path=<path to the JSON file>). Old sessions submit according to the planned application method in the preset; repeated applications do not reopen the stage window. Do not re-output the entire large document. Substantive modifications to creation rules must be implemented in task code, execution steps, or evidence inputs. After application, use a new run, reusing artifacts and submitted collections that still comply with the contract.';
  }
  /** Generates a unified table with a horizontal scroll container. */
  function table(headers, rows) {
    return h('div', {className: 'bfw-scroll'}, h('table', {className: 'bfw-table'},
      h('thead', null, h('tr', null, headers.map((text, i) => h('th', {key: i}, text)))),
      h('tbody', null, rows.map((cells, i) => h('tr', {key: i}, cells.map((cell, j) => h('td', {key: j}, cell)))))));
  }
  /** Generate option controls with accessible labels and pass selected values to the caller. */
  function select(label, value, onChange, options) {
    return h('label', {className: 'bfw-label'}, label, h('select', {className: 'bfw-select', 'aria-label': label, value, /** Convert native selection events into option strings. */ onChange: (e) => onChange(e.target.value)},
      options.map(([id, text]) => h('option', {key: id, value: id}, text))));
  }
  return {status, button, DownloadLink, card, empty, json, sceneName, questionText, planValue, planMarkdown,
    planMarkdownView, planEditInstruction, table, select};
}
