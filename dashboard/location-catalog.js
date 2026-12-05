(function exposeLocationCatalog(global) {
  'use strict';

  const DB_NAME = 'job_beeper_filter_catalogs_v1';
  const STORE_NAME = 'catalogs';
  const CACHE_KEY = 'job_beeper_location_filter_catalog_v2';
  const INVALIDATION_KEY = `${CACHE_KEY}_changed`;
  const TTL_MS = 5 * 60 * 1000;
  const scope = () => `${CACHE_KEY}_${new URL('/api', global.location.origin).origin}`;
  const levelOrder = { country: 0, state: 1, city: 2 };
  let catalog = null;
  let rawLocations = null;
  let savedAt = 0;
  let generation = 0;
  let bootstrapPromise = null;
  let refreshPromise = null;
  let refreshController = null;

  function normalize(value) {
    return String(value || '').normalize('NFKC').toLocaleLowerCase()
      .replace(/[^\p{L}\p{N}+#]+/gu, ' ').trim().replace(/\s+/g, ' ');
  }

  function compareText(first, second) {
    return first < second ? -1 : first > second ? 1 : 0;
  }

  function buildCatalog(values) {
    const seen = new Set();
    const items = [];
    for (const raw of values) {
      const path = String(raw || '').trim();
      if (!path || seen.has(path)) continue;
      seen.add(path);
      const components = path.split(',').map(value => value.trim()).filter(Boolean);
      const label = components[0] || path;
      items.push({
        id: path, parent_id: components.length > 1 ? components.slice(1).join(', ') : null, label, path,
        level: components.length <= 1 ? 'country' : components.length === 2 ? 'state' : 'city',
        has_children: false,
        normalizedLabel: normalize(label),
        normalizedPath: normalize(path),
        components: components.map(normalize),
        tokens: [...new Set(normalize(path).split(' '))],
      });
    }
    items.sort((a, b) => levelOrder[a.level] - levelOrder[b.level]
      || compareText(a.normalizedLabel, b.normalizedLabel)
      || compareText(a.normalizedPath, b.normalizedPath));
    const children = new Map();
    for (const item of items) {
      if (!item.parent_id) continue;
      if (!children.has(item.parent_id)) children.set(item.parent_id, []);
      children.get(item.parent_id).push(item);
    }
    for (const item of items) item.has_children = children.has(item.id);
    const prefix2 = new Map();
    const prefix3 = new Map();
    items.forEach((item, index) => {
      const keys2 = new Set();
      const keys3 = new Set();
      for (const part of item.components) {
        if (part.length >= 2) keys2.add(part.slice(0, 2));
        if (part.length >= 3) keys3.add(part.slice(0, 3));
      }
      for (const [map, keys] of [[prefix2, keys2], [prefix3, keys3]]) {
        for (const key of keys) {
          if (!map.has(key)) map.set(key, []);
          map.get(key).push(index);
        }
      }
    });
    return { items, children, prefix2, prefix3 };
  }

  function openDb() {
    if (!global.indexedDB) return Promise.resolve(null);
    return new Promise(resolve => {
      try {
        const request = global.indexedDB.open(DB_NAME, 1);
        request.onupgradeneeded = () => {
          if (!request.result.objectStoreNames.contains(STORE_NAME)) {
            request.result.createObjectStore(STORE_NAME, { keyPath: 'scope' });
          }
        };
        request.onsuccess = () => resolve(request.result);
        request.onerror = request.onblocked = () => resolve(null);
      } catch { resolve(null); }
    });
  }

  async function readPersisted() {
    const db = await openDb();
    if (!db) return null;
    return new Promise(resolve => {
      try {
        const request = db.transaction(STORE_NAME, 'readonly').objectStore(STORE_NAME).get(scope());
        request.onsuccess = () => resolve(request.result || null);
        request.onerror = () => resolve(null);
      } catch { resolve(null); }
      finally { db.close(); }
    });
  }

  async function writePersisted(locations, countries, timestamp) {
    const db = await openDb();
    if (!db) return;
    await new Promise(resolve => {
      try {
        const transaction = db.transaction(STORE_NAME, 'readwrite');
        transaction.objectStore(STORE_NAME).put({ scope: scope(), locations, countries, savedAt: timestamp });
        transaction.oncomplete = transaction.onerror = transaction.onabort = () => resolve();
      } catch { resolve(); }
      finally { db.close(); }
    });
  }

  async function deletePersisted() {
    const db = await openDb();
    if (!db) return;
    await new Promise(resolve => {
      try {
        const transaction = db.transaction(STORE_NAME, 'readwrite');
        transaction.objectStore(STORE_NAME).delete(scope());
        transaction.oncomplete = transaction.onerror = transaction.onabort = () => resolve();
      } catch { resolve(); }
      finally { db.close(); }
    });
  }

  function seed(locations, timestamp = Date.now()) {
    if (!Array.isArray(locations)) return;
    const nextTimestamp = Number(timestamp) || Date.now();
    if (catalog && savedAt > nextTimestamp) return;
    if (rawLocations && savedAt > nextTimestamp) return;
    rawLocations = [...new Set(locations.map(value => String(value || '').trim()).filter(Boolean))];
    catalog = null;
    savedAt = nextTimestamp;
  }

  function getCatalog() {
    if (!catalog && rawLocations) catalog = buildCatalog(rawLocations);
    return catalog;
  }

  function refresh(client) {
    if (refreshPromise) return refreshPromise;
    const requestGeneration = generation;
    const controller = typeof AbortController === 'function' ? new AbortController() : null;
    refreshController = controller;
    const task = (async () => {
      const response = await client.request('/job-locations?all=true', {
        cache: 'no-store', ...(controller ? { signal: controller.signal } : {}),
      });
      if (!response.ok) throw new Error('Location catalog unavailable');
      const data = await response.json();
      if (!Array.isArray(data?.locations)) throw new Error('Invalid location catalog');
      if (requestGeneration !== generation) return catalog;
      seed(data.locations);
      const countries = Array.isArray(data.countries) ? data.countries : [];
      await writePersisted(data.locations, countries, savedAt);
      return getCatalog();
    })();
    refreshPromise = task.finally(() => {
      if (requestGeneration === generation && refreshPromise) {
        refreshPromise = null;
        refreshController = null;
      }
    });
    return refreshPromise;
  }

  async function load(client, { force = false } = {}) {
    if (!client || typeof client.request !== 'function') throw new TypeError('Location catalog requires an authenticated client.');
    if (force) invalidate({ clearPersisted: false });
    if (rawLocations && Date.now() - savedAt < TTL_MS) return getCatalog();
    if (refreshPromise) return refreshPromise;
    if (bootstrapPromise) return bootstrapPromise;
    const requestGeneration = generation;
    const task = (async () => {
      if (!catalog) {
        const cached = await readPersisted();
        if (requestGeneration !== generation) return catalog;
        if (Array.isArray(cached?.locations)) seed(cached.locations, cached.savedAt);
      }
      if (requestGeneration !== generation) return catalog;
      if (rawLocations) {
        if (Date.now() - savedAt < TTL_MS) return getCatalog();
        void refresh(client).catch(() => {});
        return getCatalog();
      }
      return refresh(client);
    })();
    const wrapped = task.finally(() => {
      if (requestGeneration === generation && bootstrapPromise === wrapped) bootstrapPromise = null;
    });
    bootstrapPromise = wrapped;
    return bootstrapPromise;
  }

  function score(item, query, terms) {
    if (item.normalizedPath === query || item.normalizedLabel === query) return 0;
    if (item.components.includes(query)) return 1;
    if (item.normalizedLabel.startsWith(query) || item.components.some(part => part.startsWith(query))) return 2;
    if (terms.every(term => item.tokens.some(token => token.startsWith(term)))) return 3;
    return item.normalizedPath.includes(query) ? 4 : -1;
  }

  function search(query, limit = 24, parentId = null) {
    const value = normalize(query);
    if (!catalog) return [];
    const safeLimit = Math.max(1, Math.min(100, Number(limit) || 24));
    const source = parentId ? catalog.children.get(String(parentId)) || [] : catalog.items;
    if (!value) return (parentId ? source : source.filter(item => item.level === 'country')).slice(0, safeLimit)
      .map(({ id, parent_id, label, path, level, has_children }) => ({ id, parent_id, label, path, level, has_children }));
    const terms = value.split(' ');
    const first = terms[0];
    const index = first.length >= 3 ? catalog.prefix3 : first.length >= 2 ? catalog.prefix2 : null;
    const candidates = index?.get(first.slice(0, first.length >= 3 ? 3 : 2));
    const pool = parentId ? source : candidates ? candidates.map(itemIndex => catalog.items[itemIndex]) : catalog.items;
    const results = [];
    for (let rank = 0; rank <= 3 && results.length < safeLimit; rank += 1) {
      for (const item of pool) {
        if (score(item, value, terms) === rank) results.push(item);
        if (results.length === safeLimit) break;
      }
    }
    if (results.length < safeLimit) {
      const included = new Set(results);
      for (const item of source) {
        if (!included.has(item) && score(item, value, terms) === 4) results.push(item);
        if (results.length === safeLimit) break;
      }
    }
    return results.map(({ id, parent_id, label, path, level, has_children }) => ({
      id, parent_id, label, path, level, has_children,
    }));
  }

  function invalidate({ clearPersisted = true } = {}) {
    generation += 1;
    refreshController?.abort();
    refreshController = null;
    refreshPromise = null;
    bootstrapPromise = null;
    catalog = null;
    rawLocations = null;
    savedAt = 0;
    if (clearPersisted) void deletePersisted();
  }

  global.addEventListener('storage', event => {
    if (event.key === INVALIDATION_KEY) invalidate();
  });
  global.JobBeeperLocationCatalog = Object.freeze({ load, search, seed, invalidate });
})(window);
