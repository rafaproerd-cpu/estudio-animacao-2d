const DB_NAME = "estudio-2d-media";
const STORE_NAME = "audio";
const DB_VERSION = 1;
const AUDIO_PREFIX = "idb-audio:";

function openAudioDatabase(): Promise<IDBDatabase> {
  return new Promise((resolve, reject) => {
    if (typeof indexedDB === "undefined") {
      reject(new Error("O armazenamento de mídia do navegador não está disponível."));
      return;
    }
    const request = indexedDB.open(DB_NAME, DB_VERSION);
    request.onupgradeneeded = () => {
      const database = request.result;
      if (!database.objectStoreNames.contains(STORE_NAME)) {
        database.createObjectStore(STORE_NAME);
      }
    };
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error || new Error("Não foi possível abrir o armazenamento de áudio."));
    request.onblocked = () => reject(new Error("O armazenamento de áudio está ocupado por outra aba do Estúdio."));
  });
}

export function isBrowserAudioReference(uri: string): boolean {
  return uri.startsWith(AUDIO_PREFIX);
}

export async function storeBrowserAudio(blob: Blob): Promise<string> {
  const database = await openAudioDatabase();
  const id = `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;
  try {
    await new Promise<void>((resolve, reject) => {
      const transaction = database.transaction(STORE_NAME, "readwrite");
      transaction.objectStore(STORE_NAME).put(blob, id);
      transaction.oncomplete = () => resolve();
      transaction.onerror = () => reject(transaction.error || new Error("Não foi possível salvar o áudio no navegador."));
      transaction.onabort = () => reject(transaction.error || new Error("O navegador cancelou o salvamento do áudio."));
    });
    return AUDIO_PREFIX + id;
  } finally {
    database.close();
  }
}

export async function getBrowserAudioObjectUrl(uri: string): Promise<string> {
  if (!isBrowserAudioReference(uri)) return uri;
  const database = await openAudioDatabase();
  try {
    const blob = await new Promise<Blob>((resolve, reject) => {
      const request = database.transaction(STORE_NAME, "readonly").objectStore(STORE_NAME).get(uri.slice(AUDIO_PREFIX.length));
      request.onsuccess = () => request.result instanceof Blob
        ? resolve(request.result)
        : reject(new Error("Este áudio não foi encontrado no armazenamento do navegador. Selecione ou gere o áudio novamente."));
      request.onerror = () => reject(request.error || new Error("Não foi possível recuperar o áudio salvo."));
    });
    return URL.createObjectURL(blob);
  } finally {
    database.close();
  }
}

export async function deleteBrowserAudio(uri: string): Promise<void> {
  if (!isBrowserAudioReference(uri)) return;
  const database = await openAudioDatabase();
  try {
    await new Promise<void>((resolve, reject) => {
      const transaction = database.transaction(STORE_NAME, "readwrite");
      transaction.objectStore(STORE_NAME).delete(uri.slice(AUDIO_PREFIX.length));
      transaction.oncomplete = () => resolve();
      transaction.onerror = () => reject(transaction.error || new Error("Não foi possível liberar o áudio salvo."));
      transaction.onabort = () => reject(transaction.error || new Error("O navegador cancelou a remoção do áudio."));
    });
  } finally {
    database.close();
  }
}
