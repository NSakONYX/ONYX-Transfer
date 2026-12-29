import { useState } from "react";
import { useBackend } from "../../context/BackendProvider";
import { useAction } from "../../hooks/useAction";
import { useDevices } from "../../hooks/useDevices";
import { backendApi } from "../../services/backend";
import { Dialog } from "./Dialog";

/** Replaces the key of this computer. Afterwards the user has work to do on the other devices, so they are named here. */
export function RenewIdentityDialog({ onClose, onDone }: { onClose: () => void; onDone: (devices: string[]) => void }) {
  const { view } = useBackend();
  const { devices } = useDevices();
  // The list is empty as soon as the pairings have ended.
  const [names] = useState(() => devices.map((device) => device.name));
  const [understood, setUnderstood] = useState(false);
  const { pending, error, run } = useAction();
  const online = view.status === "connected";

  async function renew() {
    if (!online || !understood) return;
    if (await run("renew", backendApi.renewIdentity)) onDone(names);
  }

  return (
    <Dialog title="Give this computer a new identity" busy={pending !== null} onClose={onClose} onSubmit={() => void renew()}>
      <p>Do this if somebody else could have copied the private key of this computer. It gets a new key and a new fingerprint. All
        transfers stop, and every device has to be paired again. Received files and the history stay.</p>
      {names.length > 0 && <>
        <p>These devices still trust the old key. Until you remove this computer there, somebody with a copy of it could pass for this
          computer:</p>
        <ul className="plain-list">{names.map((name, index) => <li key={index}>{name}</li>)}</ul>
      </>}
      <label className="confirm-line">
        <input type="checkbox" checked={understood} disabled={pending !== null} onChange={(event) => setUnderstood(event.target.checked)} />
        <span>{names.length > 0 ? "I will remove this computer on these devices and pair them again."
          : "I want a new identity for this computer."}</span>
      </label>
      {error && <p className="error-text" role="alert">{error}</p>}
      <div className="button-group">
        <button className="button" type="button" disabled={pending !== null} onClick={onClose}>Cancel</button>
        <button className="button primary-button" type="submit" disabled={!online || !understood || pending !== null}>
          {pending ? "Working…" : "Renew identity"}</button>
      </div>
    </Dialog>
  );
}
