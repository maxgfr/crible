// The saved presets on a storage that belongs to the user (GitHub, GitLab,
// Codeberg, S3, WebDAV or a folder), with localkeep, which encrypts them end to
// end. It reads and writes what is stored as one more tab would, and the menu
// hears of it the same way.

import { createKeep, KeepError, type Adapter } from "localkeep";
import { LOST_KEY, mergePresets, nameHash, PRESETS_KEY, storedEntries, storeEntries } from "../presets-store";
import { isKnown, isReadable, same, toRecords, withRecords, type Content, type Entries } from "./records";

/** What this device holds as of the last reading. */
let here: Entries = toRecords([]);
/** Entries of this device that are neither sent, nor taken for deleted. */
export const countLeftOut = (): number => here.unclear.size + here.damaged.length;

/** What came and this version cannot show. For one sync: the next may bring
 *  what it can. */
const refused = new Set<string>();
let refusedLast = 0;
/** How many the last sync left on the storage for that reason. */
export const countRefused = (): number => refusedLast;

// Presets that are missing here because what was stored got damaged are left
// alone for one sync: localkeep then knows that they were not deleted, and the
// next one brings them back. The entries that cannot be read stay, so which
// ones were dealt with is noted: a later deletion is one.
const SETTLED_KEY = `${LOST_KEY}.settled`;
let settled: string | null = null;
interface Lost {
  /** the mark of presets-store, if any */
  mark: string | null;
  /** which entries cannot be read */
  damaged: string | null;
}
let lost: Lost | undefined;

// an import says itself what it removes
const isLost = (key: string): boolean => lost !== undefined && keep.state.syncing && !here.records.has(key);
const isLeftAlone = (key: string): boolean => here.unclear.has(key) || refused.has(key) || isLost(key);

function stored(): unknown[] {
  const entries = storedEntries();
  if (!entries) throw new KeepError("data", "the saved presets");
  return entries;
}

export const adapter: Adapter = {
  app: "crible",
  schema: 1,
  // nothing else runs in this page between the comparison and the writing
  atomic: true,
  // one that is left alone is not there, and was not deleted
  owns: (key) => (isLeftAlone(key) ? undefined : isKnown(key)),
  skip: isLeftAlone,
  label: (_, value) => (value as Partial<Content> | null)?.name,

  // a preset does not say when it was saved: where both devices changed the
  // same thing, one version shows, and the other is set aside
  merge(key, base, mine, theirs) {
    // `apply` leaves it alone
    if (!isReadable(key, theirs)) return theirs;
    const { value, clash } = mergePresets(base as Content | undefined, mine as Content, theirs);
    return clash ? undefined : value;
  },

  read() {
    here = toRecords(stored());
    const mark = localStorage.getItem(LOST_KEY);
    const damaged = here.damaged.length > 0 ? nameHash(JSON.stringify(here.damaged)) : null;
    const isNew = damaged !== null && damaged !== settled && damaged !== localStorage.getItem(SETTLED_KEY);
    lost = mark !== null || isNew ? { mark, damaged } : undefined;
    return here.records;
  },

  apply({ put, remove, expected, signal }) {
    // disconnected, or about to be erased
    if (signal?.aborted) throw new KeepError("stopped");
    const unreadable = [...put].filter(([key, value]) => !isReadable(key, value));
    for (const [key] of unreadable) refused.add(key);
    if (unreadable.length > 0) return false;

    const entries = stored();
    const { records } = toRecords(entries);
    if ([...put.keys(), ...remove].some((key) => !same(records.get(key), expected.get(key)))) return false;
    if (!storeEntries(withRecords(entries, put, remove))) throw new KeepError("local-full");
    // the browser only tells the other tabs
    window.dispatchEvent(new StorageEvent("storage", { key: PRESETS_KEY }));
    return true;
  },
};

export const keep = createKeep({ adapter });

function settle({ mark, damaged }: Lost) {
  settled = damaged;
  // damaged again since: that is for another sync
  if (localStorage.getItem(LOST_KEY) === mark) localStorage.removeItem(LOST_KEY);
  try {
    if (damaged) localStorage.setItem(SETTLED_KEY, damaged);
    else localStorage.removeItem(SETTLED_KEY);
  } catch {
    // full: noted until this page closes
  }
}

// another `Date` each time, for the same sync
const lastSync = () => keep.state.last?.getTime();
let last = lastSync();
keep.subscribe(({ syncing }) => {
  if (syncing) return;
  const count = refused.size;
  refused.clear();
  if (lastSync() === last) return;
  last = lastSync();
  refusedLast = count;
  if (!lost) return;
  settle(lost);
  lost = undefined;
  void keep.sync();
});
