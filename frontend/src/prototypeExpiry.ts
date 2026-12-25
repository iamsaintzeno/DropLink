export const SAMPLE_DURATION = 120 * 60;
export const SAMPLE_EXPIRY_PARAM = 'previewExpiresAt';

const TRANSFER_KEY = 'droplink-prototype-transfer';
const EXAMPLE_KEY = 'droplink-prototype-example';
const memory = new Map<string, string>();

function read(key: string) {
  try {
    return memory.get(key) ?? localStorage.getItem(key);
  } catch {
    return memory.get(key) ?? null;
  }
}

function write(key: string, value: string) {
  try {
    localStorage.setItem(key, value);
    memory.delete(key);
  } catch {
    memory.set(key, value);
  }
}

function isExpiry(value: unknown): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value > 0;
}

export function readPrototypeTransfer() {
  const value = read(TRANSFER_KEY);
  if (!value) return null;
  try {
    const { expiresAt, showSender } = JSON.parse(value);
    if (isExpiry(expiresAt) && typeof showSender === 'boolean') {
      return { expiresAt, showSender };
    }
  } catch {
    // Ignore malformed prototype data left in browser storage.
  }
  return null;
}

export function activatePrototypeTransfer(duration = SAMPLE_DURATION) {
  const expiresAt = Date.now() + duration * 1000;
  write(TRANSFER_KEY, JSON.stringify({ expiresAt, showSender: true }));
  return expiresAt;
}

export function dismissPrototypeSender() {
  const transfer = readPrototypeTransfer();
  if (transfer)
    write(TRANSFER_KEY, JSON.stringify({ ...transfer, showSender: false }));
}

export function getPrototypeReceiverExpiry(search = '') {
  const shared = new URLSearchParams(search).get(SAMPLE_EXPIRY_PARAM);
  if (shared !== null) {
    const expiresAt = Number(shared);
    // Shared data is for display in the prototype. Live transfers use the API's expires_at.
    return isExpiry(expiresAt) ? expiresAt : 0;
  }

  const transfer = readPrototypeTransfer();
  if (transfer) return transfer.expiresAt;

  const previousExample = Number(read(EXAMPLE_KEY));
  if (isExpiry(previousExample)) return previousExample;
  const expiresAt = Date.now() + SAMPLE_DURATION * 1000;
  write(EXAMPLE_KEY, String(expiresAt));
  return expiresAt;
}
