import {z} from 'zod';

const reviewStates = ['waiting_user','paused','needs_input','check_failed','elapsed','continued','superseded'];
export const ReviewSnapshot = z.object({
  review_id:z.number().int().positive(), stage:z.string(), artifact:z.string(),
  deadline:z.number(), state:z.enum(reviewStates), continuation_mode:z.enum(['timed','manual','automatic']).optional(), revision:z.number().int().nonnegative().optional(),
});
const pending = new Set(['waiting_user','paused','needs_input','check_failed']);
const released = new Set(['elapsed','continued']);
const gateStates = new Set(['planned','running','incomplete',...pending]);

/** Only domain receipts supply state; a local clock never releases a review. */
/** Merge and validate stage review snapshots, retaining only known states and valid identifier and version fields. */
export function reviewSnapshot(receipt, previous) {
  if (!receipt || ![...pending,...released,'superseded'].includes(receipt.state)) return null;
  const candidate = {...previous,...receipt,
    review_id:receipt.review_id ?? previous?.review_id,
    artifact:receipt.artifact || previous?.artifact};
  if (receipt.revision === undefined) delete candidate.revision;
  const parsed = ReviewSnapshot.safeParse(candidate);
  return parsed.success ? parsed.data : null;
}

/** Wrap the valid review snapshot as a notification source and save the previous review identifier. */
export function reviewNotice(receipt, previous) {
  const review = reviewSnapshot(receipt, previous);
  return review ? {review, previousReviewId:previous?.review_id} : {};
}

/** Determine if the notification still corresponds to the current review, rejecting overwrites of new states by older reviews or lower versions. */
export function currentReviewSnapshot(current, review, {previousReviewId, allowNewReview=false}={}) {
  if (!current) return allowNewReview;
  if (current.review_id !== review.review_id)
    return current.review_id === previousReviewId ||
      allowNewReview && review.review_id > current.review_id && review.state !== 'superseded';
  return current.revision === undefined ||
    review.revision !== undefined && review.revision >= current.revision;
}

/** Merge only still-valid review notifications into the current view and synchronize gate-related production state. */
export function reviewChanges(view, source) {
  const current = view.review, parsed = ReviewSnapshot.safeParse(source?.review);
  if (!current || !parsed.success) return {};
  const review = parsed.data;
  if (!currentReviewSnapshot(current,review,source)) return {};
  const state = gateStates.has(view.state) && (pending.has(review.state) || released.has(review.state))
    ? released.has(review.state) ? 'running' : review.state : view.state;
  return {review, state};
}
