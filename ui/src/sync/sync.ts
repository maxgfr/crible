// The saved presets on a storage that belongs to the user (GitHub, GitLab,
// Codeberg, S3, WebDAV or a folder), with localkeep, which encrypts them end to
// end. It reads and writes what is stored as one more tab would, and the menu
// hears of it the same way.

import { createKeep, KeepError, type Adapter } from "localkeep";
import type { Preset } from "../data/types";
import { LOST_KEY, otherPresetId, PRESETS_KEY, storedEntries, storeEntries } from "../presets-store";
import { isKnown, isReadable, keyOf, same, toRecords, withRecords, type Entries } from "./records";

/** What this device holds as of the last reading. */
let here: Entries = toRecords([]);
/** Entries of this device that are neither sent, nor taken for deleted. */
export const countLeftOut = (): number => here.unclear.size + here.nameless.length;

/** What came and this version cannot show. For one sync: the next may bring
 *  what it can. */
const refused = new Set<string>();

// Presets that are missing here because what was stored got damaged are left
// alone for one sync, which forgets them; the next one brings them back.
interface Lost {
  /** the mark of presets-store, if any */
  mark: string | null;
  /** the entries that no longer say which preset they are */
  nameless: string;
}
let lost: Lost | undefined;
let settled = "[]";

const isLeftAlone = (key: string): boolean =>
  here.unclear.has(key) || refused.has(key) || (lost !== undefined && !here.records.has(key));

/** Two presets that only share the slug of their names. */
const homonyms = new Set<string>();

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
  label: (_, value) => (value as Partial<Preset> | null)?.name,

  // a preset does not say when it was saved, and its filter is one whole: of
  // two versions one shows, and the other is set aside
  merge(key, base, mine, theirs) {
    // `apply` leaves it alone
    if (!isReadable(key, theirs)) return theirs;
    const [a, b] = [mine as Preset, theirs].map(({ name }) => name.trim().toLowerCase());
    if (base === undefined && a !== b) homonyms.add(key);
    return undefined;
  },

  // asked right after `merge` gave nothing: "P/E < 12" and "P/E > 12" both
  // stay, under the ids one device would have given them
  fork(key, value) {
    if (!homonyms.delete(key)) return undefined;
    const preset = value as Preset;
    const id = otherPresetId(preset.id, preset.name);
    return [keyOf(id), { ...preset, id }];
  },

  read() {
    here = toRecords(stored());
    const mark = localStorage.getItem(LOST_KEY);
    const nameless = JSON.stringify(here.nameless);
    lost = mark !== null || nameless !== settled ? { mark, nameless } : undefined;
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

// another `Date` each time, for the same sync
const lastSync = () => keep.state.last?.getTime();
let last = lastSync();
keep.subscribe(({ syncing }) => {
  if (syncing) return;
  refused.clear();
  homonyms.clear();
  if (lastSync() === last) return;
  last = lastSync();
  if (!lost) return;
  settled = lost.nameless;
  // damaged again since: that is for another sync
  if (localStorage.getItem(LOST_KEY) === lost.mark) localStorage.removeItem(LOST_KEY);
  lost = undefined;
  void keep.sync();
});
