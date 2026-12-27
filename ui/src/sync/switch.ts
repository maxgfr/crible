// Whether the saved presets are also kept on a storage of the user's own.
// Everything else about it (sync.ts, panel.ts, and localkeep behind them) is
// loaded once it is set up, or when its panel is opened. While it is off,
// crible starts and works as if none of it existed.

import { syncSwitch } from "localkeep/switch";

export const sync = syncSwitch("crible", () => import("./sync"));

/** Loads the panel, and gives what shows it. */
export const loadPanel = (): Promise<() => void> =>
  Promise.all([import("./panel"), sync.load()]).then(([{ showPanel }, loaded]) => () => showPanel(loaded));
