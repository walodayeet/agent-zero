import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const source = readFileSync(new URL('../webui/index.js', import.meta.url), 'utf8');
const start = source.indexOf('export function isLegacyAttachmentDuplicateNotice(');
assert.ok(start >= 0, 'helper is present');
const end = source.indexOf('\n}\n', start) + 3;
const helperSource = source.slice(start, end).replace(/^export /, '');
const context = vm.createContext({});
vm.runInContext(helperSource, context);
const isLegacy = context.isLegacyAttachmentDuplicateNotice;

async function messageResponse(status, body) {
  const response = new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  });
  return { response, data: await response.json() };
}

test('the actual legacy MessageAsync payload (200 + exactly true flag) notifies', async () => {
  const { response, data } = await messageResponse(200, {
    message: 'Duplicate message ignored.',
    context: 'chat-a',
    attachment_verification_unavailable: true,
  });
  assert.equal(isLegacy(response, data), true);
  assert.equal(data.attachment_verification_unavailable, true);
});

test('no notice on conflicts, other successes, or the flag absent/false/string', async () => {
  const cases = [
    [409, { message: 'Duplicate message ignored.', attachment_verification_unavailable: true }],
    [201, { message: 'Duplicate message ignored.', attachment_verification_unavailable: true }],
    [200, { message: 'Duplicate message ignored.' }],
    [200, { message: 'Duplicate message ignored.', attachment_verification_unavailable: false }],
    [200, { message: 'Duplicate message ignored.', attachment_verification_unavailable: 'true' }],
    [200, { message: 'Duplicate message ignored.', attachment_verification_unavailable: 1 }],
    [500, { attachment_verification_unavailable: true }],
  ];
  for (const [status, body] of cases) {
    const { response, data } = await messageResponse(status, body);
    assert.equal(isLegacy(response, data), false, `${status} ${JSON.stringify(body)}`);
  }
  assert.equal(isLegacy(null, { attachment_verification_unavailable: true }), false);
  assert.equal(isLegacy(new Response('{}', { status: 200 }), null), false);
});

test('the send path calls the gate and the exact informational copy once', () => {
  const sendStart = source.indexOf('export async function sendMessage(');
  const sendEnd = source.indexOf('globalThis.sendMessage = sendMessage;');
  const send = source.slice(sendStart, sendEnd);
  assert.match(send, /isLegacyAttachmentDuplicateNotice\(response, jsonResponse\)/);
  assert.match(send, /Duplicate message ignored\. This older message has no file fingerprint, so attachment contents couldn’t be compared\./);
  assert.match(send, /justToast\(/);
  assert.equal((send.match(/Duplicate message ignored/g) || []).length, 1, 'one call site');
});
