/** Turn the frozen S1 candidate budget into a bounded S3 collection target. */
export function candidateWorkForShard(shard) {
  const supply = shard.candidate_supply || {};
  const pool = shard.candidate_pool || {};
  const required = Number.isSafeInteger(supply.required)
    ? supply.required : Math.max(0, (shard.accepted || 0) + (shard.missing || 0));
  const derivedReserve = Math.max(2, Math.ceil(required * 0.35));
  const primaryLimit = Number.isSafeInteger(supply.primary_candidates)
    ? supply.primary_candidates : required + derivedReserve;
  const fallbackCandidates = Number.isSafeInteger(supply.fallback_candidates)
    ? supply.fallback_candidates : derivedReserve;
  const submitted = Number.isSafeInteger(pool.submitted)
    ? pool.submitted : Math.max(0, shard.accepted || 0);
  const lane = pool.lane === 'fallback' || submitted >= primaryLimit ? 'fallback' : 'primary';
  const candidateLimit = lane === 'fallback' ? primaryLimit + fallbackCandidates : primaryLimit;
  return {
    step: shard.step,
    lane,
    required,
    accepted: Math.max(0, shard.accepted || 0),
    missing: Math.max(0, shard.missing || 0),
    submitted_candidates: submitted,
    primary_candidate_limit: primaryLimit,
    fallback_candidates: fallbackCandidates,
    candidate_limit: candidateLimit,
    target_new_candidates: Math.max(0, candidateLimit - submitted),
    derived_candidate_supply: !Number.isSafeInteger(supply.primary_candidates),
  };
}
