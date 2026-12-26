/** Join visible text blocks and trim surrounding whitespace. */
export const visible = message => (message?.content || []).filter(block => block.type === 'text').map(block => block.text).join('\n').trim();
/** Ignore malformed event JSON during projection. */
export const parse = text => {try {return JSON.parse(text);} catch {return null;}};
/** Merge production changes and retain the S1 review receipt for same-plan repairs. */
export const patch = (state, event, changes) => ({...state,planReview:changes.review?.stage==='S1'?changes.review:state.planReview,
  view:{...state.view, revision:event.seq, lastEventAt:event.time || 0, ...changes}});
