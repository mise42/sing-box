import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { createHash, generateKeyPairSync, verify } from 'node:crypto';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

test('R4 checks the exact payload, pinned key, direct URLs and raw binaries', t => {
  const dir = mkdtempSync(join(tmpdir(), 'smart-test-'));
  t.after(() => rmSync(dir, { recursive: true }));
  const { privateKey, publicKey } = generateKeyPairSync('ed25519');
  const env = {
    KERNEL_PUBLIC_KEY: publicKey.export({ type: 'spki', format: 'pem' }),
    KERNEL_BASE_URL: 'https://example.invalid/kernel/',
  };
  const manifest = join(dir, 'manifest.json');
  const version = 'smart-v0.0.1';
  const platforms = ['linux-arm64', 'linux-x64', 'darwin-arm64'];
  for (const platform of platforms) writeFileSync(join(dir, `sing-box-${platform}`), platform);
  function run(mode, expected, extra = {}) {
    const script = fileURLToPath(new URL('./manifest.mjs', import.meta.url));
    const result = spawnSync(process.execPath, [script, mode, dir, version], { env: { ...env, ...extra } });
    assert.equal(result.status, expected, result.stderr.toString());
  }
  run('sign', 1);
  run('verify', 1);
  run('sign', 0, { KERNEL_PRIVATE_KEY: privateKey.export({ type: 'pkcs8', format: 'pem' }) });
  run('verify', 0);
  const envelope = JSON.parse(readFileSync(manifest));
  const raw = Buffer.from(envelope.payload, 'base64');
  assert(verify(null, raw, publicKey, Buffer.from(envelope.signature, 'base64')));
  const payload = JSON.parse(raw);
  assert.equal(payload.version, version);
  assert.deepEqual(Object.keys(payload.artifacts).sort(), platforms.sort());
  for (const platform of platforms) {
    assert.deepEqual(payload.artifacts[platform], {
      url: `https://example.invalid/kernel/${version}/sing-box-${platform}`,
      sha256: createHash('sha256').update(platform).digest('hex'),
    });
  }
  run('verify', 1, { KERNEL_BASE_URL: 'http://example.invalid/' });
  run('verify', 1, { KERNEL_PUBLIC_KEY: generateKeyPairSync('ed25519').publicKey.export({ type: 'spki', format: 'pem' }) });
  for (const change of [{ signature: undefined }, { signature: '' }, { payload: raw.subarray(0, -1).toString('base64') }]) {
    writeFileSync(manifest, JSON.stringify({ ...envelope, ...change }));
    run('verify', 1);
  }
  writeFileSync(manifest, JSON.stringify(envelope));
  writeFileSync(join(dir, 'sing-box-linux-arm64'), 'changed');
  run('verify', 1);
  run('rehearse', 0);
  run('verify', 1);
});
