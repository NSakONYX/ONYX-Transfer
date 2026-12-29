/** The words for requests of other programs on this computer. */
import type { EcosystemRequest } from "../types/backend";
import { formatFiles } from "./format.ts";

/** As many as the backend returns at once. */
export const FILES_PER_PAGE = 500;

const number = new Intl.NumberFormat("en-US");

/** The end of a path, also for a path of another system. */
export function lastName(path: string) {
  return path.split(/[\\/]/).filter(Boolean).pop() ?? path;
}

export function requestTitle({ sources, recipients, problem }: Pick<EcosystemRequest, "sources" | "recipients" | "problem">) {
  const [first] = sources;
  const what = first && sources.length === 1 ? `“${lastName(first.path)}”` : formatFiles(sources.length);
  const whom = recipients.length === 1 ? recipients[0] : `${recipients.length} devices`;
  return problem ? `${what} for ${whom} cannot be sent` : `Send ${what} to ${whom}?`;
}

/** The ID of a module is all that Transfer knows about it. ONYX Hub shows its name. */
export function requester({ requested_by }: Pick<EcosystemRequest, "requested_by">) {
  return requested_by ? `The application ${requested_by}` : "You, in ONYX Hub";
}

export function pageNote(offset: number, total: number) {
  const last = Math.min(offset + FILES_PER_PAGE, total);
  return `${number.format(offset + 1)} to ${number.format(last)} of ${number.format(total)}`;
}
