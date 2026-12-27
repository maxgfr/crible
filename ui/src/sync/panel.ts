// localkeep's panel in a dialog, in the colours of the page. It stays in the
// page once opened: closing it loses nothing of what is typed in it.

import { mountPanel } from "localkeep/panel";
import type * as Sync from "./sync";
import "./panel.css";

/** A preset does not say when it was saved: which of two versions shows is not
 *  a matter of date. */
const ASIDE = "Changed on two devices at once. One version shows in crible; here is the other.";

let dialog: HTMLDialogElement | undefined;

function build({ keep, countLeftOut }: typeof Sync): HTMLDialogElement {
  const element = document.createElement("dialog");
  element.className = "storage";
  element.setAttribute("aria-labelledby", "storage-title");
  element.innerHTML = `
    <div class="storage-head">
      <h2 id="storage-title">Your own storage</h2>
      <button type="button" aria-label="Close">×</button>
    </div>
    <p>
      Off unless you set it up. Your saved presets can also be kept on a storage of your own, and shared between your
      devices: GitHub, GitLab, Codeberg, S3, WebDAV, or a folder of yours, synced by Google Drive or iCloud for example.
      They are encrypted here first. Recent filters, the theme and the settings of the company panel stay on each device.
    </p>
    <p class="storage-left-out" role="status"></p>`;
  element.querySelector("button")!.addEventListener("click", () => element.close());
  // the shortcuts of the page are not for what is under the dialog
  element.addEventListener("keydown", (event) => event.stopPropagation());

  const leftOut = element.querySelector(".storage-left-out")!;
  const count = () => {
    if (keep.state.syncing) return;
    const n = keep.state.target ? countLeftOut() : 0;
    leftOut.textContent =
      n === 0 ? "" : `${n === 1 ? "One saved entry" : `${n} saved entries`} of this device cannot be read: left as is, and out of the sync.`;
  };
  count();
  keep.subscribe(count);
  mountPanel(element, keep, { lang: "en", heading: 3, messages: { asideHint: ASIDE } });
  return element;
}

export function showPanel(loaded: typeof Sync): void {
  dialog ??= document.body.appendChild(build(loaded));
  const panel = dialog.querySelector("localkeep-panel")!;
  const theme = document.documentElement.dataset.theme ?? "dark";
  if (panel.getAttribute("theme") !== theme) panel.setAttribute("theme", theme);
  if (!dialog.open) dialog.showModal();
}
