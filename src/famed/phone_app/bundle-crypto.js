// Decrypts the famed phone bundle written by src/famed/phone_export.py (ADR-046).
// Runs in the browser and in Node (tests): uses only WebCrypto and DecompressionStream.

export const FORMAT = "famed-phone-v1";

function fromBase64(text) {
  const raw = atob(text);
  const bytes = new Uint8Array(raw.length);
  for (let i = 0; i < raw.length; i += 1) bytes[i] = raw.charCodeAt(i);
  return bytes;
}

export function checkFormat(envelope) {
  if (envelope.format !== FORMAT) throw new Error(`Unsupported bundle format: ${envelope.format}`);
}

export async function deriveKey(passphrase, envelope) {
  checkFormat(envelope);
  const material = await crypto.subtle.importKey(
    "raw",
    new TextEncoder().encode(passphrase),
    "PBKDF2",
    false,
    ["deriveKey"],
  );
  return crypto.subtle.deriveKey(
    {
      name: "PBKDF2",
      hash: "SHA-256",
      salt: fromBase64(envelope.kdf.salt),
      iterations: envelope.kdf.iterations,
    },
    material,
    { name: "AES-GCM", length: 256 },
    false,
    ["decrypt"],
  );
}

// Rejects (OperationError) when the key does not match the bundle.
export async function decryptBundle(key, envelope) {
  checkFormat(envelope);
  const compressed = await crypto.subtle.decrypt(
    {
      name: "AES-GCM",
      iv: fromBase64(envelope.cipher.iv),
      additionalData: new TextEncoder().encode(FORMAT),
    },
    key,
    fromBase64(envelope.ciphertext),
  );
  const stream = new Blob([compressed]).stream().pipeThrough(new DecompressionStream("gzip"));
  return JSON.parse(await new Response(stream).text());
}
