// Stream only the requested byte range. A disconnected browser ends this body cleanly.
export function fileResponseBody(handle, start, end, signal) {
  let position = start;
  let closed = false;
  let onAbort;
  function close() {
    if (closed) return;
    closed = true;
    signal.removeEventListener('abort', onAbort);
    return handle.close();
  }
  return new ReadableStream({
    start(controller) {
      onAbort = () => {
        if (closed) return;
        controller.close();
        close()?.catch(error => console.error('Closing cancelled media file failed', error));
      };
      signal.addEventListener('abort', onAbort, {once: true});
      if (signal.aborted) onAbort();
    },
    async pull(controller) {
      try {
        const buffer = Buffer.allocUnsafe(Math.min(65536, end - position + 1));
        const {bytesRead} = await handle.read(buffer, 0, buffer.length, position);
        if (closed) return;
        if (bytesRead === 0) throw new Error('Media file ended before the requested range');
        controller.enqueue(buffer.subarray(0, bytesRead));
        position += bytesRead;
        if (position > end) {
          controller.close();
          await close();
        }
      } catch (error) {
        if (closed) return;
        controller.error(error);
        await close();
      }
    },
    cancel: close,
  });
}
