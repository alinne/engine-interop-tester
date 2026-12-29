# Google Drive diagnostic app

This local browser app consumes Engine's connection routes. It is separate from Vault and does
not host Engine, implement Google OAuth, retain downloads, or define shared connection behavior.
Start it with Python 3.11 or newer; there are no dependencies to install:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 src/drive-diagnostics/server.py
```

Open `http://127.0.0.1:8765`. Without Engine configuration, the UI opens but every action returns
`diagnostic_configuration_required`; this is layout inspection, not a simulated connection.

Supply configuration through the launcher's environment, never URL parameters or browser storage:

- `ENGINE_BASE_URL`: the selected Engine origin, HTTPS for remote hosts; local HTTP is limited to
  explicit loopback addresses. No credentials, path, query or fragment in the origin.
- `ENGINE_CERTIFICATE_SHA256`: required for remote HTTPS; the approved Engine TLS leaf certificate
  SHA-256 pin. Normal CA and hostname validation also remain enabled.
- `ENGINE_ACCESS_TOKEN` supplies the authorized Engine session for Drive and artifact inspection.
- The launcher can supply `ENGINE_DICOM_CATALOG_ACCESS_TOKEN` for an independently authorized
  catalog reader. Add `ENGINE_DICOM_FRAME_ACCESS_TOKEN` for frame checks. A frame reader
  requires a catalog reader. Omit unused variables entirely. See [ISO reader sessions](#iso-reader-sessions).
- `ENGINE_CONSUMER_ID`: the authorized tester consumer identity registered with Engine.
- `ENGINE_PRODUCT_ID`, `ENGINE_ENVIRONMENT_ID`: the configured Engine OAuth app registration.
- `ENGINE_TENANT_ID`, `ENGINE_WORKSPACE_ID`, `ENGINE_USER_ID`: the existing authorized owner scope.

Do not paste secrets into this document, Git, screenshots, shell command history or chat. Use the
existing secret manager or launcher. The app never registers raw Google credentials. TLS validation
remains enabled, redirects are rejected, environment proxies are disabled, and responses are bounded.

## Current executable scope

1. Check Google OAuth application readiness through Engine.
2. Start Engine-owned authorization, follow the validated Google consent link, return here and check
   the Engine-owned callback result. A fixed loopback return relays the callback to Engine;
   this app performs no provider token exchange.
3. Choose **Check sign-in result** in the tab where sign-in started. The tester checks the current
   authorization attempt and owner, then loads a fresh list of operational Drive connections.
   **Just signed in** marks the one matching ID when Engine reports it ready with configured
   Google OAuth credentials. If the match is missing or ambiguous, the selection stays blank.
   Check the result again once Engine is ready. **Refresh connections** loads saved choices
   without selecting one. Only ready connections for the exact configured owner appear.
   The tester keeps the consent URL and OAuth state out of the diagnostic panel.
   To change accounts, finish any pending read or status check and choose **Sign out of tester**.
   This clears the current tab and the loopback tester’s shared account bindings, including
   the consent attempt and any unread result. The bridge rejects requests from the old
   session, including requests still arriving when sign-out finished. Only the tab that
   received confirmation can continue without reloading. Other tabs check the session on
   a sign-out notice, on focus and on return from browser history. While these checks are
   pending, the tab withholds incoming results, even if a download already finished. If
   the session changed or the tab cannot confirm it, the tab clears its view and asks
   for a reload. When sign-out is refused during an active read, finish or cancel that
   read and retry sign-out. A suspended or offline tab may still
   show earlier results until it reconnects and checks. Close those tabs before sharing
   the screen. If confirmation is lost, the tab checks whether the original session
   is still active. Retry sign-out only when offered. If the session changed or the
   check failed, reload the tab before signing in again.
   Google stays signed in. Engine keeps its credentials, saved connections, retained files
   and running jobs. Use **Sign in with Google** to choose the next account, then check the
   result and browse again. **Revoke selected connection** remains a separate provider action.
4. Select a connection and browse My Drive, Shared with me, Shared drives, or a selected shared-drive
   folder through the optional canonical browse projection. Continuation cursors are sent back only
   with the same connection, location, page size and browse mode. The tester rejects repeated
   cursors and tracks at most 128 distinct continuation tokens per listing. Refreshing the
   connections clears the page and ticket bindings, even if you select the same account again.
   Direct browsing and graph preparation accept a folder or shared drive only after a
   successful browse for that connection returned the matching handle and location type.
   Each folder or shared drive in the page must have a `collectionId` and an explicit
   `kind` of `folder` or `shared_drive`. Duplicate folder handles, control characters
   in folder or drive IDs, malformed rows and pagination fields outside the nested
   result invalidate the whole page and its cursor. A legacy folder list alone
   cannot supply a browse handle.
   Any tenant, connection or provider named on a browse ticket, page or row
   must match the active request. Engine still authorizes the operation.
   Starting a direct browse discards an unsent browse preparation for that
   connection. Submitted jobs remain available for status checks. A late reply
   cannot replace a newer listing, advance its cursor or consume a new ticket.
   Files may have the same display name. Select by the handle returned for that file.
   The tester rejects a page if a file handle refers to two rows, also identifies a
   folder, or conflicts with another selection field on the file. If a handle
   changes between file and folder across pages on the same connection, the tester
   rejects the new page and its cursor. It clears the listing and unsent requests.
   Browse again from a root location. This check covers direct and graph browsing
   and explicit file selections from legacy listings. Submitted jobs, retained
   files and other connections remain available. A plain provider file ID can
   describe a row but cannot authorize a download. Direct acquisition
   and graph preparation both require one selection from the current connection.
   Engine checks that the selection is still valid and that the account still has access.
   **Back one level** opens the first page of the previous location with a fresh
   metadata request, including after a graph browse. It follows the route you took
   through shortcuts. It never replays a graph or a page cursor. Submit any prepared
   graph first. The tab remembers up to 128 locations and shows an ellipsis when
   earlier entries fall off. **Browse selected view** returns to the root. Changing
   accounts or views clears the path, as does a refusal from Engine. If a network
   interruption between the browser, bridge or Engine prevents the return, choose
   **Back one level** again to request a fresh listing. No files stay selected.
   If the next page fails to load over the network, the folder path stays visible.
   Choose **Load next page** once to retry the interrupted page. The local bridge binds the
   retry to the last direct browse request and asks Engine to check access and read the page
   again. This works even if the reply was lost after Engine returned the page. A second
   interruption, refusal, or expired cursor ends the listing. Browse the location again
   to restart. The retry never submits a graph or repeats an import.
   Switching connections, refreshing the list, starting or checking sign-in, and successful
   revocation also reset the file name, subject IDs, purposes, retention settings, output path,
   and action keys to their page defaults. Byte and time limits stay as entered. Browsing a
   different location on the same connection keeps the publication draft.
   The legacy folder/file routes remain available for comparison. Each folder list keeps
   the connection that requested it, even when two replies arrive out of order. The tester
   rejects incomplete search results and conflicting page identities before saving file
   choices or continuation tokens.
   The browser serializes account changes with active downloads. If a caller resets the
   Python client during a direct or graph acquisition, the tester interrupts its local
   wait and reports `connection_binding_changed`. A request validated before the reset
   cannot claim a new download slot, consume the next account's prepared graph or discard
   its page cursor, even when the same connection ID appears again. A late reply cannot
   change the new session.
   Check the original acquisition or revocation in Engine before retrying. Interrupting
   the local wait does not cancel the Engine job or undo a publication.
   A partial HTTP response cannot confirm consent, supply a page, or prove acquisition.
   The tester rejects range replies, ambiguous framing and responses shorter than their
   declared length, even if the received text looks complete. If the consent callback
   was interrupted, check sign-in status before starting a new attempt.
5. Select one ISO/DICOM candidate and explicitly acquire it through the retained-source operation,
   then inspect, verify, materialize, tombstone, or permanently delete the returned opaque artifact
   reference when those optional routes are projected. After a reload, the retained-artifact ID
   field can be used to request the same lifecycle operations; the client validates the opaque ID
   before constructing a route, and Engine checks access against the authenticated owner scope.
   Engine authorizes access. While a receipt is in memory, the tester also checks that
   the selected connection matches the one that acquired the file. Re-entering the ID
   cannot bypass that check.

   Before direct acquisition or graph preparation, enter an opaque artifact ID, a positive
   byte limit, a duration of 1–3600 seconds, a file name, a role, an approved retention
   policy ID and an idempotency key for this publication. The tester checks the artifact
   ID against the same rules used to read it. It never selects a policy or creates a key
   on your behalf.

   For a direct acquisition, the bridge checks the publication record against the
   selected Drive connection and the SHA-256 fingerprint of the exact selection handle.
   It requires the source kind `external-media` and provider `google-drive` even when
   Engine reuses identical content or returns an earlier publication. Missing or
   conflicting evidence leaves the acquisition unconfirmed. Check the original
   artifact and idempotency key before retrying. A matching file hash alone cannot
   identify the selected file. The bridge keeps this metadata out of the browser.

   Graph preparation uses a separate binding. Prepare must return a complete Engine
   ticket for the selected account and file.
   The tester checks the invocation, scope, root job, graph hash and UTC expiry.
   Engine decides whether the ticket has expired. If Status, Watch or Cancel
   names a different account, file or job, the tester keeps the last confirmed
   cursor and the pending download. Use Status with the original ticket before
   starting another acquisition.

   If Engine explicitly reports a source change, a rejected selection or an access
   denial, browse again before choosing that file. The tester removes the rejected
   choice and any matching unsubmitted acquisition preparation. Other files and
   submitted jobs keep their state. Any returned selection handles must agree
   with the chosen file. A plain provider asset ID can accompany a selection.
   A conflicting handle, a failed graph job with output, or an ambiguous HTTP
   error leaves the selection in place. Use Status with the original ticket
   to check a submitted job before trying again.

   If Engine confirms that the Drive connection changed, start at a root location
   and select the file again. The tester clears that connection's folders, files,
   page and retry cursors, and unsubmitted graph preparations. Published receipts
   and submitted jobs remain available for recovery. A failed job in Status or
   Watch cannot identify a rejected file. The current download route can return
   HTTP 502 when the account changes. That response leaves the cause unresolved,
   so the tester keeps the listing. Check Engine before retrying.

   For recovery after a lost
   response, use the acquisition graph from the start. Inspecting an artifact by ID
   alone cannot associate it with an interrupted direct request.

   **Inspect** compares the published size, SHA-256 and any known revision with the
   receipt. **Verify** asks Engine to check integrity. Engine's acknowledgement omits
   revision and content identity, so for a known receipt the tester also inspects the
   source before and after that request. All three calls share one deadline and use
   the same purpose. The two observations must match each other and the receipt.
   These checks cannot establish an atomic read or open a file. Without a receipt,
   Verify describes only the current Engine artifact. A pending graph must return
   its retained handle before Verify can run.

   Tombstone and delete require an explicit purpose and idempotency key;
   permanent delete additionally requires the fixed UI confirmation. The UI never auto-acquires,
   opens bytes, or falls back to the legacy public import path. Provider resource keys, raw refs,
   local paths and content are removed from the browser projection.
   A direct acquisition can take the selected transfer time plus a short wait for the receipt.
   **Cancel download request** closes the connection to Engine. This can interrupt the download,
   but Engine may still publish the artifact. If the result
   is uncertain, choose **Check wait status** when available and inspect the original artifact
   in Engine before retrying. The acquisition graph offers a separate Engine cancellation operation.
   **Materialize verified artifact** asks Engine to copy the file under its approved output
   root. The tester checks the returned artifact ID, SHA-256, byte count and integrity verdict.
   It compares the content with the acquisition receipt when available and refuses a pending
   acquisition. A manually entered ID stays unbound. A successful copy proves neither application
   access nor opening. If a reply is lost, check the destination before requesting another copy.
6. Prepare and explicitly submit browse/acquire graphs using Engine-issued invocation handles.
   When a browse graph returns another page, choose **Prepare next browse page** and then
   **Submit prepared graph**. Each page requires a fresh ticket. Direct browsing and graph
   observation use separate cursors. Keep the displayed graph kind, scope and invocation
   unchanged when submitting a prepared ticket. For acquisition, the selected file, artifact
   ID, transfer limits and publication settings must still match. A second prepare leaves
   the original ticket available. To discard an unsubmitted selection, refresh connections.
   Refreshing does not cancel a running Engine job.
   While an acquisition graph runs, enter a cancel idempotency key and choose **Request graph
   cancellation**. The tester sends one request for the original connection, scope and invocation.
   The browser waits up to five seconds for the acknowledgement. A timeout leaves the outcome
   unknown. Even an acknowledgement only confirms the request. Use **Reconcile graph status**
   or **Watch from cursor** to check the job before attempting another cancellation or using
   the result. A late submission reply cannot make an acquisition available after a cancel request.
   Cancelling a prepared graph consumes that ticket even if the cancellation reply is lost.
   You can still check its status. Only a status or watch request made after the cancellation
   attempt can enable another attempt. Only a submitted acquisition can grant local file access.
   A delayed preparation cannot replace a job already in progress.
   For each job, the tester checks that Engine’s `currentState` and `terminalDisposition`
   agree. A paused or pausing job keeps its file pending. If either field is missing,
   the two disagree, or a row contains an alternate state field, the tester returns
   `graph_binding_mismatch`. The same applies when a status or watch reply labels
   a finished graph as running. It keeps the prior cursor and leaves file access unchanged.
   Check status again on the same ticket. The displayed job states exclude nested activity details.
   Once status or watch confirms a terminal outcome, a later reply cannot reverse it,
   reopen the job or apply to a replacement ticket. A matching repeat can advance the cursor.
   Recover the opaque retained artifact descriptor from durable job status. After a reload, status
   and watch require the saved scope and invocation handle. A recovered handle permits
   observation only, even with a connection selected. It cannot submit or cancel a job.
   When a recovered acquisition finishes, the result lists the ID, hash and byte count
   under `observedArtifact`. The tester leaves the current file selection unchanged.
   To check access separately, enter that ID under **Retain & inspect** and choose
   **Inspect retained artifact**. Engine checks access to the supplied ID.
   Watch uses the last position saved in the local tester. If the browser cannot represent
   a job sequence exactly, the cursor field stays blank. Leave it blank and choose **Watch from cursor**.
   After restarting the tester, use **Reconcile graph status** to recover the current position. A changed
   starting cursor, root job, graph fingerprint or job identity cannot settle the import.
   A retry requires status reconciliation and a fresh prepare. The tester never automatically
   resubmits an uncertain import. Sanitized
   transport failures remain failures even when a host returns HTTP 200 with an unsuccessful
   semantic result. A successful response with a mismatched invocation or connection binding is
   rejected and cannot restore a retained artifact; an HTTP failure without an invocation binding
   preserves the original Engine reason instead of being rewritten as a local binding mismatch.
7. Revoke a selected connection only after an explicit confirmation.

The pinned Engine contract projects 26 operations, including graph prepare, submit, status,
watch, cancel, retained-artifact access and the DICOM catalog and frame routes. The tester offers separate checks for ISO metadata counts and a single published frame.
Refresh the projection only from the reviewed
committed Engine source and keep its source commit and hashes together. An unavailable host
capability remains `capability_unavailable`;
projected routes do not prove runtime qualification. Verified reads are consumed server-side with
bounded streaming and return only a byte count and SHA-256 hash. The diagnostic never renders medical content or
implements ISO/DICOM parsing; those remain consumer application responsibilities.

## Verify first ISO frame

Use an authorized synthetic ISO over pinned HTTPS. The Engine broker chooses the
`production` purpose for both medical routes. These requests accept no purpose override.
The tester leaves it out of the publication defaults. Include it in the allowed purposes
only when authorized. Keep `drive-diagnostics.inspect` for the separate source checks.

Acquire directly for a publication revision, or prepare and submit the acquisition
graph. For the graph, use Status or Watch to obtain the terminal content hash and byte
count, then run **Verified read** on that retained item in the same connection. The
tester compares both values with the full stream and checks the observed revision
before and after reading. A successful result remains `graphContent`. The acquisition
revision is unknown. A typed ID, a pending graph or inspection alone cannot enable
these checks. After an account reset, start a fresh acquisition.

If **Inspect**, **Verify**, **Verified read** or **Materialize** fails for a
retained source, the tester blocks ISO catalog and frame requests for that
source. This includes a cancelled read, a copy failure that reaches the
tester while a read is finishing, and a denied, mismatched or interrupted
source inspection before, between or after ISO requests. A late failure from a superseded receipt cannot block
its replacement. Select the retained item in the original
connection and run **Verified read** again. Entering its ID by hand, repeating
the publication or checking metadata alone cannot restore access. If the
revision or bytes have changed, acquire the new version under a fresh ID.

Verified reads, ISO catalogs and frame checks require a complete response.
The tester rejects a `Content-Range` header even when the status is 200
and the body otherwise matches the expected length and digest.

The tester uses the selected Drive file's name and MIME type to guide the ISO
controls. For a graph it remembers the hint for the submitted connection,
invocation and artifact, even if you select another row before Status or Watch
returns. A standalone DICOM can use **Verified read** to check its bytes.
The tester cannot open a standalone DICOM yet.

If the type is unclear, **I acquired an ISO** enables the two ISO checks only
for the current bound source. This button sends no request. Neither the file
name nor your confirmation proves the format. Engine validates the image when
you request metadata or a frame. Changing the file or editing the artifact ID
clears the binding. Typing the original ID back in cannot restore it.

### ISO reader sessions

**Inspect ISO metadata** returns counts only. **Verify first ISO frame** requests a fresh
catalog and one frame. The selected broker must support each requested operation and
authorize every read. The tester cannot grant access or combine broker profiles. Only use
Engine API credentials issued for this consumer. Never copy Google tokens or private app
host credentials into the tester. The browser cannot supply the reader, route, member path,
hash, generation or revision. A denial stops the check without trying another credential.

With both reader variables absent, the original single-session behavior remains. The
tester checks the tenant with that credential before inspection. A successful Drive
connection alone does not establish permission to read medical data.

When a catalog reader is configured, all sessions must be distinct and use the same
pinned HTTPS broker, tenant and consumer. Inspection requires `media-artifact.read`.
It can retain ordinary Drive permissions but cannot use a reserved publisher or medical
reader identity or medical read scopes. The catalog principal `isolated-dicom-catalog`
must have the `DicomCatalogReader` role with only `media-artifact.dicom-catalog.read`.
A frame check also requires `isolated-dicom-frame` with the `DicomFrameReader` role
and only `media-artifact.dicom-frame.read`. Each dedicated credential goes only to its
reviewed read route and the broker's `auth.whoami` endpoint.

The tester checks each session before use and again before accepting success. This mode
requires the broker to return its instance ID and the session ID even on versions where
those fields are optional. A missing identity, changed principal, role, scope, session
or lifetime, or a different broker or tenant stops the check. Identity comparisons stay
inside the current action. Each request shares its deadline and cancellation control.
Review any changed route together with the Engine projection and the tester's route pins.

The loopback HTTPS fixtures in `tests/drive-diagnostics/test_reader_binding.py` exercise
these checks with synthetic sessions. They cannot establish that an installed broker
offers the required combination of Drive, inspection and medical readers.

The first verified DICOM instance in UTF-8 path order must be a Secondary Capture candidate
with explicit VR little endian transfer syntax. A reported frame count other than one
stops the check. If the count is absent, Engine decides whether it can deliver a single
frame. There is no fallback to another member. The tester rechecks publication identity
before the catalog, between requests and after delivery. The response must match the
tenant, source, selected member, UIDs and fresh generation. The client checks the Gray8
layout, canonical base64, byte count and SHA-256 under the 12 MiB wire and 8 MiB pixel
limits. Both checks share the client's single read slot. Each action has one deadline of
at most 30 seconds. Use **Cancel read** to stop a pending frame check. The browser
uses a local ticket for progress, cancellation and recovery. The bridge reports closure
only after the reader exits. Programmatic callers can pass the same read control.

Before reporting either result, the tester rechecks the original source receipt as
it closes the read. A release or delete request for that file during the check
invalidates the result even if cleanup cannot be confirmed. While that request is
pending, the tester refuses new ISO checks for the same file.

The browser gets a verdict only. The tester never writes the frame to disk or presents it.
The in-memory check drops sample buffers after use. Python cannot guarantee secure erasure.
A successful check confirms delivery of this frame only. Opening a standalone DICOM file,
opening the selected original through an app session, and displaying an image each require
separate evidence. Engine remains responsible for authorization, audit and decoding.
Run the synthetic checks with
`python3 -B -m unittest discover -s tests/drive-diagnostics -p 'test_frame_check.py'`.

## Catalog handoff boundary

The Engine `media-device dicom-catalog` command is the canonical catalog handoff for an
authorized retained artifact. Its request binds the artifact ID, revision and source SHA-256;
the CLI validates the response with Engine's catalog contract before returning metadata.
This command exists in the committed Engine source pinned by this tester. It requires an
explicitly selected, already-built CLI, a pinned HTTPS Engine origin and an Engine token file.
It does not start Engine, build a CLI, acquire Google credentials or grant artifact access.

The standalone POSIX adapter projects only counts and status, discards private metadata,
and removes its private temporary request document after confirmed process-group cessation:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 src/drive-diagnostics/catalog_cli.py \
  --executable /approved/path/engine --executable-sha256 APPROVED_BINARY_SHA256 \
  --base-url https://engine.example --certificate-sha256 ENGINE_CERTIFICATE_SHA256 \
  --token-file /approved/private/token-file --artifact-id RETAINED_ARTIFACT_ID \
  --revision 1 --source-sha256 RETAINED_SOURCE_SHA256
```

Use the actual retained artifact revision and digest, and the approved binary's digest from
its qualified publication. The executable checksum is an invocation pin, not proof of its
dependency closure or source provenance. The existing token file must be private and remains
owned by its credential provider. Tokens never enter arguments, output or the child environment.
Only the explicit executable runs; no shell, PATH search, automatic build or host startup occurs.
The adapter caps stdout at 16 MiB, discards stderr and has a finite process deadline plus a
five-second settlement bound. It requires POSIX `waitid/WNOWAIT` and default `SIGCHLD` handling
to retain the leader identity until the last group signal. It joins that child and observes group
absence before deleting the request. This is custody of the trusted executable's process group;
executables that detach children into other groups/sessions require a supported host supervisor
and are outside this adapter's qualification. It does not prove arbitrary descendant closure.
An `engine_cli_close_uncertain` failure takes precedence over success, timeout or cancellation.
It retains the `engine-catalog-request-*` private directory (`0700`, request `0600`) in the
system temporary root for the invoking operator's recovery; it does not print private paths.
In-process callers receive the directory and original process object on the exception. Preserve
that custody and review within 24 hours; retire through its supported owner only after actual
closure is established. No automatic retry or cleanup is authorized by the error.
An interrupted exit observation retries within the invocation deadline. If the observer fails
irrecoverably, the adapter refuses further numeric group signals because ownership may be lost.
The standalone CLI cannot retain its in-memory process owner after exiting in that state;
recovery requires the invoking host's supported owner/watchdog. Use the in-process interface
with that owner when recoverable lifetime custody is required. Request retention alone is not
proof of a joined process, and this diagnostic is not a production process supervisor.
Synthetic
adapter tests exercise that boundary; running them does not qualify a real Engine/Google/medical
host. The browser UI does not automatically invoke this standalone command.

Catalog acceptance is metadata evidence only. It does not prove pixel decoding, display,
successful ISO opening or live Google Drive qualification. The medical owner retains those
execution and qualification boundaries. A failed command, timeout or malformed response must
remain a failed handoff; no fallback parser or local file opening is permitted here.

## Contract authority and proof

Before acquisition, an Engine administrator must register a retention policy in the selected tenant
through Engine's authenticated privacy retention-policy API. Enter its exact policy ID and matching
retention class in the form; a policy name in this UI does not create a policy. Publication requires
the canonical `storage` purpose as well as the purpose used for subsequent inspection and reads.
The form includes both purposes by default and leaves the policy ID empty to avoid implying that
an unprovisioned policy exists. Keep diagnostic retention finite and separate from production policy.

For download proof, record the successful acquisition's byte size and SHA-256, then click
**Verified read (discard bytes)**. Its complete streamed byte count and SHA-256 must match the
publication. This proves the bytes crossed both Drive-to-Engine and Engine-to-consumer boundaries
without displaying content or saving a second copy. HTTP success alone is insufficient. A failed
graph must be reconciled before preparing a new attempt; use a fresh publication idempotency key
when changing publication metadata.

`src/drive-diagnostics/contracts.json` is a generated consumer projection of the seven baseline Engine
route declarations plus any optional browse/retained-artifact declarations present in the selected
committed source. It retains the selected source commit and SHA-256 for every projected source file.
Refresh only from committed Engine source, review the projection, then run:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 scripts/ops/Sync-DriveContracts.py --engine-root /path/to/engine
PYTHONDONTWRITEBYTECODE=1 python3 scripts/ops/Sync-DriveContracts.py --engine-root /path/to/engine --check
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests/drive-diagnostics
node --check src/drive-diagnostics/web/app.js
```

The repository verifier always compares the projection against its recorded immutable Engine commit.
Supply `-EngineRoot` or `ENGINE_CONTRACT_SOURCE_ROOT` outside the normal Workbench layout. It does
not change or read uncommitted Engine source to verify that pinned input.

Browse operations are catalogued **internal** by the selected Engine contract. This internal tester
does not promote them to a stable consumer SDK. Use only an Engine host that deliberately exposes
them to the authorized scope. A missing route, failed authorization or HTTP-200 semantic failure
remains a failure. The Python consumer uses generated contract bindings. Engine owns the corresponding typed .NET SDK
and CLI operations; this tester does not recreate their shared semantics.

The local action schema is presentation-only. Requests inject the fixed configured owner scope;
connections and collections must have been returned for that scope and connection. Starting a new
sign-in clears previous OAuth state, consent links and account selections before any fallible work;
failed sign-in attempts cannot reuse the previous account bindings. Browser input
cannot select a different tenant, Engine origin, bearer token, OAuth state, route or HTTP method.
The UI displays allowlisted fields without HTML interpolation. No request/response files are saved.

**Compliance dependency:** meaningful Engine operations use the canonical event and policy sinks in
Engine. The current Engine readiness candidate adds validated actor/tenant/session identity and
scope-decision linkage to the existing HTTP completion event, plus cloud-media allow/deny events.
Custody operations retain their existing canonical lifecycle evidence. This consumer adds no local
event schema or logging backbone and must not record tokens, provider bodies or private content.
The metadata-only live acceptance audit confirmed seven cloud-access events linked to matching
actor, tenant, session, resource, correlation and policy decisions. Engine publication and reviewed
production qualification remain pending; this local synthetic-profile observation does not qualify
retained file acquisition or production conformance.

Synthetic HTTP tests prove the harness only. They do not qualify Engine's provider logic or a live
Google account. Live proof still requires configured Google OAuth consent and personal/shared test
locations, synthetic provider failure/recovery tests in Engine, and successful ISO/DICOM opening.

## Prepare the eight Catalog workflows

The project key is `engine-interop-tester`. The reviewed inputs in
[`tests/drive-diagnostics/workflows`](../tests/drive-diagnostics/workflows) cover the seven
schema-v1 node types in Engine PR #2035 at `d61717803d894956f5f61259d9e48f639fd4a0cc`
and one two-node flow. A person chooses the item after Browse. The acquisition request
comes from the authenticated selection boundary. The only graph edge connects
`acquire.retained` to `verify.handle`. Standalone Verify accepts exactly one of
`request` and `handle`, exercised by two separate imports. Keep the project declaration
and raw inputs in tests until Engine has exported and reimported the portable files.

Use the installed `linnaeus-node-workflow` skill in PowerShell 7.6 from the tester root.
Obtain `$engineCommit`, `$assembly` and `$assemblySha256` from a trusted Engine build
receipt for the reviewed registry with its matching dependencies. Recheck the schemas
if the Engine commit changes. Set `$catalog` to a fresh approved staging directory with
an empty `flows` directory. Set `$reports` to a separate, empty evidence directory.
Use physical paths. The authoring tool verifies the assembly version and digest.

The first command checks the reviewed project, eight drafts and nine input sets
against their combined SHA-256. Keep both fixture directories free of extra files
or folders. The report checker repeats both checks even for a single flow.
Only the fixture comparison treats CRLF and LF as equivalent.
Engine reports still need the exact source and portable file hashes. If the
inputs change, review the wiring and update the pin before regenerating all
affected exports and reports. Passing this check does not qualify a graph.

```powershell
python3 -I -B tests/drive-diagnostics/check_workflow_reports.py --check-drafts
if ($LASTEXITCODE -ne 0) { throw "Reviewed workflow inputs have changed" }
$author = "$HOME/.codex/skills/linnaeus-node-workflow/scripts/author-graph.ps1"
$fixtures = "tests/drive-diagnostics/workflows"
$raw = "$fixtures/raw-drafts"
$pins = @('-EngineCommit', $engineCommit, '-EngineGraphsAssembly', $assembly,
          '-EngineGraphsSha256', $assemblySha256, '-Registry', 'built-in', '-RequireBoundInputs')
$check = @('-I', '-B', 'tests/drive-diagnostics/check_workflow_reports.py', '--catalog', $catalog,
           '--reports', $reports, '--engine-commit', $engineCommit,
           '--engine-graphs-sha256', $assemblySha256)
$project = Get-Content -Raw -LiteralPath "$fixtures/project.draft.json" | ConvertFrom-Json
foreach ($flow in $project.flows.id) {
    $inputs = "$raw/$flow.external-inputs.json"
    $portable = "$catalog/flows/$flow.graphspec.json"
    pwsh -NoProfile -File $author @pins -Origin authored -Graph "$raw/$flow.raw.graphspec.json" `
        -ExternalInputs $inputs -Output $portable > "$reports/$flow.author.json"
    if ($LASTEXITCODE -ne 0) { throw "Export failed for $flow" }
    pwsh -NoProfile -File $author @pins -Origin import -Graph $portable `
        -ExternalInputs $inputs > "$reports/$flow.import.json"
    if ($LASTEXITCODE -ne 0) { throw "Import failed for $flow" }
    if ($flow -eq 'retained-media-verify') {
        pwsh -NoProfile -File $author @pins -Origin import -Graph $portable `
            -ExternalInputs "$raw/$flow.handle-alternative.external-inputs.json" `
            > "$reports/$flow.handle.import.json"
        if ($LASTEXITCODE -ne 0) { throw "Verify handle import failed" }
    }
    python3 @check --flow $flow
    if ($LASTEXITCODE -ne 0) { throw "Report mismatch for $flow" }
}
[IO.File]::Copy((Resolve-Path "$fixtures/project.draft.json").Path, "$catalog/project.json", $false)
python3 @check
if ($LASTEXITCODE -ne 0) { throw "Project or registry mismatch" }
```

Preserve the original report bytes and build receipt. The checker compares the complete
reviewed v1 report with the expected graph content, file digests, bindings and node rows.
The full project check requires exactly the eight declared files in the staging
`flows` directory and one shared registry projection. Each graph has a distinct ID,
graph digest and manifest digest. Both standalone Verify imports use the same document.
An individual flow check cannot detect conflicts between flows. The checker cannot
authenticate reports or establish Engine's canonical hashes independently.
After the full set passes, review and
commit only `catalog/project.json` and the eight unmodified `catalog/flows/<id>.graphspec.json`
files from staging. Keep evidence outside the repo. An import proves wiring only.
Runtime registration, provider fixtures, real execution and live Catalog readback each
need separate receipts. These commands perform no acquisition, tombstone or deletion.

## Ownership and retention

External Connections owns this consumer-only source slice and its isolated Engine readiness candidate
on Mac Studio. Vault integration and the DICOM-to-image handoff remain separate; no Native, Platform
or Merges queue is dispatched from this diagnostic work. This app creates no build, dependency cache,
evidence export or retained download.
Tests disable Python bytecode writes and use short-lived loopback servers. Budget: 10 MB mutable test
output, expected near zero. No persistent consumer pins or runtime database. Stop the process to
release sockets and in-memory state. Review the temporary branch on November 20, 2026; retire the
worktree through its supported Git owner only after publication and proof of no unique/unrelated work.
Source recovery is the named committed Git branch, not a disposable output directory.

## Execution boundary

This single-user local diagnostic handles presentation and bounded HTTP requests. Engine owns
media processing, clock authority, scheduling and provider budgets. GPU and NPU execution are
not applicable. The loopback bridge admits up to six sockets, each with five seconds to deliver
one request. It serializes commands except for a matching cancellation during an acquisition
graph submission. Both handlers must finish before a different command can run. Stopping the
bridge interrupts local waits and joins the handlers. Check Engine separately for the job outcome.

Ordinary JSON requests have a ten-second total deadline and a 1 MiB response ceiling. An inline
graph acquisition can also use its declared transfer budget while waiting for response headers.
Once headers arrive, the response body has at most ten seconds within that total deadline.
Verified binary reads require a declared length of at most 64 GiB, stream in
64 KiB chunks, and have a cooperative ten-minute total deadline. Short and overlong responses fail;
bytes are hashed and discarded rather than accumulated. There are no background polls or automatic
retries. The diagnostic never stores file bytes and has
no paid-service execution route. Operation evidence remains subject to the Engine compliance dependency above.

## November 18 baseline checks

The focused verifier passed 48 synthetic tests, JavaScript syntax, consumer-boundary checks and
projection comparison against the selected committed Engine source. Desktop (1280 px) and mobile
(390 px) browser inspection passed, including an actual click returning
`diagnostic_configuration_required` with no configured Engine. No Google account or credentials were
used. This proves the diagnostic baseline, not the unfinished Engine capabilities or live readiness.

## Reusable Google test registration

Use a dedicated Google Cloud project and an External/Testing consent configuration, separate from
Vault's eventual production registration. Enable Drive API and declare only
`https://www.googleapis.com/auth/drive.readonly` for complete accessible-folder browsing and downloads.
Add approved testers to the test-user list. Google Testing authorizations expire after seven days;
re-authorize when required. Do not publish the consent app as part of local testing.

Create a **Web application** OAuth client named `External Connections Local Diagnostic` with exactly
`http://127.0.0.1:8765/oauth/callback/google-drive` as its authorized redirect URI. No JavaScript origin
is needed: the browser never holds the client secret. Keep the downloaded credentials in the existing
private runtime configuration store, outside Git and evidence. Bind Engine's `CloudConnections:OAuthApps`
registration to product `engine-interop-tester`, environment `local`, provider `google-drive`, this
client ID/secret, the exact redirect URI and read-only scope. Vault must use its own registration later.

The HTTP return is restricted to loopback. Ordinary UI/action routes retain strict cookie, Origin,
CSRF and cross-site checks. Only the fixed callback path accepts a cross-site top-level navigation;
it checks the exact Host, bounds and de-duplicates query fields, and passes only state/code/error to
the current Engine connection. Engine-issued state must match the current in-memory sign-in attempt
and is consumed before forwarding, including on an unknown transport outcome. Starting another
sign-in or signing out locally invalidates the previous callback, including any late reply.
If the callback reply is interrupted, choose **Check sign-in result** in the original tab.
This checks the same attempt without resending the code. Start again if Google denied consent
or the attempt expired. Engine still validates provider state, PKCE, expiry and credentials.
The callback sets no session cookie and returns fixed text without provider data. Access logs are
suppressed. Engine transport retains normal TLS validation and any configured certificate pin.

Google permits HTTP loopback redirects for web-app testing:
<https://developers.google.com/identity/protocols/oauth2/web-server>.
Testing limits: <https://support.google.com/cloud/answer/15549945?hl=en>.
This registration and synthetic callback proof do not establish live Drive qualification.

Use HTTPS with normal certificate validation and an explicit certificate pin for live OAuth
communication with Engine. HTTP loopback support exists for synthetic local tests only.


## November 19 readiness candidate checks

The current focused verifier record passes 98 synthetic tests plus 60 subtests, JavaScript syntax, committed-source route projection,
shell boundary and API-boundary checks. Source review confirms account/scope validation precedes
terminal settlement, uncertain submits cannot be blindly replayed, active tickets cannot be replaced,
and only successful bound graph output may restore retained artifacts. The 1,000-line transport
adapter remains one cohesive local diagnostic state machine during qualification; extract graph
state and verified streaming helpers before adding another provider or operation family. This
bounded disposition does not authorize a parallel provider, storage or audit implementation.

The projection is pinned to Engine `61f7a6345fe940153a51bbaa037071c9d60aed0f`. Browser acceptance
renewed the existing read-only Google authorization, prepared and explicitly submitted a browse
graph, observed successful root and node settlement, and recovered the same successful invocation
after a page reload and an Engine restart without resubmission. A stale browser session was denied
until refreshed. An expired connection correctly reported refresh and graph failure. This is live
metadata-only proof under a local synthetic admission profile; no Drive content was downloaded or
modified. Representative non-patient ISO/DICOM acquisition and production qualification remain open.

## November 19 live download proof

The alternate approved Google account successfully acquired an accessible shared ISO into Engine
retained storage: **82,982,912 bytes**, with SHA-256
`ca9dce01d3df49dea8ef143fb56290f9833571e0549853d7f4c3868fe3e34160`.
The diagnostic then streamed all **82,982,912 bytes** back through Engine's verified-read route,
computed the same SHA-256, and discarded the transferred bytes. No content was rendered and the
Google source was not modified. Selected proof is retained in the owning External Connections
evidence collection; credentials and runtime databases remain in the private runtime store.

This was a local diagnostic using the candidate Engine build and synthetic admission profile.
It proves live retained download and complete consumer read; it does not establish production
qualification, ISO/DICOM parsing, or Vault integration. The run also exposed missing local retention
policy configuration, a missing publication `storage` purpose, and consumer graph/verification
projection issues, which must remain distinct from provider-download failures.

## Local verified-read controls

The [diagnostic action schema](../schemas/json/drive-diagnostics-action.v1.schema.json) covers the
loopback UI. The existing Engine verified-read route still owns the byte stream. The local controls
add no Engine endpoint or compliance event.

- `acquireBegin` submits one direct acquisition. The bridge checks that the byte limit fits
  an exact browser integer. The validated transfer budget is 1 to 3,600 seconds. The bridge
  allows the transfer budget plus its control timeout for headers and bounds the reply body
  separately within the remaining deadline. Engine supplies no live download count on this
  route, so both counters remain zero and the browser shows **Waiting for Engine**.
  A successful receipt exposes the matching artifact ID, SHA-256 and byte count. The exact
  publication revision stays in the bridge. A lost poll can only repeat a status check.
  **Check wait status** uses the original local ticket. Changing the selection or settings
  discards recovery, even if you restore the same file or settings. A late reply cannot
  bind the old download to the new selection. If the terminal reply was lost, use
  **Check cleanup** to check the worker and inspect the original artifact in Engine.
  The tester never resubmits the acquisition.
- `verifiedReadBegin` takes a connection and one retained reference. After a reload, an explicitly
  entered artifact ID can use an empty connection field. Its inspection alone cannot establish
  which acquisition produced it.
- **Inspect ISO metadata** starts `dicomCatalogBegin`. **Verify first ISO frame** starts
  `dicomFrameBegin`. Both require the original connection and a retained reference bound to
  the acquisition. Use **Cancel read** to stop either check. The 30-second maximum covers
  source checks and the response body together.
- Progress measures the requested response in bytes. Frame progress excludes the preliminary
  catalog. Even at the full byte count, the tester waits for validation and a final check of
  the source. A successful metadata check returns counts only. It does not open the ISO for
  the app, decode pixels or display an image.
- The browser polls `verifiedReadProgress` with the short-lived read ID. Only that ID is accepted
  for progress and cancellation. Keep it in memory. The reply shapes are in `$defs/readReply`.
- `verifiedReadCancel` returns `stopping`. Wait for a `closed` result before treating a read as
  finished. If a progress reply is lost, check the same read again before starting another action.
  **Check read status** only polls the existing ticket, even if a stop acknowledgement was lost.
  While the result is uncertain, other commands wait. A click on Browse, Open folder or Submit
  leaves the original page location and prepared graph intact. After checking the result,
  choose the next action again. The tester never queues those clicks for later.
  The bridge returns a terminal result once. It forgets an undelivered result when a later command
  can change accounts. A lost terminal reply or unknown ticket leaves closure unconfirmed. A new read
  cannot prove the old one closed.
- Switching accounts or changing the source discards the previous ticket. If the worker might
  still be running, choose **Check cleanup**. The local session reports only whether the worker
  is busy alongside the existing session safeguard. This check does not fetch an earlier result
  or extend the idle deadline. Wait for the controls to unlock, then choose the next action.
  A free worker slot leaves the previous operation's outcome unknown. The tester never replays it.
- Cancellation covers name lookup, TCP connection, TLS negotiation, headers and body transfer.
  Numeric Engine addresses skip lookup. For a hostname the read worker starts an isolated Python
  resolver with only the host and port on its input pipe, then waits for it to exit before freeing
  the read slot. All candidate addresses share the connection timeout. Certificate and hostname
  validation and the configured pin still precede any authenticated request. The tester uses
  CPython's per-connection `http.client` hook `_create_connection`. Controlled reads fail
  before dialing if that hook is unavailable. Run the transport suite on interpreter upgrades.
- The acquisition record must identify the configured tenant. Engine normally omits the
  tenant from consumer records. If an acquisition envelope, inspection, verification or
  cleanup reply includes a tenant, it must match before the tester accepts the result.
  A conflicting inspection stops the next read or discards a result already in flight.
- For a tombstone or deletion, the tester checks the selected account against any known owner
  before sending the request. The reply must match the requested artifact and state, any known
  hash and byte count, and the original account and acquisition. A state change must advance a
  known revision. A repeat confirmation of the same state must match its revision exactly.
  With only an explicit ID after reload, Engine checks owner access and the tester can check
  only the returned record and request until it has a local reference for comparison.
- Once confirmed, the tester retires the matching read and acquisition references. It keeps
  the ID, known owner, hash, length, revision and state in memory to reject stale graph results
  and check a later delete. Refreshing the connection list or clearing the session forgets
  this comparison record. A tombstone leaves the ID visible for an explicit delete. Deletion
  clears the matching field and confirms the Engine record state. Shared bytes may still exist.
- A failed, lost or mismatched reply leaves cleanup unconfirmed. Engine may already have acted.
  Reconcile the record before another manual attempt. The tester never retries cleanup automatically.
  Starting cleanup invalidates overlapping inspection, verification, byte reads and server-copy
  results for that file in the current account. It also clears eligibility for ISO checks.
  The tester refuses new checks for that file until all matching cleanup requests have finished.
  A fresh read can then verify a surviving source. It cannot confirm what happened to an earlier
  cleanup or server copy.
- A verified read checks the binding, byte count and hash. Revisions cross the browser boundary as
  positive decimal text from 1 through 9223372036854775807. ISO or DICOM opening needs its own
  reader result. A DICOM catalog describes metadata.

The schema covers message shapes. The bridge checks byte budgets, ticket ownership and lifetime.
The browser checks source correspondence, revision range and progress across replies. The diagnostic
verification script runs the request and reply fixtures alongside the server and browser tests.

### Reproduce account switching and Drive graph selections

Run from the tester checkout with Python 3, Node.js with built-in fetch, OpenSSL and POSIX
file descriptors. The existing verification suite also discovers these tests.

```sh
cd tests/drive-diagnostics
python3 -B -m unittest -v test_account_handoff test_graph_journeys
```

The account checks run two isolated copies of the shipped browser script against one
loopback bridge. They hold the final read response during sign-out and verify that the
second account can select and acquire its own file. DOM events and delivery timing are
simulated. The graph checks exercise both file choices under all three Drive locations,
including empty and duplicate-name pages, cross-account refusal, failed reads, recovery
and cleanup. The endpoints use scripted replies over local TLS. Live Google access,
Engine graph execution, decoding and opening the selected source require separate runs.
