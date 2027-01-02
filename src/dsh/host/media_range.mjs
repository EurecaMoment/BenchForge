/** Parse the single byte range supported by every workbench media route. */
export function mediaRange(value, size) {
  if (value === null) return {start: 0, end: size - 1, status: 200};
  const match = /^bytes=(\d*)-(\d*)$/.exec(value);
  if (!match || !match[1] && !match[2]) return null;
  const start = match[1] ? Number(match[1]) : Math.max(0, size - Number(match[2]));
  const end = match[1] && match[2] ? Math.min(Number(match[2]), size - 1) : size - 1;
  if (!Number.isSafeInteger(start) || !Number.isSafeInteger(end) || start < 0 || start > end || start >= size)
    return null;
  return {start, end, status: 206};
}

export function rangeFailure(headers, size) {
  headers.set('content-range', 'bytes */' + size);
  return new Response(null, {status: 416, headers});
}
