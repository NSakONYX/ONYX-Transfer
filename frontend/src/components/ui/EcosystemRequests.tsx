import { useEffect, useState } from "react";
import { Send } from "lucide-react";
import { useBackend } from "../../context/BackendProvider";
import { useAction } from "../../hooks/useAction";
import { backendApi, describeError } from "../../services/backend";
import { FILES_PER_PAGE, pageNote, requestTitle, requester } from "../../services/ecosystem";
import { formatBytes, formatDate, formatFiles } from "../../services/format";
import type { EcosystemFiles, EcosystemRequest } from "../../types/backend";
import { Dialog } from "./Dialog";

/** Every file of a request. A folder can have 20,000 of them, so they come in pages. */
function FileList({ request }: { request: EcosystemRequest }) {
  const [offset, setOffset] = useState(0);
  const [page, setPage] = useState<{ offset: number; files: EcosystemFiles } | null>(null);
  const [error, setError] = useState("");

  useEffect(() => {
    let current = true;
    setError("");
    backendApi.ecosystemFiles(request.id, offset).then(
      (files) => { if (current) setPage({ offset, files }); },
      (reason: unknown) => { if (current) setError(describeError(reason)); },
    );
    return () => { current = false; };
  }, [request.id, offset]);

  const loading = page?.offset !== offset && !error;
  return (
    <>
      {error ? <p className="error-text" role="alert">{error}</p>
        : <ul className="offered-files request-files" aria-label="Files in this transfer" tabIndex={0} aria-busy={loading}>
          {page?.files.items.map((file, index) => (
            <li key={page.offset + index}>
              <span title={file.path}>{file.path}</span>
              <span>{formatBytes(file.bytes)}</span>
            </li>
          ))}
        </ul>}
      {request.file_count > FILES_PER_PAGE && <div className="selection-bar">
        <span role="status">{pageNote(offset, request.file_count)}</span>
        <span>
          <button className="text-button" type="button" disabled={loading || offset === 0}
            onClick={() => setOffset(offset - FILES_PER_PAGE)}>Previous</button>
          <button className="text-button" type="button" disabled={loading || offset + FILES_PER_PAGE >= request.file_count}
            onClick={() => setOffset(offset + FILES_PER_PAGE)}>Next</button>
        </span>
      </div>}
    </>
  );
}

/** Everything that would leave this computer, and everybody who would get it. */
function ReviewDialog({ request, online, onClose }: { request: EcosystemRequest; online: boolean; onClose: () => void }) {
  const { pending, error, run } = useAction();
  const disabled = !online || pending !== null;
  const folder = request.sources.find((source) => source.is_folder);

  async function decide(accept: boolean) {
    const answered = await run(accept ? "send" : "decline", () =>
      backendApi.decideEcosystemRequest(request.id, accept, accept ? request.selection : null));
    if (answered) onClose();
  }

  return (
    <Dialog title={requestTitle(request)} wide busy={pending !== null} onClose={onClose}>
      <dl className="detail-list">
        <dt>Requested by</dt><dd>{requester(request)}</dd>
        <dt>To</dt><dd>{request.recipients.map((name, index) => <div key={index}>{name}</div>)}</dd>
        {folder && <><dt>Folder</dt><dd>{folder.path}</dd></>}
        <dt>Size</dt><dd>{formatFiles(request.file_count)}, {formatBytes(request.total_bytes)}
          {request.recipients.length > 1 && " for each device"}</dd>
        {request.update && <><dt>Kind</dt><dd>Smart Folder Update</dd></>}
      </dl>
      {request.problem ? <p className="error-text">{request.problem}</p> : <FileList key={request.selection} request={request} />}
      <p className="field-note">Your answer is only for exactly this. If a file changes before it is sent, nothing is sent. The receiver
        still decides as well.</p>
      {error && <p className="error-text" role="alert">{error}</p>}
      <div className="button-group">
        <button className="button leading" type="button" disabled={pending !== null} onClick={onClose}>Later</button>
        <button className="button" type="button" disabled={disabled} onClick={() => void decide(false)}>Decline</button>
        {!request.problem && <button className="button primary-button" type="button" disabled={disabled || !request.selection}
          onClick={() => void decide(true)}>{pending === "send" ? "Sending…" : "Send"}</button>}
      </div>
    </Dialog>
  );
}

/** What other programs on this computer want to send through ONYX Hub. Nothing leaves without an answer of the user. */
export function EcosystemRequests() {
  const { view } = useBackend();
  const online = view.status === "connected";
  const waiting = view.snapshot?.ecosystem_requests.join() ?? "";
  const [requests, setRequests] = useState<EcosystemRequest[]>([]);
  const [error, setError] = useState("");
  const [reviewed, setReviewed] = useState<string | null>(null);

  useEffect(() => {
    if (!online) return;
    setError("");
    if (!waiting) {
      setRequests([]);
      return;
    }
    let current = true;
    backendApi.ecosystemRequests().then(
      (list) => { if (current) setRequests(list); },
      (reason: unknown) => { if (current) setError(describeError(reason)); },
    );
    return () => { current = false; };
  }, [online, waiting, view.connection]);

  // A request that was answered elsewhere or has expired disappears, also while it is open here.
  const known = waiting.split(",");
  const shown = requests.filter((request) => known.includes(request.id));
  const open = shown.find((request) => request.id === reviewed);
  if (!shown.length && !error) return null;
  return (
    <section className="incoming-notices" aria-labelledby="ecosystem-requests-heading">
      <div className="section-heading"><h2 id="ecosystem-requests-heading">Requests from this computer</h2></div>
      {error && <p className="error-text" role="alert">{error}</p>}
      <ul className="live-list">
        {shown.map((request) => (
          <li className="live-row peer-request" key={request.id}>
            <Send size={17} aria-hidden="true" />
            <div className="file-details">
              <strong>{requestTitle(request)}</strong>
              <span>{requester(request)} · {formatFiles(request.file_count)}, {formatBytes(request.total_bytes)}
                {request.expires_at !== null && ` · Open until ${formatDate(new Date(request.expires_at).toISOString())}`}</span>
              {request.problem && <span className="error-text">{request.problem}</span>}
            </div>
            <button className="button primary-button" type="button" disabled={!online} onClick={() => setReviewed(request.id)}>
              Look at it</button>
          </li>
        ))}
      </ul>
      {open && <ReviewDialog key={open.id} request={open} online={online} onClose={() => setReviewed(null)} />}
    </section>
  );
}
