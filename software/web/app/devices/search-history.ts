/** Browser-local MRU. History is a search hint, never qualification or admission. */
export const SEARCH_HISTORY_KEY = "plasma.ic-selector.search-history.v1";
export const SEARCH_HISTORY_LIMIT = 10;

export function normalizeSearchHistory(input: unknown): string[] {
  if (!Array.isArray(input)) return [];
  const seen = new Set<string>();
  const result: string[] = [];
  for (const value of input) {
    if (typeof value !== "string") continue;
    const term = value.trim();
    const key = term.toLowerCase();
    if (!term || seen.has(key)) continue;
    seen.add(key);
    result.push(term);
    if (result.length === SEARCH_HISTORY_LIMIT) break;
  }
  return result;
}

export function rememberSearch(history: string[], value: string): string[] {
  return normalizeSearchHistory([value, ...history]);
}

export function removeSearch(history: string[], value: string): string[] {
  return normalizeSearchHistory(history).filter(item => item.toLowerCase() !== value.trim().toLowerCase());
}

export function readSearchHistory(fallback: string[] = []): string[] {
  try {
    const raw = window.localStorage.getItem(SEARCH_HISTORY_KEY);
    return raw === null ? [] : normalizeSearchHistory(JSON.parse(raw));
  } catch {
    return normalizeSearchHistory(fallback);
  }
}

export function saveSearchHistory(history: string[]): void {
  try {
    window.localStorage.setItem(SEARCH_HISTORY_KEY, JSON.stringify(normalizeSearchHistory(history)));
  } catch {
    // Blocked/unavailable browser storage must not interrupt catalog search.
  }
}
