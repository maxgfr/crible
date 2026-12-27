// FR-009 — presets menu: a grouped popover (Scores / Ranks / Value / … /
// Custom) where every entry shows its FULL DSL (visible, editable — never
// hidden logic). Picking one loads the DSL into the query bar; the active
// preset is named on the trigger. The current query saves inline as a named
// custom preset (stored locally, FR-009 AC-2); custom presets can be deleted,
// and kept on a storage of the user's own (sync/), set up from here.

import { useEffect, useMemo, useRef, useState } from "react";
import { presets as fetchPresets, type Preset } from "../data";
import { fieldGroup } from "../data/field-catalog";
import {
  type CustomPresetsResult,
  deleteCustomPreset,
  findCustomPreset,
  loadCustomPresets,
  mergePresets,
  PRESETS_KEY,
  saveCustomPreset,
} from "../presets-store";
import { loadPanel } from "../sync/switch";

interface Props {
  /** the whole preset: the DSL to run + the columns it wants visible */
  onPick: (preset: Preset) => void;
  currentQuery: string;
  /** the DSL of the last-run screen — names the active preset on the trigger */
  activeDsl?: string | null;
  /** the current screen is over the main listings only — saved with the query */
  mainOnly?: boolean;
}

const GROUP_ORDER = ["Scores", "Ranks", "Value", "Screens", "Custom"];

function groupOf(preset: Preset): string {
  if (preset.id.startsWith("custom-")) return "Custom";
  const firstField = preset.dsl.match(/^[A-Za-z_][A-Za-z0-9_]*/)?.[0];
  const group = firstField ? fieldGroup(firstField) : "Screens";
  return GROUP_ORDER.includes(group) ? group : "Screens";
}

export function PresetsMenu({ onPick, currentQuery, activeDsl, mainOnly }: Props) {
  const [shipped, setShipped] = useState<Preset[]>([]);
  const [custom, setCustom] = useState<Preset[]>([]);
  const [open, setOpen] = useState(false);
  const [saveName, setSaveName] = useState("");
  // the last change could not be stored: say so rather than look saved
  const [unsaved, setUnsaved] = useState(false);
  /** the custom preset last picked or saved here, with the values it had here then */
  const [picked, setPicked] = useState<Preset | null>(null);
  /** those that a reload or a permalink opened: they had the query of the screen */
  const [matching, setMatching] = useState<Preset[]>([]);
  /** what it became elsewhere, when saving would undo that */
  const [clash, setClash] = useState<Preset | null>(null);
  const [panelFailed, setPanelFailed] = useState(false);
  const rootRef = useRef<HTMLDivElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    fetchPresets().then(setShipped).catch(() => setShipped([]));
    setCustom(loadCustomPresets());
  }, []);

  // changed by another tab or by a sync (no key: the storage was cleared).
  // A change that is only on this page stays there: the alert says so
  useEffect(() => {
    if (unsaved) return;
    const onStorage = ({ key }: StorageEvent) => {
      if (key === PRESETS_KEY || key === null) setCustom(loadCustomPresets());
    };
    window.addEventListener("storage", onStorage);
    return () => window.removeEventListener("storage", onStorage);
  }, [unsaved]);

  useEffect(() => {
    if (!open) return;
    const onPointerDown = (event: PointerEvent) => {
      if (rootRef.current && !rootRef.current.contains(event.target as Node)) setOpen(false);
    };
    document.addEventListener("pointerdown", onPointerDown);
    return () => document.removeEventListener("pointerdown", onPointerDown);
  }, [open]);

  const all = useMemo(() => [...shipped, ...custom], [shipped, custom]);
  const active = all.find((p) => activeDsl != null && p.dsl === activeDsl) ?? null;
  // several can have one query: the name to save under tells which was meant.
  // What could not be stored is not what a save would replace
  useEffect(() => {
    if (unsaved) return;
    const found = custom.filter((p) => p.dsl === activeDsl);
    if (found.length === 0) return;
    setMatching((was) => {
      // as they were then, even if they changed elsewhere since
      const kept = was.filter((p) => p.dsl === activeDsl || found.some(({ id }) => id === p.id));
      return [...kept, ...found.filter((p) => !kept.some(({ id }) => id === p.id))];
    });
  }, [custom, activeDsl, unsaved]);
  const openAs = (preset: Preset) => {
    setPicked(preset);
    setMatching((was) => was.filter(({ id }) => id !== preset.id));
  };
  const groups = useMemo(() => {
    const byGroup = new Map<string, Preset[]>();
    for (const preset of all) {
      const group = groupOf(preset);
      byGroup.set(group, [...(byGroup.get(group) ?? []), preset]);
    }
    return GROUP_ORDER.filter((g) => byGroup.has(g)).map((g) => [g, byGroup.get(g)!] as const);
  }, [all]);
  const replaced = findCustomPreset(custom, saveName);
  const wouldReplace = replaced !== undefined;
  // asked about that very version
  const asked = clash && replaced && JSON.stringify(clash) === JSON.stringify(replaced) ? clash : null;
  const applyChange = ({ presets, persisted }: CustomPresetsResult) => {
    setCustom(presets);
    setUnsaved(!persisted);
  };
  /** Only what was changed here since the preset was opened is written over
   *  what it became elsewhere. */
  const save = (theirs: Preset | undefined) => {
    const name = saveName.trim();
    const here: Omit<Preset, "id"> = { name, description: "custom preset", dsl: currentQuery, ...(mainOnly ? { listings: "main" } : {}) };
    let mine = here;
    const opened = findCustomPreset(picked ? [picked, ...matching] : matching, name);
    if (theirs && opened) {
      const { id: _, ...content } = theirs;
      const { value, clash: isClash } = mergePresets(opened, here, content);
      if (isClash && !asked) {
        // the question is about what is stored, not about a save that failed
        applyChange({ presets: loadCustomPresets(), persisted: true });
        return setClash(theirs);
      }
      mine = value;
    }
    const result = saveCustomPreset(name, mine.dsl, mine.listings === "main");
    applyChange(result);
    // the query bar still has the values of here, not those from elsewhere
    const saved = findCustomPreset(result.presets, name);
    if (saved && result.persisted) openAs({ ...here, id: saved.id });
    setClash(null);
    setSaveName("");
  };
  const openPanel = () => {
    setPanelFailed(false);
    loadPanel().then(
      (show) => {
        // the panel gives the focus back to it when it closes
        triggerRef.current?.focus();
        setOpen(false);
        show();
      },
      () => setPanelFailed(true),
    );
  };

  return (
    <div
      className="picker presets"
      ref={rootRef}
      onKeyDown={(event) => {
        if (event.key === "Escape") setOpen(false);
      }}
    >
      <button ref={triggerRef} onClick={() => setOpen((v) => !v)} aria-expanded={open} aria-haspopup="true">
        {active ? `Preset: ${active.name}` : "Presets"}
      </button>
      {open && (
        <div className="picker-menu presets-menu">
          {groups.map(([group, items]) => (
            <div key={group} className="preset-group" role="group" aria-label={group}>
              <div className="preset-group-name">{group}</div>
              {items.map((preset) => (
                <div
                  key={preset.id}
                  className={preset.id === active?.id ? "preset-item active" : "preset-item"}
                >
                  <button
                    className="preset-pick"
                    title={preset.description}
                    onClick={() => {
                      if (preset.id.startsWith("custom-") && !unsaved) openAs(preset);
                      onPick(preset);
                      setOpen(false);
                    }}
                  >
                    <span className="preset-name">{preset.name}</span>
                    <code className="preset-dsl">{preset.dsl}</code>
                  </button>
                  {preset.id.startsWith("custom-") && (
                    <button
                      className="preset-delete"
                      aria-label={`Delete preset ${preset.name}`}
                      title={`Delete preset ${preset.name}`}
                      onClick={() => applyChange(deleteCustomPreset(preset.id, preset.name))}
                    >
                      ×
                    </button>
                  )}
                </div>
              ))}
            </div>
          ))}
          <form
            className="preset-save"
            onSubmit={(event) => {
              event.preventDefault();
              if (saveName.trim() && currentQuery.trim()) {
                // saved in another tab since: the button said "Save", so show
                // that preset and let it say "Replace" first
                const stored = loadCustomPresets();
                const found = findCustomPreset(stored, saveName);
                if (!wouldReplace && found) {
                  setCustom(stored);
                  return;
                }
                save(found);
              }
            }}
          >
            <input
              aria-label="New preset name"
              placeholder="Save current query as…"
              value={saveName}
              onChange={(event) => setSaveName(event.target.value)}
            />
            <button type="submit" disabled={!saveName.trim() || !currentQuery.trim()}>
              {asked ? "Replace anyway" : wouldReplace ? "Replace" : "Save"}
            </button>
          </form>
          {asked && (
            <p className="preset-unsaved" role="alert">
              “{asked.name}” changed elsewhere since you opened it: <code>{asked.dsl}</code>, over{" "}
              {asked.listings === "main" ? "the main listings" : "every listing"}. Replace it, or save yours under another name.
            </p>
          )}
          {unsaved && (
            <p className="preset-unsaved" role="alert">
              Storage for this site is full or blocked — this change will be lost on reload.
            </p>
          )}
          <button className="preset-storage" onClick={openPanel}>
            Your own storage…
          </button>
          {panelFailed && (
            <p className="preset-unsaved" role="alert">
              This part of crible could not be loaded. Check the connection, or reload the page.
            </p>
          )}
        </div>
      )}
    </div>
  );
}
