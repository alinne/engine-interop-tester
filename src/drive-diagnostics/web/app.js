"use strict";
let csrf = "";
let signInAttempt = null;
let selected = null;
let selectedRow = null;
const ARTIFACT_ID = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,159}$/;
let retainedArtifact = null;
let retainedArtifactDetails = null;
let continuationToken = null;
let pageReceipt = null;
let retryPage = false;
let browseContext = null;
// Bound local history to CloudAssetPaginationCursorStore.MaxPages. These are
// opaque Engine cursors. Only Engine can decide whether one is still valid.
const MAX_BROWSE_CURSORS = 128;
const browseHistory = new Set();
let activeRequest = null;
let pendingActions = 0;
let cleanupPending = false;
let checkStoppedRead = null;
let localResetPending = false;
let sessionExpired = false;
let folderRecords = new Map();
// Browser history records the route taken, including shortcuts. Never infer
// parents from provider paths or keep page contents, tickets or cursors here.
const folderTrail = [];
const MAX_FOLDER_LOCATIONS = 128;
let trailTruncated = false;
let preparedGraph = null;
let graphBrowsePage = null;
const graphHistory = new Set();
// A submitted acquire can outlive the browser request. Keep its immutable
// ticket separate from activeRequest so one explicit cancellation cannot
// replace or settle the submission response.
let pendingGraphSubmission = null;
let graphCancelLock = null;
const byId = id => document.getElementById(id);
const connectionId = () => byId("connection").value;
function clearGraphPages() {
  graphBrowsePage = null;
  graphHistory.clear();
  byId("graph-next-page").hidden = true;
}
clearGraphPages();
let catalogBinding = null;
let submittedMediaHint = null;
let retainedMediaHint = "unknown";
// File names and MIME types only guide the UI. They never establish source
// identity or grant access, and are never sent to the medical endpoints.
function selectedMediaHint(selectionRef) {
  if (!selectionRef || selectionRef !== selectedSelectionRef()) return "unknown";
  const mime = String(selected?.mimeType || "").split(";")[0].trim().toLowerCase();
  const name = String(selected?.displayName || "").trim();
  if (mime === "application/dicom" || /\.(dcm|dicom)$/i.test(name)) return "dicom";
  if (["application/x-iso9660-image", "application/x-iso-image"].includes(mime) || /\.iso$/i.test(name)) return "iso";
  return "unknown";
}
function submittedHintFor(payload, data) {
  const source = submittedMediaHint;
  // Status and Watch can use the bridge's stored ticket. The bridge checks
  // its scope, and the response must still echo the original invocation.
  const savedTicket = payload.graphScopeId == null && payload.graphInvocationRef == null;
  if (!source || source.connectionId !== connectionId() || source.artifactId !== data.retainedArtifact.artifactId
      || payload.connectionId !== source.connectionId || payload.graphKind !== "acquire"
      || (!savedTicket && (payload.graphScopeId !== source.graphScopeId || payload.graphInvocationRef !== source.graphInvocationRef))
      || (data.scopeId != null && data.scopeId !== source.graphScopeId)
      || (data.graphInvocationRef != null && data.graphInvocationRef !== source.graphInvocationRef)
      || (data.invocationRef ?? data.graphInvocationRef) !== source.graphInvocationRef) return "unknown";
  return source.hint;
}
function syncCatalogButton() {
  const bound = !!catalogBinding && catalogBinding.id === retainedArtifact
    && catalogBinding.connection === connectionId() && byId("artifact-id").value.trim() === retainedArtifact;
  const ready = bound && !pendingActions && !checkStoppedRead && !cleanupPending && !localResetPending;
  const confirmed = retainedMediaHint === "iso" || catalogBinding?.confirmedIso === true;
  const disabled = !ready || !confirmed;
  byId("iso-catalog").disabled = disabled;
  byId("iso-frame").disabled = disabled;
  const confirm = byId("confirm-iso");
  confirm.hidden = !bound || confirmed || retainedMediaHint !== "unknown";
  confirm.disabled = confirm.hidden || !ready;
  byId("iso-hint").textContent = retainedMediaHint === "dicom"
    ? "This looks like a standalone DICOM. Verified read checks its bytes. This tester cannot open standalone DICOM files yet."
    : !bound ? "" : confirmed ? "Engine checks the disc image when you request metadata or a frame."
    : "The file type is unclear. Enable ISO checks only if you acquired a disc image.";
}
byId("confirm-iso").addEventListener("click", () => {
  syncCatalogButton();
  if (byId("confirm-iso").disabled) return;
  catalogBinding.confirmedIso = true;
  syncCatalogButton();
});
syncCatalogButton();
function clearResult(message = "Selection changed. Run an action to refresh the diagnostic result.") {
  byId("status").dataset.failed = "false";
  byId("status").textContent = message;
  byId("result").textContent = "No current result.";
}
function setGraphCancelStatus(message, failed = false) {
  const element = byId("graph-cancel-status");
  if (!element) return;
  element.textContent = message;
  element.dataset.failed = String(failed);
}
function syncPendingGraphCancelButton() {
  const button = byId("graph-cancel");
  if (!button) return;
  const pending = pendingGraphSubmission;
  if (!pending) {
    button.disabled = !!(graphCancelLock || pendingActions || cleanupPending || checkStoppedRead || localResetPending);
    return;
  }
  button.disabled = (
    pending.invalidated || pending.cancelRequested
    || pending.ticket.connectionId !== connectionId()
  );
}
function restoreGraphTicket(ticket) {
  if (!ticket || ticket.connectionId !== connectionId()) return;
  byId("graph-kind").value = ticket.graphKind;
  byId("graph-scope-id").value = ticket.graphScopeId;
  byId("graph-invocation-ref").value = ticket.graphInvocationRef;
  byId("graph-cursor").value = "";
}
function clearFiles({resetBrowse = true, clearArtifact = false} = {}) {
  selected = null;
  selectedRow = null;
  byId("acquisition-hint").textContent = "";
  byId("selection").textContent = "Select one downloadable file.";
  byId("assets").replaceChildren();
  byId("pagination").hidden = true;
  byId("next-page").hidden = true;
  continuationToken = null;
  pageReceipt = null;
  retryPage = false;
  if (resetBrowse) {
    forgetRecovery();
    browseContext = null;
    browseHistory.clear();
    activeRequest = null;
  }
  if (clearArtifact) {
    retainedArtifact = null;
    retainedArtifactDetails = null;
    byId("artifact-id").value = "";
    renderRetainedArtifact(null);
  }
  if (resetBrowse) {
    preparedGraph = null;
    clearGraphPages();
  }
}
function resetConnectionDrafts() {
  // Restore the page defaults only at an account boundary. A location change
  // keeps the draft, and switching accounts must never widen the read limits.
  for (const id of [
    "publication-file-name", "publication-role", "publication-subject-ids",
    "publication-allowed-purposes", "publication-consent-purposes",
    "publication-retention-policy", "publication-idempotency", "access-purpose",
    "relative-output-path", "release-idempotency", "delete-purpose",
    "delete-idempotency", "graph-cancel-idempotency"
  ]) {
    const field = byId(id);
    field.value = field.defaultValue;
  }
  for (const id of ["publication-kind", "publication-classification", "publication-retention-class", "graph-kind"]) {
    byId(id).selectedIndex = 0;
  }
}
function resetFolders({clearResult: resetResult = false} = {}) {
  clearFolderTrail();
  graphCancelLock = null;
  submittedMediaHint = null;
  if (!pendingGraphSubmission) setGraphCancelStatus("");
  resetConnectionDrafts();
  byId("folder").replaceChildren(new Option("Load folders for this connection", ""));
  folderRecords = new Map();
  clearFiles({clearArtifact: true});
  retainedArtifact = null;
  byId("graph-scope-id").value = "";
  byId("graph-invocation-ref").value = "";
  byId("graph-cursor").value = "";
  if (resetResult) clearResult();
}
function clearConnectionState() {
  resetFolders();
  byId("connection").replaceChildren(new Option("Load connections for this account", ""));
  byId("connection").value = "";
}
function hideConsent() {
  byId("consent").hidden = true;
  byId("consent").removeAttribute("href");
}
function signInMessage(message, failed = false) {
  byId("connection-hint").textContent = message;
  byId("status").textContent = message;
  byId("status").dataset.failed = String(failed);
}
function renderRetainedArtifact(record, hint = "unknown", sourceBinding = null) {
  catalogBinding = null;
  retainedMediaHint = record ? hint : "unknown";
  syncCatalogButton();
  const element = byId("retained-artifact-status");
  if (!element) return;
  if (!record || typeof record !== "object" || typeof record.artifactId !== "string") {
    element.textContent = "No retained artifact is bound to this connection yet.";
    return;
  }
  // Only the acquisition path determines which kind of proof can re-arm
  // this source. A later read cannot upgrade a graph to a publication.
  retainedArtifactDetails = {...record, sourceBinding};
  retainedArtifact = record.artifactId;
  byId("artifact-id").value = record.artifactId;
  const details = ["Bound artifact: " + record.artifactId];
  if (typeof record.contentHash === "string") details.push("hash " + record.contentHash);
  if (Number.isInteger(record.byteSize)) details.push(record.byteSize + " bytes");
  element.textContent = details.join(" · ");
}
function invalidateBrowseContext() {
  clearFiles({clearArtifact: true});
  clearResult();
}
function changeBrowseView() {
  clearFolderTrail();
  // A folder reference is scoped to the previous view; retaining it would
  // send a valid opaque ID with the wrong location and create a stale listing.
  byId("folder").replaceChildren(new Option("Browse to load folders", ""));
  folderRecords = new Map();
  invalidateBrowseContext();
}
function fillSelect(id, items, key, label) {
  const element = byId(id);
  element.replaceChildren(new Option("Select…", ""));
  for (const item of items) element.add(new Option(String(item[label] || item[key]), String(item[key])));
}
const LOCATION_KINDS = {
  "my-drive": "my_drive_root",
  "shared-with-me": "shared_with_me",
  "shared-drives": "shared_drives"
};
const ROOT_LABELS = {
  my_drive_root: "My Drive", shared_with_me: "Shared with me", shared_drives: "Shared drives"
};
function showFolderPath(text) {
  const path = byId("folder-path");
  path.textContent = text;
  path.hidden = !text;
}
function clearFolderTrail() {
  folderTrail.length = 0;
  trailTruncated = false;
  showFolderPath("");
  byId("folder-back").hidden = true;
}
function recordFolder(location) {
  if (!location?.connectionId || location.connectionId !== connectionId()) return clearFolderTrail();
  const {connectionId: account, locationKind, locationRef, driveId} = location;
  const current = folderTrail.at(-1)?.location;
  if (!locationRef || current?.connectionId !== account) clearFolderTrail();
  // Only Back passes the stored object itself. Following a shortcut to an
  // earlier folder still counts as a new visit, even with an identical ID.
  if (location === folderTrail.at(-2)?.location) {
    folderTrail.pop();
  } else if (!folderTrail.length || current.locationKind !== locationKind
      || current.locationRef !== locationRef || current.driveId !== driveId) {
    const folder = folderRecords.get(locationRef);
    const label = ROOT_LABELS[locationKind] || folder?.displayName || folder?.name
      || (locationKind === "shared_drive" ? "Shared drive" : "Folder");
    const target = {connectionId: account, locationKind};
    if (locationRef) target.locationRef = locationRef;
    if (driveId) target.driveId = driveId;
    folderTrail.push({location: target, label});
    if (folderTrail.length > MAX_FOLDER_LOCATIONS) {
      folderTrail.shift();
      trailTruncated = true;
    }
  }
  showFolderPath((trailTruncated ? "… › " : "") + folderTrail.map(row => row.label).join(" › "));
  byId("folder-back").hidden = folderTrail.length < 2;
}
function publicationPayload() {
  const list = value => value.split(",").map(item => item.trim()).filter(Boolean);
  return {
    fileName: byId("publication-file-name").value.trim(),
    role: byId("publication-role").value.trim(),
    kind: byId("publication-kind").value,
    classification: byId("publication-classification").value,
    subjectIds: list(byId("publication-subject-ids").value),
    allowedPurposes: list(byId("publication-allowed-purposes").value),
    consentRequiredPurposes: list(byId("publication-consent-purposes").value),
    retentionPolicyId: byId("publication-retention-policy").value.trim(),
    retentionClass: byId("publication-retention-class").value,
    idempotencyKey: byId("publication-idempotency").value.trim()
  };
}
function unsafeCursorPosition(cursor) {
  return Array.isArray(cursor?.jobCursors) &&
    cursor.jobCursors.some(row => !Number.isSafeInteger(row?.afterSequence));
}
function discardPreparation() {
  const ticket = preparedGraph?.ticket;
  preparedGraph = null;
  // The visible fields may already describe a different submitted job.
  if (ticket && ticket.graphKind === byId("graph-kind").value
      && ticket.graphScopeId === byId("graph-scope-id").value.trim()
      && ticket.graphInvocationRef === byId("graph-invocation-ref").value.trim()) {
    byId("graph-scope-id").value = "";
    byId("graph-invocation-ref").value = "";
    byId("graph-cursor").value = "";
  }
}
function retireRejectedSelection(payload, reasons) {
  if (!payload.selectionRef || payload.selectionRef !== selectedSelectionRef()
      || payload.connectionId !== connectionId() || !Array.isArray(reasons)) return "";
  let message;
  if (reasons.includes("cloud_external_media_access_denied")) {
    message = "Engine denied access. Check permissions and browse again.";
  } else if (reasons.includes("cloud_download_source_changed")
      || reasons.includes("cloud_download_source_changed_since_selection")) {
    message = "The selected file changed. Browse again to select the current version.";
  } else if (reasons.includes("cloud_retained_selection_invalid")
      || reasons.includes("cloud_retained_selection_ineligible")) {
    message = "This selection is no longer available. Browse again to choose a file.";
  } else return "";

  // Keep other rows and any submitted job's recovery coordinates intact.
  const ticket = preparedGraph?.ticket;
  if (ticket?.graphKind === "acquire" && ticket.connectionId === payload.connectionId
      && preparedGraph.selectionRef === payload.selectionRef) {
    discardPreparation();
  }
  if (selectedRow) {
    selectedRow.first.replaceChildren();
    selectedRow.availability.textContent = "Browse again";
  }
  selected = selectedRow = null;
  byId("selection").textContent = message;
  return message;
}
function render(action, data, retryToken = null, payload = {}, expectedConnection = null) {
  let next = null;
  const nextReceipt = data.pageReceipt;
  if (action === "browse" && nextReceipt !== undefined) {
    data = {...data};
    delete data.pageReceipt;
    if (typeof nextReceipt !== "string" || !/^[a-f0-9]{32}$/.test(nextReceipt)) {
      data = {isSuccess: false, reasonCodes: ["diagnostic_response_invalid"]};
      retryToken = null;
    }
  }
  const graphBrowse = action === "graphSubmitBrowse";
  if (graphBrowse && data.isSuccess && (!graphBrowsePage || data.graphOutput?.kind !== "browse"
      || data.graphOutput.connectionId !== graphBrowsePage.connectionId
      || data.scopeId !== payload.graphScopeId || data.invocationRef !== payload.graphInvocationRef)) {
    data = {isSuccess: false, reasonCodes: ["graph_binding_mismatch"]};
  }
  if ((action === "browse" || graphBrowse) && data.isSuccess === true) {
    const history = graphBrowse ? graphHistory : browseHistory;
    next = data.continuationToken ?? data.nextPageToken ?? null;
    if ((next !== null && (typeof next !== "string" || !next.trim() || next.length > 4096))
        || (data.nextPageToken != null && data.nextPageToken !== next)
        || (data.hasMore !== undefined && data.hasMore !== !!next)) {
      data = {isSuccess: false, reasonCodes: ["diagnostic_response_invalid"]};
      next = null;
    } else if (next && history.has(next)) {
      data = {isSuccess: false, reasonCodes: ["continuation_token_repeated"]};
    } else if (next && history.size >= MAX_BROWSE_CURSORS) {
      data = {isSuccess: false, reasonCodes: ["continuation_history_limit"]};
    } else if (next) {
      history.add(next);
    }
  }
  if (["graphPrepareBrowse", "graphPrepareAcquire"].includes(action) && data.isSuccess
      && (!data.scopeId || !data.invocationRef)) {
    data = {isSuccess: false, reasonCodes: ["diagnostic_response_invalid"]};
  }
  // Rebuild the verdict before rendering so an unexpected bridge payload
  // cannot put member identifiers, sample bytes or provider text on screen.
  if (isMedicalRead(action)) {
    const bound = data.action === action && data.isSuccess === true
      && !!catalogBinding && data.sourceBinding === catalogBinding.sourceBinding && data.diagnosticOnly === true
      && data.openVerified === false && data.displayVerified === false
      && Array.isArray(data.reasonCodes) && data.reasonCodes.length === 0;
    const verified = bound && (action === "dicomFrame"
      ? data.frameDeliveryVerified === true && Object.keys(data).length === 8
      : data.pixelsDecoded === false && data.reportedMetadataComplete === true && Object.keys(data).length === 13
        && ["inventoryEntryCount", "memberCount", "instanceCount", "studyCount"].every(key =>
          Number.isSafeInteger(data[key]) && data[key] >= 0 && data[key] <= 1_000_000));
    const reasons = ["frame_member_unavailable", "frame_read_refused", "frame_transport_failed",
      "capability_unavailable", "catalog_publication_required", "catalog_source_unavailable",
      "catalog_read_refused", "catalog_transport_failed", "engine_read_in_progress", "engine_verified_read_source_changed",
      "engine_verified_read_cancelled", "engine_verified_read_timeout", "diagnostic_transport_failed",
      "diagnostic_configuration_required", "diagnostic_request_failed", "verified_read_expired",
      "verified_read_closure_unconfirmed"];
    if (!verified) {
      const reason = data.isSuccess === false && Array.isArray(data.reasonCodes) && data.reasonCodes.length === 1
        && reasons.includes(data.reasonCodes[0]) ? data.reasonCodes[0] : "diagnostic_response_invalid";
      data = {isSuccess: false, reasonCodes: [reason]};
    }
  }
  if (action === "materialize") {
    // A copy stays in Engine custody. Keep the selected receipt intact, and
    // never turn an explicitly entered ID into an acquired source.
    const id = payload.retainedArtifactId || payload.artifactId;
    const pin = payload.retainedArtifactId ? retainedArtifactDetails : null;
    const valid = data.isSuccess === true && data.action === action && data.httpStatus === 200
      && data.materialized === true && data.openVerified === false && Object.keys(data).length === 9
      && Array.isArray(data.reasonCodes) && data.reasonCodes.length === 0
      && typeof id === "string" && id && data.artifactId === id && byId("artifact-id").value.trim() === id
      && typeof data.contentSha256 === "string" && /^[0-9a-f]{64}$/.test(data.contentSha256)
      && typeof data.sizeBytes === "string" && /^(0|[1-9][0-9]{0,18})$/.test(data.sizeBytes)
      && (data.sizeBytes.length < 19 || data.sizeBytes <= "9223372036854775807")
      && (!payload.retainedArtifactId || (pin?.artifactId === id && payload.connectionId === connectionId()))
      && (pin?.contentHash == null || pin.contentHash === data.contentSha256)
      && (pin?.byteSize == null || String(pin.byteSize) === data.sizeBytes);
    if (!valid) {
      const reasons = ["engine_http_error", "media_artifact_caller_unavailable", "cloud_external_media_access_denied",
        "cloud_external_media_operation_failed", "engine_verified_read_receipt_required", "unknown_artifact_reference",
        "unknown_connection_reference", "connection_binding_changed", "engine_verified_read_source_changed",
        "artifact_access_purpose_invalid", "materialize_output_path_invalid", "retained_artifact_id_required",
        "diagnostic_transport_failed", "engine_unreachable", "engine_response_invalid", "capability_unavailable",
        "engine_read_in_progress", "diagnostic_request_failed", "diagnostic_configuration_required"];
      const reason = data.isSuccess === false && Array.isArray(data.reasonCodes) && data.reasonCodes.length === 1
        && reasons.includes(data.reasonCodes[0]) ? data.reasonCodes[0] : "diagnostic_response_invalid";
      data = {isSuccess: false, reasonCodes: [reason]};
    }
  }
  if (action === "verifiedRead" && data.isSuccess && payload.retainedArtifactId) {
    // A matching full read can restore ISO checks after an unsuccessful
    // verification. An explicit ID is never a retained acquisition receipt.
    if (payload.connectionId && payload.connectionId === connectionId()
        && payload.retainedArtifactId === retainedArtifact && data.artifactId === retainedArtifact
        && retainedArtifactDetails?.sourceBinding === data.sourceBinding
        && retainedArtifactDetails?.contentHash === data.contentSha256
        && retainedArtifactDetails?.byteSize === data.verifiedBytesRead) {
      catalogBinding = {id: retainedArtifact, connection: payload.connectionId, sourceBinding: data.sourceBinding};
    } else {
      data = {isSuccess: false, reasonCodes: ["diagnostic_response_invalid"]};
    }
  }
  if (["inspect", "verify", "verifiedRead", "materialize", "dicomCatalog", "dicomFrame"].includes(action)
      && data.isSuccess !== true) catalogBinding = null;
  // HTTP success is transport evidence only; Engine's result controls the status.
  const success = data.isSuccess === true;
  // An Int64 sequence may already have rounded during response.json(). The
  // bridge retains the exact cursor. Omit the browser copy in that case.
  const savedCursor = unsafeCursorPosition(data.graphNextCursor);
  if (savedCursor) {
    data = {...data};
    delete data.graphNextCursor;
    byId("graph-cursor").value = "";
  }
  byId("status").dataset.failed = String(!success);
  byId("status").textContent = success ? "Engine request succeeded." : "Request did not complete successfully. See reason codes below.";
  // The consent link and state belong only to the current tab's sign-in.
  const diagnostic = action === "start" || action === "status"
    ? {action, isSuccess: success, status: data.status, reasonCodes: data.reasonCodes} : data;
  byId("result").textContent = JSON.stringify(diagnostic, null, 2);
  if (action === "materialize" && success) {
    byId("status").textContent = "Engine confirmed a server copy of " + data.sizeBytes + " bytes. The file was not opened.";
  }
  const changed = data.connectionChanged === true && Array.isArray(data.reasonCodes) && (
    (action === "browse" && data.reasonCodes.includes("cloud_browse_connection_changed"))
    || (action === "acquire" && data.reasonCodes.includes("cloud_download_connection_changed")));
  const conflict = data.listingRetired === true && ["browse", "graphSubmitBrowse", "assets"].includes(action)
    && Array.isArray(data.reasonCodes) && data.reasonCodes.length === 1 && data.reasonCodes[0] === "browse_handle_conflict";
  if (!success && payload.connectionId === connectionId() && (changed || conflict)) {
    discardPreparation();
    clearFolderTrail();
    folderRecords.clear();
    byId("folder").replaceChildren(new Option("Browse to load folders", ""));
    clearFiles();
    byId("status").textContent = conflict
      ? "The same selection identified a file and a folder. Browse again from a root location."
      : "This Drive connection changed. Browse again from a root location and select a file.";
    return;
  }
  if (action === "acquire" && !success) {
    byId("status").textContent = checkStoppedRead
      ? "Choose Check wait status to recover the original request. Check Engine before retrying."
      : retireRejectedSelection(payload, data.reasonCodes)
        || "Check the artifact in Engine before retrying. Engine may have finished the download even if the request was interrupted.";
  } else if (action === "graphSubmitAcquire" && !success && data.selectionRejected === true
      && pendingGraphSubmission && !pendingGraphSubmission.invalidated) {
    const message = retireRejectedSelection(pendingGraphSubmission, data.reasonCodes);
    if (message) byId("status").textContent = message + " Check graph status before retrying.";
  } else if (isTicketedRead(action) && data.reasonCodes?.includes("verified_read_closure_unconfirmed")) {
    byId("status").textContent = "Read may still be stopping. Choose Check read status before starting another action.";
  }
  if (action === "verifiedRead" && success) {
    byId("status").textContent = "Verified " + data.verifiedBytesRead + " bytes. The file was not opened.";
    if (catalogBinding?.sourceBinding === "graphContent") {
      byId("status").textContent += " Graph content matched.";
    }
  }
  if (action === "dicomFrame" && success) {
    byId("status").textContent = "Verified one ISO frame delivery. The tester discarded the pixels without displaying them.";
  }
  if (action === "dicomCatalog" && success) {
    byId("status").textContent = "Engine reported ISO metadata. No images were decoded or displayed.";
  }
  if (action === "revoke" && success) {
    signInAttempt = null;
    hideConsent();
    clearConnectionState();
    signInMessage("Connection revoked. Sign in again or refresh saved connections.");
  }
  if (success && ["graphSubmitAcquire", "graphStatus", "graphWatch"].includes(action)
      && data.retainedArtifact && typeof data.retainedArtifact === "object") {
    renderRetainedArtifact(data.retainedArtifact, submittedHintFor(payload, data), "graphContent");
  }
  if (action === "start") {
    const link = byId("consent");
    hideConsent();
    if (success && data.authorizationUrl && typeof data.state === "string" && data.state) {
      const url = new URL(data.authorizationUrl);
      if (url.protocol === "https:" && url.hostname === "accounts.google.com" && !url.username && !url.password && (!url.port || url.port === "443")) {
        signInAttempt = data.state;
        link.href = url.href;
        link.hidden = false;
        signInMessage("Continue to Google, then return here and choose Check sign-in result.");
      }
    }
    if (!signInAttempt) signInMessage("Couldn't start sign-in. Check the configuration and try again.", true);
  }
  if (action === "status") {
    if (signInAttempt && data.state === signInAttempt && ["pending", "processing"].includes(data.status)) {
      signInMessage("Sign-in is pending. Finish in Google, then check the result again.");
    } else {
      hideConsent();
      signInMessage("Couldn't confirm this sign-in. Check the result again or start a new sign-in.", true);
    }
  }
  if (action === "connections") {
    resetFolders();
    const rows = success && Array.isArray(data.connections) ? data.connections : [];
    const matched = expectedConnection && data.signedInConnectionId === expectedConnection
      && rows.filter(row => row.connectionId === expectedConnection).length === 1
      && rows.some(row => row.connectionId === expectedConnection && row.providerId === "google-drive");
    fillSelect("connection", rows.map(row => ({...row, label: matched && row.connectionId === expectedConnection
      ? "Just signed in · " + row.connectionId : row.connectionId})), "connectionId", "label");
    byId("connection").value = matched ? expectedConnection : "";
    if (matched) {
      signInMessage("Your new connection is selected. Choose a Drive location and browse.");
    } else if (expectedConnection) {
      signInMessage("Google sign-in succeeded, but the connection isn't ready. Check the sign-in result again.", true);
    } else {
      signInMessage(!success ? "Couldn't refresh connections. Try again." : rows.length
        ? "Choose a saved connection, or sign in to select the account you want."
        : "No ready connections. Sign in with Google to continue.", !success);
    }
  }
  if (action === "browse" || action === "graphSubmitBrowse") {
    clearFiles({resetBrowse: false, clearArtifact: true});
    if (graphBrowse) {
      if (success) {
        const {continuationToken: previous, ...location} = graphBrowsePage;
        browseContext = location;
      }
      if (success && next) {
        graphBrowsePage = {...browseContext, continuationToken: next};
        byId("graph-next-page").hidden = false;
      } else {
        clearGraphPages();
      }
    }
    if (success) {
      recordFolder(graphBrowse ? browseContext : payload);
    } else if (!graphBrowse && payload === folderTrail.at(-2)?.location
        && data.action === undefined && Array.isArray(data.reasonCodes) && data.reasonCodes.length === 1
        && ["diagnostic_transport_failed", "engine_unreachable", "engine_request_timeout"].includes(data.reasonCodes[0])) {
      // Only a local transport failure lacks an action. A provider refusal
      // cannot authorize a retry by including a transport-looking reason.
      showFolderPath("");
      byId("status").textContent = "Couldn’t reach the folder. Choose Back one level to try again.";
    } else if (!retryToken) {
      // A retryable continuation still belongs to the displayed folder.
      clearFolderTrail();
    }
    const collections = success ? data.collections || [] : [];
    folderRecords = new Map(collections.map(item => [String(item.collectionRef || item.collectionId || ""), item]));
    const folderSelect = byId("folder");
    folderSelect.replaceChildren(new Option("Select…", ""));
    for (const item of collections) {
      const ref = item.collectionRef || item.collectionId;
      if (ref) folderSelect.add(new Option(String(item.displayName || item.name || ref), String(ref)));
    }
    if (success && browseContext?.locationRef) byId("folder").value = browseContext.locationRef;
    renderAssets(success ? (data.assets || data.items || []) : []);
    // Never send a graph result's cursor through the direct browse action.
    continuationToken = graphBrowse ? null : (success ? next : retryToken);
    if (continuationToken) {
      retryPage = !!retryToken;
      pageReceipt = retryPage ? payload.pageReceipt : nextReceipt;
      if (retryPage) byId("status").textContent = "Page interrupted. Choose Load next page to retry once.";
    }
    if (!continuationToken) browseHistory.clear();
    if (!success && !retryToken) browseContext = null;
  }
  if (action === "collections") {
    clearFolderTrail();
    clearFiles();
    fillSelect("folder", success ? data.collections || [] : [], "collectionId", "displayName");
  }
  if (action === "assets") {
    clearFolderTrail();
    clearFiles({clearArtifact: true});
    renderAssets(success ? data.assets || [] : []);
  }
  if (action === "acquire" && success) {
    const publicationArtifact = data.publication?.artifactId;
    const id = data.retainedArtifactId || data.artifactId || publicationArtifact || data.artifacts?.[0]?.retainedArtifactId || data.artifacts?.[0]?.artifactId || null;
    if (id) renderRetainedArtifact({artifactId: id, contentHash:data.contentSha256, byteSize:data.byteSize},
      selectedMediaHint(payload.selectionRef), "publicationRevision");
    if (id && connectionId()) {
      catalogBinding = {id, connection: connectionId(), sourceBinding: "publicationRevision"};
      syncCatalogButton();
    }
  }
  if (action === "graphPrepareBrowse" && !success) clearGraphPages();
  if (["graphPrepareBrowse", "graphPrepareAcquire"].includes(action) && success) {
    if (action === "graphPrepareAcquire") {
      graphCancelLock = null;
      setGraphCancelStatus("");
    }
    // Both snapshots use graphAcquirePayload's fixed order and normalization.
    // Keep the original intent local. Only the opaque ticket goes to submit.
    preparedGraph = {
      ticket: {graphKind: action === "graphPrepareBrowse" ? "browse" : "acquire",
        connectionId: payload.connectionId, graphScopeId: data.scopeId, graphInvocationRef: data.invocationRef},
      selectionRef: action === "graphPrepareAcquire" ? payload.selectionRef : null,
      acquisition: action === "graphPrepareAcquire" ? JSON.stringify(payload) : null
    };
    byId("graph-kind").value = preparedGraph.ticket.graphKind;
    byId("graph-cursor").value = "";
    if (action === "graphPrepareBrowse") graphBrowsePage = payload;
  }
  if (["graphStatus", "graphWatch"].includes(action) && success) {
    byId("status").textContent = action === "graphWatch"
      ? "Graph watch advanced. Reconcile the result before starting another attempt."
      : "Graph status inspected. Reconcile the result before starting another attempt.";
    if (data.observedArtifact) {
      byId("status").textContent = "Observation only. The acquisition finished, but this result is not linked to the selected account. " +
        "To check access, enter the observed artifact ID under Retain & inspect.";
    }
    if (savedCursor) byId("status").textContent += " Watch will use the exact position saved by the local tester.";
    const locked = graphCancelLock;
    if (locked && payload.connectionId === locked.ticket.connectionId
        && payload.graphKind === locked.ticket.graphKind
        && payload.graphScopeId === locked.ticket.graphScopeId
        && payload.graphInvocationRef === locked.ticket.graphInvocationRef) {
      graphCancelLock = null;
      setGraphCancelStatus("");
    }
  }
  if (["graphPrepareBrowse", "graphPrepareAcquire", "graphSubmitBrowse", "graphSubmitAcquire", "graphStatus", "graphWatch"].includes(action) && success) {
    if (typeof data.scopeId === "string") byId("graph-scope-id").value = data.scopeId;
    if (typeof data.invocationRef === "string") byId("graph-invocation-ref").value = data.invocationRef;
    if (data.graphNextCursor && typeof data.graphNextCursor === "object") {
      byId("graph-cursor").value = JSON.stringify(data.graphNextCursor);
    }
  }
  if (["browse", "assets"].includes(action)) {
    byId("pagination").hidden = !continuationToken;
    byId("next-page").hidden = !continuationToken;
  }
}
function renderAssets(assets) {
  for (const asset of assets) {
      const downloadability = assetDownloadability(asset);
      const downloadable = downloadability !== "unavailable";
      const row = document.createElement("tr");
      const choose = document.createElement("input");
      choose.type = "radio";
      choose.name = "asset";
      choose.setAttribute("aria-label", "Select " + (asset.displayName || asset.assetId));
      choose.disabled = !downloadable;
      if (!downloadable) choose.title = isWorkspaceFile(asset)
        ? "Google Workspace-native files cannot be downloaded as binary content."
        : "Engine reports that this file is not downloadable.";
      choose.addEventListener("change", () => {
        if (selected === asset) return;
        // A download may already own a ticket before it returns any artifact.
        invalidatePendingRead();
        if (retainedArtifact) {
          // Selecting another row must not leave the last file's ISO actions armed.
          retainedArtifact = null;
          retainedArtifactDetails = null;
          byId("artifact-id").value = "";
          renderRetainedArtifact(null);
          clearResult();
        }
        selected = asset;
        selectedRow = {first, availability};
        byId("acquisition-hint").textContent = "";
        byId("selection").textContent = asset.displayName || asset.assetId;
      });
      const first = document.createElement("td");
      first.append(choose); row.append(first);
      for (const value of [asset.displayName, asset.mimeType, asset.sizeBytes]) {
        const cell = document.createElement("td");
        cell.textContent = value == null ? "—" : String(value);
        row.append(cell);
      }
      const availability = document.createElement("td");
      availability.textContent = downloadability === "downloadable"
        ? "Downloadable"
        : downloadability === "unknown" ? "Checked on acquisition" : "Unavailable";
      row.append(availability);
      byId("assets").append(row);
  }
}
function isWorkspaceFile(asset) {
  return typeof asset?.mimeType === "string"
    && asset.mimeType.toLowerCase().startsWith("application/vnd.google-apps.");
}
function assetDownloadability(asset) {
  if (!asset || typeof asset !== "object" || isWorkspaceFile(asset)
      || String(asset.kind || "").toLowerCase() === "folder") return "unavailable";
  const capability = asset.canDownload
    ?? asset.driveCanDownload
    ?? asset.capabilities?.canDownload
    ?? asset.metadata?.driveCanDownload;
  if (capability === false || capability === "false") return "unavailable";
  if (capability === true || capability === "true") return "downloadable";
  return "unknown";
}
function isDownloadableAsset(asset) {
  return assetDownloadability(asset) !== "unavailable";
}
// Local read tickets are single-use and never become Engine inputs or UI results.
const readCancel = byId("cancel-read");
const readProgress = byId("read-progress");
readCancel.hidden = true;
let stopRead = null;
function requireCleanup() {
  if (sessionExpired) return;
  // Drop all ticket and payload references. A different selection may
  // observe only whether the local worker has actually finished.
  checkStoppedRead = null;
  cleanupPending = true;
  document.querySelectorAll("button, select").forEach(button => button.disabled = true);
  readCancel.hidden = false;
  readCancel.disabled = !!pendingActions;
  readCancel.textContent = "Check cleanup";
  readProgress.textContent = "Previous operation cleanup pending. Check again before starting another action.";
}
function forgetRecovery() {
  if (checkStoppedRead) requireCleanup();
}
async function checkCleanup() {
  if (readCancel.disabled) return;
  readCancel.disabled = true;
  try {
    const state = await checkTabSession();
    if (!csrf || state?.csrf !== csrf || state.readBusy !== false) return;
    cleanupPending = false;
    readProgress.textContent = "";
    readCancel.hidden = true;
    document.querySelectorAll("button, select").forEach(button => button.disabled = false);
    syncCatalogButton();
    syncPendingGraphCancelButton();
  } catch (_) {
    // A lost status reply says nothing about the original read.
  } finally {
    readCancel.disabled = sessionExpired;
  }
}
readCancel.addEventListener("click", () => cleanupPending ? checkCleanup() : stopRead ? stopRead() : checkStoppedRead?.resume());

async function postAction(action, payload, signal) {
  if (sessionExpired) throw new Error("diagnostic_session_expired");
  const original = csrf;
  const response = await fetch("/action", {
    method: "POST", credentials: "same-origin", signal,
    headers: {"Content-Type": "application/json", "X-Drive-CSRF": original},
    body: JSON.stringify({action, payload})
  });
  if (original !== csrf) throw new Error("diagnostic_session_expired");
  if (response.status === 403) expireSession();
  if (sessionExpired) throw new Error("diagnostic_session_expired");
  return response;
}

// A reply already in the browser can outlive a successful reset in another
// tab. A check started before the reset cannot settle a later notice.
const sessionChecks = new Set();
async function actionBody(response) {
  const value = await response.json();
  while (!sessionExpired && sessionChecks.size) await Promise.all(sessionChecks);
  if (sessionExpired) throw new Error("diagnostic_session_expired");
  return value;
}

async function readAction(action, payload) {
  const response = await postAction(action, payload, AbortSignal.timeout(5000));
  const value = await actionBody(response);
  if (action === "verifiedReadProgress" && response.status === 404 &&
      value?.reasonCodes?.[0] === "verified_read_unknown") return {state:"unknown"};
  if (!response.ok) throw new Error("read_control_unavailable");
  return value;
}

// The reader sends positive Int64 revisions as decimal strings. Converting to
// a JavaScript Number can silently change the identity of the selected source.
function validateReadResult(result, payload, expected) {
  if (result?.action !== "verifiedRead" || typeof result.isSuccess !== "boolean" ||
      !Array.isArray(result.reasonCodes)) throw new SyntaxError();
  if (!result.isSuccess) {
    if (!result.reasonCodes.length || result.reasonCodes.some(code =>
      typeof code !== "string" || !/^[a-z0-9_:-]{1,128}$/.test(code))) throw new SyntaxError();
    return {action:result.action, isSuccess:false, reasonCodes:result.reasonCodes};
  }
  const id = payload.retainedArtifactId || payload.artifactId;
  const inspected = result.sourceBinding === "inspectionOnly";
  const publication = result.sourceBinding === "publicationRevision";
  if (result.diagnosticOnly !== true || result.openVerified !== false || result.reasonCodes.length ||
      (!publication && !inspected && result.sourceBinding !== "graphContent") ||
      result.acquisitionRevisionVerified !== publication ||
      (inspected ? (payload.retainedArtifactId || result.artifactId !== undefined) : result.artifactId !== id) ||
      typeof result.revision !== "string" || !/^[1-9][0-9]{0,18}$/.test(result.revision) ||
      (result.revision.length === 19 && result.revision > "9223372036854775807") ||
      typeof result.contentSha256 !== "string" || !/^[0-9a-f]{64}$/.test(result.contentSha256) ||
      !Number.isSafeInteger(result.verifiedBytesRead) || result.verifiedBytesRead <= 0 ||
      (expected && result.verifiedBytesRead !== expected)) throw new SyntaxError();
  const allowed = ["action", "isSuccess", "reasonCodes", "diagnosticOnly", "openVerified", "sourceBinding",
    "acquisitionRevisionVerified", "revision", "contentSha256", "verifiedBytesRead", "artifactId"];
  if (Object.keys(result).some(key => !allowed.includes(key))) throw new SyntaxError();
  return result;
}

function validateAcquireResult(result, payload) {
  if (typeof result.isSuccess !== "boolean" || !Array.isArray(result.reasonCodes)) throw new SyntaxError();
  if (!result.isSuccess) {
    if (!result.reasonCodes.length || result.reasonCodes.length > 32 || result.reasonCodes.some(code =>
      typeof code !== "string" || !/^[a-z0-9_:-]{1,128}$/.test(code))) throw new SyntaxError();
    return {action:"acquire", isSuccess:false, reasonCodes:result.reasonCodes,
      ...(result.connectionChanged === true ? {connectionChanged:true} : {})};
  }
  const limit = Number(payload.maximumBytes);
  if (Object.keys(result).length !== 6 || result.reasonCodes.length ||
      !payload.connectionId || payload.connectionId !== connectionId() ||
      typeof result.retainedArtifactId !== "string" || !ARTIFACT_ID.test(result.retainedArtifactId) ||
      result.retainedArtifactId !== payload.artifactId || byId("artifact-id").value.trim() !== payload.artifactId ||
      !Number.isSafeInteger(limit) || limit <= 0 || !Number.isSafeInteger(result.byteSize) ||
      result.byteSize < 0 || result.byteSize > limit ||
      typeof result.contentSha256 !== "string" || !/^[0-9a-f]{64}$/.test(result.contentSha256)) throw new SyntaxError();
  return result;
}

function isMedicalRead(action) {
  return action === "dicomCatalog" || action === "dicomFrame";
}

function isTicketedRead(action) {
  return action === "acquire" || action === "verifiedRead" || isMedicalRead(action);
}

async function readWithProgress(action, payload, isCurrent, recovery) {
  const acquiring = action === "acquire";
  const intent = acquiring ? JSON.stringify(graphAcquirePayload()) : null;
  clearResult(acquiring ? "Waiting for Engine to acquire the file…" : recovery ? "Checking read status…" : "Checking source…");
  let started;
  try {
    started = recovery ? {state:"pending", readId:recovery.ticket.readId}
      : await readAction(action + "Begin", payload);
    if (started?.state !== "pending" || typeof started.readId !== "string" ||
        !/^[0-9a-f]{32}$/.test(started.readId)) throw new SyntaxError();
  } catch (error) {
    // A lost begin reply can leave a worker with no ticket in the browser.
    requireCleanup();
    throw error;
  }
  const ticket = {readId: started.readId};
  // The Engine transfer budget precedes the bridge's bounded control wait.
  // Allow 15 more seconds for local cleanup or a status-only recovery.
  const seconds = Number(payload.maximumDurationSeconds);
  const deadlineMs = acquiring ? 1000 * (60 + (Number.isInteger(seconds) && seconds >= 1 && seconds <= 3600 ? seconds : 3600))
    : isMedicalRead(action) ? 30000 : 600000;
  let end = Date.now() + 15000 + (recovery ? 0 : deadlineMs);
  // A lost cancellation acknowledgement leaves ownership uncertain.
  // Status recovery may only poll this ticket, even after a failed poll.
  const observeOnly = recovery != null;
  let requested = recovery?.requested ?? false;
  let stop = requested;
  let closed = false;
  let unknown = false;
  let previous = recovery?.previous ?? 0;
  let expected = recovery?.expected ?? 0;
  let lost = 0;
  const uncertain = () => {
    if (isCurrent()) {
      // Only this closure holds the original local ticket. Never recreate a
      // read just because the response was lost.
      checkStoppedRead = {
        action,
        resume() {
          if (acquiring && intent !== JSON.stringify(graphAcquirePayload())) {
            clearResult("The selection or settings changed. Check the original artifact in Engine before retrying.");
            return requireCleanup();
          }
          return run(action, payload, {ticket, previous, expected, requested});
        }
      };
    }
    return {action, isSuccess:false, reasonCodes:["verified_read_closure_unconfirmed"]};
  };
  const cancel = () => {
    stop = true;
    end = Math.min(end, Date.now() + 15000);
    readCancel.disabled = true;
    readProgress.textContent = acquiring ? "Cancelling download request…" : "Stopping read…";
  };
  stopRead = cancel;
  readCancel.textContent = acquiring ? "Cancel download request" : "Cancel read";
  readCancel.hidden = observeOnly || !isCurrent();
  readCancel.disabled = observeOnly || stop || !isCurrent();
  try {
    while (Date.now() < end) {
      if (!isCurrent()) return uncertain();
      let value;
      try {
        if (!observeOnly && stop && !requested) {
          // A missing acknowledgement does not mean the stop was not sent.
          requested = true;
          const ack = await readAction("verifiedReadCancel", ticket);
          if (ack?.state !== "stopping") throw new SyntaxError();
          if (!isCurrent()) return uncertain();
        }
        value = await readAction("verifiedReadProgress", ticket);
      } catch (error) {
        if (sessionExpired) return uncertain();
        if (error?.name === "SyntaxError") throw error;
        if (!observeOnly && !acquiring) cancel();
        if (++lost >= 3) return uncertain();
        await new Promise(resolve => setTimeout(resolve, 150 * lost));
        continue;
      }
      lost = 0;
      if (value?.state === "unknown") {
        // A terminal reply can be lost after the bridge consumed it. Only a
        // session cleanup check can establish that the worker slot is free.
        unknown = true;
        return {action, isSuccess:false, reasonCodes:["verified_read_unknown"]};
      }
      if (value?.state === "stopping") {
        requested = true;
        cancel();
        await new Promise(resolve => setTimeout(resolve, 150));
        continue;
      }
      if (value?.state === "closed") {
        closed = true;
        if (value.result?.action !== action) throw new SyntaxError();
        if (acquiring) {
          if (intent !== JSON.stringify(graphAcquirePayload())) throw new SyntaxError();
          return validateAcquireResult(value.result, payload);
        }
        // render() validates the exact medical verdict and its source binding.
        return isMedicalRead(action) ? value.result : validateReadResult(value.result, payload, expected);
      }
      const count = value?.bytesRead, total = value?.totalBytes;
      if (value?.state !== "pending" || !Number.isSafeInteger(count) || !Number.isSafeInteger(total) ||
          count < previous || total < count || (expected && expected !== total)) throw new SyntaxError();
      previous = count;
      expected = total;
      if (acquiring && (count || total)) throw new SyntaxError();
      if (!stop && isCurrent()) readProgress.textContent = acquiring ? "Waiting for Engine…" : total
        ? count + " of " + total + " bytes" + (count === total ? " · Checking source…" : "")
        : "Checking source…";
      await new Promise(resolve => setTimeout(resolve, acquiring ? 500 : 150));
    }
    return uncertain();
  } finally {
    // A lost poll cannot justify stopping a recoverable acquisition.
    if (!observeOnly && !closed && !unknown && !requested && !(acquiring && checkStoppedRead)) {
      try { await readAction("verifiedReadCancel", ticket); } catch (_) { /* Server idle expiry also stops orphaned reads. */ }
    }
    if (stopRead === cancel) {
      stopRead = null;
      readCancel.hidden = !checkStoppedRead;
      if (checkStoppedRead) readCancel.textContent = acquiring ? "Check wait status" : "Check read status";
      readProgress.textContent = "";
      if (!closed && !checkStoppedRead) requireCleanup();
    }
  }
}

function clearSessionDisplay() {
  signInAttempt = null;
  hideConsent();
  clearConnectionState();
  setGraphCancelStatus("");
  readProgress.textContent = "";
  clearResult();
}

function expireSession(message = "The tester session changed. Reload this tab before continuing.") {
  if (sessionExpired) return;
  sessionExpired = localResetPending = true;
  csrf = "";
  checkStoppedRead = stopRead = null;
  cleanupPending = false;
  readCancel.hidden = true;
  if (pendingGraphSubmission) pendingGraphSubmission.invalidated = true;
  clearSessionDisplay();
  document.querySelectorAll("button, select").forEach(control => control.disabled = true);
  signInMessage(message, true);
}

// A hint carries no account data or credentials. Only the loopback bridge
// knows the current session. Never adopt another tab's session in this view.
async function checkTabSession({duringReset = false} = {}) {
  const original = csrf;
  if (!original || localResetPending !== duringReset) return;
  try {
    const response = await fetch("/session", {credentials:"same-origin", signal:AbortSignal.timeout(5000)});
    const session = response.ok ? await response.json() : null;
    if (csrf !== original || localResetPending !== duringReset) return;
    if (response.status === 403) return expireSession();
    if (typeof session?.csrf !== "string" || !session.csrf) return;
    if (session.csrf !== original) return expireSession();
    return session;
  } catch (_) {
    // Losing a focus check cannot settle an in-flight operation. Each POST
    // must still pass the server's session check at dispatch.
  }
}
function revalidateTab() {
  if (!csrf || localResetPending) return;
  const original = csrf;
  const check = checkTabSession();
  sessionChecks.add(check);
  check.then(session => {
    sessionChecks.delete(check);
    // A refused reset leaves the session usable. When revalidation fails,
    // clear only this view. A later sign-out can already own a fresh session.
    if (!session && original === csrf && !localResetPending) expireSession();
  });
}
let sessionChannel;
try {
  sessionChannel = new BroadcastChannel("drive-tester-session");
  sessionChannel.onmessage = event => {
    if (event.data === "signed-out") revalidateTab();
  };
} catch (_) { /* Storage-restricted tabs still check on focus and restore. */ }
globalThis.addEventListener?.("focus", revalidateTab);
globalThis.addEventListener?.("pageshow", event => { if (event.persisted) revalidateTab(); });

async function clearLocalSession() {
  if (!csrf || pendingActions || cleanupPending || pendingGraphSubmission) return;
  if (checkStoppedRead) {
    signInMessage("Check the previous operation’s status before signing out.", true);
    return;
  }
  const button = byId("clear-local-session");
  const controls = document.querySelectorAll("button, select");
  pendingActions++;
  localResetPending = true;
  controls.forEach(control => control.disabled = true);
  clearSessionDisplay();
  signInMessage("Clearing the tester session…");
  try {
    const response = await postAction("clearLocalSession", {}, AbortSignal.timeout(5000));
    const reply = await response.json();
    if (!response.ok || reply?.action !== "clearLocalSession" || reply.isSuccess !== true ||
        !Array.isArray(reply.reasonCodes) || reply.reasonCodes.length) throw new Error();
    const fresh = response.headers?.get("X-Drive-CSRF");
    if (!fresh || fresh === csrf) return expireSession();
    csrf = fresh;
    localResetPending = false;
    signInMessage("Signed out of the tester. Sign in with Google or refresh saved connections.");
  } catch (_) {
    // The bridge may already have rotated the session before the reply was
    // lost. Only offer a retry for the same session, never adopt a replacement.
    if (sessionExpired) return;
    if (!await checkTabSession({duringReset: true})) {
      return expireSession("Couldn’t confirm sign-out. Reload this tab before continuing.");
    }
    signInMessage("This tab is clear. Sign-out wasn’t confirmed. Finish any active operation and retry sign-out.", true);
  } finally {
    // Even a lost acknowledgement may have cleared the shared bindings.
    try { sessionChannel?.postMessage("signed-out"); } catch (_) { /* Check on focus. */ }
    pendingActions--;
    if (!localResetPending) controls.forEach(control => control.disabled = false);
    button.disabled = sessionExpired;
    syncCatalogButton();
    syncPendingGraphCancelButton();
  }
}
byId("clear-local-session").addEventListener("click", clearLocalSession);

async function run(action, payload = {}, recovery = null, expectedConnection = null) {
  if (cleanupPending || localResetPending) return;
  // Only an explicit context change may discard the one-shot result. Handlers
  // that change a location or consume a graph ticket must wait before doing so.
  if (checkStoppedRead && !recovery) return;
  if (preparedGraph && (action === "graphPrepareBrowse" || action === "graphPrepareAcquire")) {
    render("graphPrepare", {isSuccess: false, reasonCodes: ["graph_already_prepared"]});
    byId("status").textContent = "A graph is ready. Submit it or refresh connections to clear this local selection.";
    return;
  }
  checkStoppedRead = null;
  if (["acquire", "release", "delete", "revoke", "graphSubmitAcquire", "verifiedRead"].includes(action)) {
    catalogBinding = null;
    syncCatalogButton();
  }
  if (action === "start" || action === "status") {
    if (action === "start") {
      signInAttempt = null;
      hideConsent();
    }
    clearConnectionState();
    clearResult();
    byId("connection-hint").textContent = action === "start" ? "Starting sign-in…" : "Checking sign-in…";
  }
  if (action === "browse") {
    if (!payload.continuationToken) browseHistory.clear();
    clearGraphPages();
    if (preparedGraph?.ticket.graphKind === "browse") discardPreparation();
  }
  if (action === "graphPrepareBrowse") {
    if (!payload.continuationToken) clearGraphPages();
    graphBrowsePage = null;
    byId("graph-next-page").hidden = true;
    continuationToken = null;
    pageReceipt = null;
    retryPage = false;
    browseHistory.clear();
    byId("pagination").hidden = true;
    byId("next-page").hidden = true;
  }
  // A reset invalidates even a later selection of the same account. Never
  // rebind artifacts, graph recovery fields or pages from an older request.
  const request = {action, connection: connectionId()};
  activeRequest = request;
  if (action === "graphSubmitAcquire" && pendingGraphSubmission && !pendingGraphSubmission.request) {
    pendingGraphSubmission.request = request;
  }
  const isCurrent = () => activeRequest === request && request.connection === connectionId();
  const retryToken = action === "browse" && !payload.explicitRetry && payload.pageReceipt
    && payload.pageReceipt === pageReceipt && payload.continuationToken === continuationToken
    ? continuationToken : null;
  pendingActions++;
  const buttons = document.querySelectorAll("button, select");
  buttons.forEach(button => button.disabled = true);
  const acquisitionInputs = action === "acquire" ? document.querySelectorAll("input:enabled") : [];
  acquisitionInputs.forEach(input => input.disabled = true);
  if (action === "graphSubmitAcquire") syncPendingGraphCancelButton();
  byId("status").textContent = "Waiting for Engine…";
  try {
    let response;
    let data;
    try {
      if (isTicketedRead(action)) {
        data = await readWithProgress(action, payload, isCurrent, recovery);
      } else {
        response = await postAction(action, payload);
        data = await actionBody(response);
      }
    } catch (error) {
      if (!isCurrent()) return;
      const invalid = response?.ok === false || error?.name === "SyntaxError";
      // A manual retry is safe only for an interrupted read of this page.
      // Received Engine errors, including expired cursors, end the chain.
      const reason = invalid ? "diagnostic_response_invalid" : "diagnostic_transport_failed";
      render(action, {isSuccess: false, reasonCodes: [reason]}, invalid ? null : retryToken, payload, expectedConnection);
      return;
    }
    if (!isCurrent()) return;
    if (typeof data?.isSuccess !== "boolean" || (response?.ok === false && data.isSuccess)) {
      data = {isSuccess: false, reasonCodes: ["diagnostic_response_invalid"]};
    }
    const cancellationPending = action === "graphSubmitAcquire"
      && pendingGraphSubmission?.request === request
      && pendingGraphSubmission.cancelRequested;
    if (cancellationPending) {
      // A cancellation intent, including a timed-out or ambiguous response,
      // prevents a submit reply from becoming an acquisition verdict. The
      // original scope and invocation remain in the recovery fields below.
      data = {action, isSuccess: false, reasonCodes: ["graph_reconciliation_required"]};
    }
    if (action === "status" && data.isSuccess) {
      const id = data.connection?.connectionId;
      if (signInAttempt && data.state === signInAttempt && data.status === "connected"
          && data.connection?.providerId === "google-drive" && typeof id === "string" && id) {
        hideConsent();
        // A callback identifies the candidate. Only a separate fresh list
        // can make that exact connection selectable. Never browse here.
        await run("connections", {}, null, id);
        return;
      }
      data = {isSuccess: false, reasonCodes: ["sign_in_attempt_mismatch"]};
    }
    if (data.isSuccess && (action === "release" || action === "delete")) {
      const retired = payload.retainedArtifactId || payload.artifactId;
      if (retired && retainedArtifact === retired) {
        retainedArtifact = null;
        retainedArtifactDetails = null;
        renderRetainedArtifact(null);
      }
      // A tombstone may still need an explicit delete. Do not erase an ID
      // typed while this response was in flight.
      if (action === "delete" && byId("artifact-id").value.trim() === retired) {
        byId("artifact-id").value = "";
      }
    }
    const interrupted = response?.ok === true && data.action === "browse" && data.isSuccess === false
      && data.pageRetryable === true && Array.isArray(data.reasonCodes) && data.reasonCodes.length === 1
      && ["engine_unreachable", "engine_request_timeout"].includes(data.reasonCodes[0]);
    render(action, data, interrupted ? retryToken : null, payload, expectedConnection);
    if (cancellationPending) {
      byId("status").textContent = "Cancellation was requested or is uncertain. Reconcile graph status or watch before using the acquisition.";
    }
  } catch (_) {
    if (isCurrent()) render(action, {isSuccess: false, reasonCodes: ["diagnostic_response_invalid"]});
  } finally {
    if (action === "graphSubmitAcquire" && pendingGraphSubmission?.request === request) {
      const submitted = pendingGraphSubmission;
      const current = isCurrent() && !submitted.invalidated;
      if (current) restoreGraphTicket(submitted.ticket);
      if (current && submitted.cancelRequested) {
        setGraphCancelStatus("Cancellation is unresolved. Check graph status before another attempt.");
        graphCancelLock = {ticket: submitted.ticket};
      } else if (current) {
        setGraphCancelStatus("");
      }
      pendingGraphSubmission = null;
    }
    if (activeRequest === request) activeRequest = null;
    acquisitionInputs.forEach(input => input.disabled = false);
    pendingActions--;
    if (!pendingActions && !localResetPending) {
      if (cleanupPending) requireCleanup();
      else buttons.forEach(button => button.disabled = false);
    }
    syncCatalogButton();
    syncPendingGraphCancelButton();
  }
}
function retainedArtifactPayload() {
  if (retainedArtifact) return {retainedArtifactId: retainedArtifact};
  const explicit = byId("artifact-id").value.trim();
  if (explicit) return {artifactId: explicit};
  return null;
}
function selectedSelectionRef() {
  const explicit = selected?.selectionRef || selected?.opaqueSelectionRef;
  if (typeof explicit === "string" && explicit) return explicit;
  const assetId = selected?.assetId;
  return typeof assetId === "string" && /^cloud-selection:[A-Za-z0-9][A-Za-z0-9._:-]{0,255}$/.test(assetId)
    ? assetId
    : "";
}
function runRetained(action, extra = {}) {
  const reference = retainedArtifactPayload();
  if (!reference) {
    return render(action, {isSuccess: false, reasonCodes: ["retained_artifact_id_required"]});
  }
  return run(action, {connectionId: connectionId(), ...reference, ...extra});
}
document.querySelectorAll("[data-action]").forEach(button => button.addEventListener("click", () => run(button.dataset.action)));
byId("connection").addEventListener("change", () => {
  if (pendingGraphSubmission) {
    pendingGraphSubmission.invalidated = true;
    setGraphCancelStatus("The account changed. Reconcile the original graph from its owning account.", true);
  }
  resetFolders({clearResult: true});
  byId("connection-hint").textContent = "Changing the connection clears the selection, file details, and action settings.";
  syncPendingGraphCancelButton();
});
function invalidatePendingRead() {
  if (checkStoppedRead) clearResult("The request changed. Check the original artifact in Engine before retrying.");
  forgetRecovery();
  if (!isTicketedRead(activeRequest?.action)) return;
  activeRequest = null;
  clearResult();
  stopRead?.();
}
// Editing then restoring a field cannot reattach a discarded download ticket.
document.querySelectorAll('#maximum-bytes, #maximum-duration, [id^="publication-"]').forEach(field => {
  field.addEventListener("input", () => {
    if (activeRequest?.action === "acquire" || checkStoppedRead?.action === "acquire") invalidatePendingRead();
  });
});
byId("access-purpose").addEventListener("input", invalidatePendingRead);
byId("artifact-id").addEventListener("input", () => {
  invalidatePendingRead();
  const typed = byId("artifact-id").value.trim();
  // An edited field is an explicit post-reload reference. Drop the in-memory
  // binding and details so a delete/access action cannot silently target the
  // artifact remembered before the user changed the field.
  if (retainedArtifact && typed !== retainedArtifact) {
    activeRequest = null;
    clearResult();
    retainedArtifact = null;
    retainedArtifactDetails = null;
    renderRetainedArtifact(null);
  }
});
byId("view").addEventListener("change", changeBrowseView);
byId("folder").addEventListener("change", () => {
  invalidateBrowseContext();
  // Only an explicit choice changes the graph target. Rendering options or
  // restoring a select value must not redirect a new graph to a child folder.
  browseContext = selectedFolderBrowsePayload();
});
function selectedFolderBrowsePayload() {
  const connection = connectionId();
  const selectedRef = byId("folder").value;
  const folder = folderRecords.get(selectedRef);
  const folderRef = folder?.collectionRef || folder?.collectionId;
  if (!connection || !selectedRef || !folder || folderRef !== selectedRef) return null;
  const payload = {
    connectionId: connection,
    locationKind: folder.kind === "shared_drive" ? "shared_drive" : "folder",
    locationRef: folderRef
  };
  if (typeof folder.driveId === "string" && folder.driveId) payload.driveId = folder.driveId;
  return payload;
}
function openSelectedFolder() {
  if (checkStoppedRead) return;
  const payload = selectedFolderBrowsePayload();
  if (!payload) return render("openFolder", {isSuccess: false, reasonCodes: ["folder_selection_required"]});
  browseContext = payload;
  return run("browse", payload);
}
byId("open-folder").addEventListener("click", openSelectedFolder);
byId("folder-back").addEventListener("click", () => {
  if (pendingActions || checkStoppedRead || cleanupPending || localResetPending) return;
  const parent = folderTrail.at(-2)?.location;
  if (!parent || parent.connectionId !== connectionId()) return;
  if (preparedGraph) {
    byId("status").textContent = "Submit the prepared graph or refresh connections before going back.";
    return;
  }
  browseContext = parent;
  return run("browse", parent);
});
byId("folders").addEventListener("click", () => {
  if (checkStoppedRead) return;
  browseContext = {
    connectionId: connectionId(),
    locationKind: LOCATION_KINDS[byId("view").value] || "my_drive_root"
  };
  run("browse", browseContext);
});
byId("next-page").addEventListener("click", () => {
  if (!browseContext || !continuationToken) return;
  run("browse", {...browseContext, continuationToken, ...(pageReceipt ? {pageReceipt} : {}),
    ...(retryPage ? {explicitRetry: true} : {})});
});
byId("acquire").addEventListener("click", () => startAcquisition("acquire"));
byId("inspect").addEventListener("click", () => runRetained("inspect"));
byId("verify").addEventListener("click", () => runRetained("verify", {purpose: byId("access-purpose").value.trim()}));
byId("iso-frame").addEventListener("click", () => {
  syncCatalogButton();
  if (!byId("iso-frame").disabled) return runRetained("dicomFrame");
});
byId("iso-catalog").addEventListener("click", () => {
  syncCatalogButton();
  if (!byId("iso-catalog").disabled) return runRetained("dicomCatalog");
});
byId("verified-read").addEventListener("click", () => runRetained("verifiedRead", {purpose: byId("access-purpose").value.trim()}));
byId("materialize").addEventListener("click", () => runRetained("materialize", {purpose: byId("access-purpose").value.trim(), relativeOutputPath: byId("relative-output-path").value.trim()}));
byId("release").addEventListener("click", () => {
  if (window.confirm("Tombstone this retained artifact?")) runRetained("release", {purpose: byId("access-purpose").value.trim(), idempotencyKey: byId("release-idempotency").value.trim()});
});
byId("delete").addEventListener("click", () => {
  const purpose = byId("delete-purpose").value.trim();
  const idempotencyKey = byId("delete-idempotency").value.trim();
  if (!purpose) return render("delete", {isSuccess: false, reasonCodes: ["delete_purpose_required"]});
  if (!idempotencyKey) return render("delete", {isSuccess: false, reasonCodes: ["delete_idempotency_key_required"]});
  if (window.confirm("Permanently delete this retained artifact? This cannot be undone.")) {
    runRetained("delete", {purpose, idempotencyKey});
  }
});
byId("revoke").addEventListener("click", () => {
  if (connectionId() && window.confirm("Revoke this selected Google Drive connection?")) run("revoke", {connectionId: connectionId()});
});
function graphBrowsePayload() {
  const location = browseContext || {locationKind: LOCATION_KINDS[byId("view").value] || "my_drive_root"};
  return {
    connectionId: connectionId(),
    locationKind: location.locationKind,
    ...(location.locationRef ? {locationRef: location.locationRef} : {}),
    ...(location.driveId ? {driveId: location.driveId} : {})
  };
}
function graphAcquirePayload() {
  return {
    connectionId: connectionId(),
    selectionRef: selectedSelectionRef(),
    artifactId: byId("artifact-id").value.trim(),
    maximumBytes: byId("maximum-bytes").value.trim(),
    maximumDurationSeconds: byId("maximum-duration").value.trim(),
    publication: publicationPayload()
  };
}
function startAcquisition(action) {
  if (pendingActions || cleanupPending || checkStoppedRead || localResetPending) return;
  const payload = graphAcquirePayload();
  // Report the existing one-shot ticket before checking a second draft.
  if (action === "graphPrepareAcquire" && preparedGraph) return run(action, payload);
  const publication = payload.publication;
  const hint = byId("acquisition-hint");
  const invalid = [];
  const positiveInteger = value => /^[0-9]{1,32}$/.test(value)
    && Number.isSafeInteger(Number(value)) && Number(value) > 0;
  if (!ARTIFACT_ID.test(payload.artifactId)) invalid.push("artifact ID");
  if (!positiveInteger(payload.maximumBytes)) invalid.push("maximum bytes");
  if (!positiveInteger(payload.maximumDurationSeconds) || Number(payload.maximumDurationSeconds) > 3600)
    invalid.push("duration (1–3600 seconds)");
  if (!publication.fileName) invalid.push("file name");
  if (!publication.role) invalid.push("retention role");
  if (!publication.retentionPolicyId) invalid.push("retention policy ID");
  if (!publication.idempotencyKey) invalid.push("idempotency key");
  hint.textContent = !payload.connectionId || !payload.selectionRef
    ? "Select a connection and a downloadable file from the current listing."
    : invalid.length ? "Enter valid values for the following fields — " + invalid.join(", ") + "." : "";
  if (hint.textContent) {
    clearResult("Acquisition did not start. Check the selection and required fields.");
    byId("status").dataset.failed = "true";
    return;
  }
  return run(action, payload);
}
function graphRecoveryPayload({includeCursor = false} = {}) {
  const scopeId = byId("graph-scope-id").value.trim();
  const invocationRef = byId("graph-invocation-ref").value.trim();
  if ((scopeId && !invocationRef) || (!scopeId && invocationRef)) {
    return {error: "graph_recovery_fields_required"};
  }
  const payload = {graphKind: byId("graph-kind").value};
  if (connectionId()) payload.connectionId = connectionId();
  else if (!scopeId) return {error: "graph_recovery_fields_required"};
  if (scopeId) {
    payload.graphScopeId = scopeId;
    payload.graphInvocationRef = invocationRef;
  }
  if (includeCursor) {
    const text = byId("graph-cursor").value.trim();
    if (text) {
      try {
        payload.graphCursor = JSON.parse(text);
        if (unsafeCursorPosition(payload.graphCursor)) return {error: "graph_cursor_invalid"};
      } catch (_) {
        return {error: "graph_cursor_invalid"};
      }
    }
  }
  return {payload};
}
byId("graph-prepare-browse").addEventListener("click", () => run("graphPrepareBrowse", graphBrowsePayload()));
byId("graph-next-page").addEventListener("click", () => {
  if (pendingActions || !graphBrowsePage?.continuationToken || byId("graph-next-page").hidden
      || graphBrowsePage.connectionId !== connectionId()) return;
  return run("graphPrepareBrowse", graphBrowsePage);
});
byId("graph-prepare-acquire").addEventListener("click", () => startAcquisition("graphPrepareAcquire"));
byId("graph-submit").addEventListener("click", () => {
  if (pendingActions || cleanupPending || checkStoppedRead) return;
  const ticket = preparedGraph?.ticket;
  if (!ticket || ticket.connectionId !== connectionId()) {
    return render("graphSubmit", {isSuccess: false, reasonCodes: ["graph_not_prepared"]});
  }
  if (ticket.graphKind !== byId("graph-kind").value
      || ticket.graphScopeId !== byId("graph-scope-id").value.trim()
      || ticket.graphInvocationRef !== byId("graph-invocation-ref").value.trim()
      || (ticket.graphKind === "acquire" && preparedGraph.acquisition !== JSON.stringify(graphAcquirePayload()))) {
    render("graphSubmit", {isSuccess: false, reasonCodes: ["graph_binding_mismatch"]});
    byId("status").textContent = "The selection or settings changed. Restore the prepared values or refresh connections to start over.";
    return;
  }
  preparedGraph = null;
  if (ticket.graphKind === "acquire") {
    // Status and Watch may arrive after the selection changes. Snapshot only
    // the hint for this submitted ticket, never the name or provider record.
    submittedMediaHint = {...ticket, artifactId: byId("artifact-id").value.trim(),
      hint: selectedMediaHint(selectedSelectionRef())};
    pendingGraphSubmission = {
      connectionId: ticket.connectionId,
      selectionRef: selectedSelectionRef(),
      ticket: Object.freeze({
        connectionId: ticket.connectionId,
        graphKind: "acquire",
        graphScopeId: ticket.graphScopeId,
        graphInvocationRef: ticket.graphInvocationRef
      }),
      invalidated: false,
      cancelRequested: false,
      request: null
    };
    setGraphCancelStatus("Cancellation is available while Engine processes this acquire.");
  }
  return run(ticket.graphKind === "browse" ? "graphSubmitBrowse" : "graphSubmitAcquire", ticket);
});
byId("graph-status").addEventListener("click", () => {
  const recovery = graphRecoveryPayload();
  if (recovery.error) return render("graphStatus", {isSuccess: false, reasonCodes: [recovery.error]});
  run("graphStatus", recovery.payload);
});
byId("graph-watch").addEventListener("click", () => {
  const recovery = graphRecoveryPayload({includeCursor: true});
  if (recovery.error) return render("graphWatch", {isSuccess: false, reasonCodes: [recovery.error]});
  run("graphWatch", recovery.payload);
});
byId("graph-cancel").addEventListener("click", () => {
  const idempotencyKey = byId("graph-cancel-idempotency").value.trim();
  if (!/^[A-Za-z0-9._:-]{1,128}$/.test(idempotencyKey)) {
    if (pendingGraphSubmission) {
      setGraphCancelStatus("Enter a valid cancellation idempotency key.", true);
      return;
    }
    return render("graphCancel", {isSuccess: false, reasonCodes: ["graph_cancel_idempotency_key_required"]});
  }
  const pending = pendingGraphSubmission;
  if (pending) {
    const ticket = pending.ticket;
    if (pending.invalidated || ticket.connectionId !== connectionId()) {
      setGraphCancelStatus("The account changed. Reconcile the original graph from its owning account.", true);
      return;
    }
    if (pending.cancelRequested) return;
    pending.cancelRequested = true;
    syncPendingGraphCancelButton();
    setGraphCancelStatus("Sending cancellation request…");
    const payload = {
      connectionId: ticket.connectionId,
      graphKind: "acquire",
      graphScopeId: ticket.graphScopeId,
      graphInvocationRef: ticket.graphInvocationRef,
      idempotencyKey
    };
    // This request intentionally does not call run(). It cannot replace the
    // submit request, render its late response, or infer graph settlement.
    postAction("graphCancel", payload, AbortSignal.timeout(5000))
      .then(async response => {
        const data = await actionBody(response);
        if (!response.ok || typeof data?.isSuccess !== "boolean") throw new Error("diagnostic_response_invalid");
        if (pendingGraphSubmission !== pending || pending.invalidated || connectionId() !== ticket.connectionId) return;
        if (data.isSuccess) {
          setGraphCancelStatus("Cancellation requested. Reconcile graph status or watch before another attempt.");
        } else {
          setGraphCancelStatus("Cancellation was refused. Reconcile graph status before retrying.", true);
        }
      })
      .catch(() => {
        if (pendingGraphSubmission !== pending || pending.invalidated || connectionId() !== ticket.connectionId) return;
        setGraphCancelStatus("Cancellation response was unavailable. Reconcile graph status before retrying.", true);
      })
      .finally(() => {
        if (pendingGraphSubmission === pending) {
          syncPendingGraphCancelButton();
        }
      });
    return;
  }
  if (graphCancelLock) {
    setGraphCancelStatus("Cancellation is unresolved. Check graph status or watch before another attempt.", true);
    return;
  }
  const recovery = graphRecoveryPayload();
  if (recovery.error || !connectionId()) {
    return render("graphCancel", {isSuccess: false, reasonCodes: [recovery.error || "graph_not_prepared"]});
  }
  run("graphCancel", {...recovery.payload, idempotencyKey});
});
// A click before the initial session arrives would send an empty token and
// look like an expired tab. Keep the form inert until it has a session.
fetch("/session", {credentials: "same-origin", signal: globalThis.AbortSignal?.timeout?.(5000)}).then(response => {
  if (!response.ok) throw new Error();
  return response.json();
}).then(session => {
  if (sessionExpired || typeof session?.csrf !== "string" || !session.csrf) throw new Error();
  csrf = session.csrf;
  byId("clear-local-session").disabled = !csrf || !!pendingActions;
  if (session.readBusy === true) requireCleanup();
  byId("session-start").hidden = true;
  byId("tester").inert = false;
}).catch(() => {
  byId("session-start").textContent = "The local tester session is unavailable. Reload this tab to try again.";
});
