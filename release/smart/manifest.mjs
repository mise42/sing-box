import { createHash, createPrivateKey, createPublicKey, generateKeyPairSync, sign, verify } from 'node:crypto';
import { readFileSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';

const platforms = ['linux-arm64', 'linux-x64', 'darwin-arm64'];
const sha256 = bytes => createHash('sha256').update(bytes).digest('hex');
const [mode, dir, version] = process.argv.slice(2);
const local = mode === 'rehearse';

function releaseBase() {
  if (!/^smart-v\d+\.\d+\.\d+$/.test(version)) throw Error('Expected smart-vMAJOR.MINOR.PATCH');
  const url = new URL(process.env.KERNEL_BASE_URL);
  if (url.protocol !== 'https:' || url.username || url.password || url.search || url.hash ||
      !url.pathname.endsWith('/')) throw Error('Expected a direct HTTPS directory ending in /');
  return new URL(`${version}/`, url);
}

function trustedKey() {
  const pem = process.env.KERNEL_PUBLIC_KEY;
  if (!pem?.startsWith('-----BEGIN PUBLIC KEY-----')) throw Error('Missing independent SPKI public key');
  const key = createPublicKey(pem);
  if (key.asymmetricKeyType !== 'ed25519') throw Error('Expected Ed25519');
  return key;
}

async function main() {
  if (!['rehearse', 'sign', 'verify', 'check-origin'].includes(mode) || !dir || !version) {
    throw Error('Usage: manifest.mjs rehearse|sign|verify|check-origin DIR VERSION');
  }
  const base = local ? pathToFileURL(dir + '/') : releaseBase();
  const artifacts = {};
  let sums = '';
  for (const platform of platforms) {
    const name = `sing-box-${platform}`;
    const bytes = readFileSync(join(dir, name));
    if (!bytes.length) throw Error(`Empty ${name}`);
    const hash = sha256(bytes);
    const url = new URL(name, base).href;
    artifacts[platform] = { url, sha256: hash };
    sums += `${hash}  ${name}\n`;
    if (mode === 'check-origin') {
      const response = await fetch(url, { redirect: 'error', signal: AbortSignal.timeout(60_000) });
      if (!response.ok || sha256(new Uint8Array(await response.arrayBuffer())) !== hash) {
        throw Error(`Direct download mismatch: ${name}`);
      }
    }
  }
  if (mode === 'check-origin') return;
  const data = Buffer.from(JSON.stringify({ version, artifacts }) + '\n');
  const manifest = join(dir, 'manifest.json');
  const checksums = join(dir, 'SHA256SUMS');
  const pair = local ? generateKeyPairSync('ed25519') : null;
  const key = local ? pair.publicKey : trustedKey();
  if (mode !== 'verify') {
    if (!local && !process.env.KERNEL_PRIVATE_KEY) throw Error('Missing kernel signing key');
    const secret = local ? pair.privateKey : createPrivateKey(process.env.KERNEL_PRIVATE_KEY);
    if (secret.asymmetricKeyType !== 'ed25519' || !createPublicKey(secret).equals(key)) {
      throw Error('Signing key does not match trusted Ed25519 public key');
    }
    const signature = sign(null, data, secret).toString('base64');
    const payload = data.toString('base64');
    if (local) writeFileSync(join(dir, 'TEST-ONLY.pem'), key.export({ type: 'spki', format: 'pem' }));
    writeFileSync(checksums, sums);
    writeFileSync(manifest, JSON.stringify({ payload, signature }) + '\n');
  }
  // Verify the actual envelope bytes, then bind all three files and URLs to this build.
  const envelope = JSON.parse(readFileSync(manifest));
  const raw = Buffer.from(envelope.payload, 'base64');
  const signature = Buffer.from(envelope.signature, 'base64');
  if (!verify(null, raw, key, signature) || !raw.equals(data) || readFileSync(checksums, 'utf8') !== sums) {
    throw Error('Invalid signature, payload or checksums');
  }
  console.log(`${mode}: ${version}, SPKI DER SHA256 ${sha256(key.export({ type: 'spki', format: 'der' }))}`);
}

main().catch(error => {
  console.error(error.message);
  process.exitCode = 1;
});
