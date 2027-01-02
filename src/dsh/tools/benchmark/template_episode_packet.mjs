import {createCipheriv, createDecipheriv, createHmac, randomBytes} from 'node:crypto';

const algorithm = 'aes-256-gcm';
const validForMs = 2 * 24 * 60 * 60 * 1000;

function key(secret, scope) {
  return createHmac('sha256', secret).update(JSON.stringify([
    'benchforge.template-review-episode/v1', scope.host_id, scope.owner_id,
  ])).digest();
}

export function sealEpisode(packet, secret, scope) {
  const nonce = randomBytes(12);
  const cipher = createCipheriv(algorithm, key(secret, scope), nonce);
  const value = Buffer.from(JSON.stringify({expires: Date.now() + validForMs, packet}));
  const encrypted = Buffer.concat([cipher.update(value), cipher.final()]);
  return Buffer.concat([nonce, cipher.getAuthTag(), encrypted]).toString('base64url');
}

export function openEpisode(token, secret, scope) {
  if (typeof token !== 'string' || token.length > 512 * 1024) throw new Error('Invalid review episode');
  try {
    const data = Buffer.from(token, 'base64url');
    const cipher = createDecipheriv(algorithm, key(secret, scope), data.subarray(0, 12));
    cipher.setAuthTag(data.subarray(12, 28));
    const {expires, packet} = JSON.parse(Buffer.concat([cipher.update(data.subarray(28)), cipher.final()]));
    if (Date.now() >= expires) throw new Error('Expired episode');
    return packet;
  } catch {
    throw new Error('Invalid or expired review episode. For a single assigned delivery review, call benchforge_template_play with token="assigned". For template cases use the current frozen review packet.');
  }
}
