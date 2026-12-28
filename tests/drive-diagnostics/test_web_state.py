"""Exercise sign-in UI state without a provider account or browser dependency."""
from pathlib import Path
import subprocess
import unittest


class WebStateTests(unittest.TestCase):
    def test_tester_controls_wait_for_a_valid_initial_session(self):
        script = r"""
const assert = require('node:assert/strict'), vm = require('node:vm'), fs = require('node:fs');
const source = fs.readFileSync(process.argv[1], 'utf8');
async function check(mode) {
  const elements = new Map();
  function el(id) {
    if (!elements.has(id)) elements.set(id, {value:'', dataset:{}, textContent:'', inert:true,
      addEventListener() {}, removeAttribute() {}, replaceChildren() {}});
    return elements.get(id);
  }
  let reply;
  const context = vm.createContext({
    document:{getElementById:el,querySelectorAll:() => []}, URL, AbortSignal,
    Option:function(text, value) { this.text = text; this.value = value; },
    fetch:url => {
      assert.equal(url, '/session');
      return new Promise(resolve => { reply = resolve; });
    }
  });
  vm.runInContext(source, context);
  assert.equal(el('tester').inert, true);
  if (mode === 'expired') context.expireSession();
  reply({ok:true,json:async () => ({csrf:mode === 'malformed' ? null : 'test', readBusy:false})});
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(el('tester').inert, mode !== 'ready');
  assert.equal(Boolean(vm.runInContext('csrf', context)), mode === 'ready');
  if (mode === 'ready') assert.equal(el('session-start').hidden, true);
  else assert.match(el('session-start').textContent, /reload/i);
}
(async () => { for (const mode of ['ready','malformed','expired']) await check(mode); })()
  .catch(e => { console.error(e); process.exitCode = 1; });
"""
        web = Path(__file__).parents[2] / "src/drive-diagnostics/web"
        result = subprocess.run(["node", "-e", script, str(web / "app.js")], capture_output=True, text=True, timeout=10)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn('<main id="tester" inert>', (web / "index.html").read_text(encoding="utf-8"))

    def test_start_clears_previous_account_before_network_completes(self):
        script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const elements = new Map();
function element(id) {
  if (!elements.has(id)) elements.set(id, {
    value: 'old-account', hidden: false, href: 'https://accounts.google.com/old',
    textContent: 'old selection', children: [], dataset: {},
    addEventListener() {}, add(child) { this.children.push(child); },
    replaceChildren(...children) { this.children = children; this.value = ''; },
    removeAttribute(name) { delete this[name]; }
  });
  return elements.get(id);
}
let actionRequested = false;
const context = vm.createContext({
  document: { getElementById: element, querySelectorAll: () => [] },
  Option: function(text, value) { this.text = text; this.value = value; },
  fetch: url => {
    if (url === '/session') return Promise.resolve({ok: true, json: async () => ({csrf: 'test'})});
    actionRequested = true;
    return new Promise(() => {}); // Inspect state while the new attempt is pending.
  }, URL
});
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), context);
element('assets').children = ['old-file'];
context.run('start');
assert.equal(actionRequested, true);
assert.equal(element('consent').hidden, true);
assert.equal(element('consent').href, undefined);
assert.equal(element('connection').value, '');
assert.equal(element('folder').value, '');
assert.equal(element('assets').children.length, 0);
assert.equal(element('selection').textContent, 'Select one downloadable file.');
"""
        app = Path(__file__).parents[2] / "src/drive-diagnostics/web/app.js"
        result = subprocess.run(["node", "-e", script, str(app)], capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)

    def test_signin_selects_the_exact_ready_connection_for_this_tab(self):
        script = r"""
const assert = require('node:assert/strict'), vm = require('node:vm'), fs = require('node:fs');
const elements = new Map(), requests = [], replies = [];
function element(id) {
  if (!elements.has(id)) elements.set(id, {
    value: '', hidden: false, textContent: '', dataset: {}, children: [],
    addEventListener(type, fn) { this[type] = fn; }, add(child) { this.children.push(child); },
    replaceChildren(...children) { this.children = children; this.value = ''; },
    removeAttribute(name) { delete this[name]; }
  });
  return elements.get(id);
}
const ui = vm.createContext({
  document: {getElementById: element, querySelectorAll: () => []},
  Option: function(text, value) { this.text = text; this.value = value; },
  fetch: async (url, options) => {
    if (url === '/session') return {ok: true, json: async () => ({csrf: 'test'})};
    requests.push(JSON.parse(options.body).action);
    const reply = replies.shift();
    if (reply instanceof Error) throw reply;
    return {ok: true, json: async () => reply};
  }, URL
});
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), ui);
const state = 'private-attempt';
const start = {action:'start', isSuccess:true, status:'pending', state,
  authorizationUrl:'https://accounts.google.com/o/oauth2/v2/auth?state='+state};
const status = {action:'status', isSuccess:true, status:'connected', state,
  connection:{connectionId:'exact', providerId:'google-drive'}};
const list = {action:'connections', isSuccess:true, signedInConnectionId:'exact',
  connections:['old','exact','other'].map(connectionId => ({providerId:'google-drive',connectionId}))};
const select = element('connection');
async function begin() {
  replies.push(start);
  await ui.run('start');
  assert.equal(select.value, '');
  assert.equal(element('consent').hidden, false);
  assert.doesNotMatch(element('result').textContent, /private-attempt|accounts\.google/);
}
(async () => {
  await begin();
  replies.push({isSuccess:false, status:'pending', state});
  await ui.run('status');
  assert.match(element('status').textContent, /pending/i);
  assert.equal(element('consent').hidden, false);
  assert.doesNotMatch(element('result').textContent, /private-attempt/);
  replies.push(status, list);
  await ui.run('status');
  assert.deepEqual(requests, ['start','status','status','connections']);
  assert.equal(select.value, 'exact');
  assert.match(select.children[2].text, /just signed in/i);
  assert.equal(element('consent').hidden, true);
  assert.equal(element('consent').href, undefined);
  assert.match(element('status').textContent, /selected/i);
  select.value = 'other';
  select.change();
  replies.push(list);
  await ui.run('connections');
  assert.equal(select.value, '');
  for (const bad of [{...list, signedInConnectionId:'old'}, {...list, signedInConnectionId:null},
      {...list, connections:[list.connections[0]]}, {...list, connections:[...list.connections, list.connections[1]]},
      {isSuccess:false}, new Error('offline')]) {
    await begin();
    replies.push(status, bad);
    await ui.run('status');
    assert.equal(select.value, '');
    assert.equal(element('status').dataset.failed, 'true');
    assert.doesNotMatch(element('status').textContent, /is selected/i);
  }
  await begin();
  // A manual refresh while Google is open can expose saved connections.
  // A refused status must leave no previous selection or source on screen.
  replies.push(list);
  await ui.run('connections');
  select.value = 'old';
  select.change();
  element('artifact-id').value = 'old-source';
  const before = requests.length;
  replies.push({...status, state:'different-tab'});
  await ui.run('status');
  assert.equal(requests.length, before+1);
  assert.equal(select.value, '');
  assert.equal(element('artifact-id').value, '');
  assert.equal(element('status').dataset.failed, 'true');
  assert.equal(element('consent').hidden, true);
  assert.equal(replies.length, 0);
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
        app = Path(__file__).parents[2] / "src/drive-diagnostics/web/app.js"
        result = subprocess.run(["node", "-e", script, str(app)], capture_output=True, text=True, timeout=10)
        self.assertEqual(0, result.returncode, result.stderr)

    def test_local_signout_clears_display_requires_confirmation_and_never_revokes(self):
        script = r"""
const assert = require('node:assert/strict'), vm = require('node:vm'), fs = require('node:fs');
const elements = new Map(), requests = [];
function el(id) {
  if (!elements.has(id)) elements.set(id, {
    value: '', defaultValue: '', hidden: false, textContent: '', dataset: {}, children: [],
    addEventListener(type, fn) { this[type] = fn; }, add(child) { this.children.push(child); },
    replaceChildren(...children) { this.children = children; this.value = ''; },
    removeAttribute(name) { delete this[name]; }
  });
  return elements.get(id);
}
let settle;
const hints = [];
const controls = [el('clear-local-session'), el('connection'), el('revoke')];
const ui = vm.createContext({
  BroadcastChannel: class { postMessage(message) { hints.push(message); } },
  document: {getElementById: el, querySelectorAll: selector => selector === 'button, select' ? controls : []},
  Option: function(text, value) { this.text = text; this.value = value; },
  fetch: async (url, options) => {
    if (url === '/session') return {ok:true, json:async () => ({csrf:'test'})};
    requests.push(JSON.parse(options.body));
    return new Promise(resolve => { settle = (data, token) => resolve({ok:true,
      headers:{get:key => key === 'X-Drive-CSRF' ? token : null}, json:async () => data}); });
  }, URL, AbortSignal
});
const evaluate = code => vm.runInContext(code, ui);
evaluate(fs.readFileSync(process.argv[1], 'utf8'));
const button = el('clear-local-session');
(async () => {
  await new Promise(resolve => setImmediate(resolve));
  el('connection').value = 'first';
  el('consent').href = 'https://accounts.google.com/old';
  el('assets').children = ['first-file'];
  el('read-progress').textContent = 'prior byte count';
  el('graph-scope-id').value = el('graph-invocation-ref').value = el('graph-cursor').value = 'first-graph';
  el('publication-file-name').value = el('result').textContent = 'first-file';
  ui.renderRetainedArtifact({artifactId:'first-artifact'});
  evaluate(`signInAttempt = 'first-attempt'; selected = {selectionRef:'first-file'}; continuationToken = 'first-page';
    preparedGraph = {ticket:{connectionId:'first'}}; graphBrowsePage = {connectionId:'first'};
    browseHistory.add('first-page'); graphHistory.add('first-page'); folderRecords.set('folder', {});
    pendingActions = 1;`);
  await button.click();
  assert.equal(requests.length, 0);
  assert.equal(el('connection').value, 'first');
  evaluate('pendingActions = 0; checkStoppedRead = {action:"acquire", resume() {}};');
  await button.click();
  assert.equal(requests.length, 0);
  assert.equal(evaluate('checkStoppedRead?.action'), 'acquire');
  evaluate('checkStoppedRead = null');
  const first = button.click();
  assert.ok(controls.every(element => element.disabled));
  assert.equal(el('consent').href, undefined);
  assert.equal(el('assets').children.length, 0);
  assert.equal(el('read-progress').textContent, '');
  assert.doesNotMatch(el('result').textContent, /first/);
  for (const id of ['connection','artifact-id','publication-file-name','graph-scope-id','graph-invocation-ref','graph-cursor']) {
    assert.equal(el(id).value, '', id);
  }
  assert.ok(evaluate(`!signInAttempt && !selected && !retainedArtifact && !retainedArtifactDetails && !catalogBinding
    && !continuationToken && !browseContext && !preparedGraph && !graphBrowsePage
    && !folderRecords.size && !browseHistory.size && !graphHistory.size`));
  // Even success for a different action cannot stand in for this acknowledgement.
  settle({isSuccess:true, action:'connections', reasonCodes:[]});
  await first;
  assert.equal(el('status').dataset.failed, 'true');
  assert.equal(button.disabled, false);
  assert.equal(el('connection').disabled, true);
  assert.equal(el('revoke').disabled, true);
  const retry = button.click();
  settle({isSuccess:true, action:'clearLocalSession', reasonCodes:[]}, 'fresh');
  await retry;
  assert.equal(evaluate('csrf'), 'fresh');
  assert.ok(hints.length && hints.every(message => message === 'signed-out'));
  assert.equal(el('status').dataset.failed, 'false');
  assert.match(el('status').textContent, /signed out of the tester/i);
  assert.ok(controls.every(element => !element.disabled));
  assert.equal(el('iso-frame').disabled, true);
  assert.deepEqual(requests, Array(2).fill({action:'clearLocalSession',payload:{}}));
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
        web = Path(__file__).parents[2] / "src/drive-diagnostics/web"
        result = subprocess.run(["node", "-e", script, str(web / "app.js")], capture_output=True, text=True, timeout=10)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn('id="clear-local-session"', (web / "index.html").read_text(encoding="utf-8"))

    def test_other_tabs_clear_after_reset_and_cannot_restore_late_results(self):
        script = r"""
const assert = require('node:assert/strict'), vm = require('node:vm'), fs = require('node:fs');
const source = fs.readFileSync(process.argv[1], 'utf8');
const flush = () => new Promise(resolve => setImmediate(resolve));
async function check(mode) {
  const elements = new Map(), events = {}, sent = [];
  let channel, token = 'old', settle;
  function el(id) {
    if (!elements.has(id)) elements.set(id, {
      value:'', defaultValue:'', textContent:'', dataset:{}, children:[],
      addEventListener(type, fn) { this[type] = fn; },
      replaceChildren(...children) { this.children = children; this.value = ''; },
      removeAttribute(name) { delete this[name]; }
    });
    return elements.get(id);
  }
  const controls = ['connection','clear-local-session','graph-cancel','revoke'].map(el);
  const ui = vm.createContext({
    document:{getElementById:el,querySelectorAll:key => key === 'button, select' ? controls : []},
    addEventListener(type, fn) { events[type] = fn; },
    BroadcastChannel:class { constructor() {
      if (mode !== 'hint') throw new Error('unavailable');
      channel = this;
    }},
    Option:function(text, value) { this.text = text; this.value = value; },
    fetch:async (url, options) => {
      if (url === '/session') return {ok:true,json:async () => ({csrf:token,readBusy:false})};
      sent.push(options.headers['X-Drive-CSRF']);
      return new Promise(resolve => { settle = (status, body) =>
        resolve({ok:status === 200,status,json:async () => body}); });
    }, URL, AbortSignal
  });
  const evaluate = code => vm.runInContext(code, ui);
  evaluate(source);
  await flush();
  el('connection').value = 'previous';
  el('assets').children = ['previous-file'];
  el('consent').href = 'https://accounts.google.com/previous';
  el('artifact-id').value = el('result').textContent = 'previous-artifact';
  el('graph-invocation-ref').value = 'previous-graph';
  evaluate("selected = {selectionRef:'previous-file'}; signInAttempt = 'previous-attempt';");
  if (mode === 'hint') {
    channel.onmessage({data:'signed-out'});
    await flush();
    assert.equal(el('connection').value, 'previous', 'a hint alone cannot establish a new session');
  }
  if (mode === 'cleanup') {
    ui.requireCleanup();
    token = 'other';
    await ui.checkCleanup();
    assert.equal(el('assets').children.length, 0);
    assert.equal(el('cancel-read').hidden, true);
    assert.match(el('status').textContent, /reload/i);
    assert.ok(controls.every(el => el.disabled));
    assert.deepEqual(sent, []);
    return;
  }
  const pending = ui.run('connections');
  token = 'other';
  if (mode === 'reject') {
    settle(403, {isSuccess:false,reasonCodes:['diagnostic_request_denied']});
  } else {
    if (mode === 'hint') channel.onmessage({data:'signed-out'});
    else if (mode === 'focus') events.focus();
    else events.pageshow({persisted:true});
    await flush();
    assert.equal(el('assets').children.length, 0);
    settle(200, {isSuccess:true, connections:[{connectionId:'previous',displayName:'previous'}]});
  }
  await pending;
  assert.equal(el('consent').href, undefined);
  assert.equal(el('assets').children.length, 0);
  assert.equal(el('connection').value, '');
  assert.equal(el('graph-invocation-ref').value, '');
  assert.equal(el('artifact-id').value, '');
  assert.doesNotMatch(el('result').textContent, /previous/);
  assert.match(el('status').textContent, /reload/i);
  assert.ok(evaluate('!csrf && !selected && !signInAttempt && !activeRequest'));
  assert.ok(controls.every(el => el.disabled));
  await ui.run('connections');
  await el('clear-local-session').click();
  assert.deepEqual(sent, ['old']);
}
(async () => { for (const mode of ['hint','focus','restore','reject','cleanup']) await check(mode); })()
  .catch(e => { console.error(e); process.exitCode = 1; });
"""
        app = Path(__file__).parents[2] / "src/drive-diagnostics/web/app.js"
        result = subprocess.run(["node", "-e", script, str(app)], capture_output=True, text=True, timeout=10)
        self.assertEqual(0, result.returncode, result.stderr)

    def test_connection_boundaries_clear_file_policy_and_action_drafts(self):
        script = r"""
const assert = require('node:assert/strict'), vm = require('node:vm'), fs = require('node:fs');
const controls = new Map();
function element(id) {
  if (!controls.has(id)) controls.set(id, {
    value: '', defaultValue: '', dataset: {}, children: [],
    addEventListener(type, fn) { this[type] = fn; }, add(child) { this.children.push(child); },
    replaceChildren(...children) { this.children = children; this.value = ''; },
    removeAttribute(name) { delete this[name]; }
  });
  return controls.get(id);
}
const ui = vm.createContext({
  document: {getElementById: element, querySelectorAll: () => []},
  Option: function(text, value) { this.text = text; this.value = value; },
  fetch: async url => {
    if (url === '/session') return {ok:true, json:async () => ({csrf:'test'})};
    throw new Error('offline');
  }, URL
});
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), ui);
const fields = {
  'publication-file-name':'', 'publication-role':'source', 'publication-subject-ids':'',
  'publication-allowed-purposes':'storage,drive-diagnostics.inspect', 'publication-consent-purposes':'',
  'publication-retention-policy':'', 'publication-idempotency':'', 'access-purpose':'drive-diagnostics.inspect',
  'relative-output-path':'', 'release-idempotency':'', 'delete-purpose':'vault-diagnostics.cleanup',
  'delete-idempotency':'', 'graph-cancel-idempotency':'', 'graph-cursor':'',
  'graph-scope-id':'', 'graph-invocation-ref':'', 'artifact-id':''
};
const choices = ['publication-classification', 'publication-retention-class', 'graph-kind'];
function seed() {
  element('connection').value = 'first';
  element('maximum-bytes').value = '4096';
  element('maximum-duration').value = '30';
  for (const [id, value] of Object.entries(fields)) {
    element(id).defaultValue = value;
    element(id).value = 'previous-' + id;
  }
  for (const id of choices) element(id).selectedIndex = 1;
}
function checkReset(boundary) {
  for (const [id, value] of Object.entries(fields)) assert.equal(element(id).value, value, boundary+' '+id);
  for (const id of choices) assert.equal(element(id).selectedIndex, 0, boundary+' '+id);
  assert.equal(element('maximum-bytes').value, '4096');
  assert.equal(element('maximum-duration').value, '30');
}
(async () => {
  seed();
  element('view').change();
  assert.equal(element('publication-file-name').value, 'previous-publication-file-name');
  ui.render('revoke', {isSuccess:false});
  assert.equal(element('publication-subject-ids').value, 'previous-publication-subject-ids');
  element('connection').value = 'second';
  element('connection').change();
  assert.equal(element('connection').value, 'second');
  checkReset('switch');
  for (const action of ['revoke', 'connections']) {
    seed();
    ui.render(action, {isSuccess:true, connections:[]});
    checkReset(action);
  }
  for (const action of ['start', 'status', 'connections']) {
    seed();
    await ui.run(action);
    checkReset('offline '+action);
  }
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
        app = Path(__file__).parents[2] / "src/drive-diagnostics/web/app.js"
        result = subprocess.run(["node", "-e", script, str(app)], capture_output=True, text=True, timeout=10)
        self.assertEqual(0, result.returncode, result.stderr)

    def test_folder_navigation(self):
        self._run_browse_scenarios(("nav-my-drive", "nav-shared-with-me", "nav-shared-drives",
                                    "nav-graph", "nav-retry", "nav-denied", "nav-reset", "nav-late",
                                    "nav-unreachable", "nav-timeout", "nav-mixed", "nav-provider",
                                    "nav-depth", "nav-shortcut", "nav-root"))

    def _run_browse_scenarios(self, scenarios):
        script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const elements = new Map(), requests = [], replies = [], requestedActions = [];
function element(id) {
  if (!elements.has(id)) elements.set(id, {
    value: '', hidden: false, textContent: '', dataset: {}, children: [],
    addEventListener(type, fn) { this[type] = fn; },
    add(child) { this.children.push(child); },
    replaceChildren(...children) { this.children = children; this.value = ''; },
    removeAttribute(name) { delete this[name]; }
  });
  return elements.get(id);
}
const ui = vm.createContext({
  document: {getElementById: element, querySelectorAll: () => []},
  Option: function(text, value) { this.text = text; this.value = value; },
  fetch: async (url, options) => {
    if (url === '/session') return {ok: true, json: async () => ({csrf: 'test'})};
    requestedActions.push(JSON.parse(options.body).action);
    requests.push(JSON.parse(options.body).payload);
    const reply = replies.shift();
    if (reply instanceof Error) throw reply;
    if (reply === 'invalid-json') return {ok: true, json: async () => { throw new SyntaxError('bad'); }};
    if (reply === 'http-error') return {ok: false, json: async () => page('bad')};
    return {ok: true, json: async () => reply};
  }, URL, AbortSignal, setTimeout
});
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), ui);
const page = token => ({isSuccess: true, continuationToken: token,
  collections: [{collectionRef: 'folder1', kind: 'folder'}], assets: []});
const ticket = id => ({isSuccess: true, scopeId: 'scope', invocationRef: id.repeat(64)});
const graphPage = (id, token) => ({...ticket(id), ...page(token),
  graphOutput: {kind: 'browse', connectionId: 'first'}, graphNextCursor: {sequence: 7}});
const result = () => JSON.parse(element('result').textContent);
async function click(id, reply) {
  if (reply !== undefined) replies.push(reply);
  element(id).click();
  await new Promise(resolve => setImmediate(resolve));
}
function checkStopped(reasonOrReply) {
  assert.equal(element('status').dataset.failed, 'true');
  assert.deepEqual(result(), typeof reasonOrReply === 'string'
    ? {isSuccess: false, reasonCodes: [reasonOrReply]} : reasonOrReply);
  assert.equal(element('next-page').hidden, true);
  assert.equal(element('pagination').hidden, true);
  assert.equal(element('folder').children.length, 1);
}
async function checkCannotContinue() {
  const count = requests.length;
  await click('next-page');
  assert.equal(requests.length, count);
}
async function navigation(scenario) {
  const view = scenario === 'nav-shortcut' ? 'shared-with-me' : scenario.slice(4);
  const [kind, label] = ({'my-drive':['my_drive_root', 'My Drive'],
    'shared-with-me':['shared_with_me', 'Shared with me']})[view] || ['shared_drives', 'Shared drives'];
  const drive = kind === 'shared_drives';
  const scope = drive ? {driveId: 'opaque-drive'} : {};
  const first = {collectionRef:'opaque-parent', displayName:'Archive', kind:drive ? 'shared_drive' : 'folder', ...scope};
  const second = {collectionRef:'opaque-child', displayName:'Series <A>', kind:'folder', ...scope};
  const listing = (folder, token = null) => ({...page(token), collections:folder ? [folder] : []});
  const path = () => element('folder-path').textContent;
  const back = element('folder-back');
  function choose(folder) {
    element('folder').value = folder.collectionRef;
    element('folder').change();
  }
  element('view').value = drive ? 'shared-drives' : view;
  element('view').change();
  await click('folders', listing(null, 'root-cursor'));
  await click('next-page', listing(first));
  assert.equal(path(), label);
  assert.equal(back.hidden, true);
  choose(first);
  assert.equal(path(), label);
  await click('open-folder', listing(second, 'parent-cursor'));
  const parent = {connectionId:'first', locationKind:first.kind, locationRef:first.collectionRef, ...scope};
  assert.deepEqual(requests.at(-1), parent);
  assert.equal(path(), label + ' › Archive');
  assert.equal(element('folder-path').hidden, false);
  assert.equal(back.hidden, false);
  if (scenario === 'nav-depth') {
    for (let n = 0; n < 132; n++) {
      choose({...second, collectionRef:n ? 'f' + n : second.collectionRef});
      await click('open-folder', listing({...second, collectionRef:'f' + (n + 1), displayName:'Level ' + (n + 1)}));
    }
    assert.ok(path().startsWith('… › '));
    assert.ok(path().endsWith('Level 131'));
    assert.ok(!path().includes('Archive'));
    await click('folder-back', listing(null));
    assert.equal(requests.at(-1).locationRef, 'f130');
    return;
  }
  choose(second);
  if (scenario === 'nav-graph') {
    await click('graph-prepare-browse', ticket('a'));
    const count = requests.length;
    await click('folder-back');
    assert.equal(requests.length, count, 'Back must preserve an unsubmitted ticket');
    assert.equal(path(), label + ' › Archive');
    await click('graph-submit', graphPage('a', 'cursor'));
    await click('graph-next-page', ticket('b'));
    await click('graph-submit', graphPage('b', 'more'));
  } else {
    const retry = scenario === 'nav-shared-drives' || scenario === 'nav-shared-with-me';
    const receipt = retry ? {pageReceipt: 'f'.repeat(32)} : {};
    await click('open-folder', {...listing(null, 'child-cursor'), ...receipt});
    if (retry) {
      await click('next-page', new Error('offline'));
      assert.deepEqual(result().reasonCodes, ['diagnostic_transport_failed']);
      assert.equal(path(), label + ' › Archive › Series <A>');
      assert.equal(element('folder-path').hidden, false);
      assert.equal(back.hidden, false);
      assert.equal(element('next-page').hidden, false);
    }
    const shortcut = {...first, displayName:'Alias', isShortcut:true};
    await click('next-page', listing(scenario === 'nav-shortcut' ? shortcut
      : {collectionRef:'unopened', kind:'folder'}, 'more'));
    assert.deepEqual(requests.at(-1), {connectionId:'first', locationKind:'folder',
      locationRef:second.collectionRef, ...scope, continuationToken:'child-cursor',
      ...receipt, ...(retry ? {explicitRetry: true} : {})});
  }
  assert.equal(path(), label + ' › Archive › Series <A>');
  if (scenario === 'nav-shortcut') {
    choose(first);
    await click('open-folder', listing(null));
    assert.equal(path(), label + ' › Archive › Series <A> › Alias');
    await click('folder-back', listing(first));
    assert.deepEqual(requests.at(-1), {connectionId:'first', locationKind:'folder',
      locationRef:second.collectionRef, ...scope});
    assert.equal(path(), label + ' › Archive › Series <A>');
    return;
  }
  if (scenario === 'nav-root') {
    await click('folders', listing(first));
    assert.equal(path(), label);
    assert.equal(back.hidden, true);
    return;
  }
  if (scenario === 'nav-late' || scenario === 'nav-reset') {
    if (scenario === 'nav-late') {
      replies.push(listing(first));
      back.click();
      assert.deepEqual(requests.at(-1), parent);
      for (const id of ['second', 'first']) {
        element('connection').value = id;
        element('connection').change();
      }
    } else {
      element('view').value = 'my-drive';
      element('view').change();
    }
    const count = requests.length;
    await click('folder-back');
    assert.equal(requests.length, count);
    assert.equal(path(), '');
    assert.equal(element('folder-path').hidden, true);
    assert.equal(back.hidden, true);
    assert.equal(element('folder').children.length, 1);
    return;
  }
  if (['nav-denied', 'nav-mixed', 'nav-provider'].includes(scenario)) {
    const refusal = {isSuccess:false, reasonCodes:['cloud_external_media_access_denied']};
    if (scenario === 'nav-mixed') refusal.reasonCodes.push('diagnostic_transport_failed');
    if (scenario === 'nav-provider') Object.assign(refusal, {action:'browse', reasonCodes:['engine_unreachable']});
    await click('folder-back', refusal);
    checkStopped(refusal);
    await checkCannotContinue();
    assert.equal(path(), '');
    assert.equal(back.hidden, true);
    return;
  }
  if (['nav-retry', 'nav-unreachable', 'nav-timeout'].includes(scenario)) {
    const reason = scenario === 'nav-retry' ? 'diagnostic_transport_failed'
      : scenario === 'nav-unreachable' ? 'engine_unreachable' : 'engine_request_timeout';
    await click('folder-back', scenario === 'nav-retry' ? new Error('offline')
      : {isSuccess:false, reasonCodes:[reason]});
    checkStopped(reason);
    await checkCannotContinue();
    assert.deepEqual(requests.at(-1), parent);
    assert.equal(back.hidden, false);
    assert.match(element('status').textContent, /Back one level/i);
    assert.equal(path(), '');
  } else if (scenario !== 'nav-graph') {
    choose({collectionRef:'unopened'});
  }
  ui.render('acquire', {isSuccess:true, retainedArtifactId:'child-only'});
  await click('folder-back', listing(second, 'fresh'));
  assert.equal(requestedActions.at(-1), 'browse');
  assert.deepEqual(requests.at(-1), parent);
  assert.equal(element('artifact-id').value, '');
  assert.equal(element('graph-next-page').hidden, true);
  assert.equal(path(), label + ' › Archive');
  await click('next-page', listing(null));
  assert.deepEqual(requests.at(-1), {...parent, continuationToken:'fresh'});
  await click('folder-back', listing(first));
  assert.deepEqual(requests.at(-1), {connectionId:'first', locationKind:kind});
  assert.equal(path(), label);
  assert.equal(back.hidden, true);
}
(async () => {
  element('connection').value = 'first';
  if (process.argv[2].startsWith('nav-')) return navigation(process.argv[2]);
  element('view').value = 'shared-with-me';
  const receipt = 'b'.repeat(32);
  const issueReceipt = ['retry', 'retry-limit', 'retry-engine', 'retry-timeout', 'retry-refused',
    'retry-view-change'].includes(process.argv[2]);
  await click('folders', {...page('A'), ...(issueReceipt ? {pageReceipt: receipt} : {})});
  assert.equal(element('next-page').hidden, false);
  switch (process.argv[2]) {
    case 'repeat':
    case 'cycle':
      if (process.argv[2] === 'cycle') await click('next-page', page('B'));
      await click('next-page', {isSuccess: true, nextPageToken: 'A',
        collections: [{collectionRef: 'discard'}]});
      checkStopped('continuation_token_repeated');
      await checkCannotContinue();
      break;
    case 'retry-view-change':
      await click('next-page', new Error('offline'));
      assert.deepEqual(requests.at(-1), {connectionId:'first', locationKind:'shared_with_me',
        continuationToken:'A', pageReceipt:receipt});
      assert.equal(element('next-page').hidden, false);
      element('view').value = 'my-drive';
      element('view').change();
      assert.equal(element('next-page').hidden, true);
      await checkCannotContinue();
      await click('folders', {...page('A'), pageReceipt:'c'.repeat(32)});
      assert.deepEqual(requests.at(-1), {connectionId:'first', locationKind:'my_drive_root'});
      await click('next-page', page(null));
      assert.deepEqual(requests.at(-1), {connectionId:'first', locationKind:'my_drive_root',
        continuationToken:'A', pageReceipt:'c'.repeat(32)});
      break;
    case 'retry':
    case 'retry-engine':
    case 'retry-timeout':
    case 'retry-limit':
    case 'retry-refused': {
      assert.ok(!element('result').textContent.includes(receipt));
      const bridge = process.argv[2] === 'retry-timeout' ? 'engine_request_timeout'
        : process.argv[2] === 'retry-engine' ? 'engine_unreachable' : null;
      if (process.argv[2] === 'retry-refused') {
        await click('next-page', {isSuccess:false, reasonCodes:['engine_unreachable']});
        checkStopped('engine_unreachable');
        await checkCannotContinue();
        break;
      }
      await click('next-page', bridge
        ? {action:'browse', isSuccess:false, reasonCodes:[bridge], pageRetryable:true}
        : new Error('offline'));
      assert.equal(requests[1].pageReceipt, receipt);
      assert.equal(requests[1].explicitRetry, undefined);
      assert.deepEqual(result().reasonCodes, [bridge || 'diagnostic_transport_failed']);
      assert.equal(element('next-page').hidden, false);
      assert.equal(element('status').dataset.failed, 'true');
      if (process.argv[2] === 'retry-limit') {
        await click('next-page', new Error('offline'));
        checkStopped('diagnostic_transport_failed');
        await checkCannotContinue();
        break;
      }
      await click('next-page', {...page('B'), pageReceipt:'d'.repeat(32)});
      assert.deepEqual(requests[2], {...requests[1], explicitRetry:true});
      assert.equal(requests[2].continuationToken, 'A');
      await click('next-page', page('A'));
      assert.equal(requests[3].explicitRetry, undefined);
      assert.equal(requests[3].pageReceipt, 'd'.repeat(32));
      checkStopped('continuation_token_repeated');
      break;
    }
    case 'expired':
      await click('next-page', {isSuccess: false, reasonCodes: ['cloud_pagination_cursor_invalid']});
      checkStopped('cloud_pagination_cursor_invalid');
      await checkCannotContinue();
      break;
    case 'reset':
      for (const action of ['folders', 'open-folder', 'view', 'connection']) {
        if (action === 'open-folder') element('folder').value = 'folder1';
        if (action !== 'folders') {
          const control = element(action === 'open-folder' ? 'folder' : action);
          if (action !== 'open-folder') control.value = action === 'view' ? 'my-drive' : 'second';
          control.change();
          await checkCannotContinue();
        }
        await click(action === 'open-folder' ? action : 'folders', page('A'));
        assert.equal(result().isSuccess, true);
        assert.equal(element('next-page').hidden, false);
        assert.equal(requests.at(-1).continuationToken, undefined);
        if (action === 'open-folder') assert.equal(requests.at(-1).locationRef, 'folder1');
      }
      await click('next-page', page(null));
      assert.equal(requests.at(-1).connectionId, 'second');
      assert.equal(requests.at(-1).locationKind, 'my_drive_root');
      assert.equal(element('next-page').hidden, true);
      await checkCannotContinue();
      break;
    case 'frame-browse-recovery':
    case 'frame-folder-recovery': {
      // Include the controls that run() re-enables when a request settles.
      ui.document.querySelectorAll = sel => sel === 'button, select'
        ? ['cancel-read', 'folders', 'open-folder', 'next-page', 'iso-frame'].map(element) : [];
      // An unresolved frame read must keep the original continuation and its location together.
      const child = process.argv[2] === 'frame-browse-recovery';
      if (child) {
        element('folder').value = 'folder1';
        element('folder').change();
        await click('open-folder', page('A'));
      } else {
        // Exercise a listed child without first opening it.
        element('folder').value = 'folder1';
      }
      ui.render('acquire', {isSuccess: true, retainedArtifactId: 'acquired-id'});
      element('confirm-iso').click();
      const handle = {state: 'pending', readId: '2'.repeat(32)};
      const lost = () => new Error('offline');
      replies.push(handle, lost(), {state: 'stopping'}, lost(), lost());
      await element('iso-frame').click();
      assert.deepEqual(result().reasonCodes, ['verified_read_closure_unconfirmed']);
      const cancel = element('cancel-read');
      const before = requests.length;
      const action = child ? 'folders' : 'open-folder';
      if (!element(action).disabled) await click(action);
      if (child) await click('folder-back');
      assert.equal(requests.length, before, 'Wait for the existing frame read before browsing');
      assert.equal(cancel.hidden, false);
      assert.equal(cancel.disabled, false);
      replies.push({state: 'closed', result: {action: 'dicomFrame', isSuccess: false,
        reasonCodes: ['verified_read_expired']}});
      await cancel.click();
      assert.deepEqual(result().reasonCodes, ['verified_read_expired']);
      assert.equal(requestedActions.at(-1), 'verifiedReadProgress');
      assert.deepEqual(requests.at(-1), {readId: handle.readId});
      assert.equal(requestedActions.filter(x => x === 'dicomFrameBegin').length, 1);
      assert.equal(requestedActions.filter(x => x === 'verifiedReadCancel').length, 1);
      assert.ok(!element('result').textContent.includes(handle.readId));
      await click('next-page', page(null));
      assert.equal(requestedActions.at(-1), 'browse');
      assert.deepEqual(requests.at(-1), {connectionId: 'first', continuationToken: 'A',
        ...(child ? {locationKind: 'folder', locationRef: 'folder1'} : {locationKind: 'shared_with_me'})},
        'An ignored action must preserve the continuation location');
      assert.equal(replies.length, 0);
      break;
    }
    case 'folder-retry':
      element('folder').value = 'folder1';
      element('folder').change();
      await click('open-folder', {...page('A'), pageReceipt:receipt});
      await click('next-page', new Error('offline'));
      await click('next-page', page('B'));
      assert.deepEqual(requests.at(-1), {connectionId: 'first', locationKind: 'folder',
        locationRef: 'folder1', continuationToken: 'A', pageReceipt:receipt, explicitRetry:true});
      assert.equal(result().isSuccess, true);
      break;
    case 'graph':
      ui.render('graphSubmitBrowse', page('graph-only'));
      assert.equal(element('next-page').hidden, true);
      await checkCannotContinue();
      break;
    case 'revoke':
      ui.render('revoke', {isSuccess: true});
      await checkCannotContinue();
      assert.equal(element('connection').value, '');
      break;
    case 'late-failure':
    case 'late':
      replies.push(process.argv[2] === 'late' ? page('late-account-cursor') : new Error('offline'));
      element('next-page').click();
      element('connection').value = 'second';
      element('connection').change();
      await new Promise(resolve => setImmediate(resolve));
      assert.equal(element('result').textContent, 'No current result.');
      assert.equal(element('next-page').hidden, true);
      await checkCannotContinue();
      break;
    case 'late-acquire':
    case 'late-connections':
    case 'late-materialize':
    case 'late-graphStatus':
    case 'late-graphSubmitAcquire': {
      const action = process.argv[2].slice(5);
      if (action === 'acquire') replies.push({state:'pending', readId:'b'.repeat(32)}, {state:'stopping'});
      else replies.push({isSuccess: true, retainedArtifact: {artifactId: 'old-artifact'},
        connections: [{connectionId: 'old'}], scopeId: 'old-scope', invocationRef: 'old-invocation'});
      const pending = ui.run(action, {connectionId: 'first'});
      element('connection').value = 'second';
      element('connection').change();
      await pending;
      assert.equal(element('connection').value, 'second');
      assert.equal(element('artifact-id').value, '');
      assert.equal(element('graph-scope-id').value, '');
      assert.equal(element('result').textContent, 'No current result.');
      break;
    }
    case 'stale-same-account': {
      replies.push({state:'pending', readId:'b'.repeat(32)}, {state:'stopping'});
      const pending = ui.run('acquire', {connectionId: 'first'});
      element('connection').change();
      await pending;
      assert.deepEqual(requestedActions.slice(-2), ['acquireBegin','verifiedReadCancel']);
      assert.equal(element('artifact-id').value, '');
      assert.equal(element('result').textContent, 'No current result.');
      break;
    }
    case 'duplicate-prepare': {
      await click('graph-prepare-browse', ticket('a'));
      const count = requests.length;
      for (const other of ['graph-prepare-browse', 'graph-prepare-acquire']) {
        await click(other);
        assert.equal(requests.length, count);
        assert.deepEqual(result().reasonCodes, ['graph_already_prepared']);
      }
      await click('graph-submit', graphPage('a', 'next'));
      assert.equal(requests.length, count + 1);
      assert.equal(requests.at(-1).graphInvocationRef, 'a'.repeat(64));
      assert.equal(element('graph-next-page').hidden, false);
      break;
    }
    case 'graph-edited': {
      await click('graph-prepare-browse', ticket('a'));
      const count = requests.length;
      for (const [id, value] of [['graph-invocation-ref', 'b'.repeat(64)],
          ['graph-scope-id', 'other'], ['graph-kind', 'acquire']]) {
        const field = element(id);
        const original = field.value;
        field.value = value;
        await click('graph-submit');
        assert.equal(requests.length, count);
        assert.deepEqual(result().reasonCodes, ['graph_binding_mismatch']);
        field.value = original;
      }
      await click('graph-submit', graphPage('a', null));
      assert.equal(requests.length, count + 1);
      assert.equal(requests.at(-1).graphInvocationRef, 'a'.repeat(64));
      break;
    }
    case 'graph-watch-precision': {
      await click('graph-prepare-browse', ticket('a'));
      await click('graph-submit', graphPage('a', null));
      const exact = '{"jobCursors":[{"afterSequence":9007199254740993}]}';
      await click('graph-status', {...ticket('a'), graphNextCursor: JSON.parse(exact)});
      assert.equal(element('graph-cursor').value, '');
      assert.equal(result().graphNextCursor, undefined);
      assert.match(element('status').textContent, /saved/i);
      await click('graph-watch', {...ticket('a'), graphNextCursor: {jobCursors: [{afterSequence: 7}]}});
      assert.equal(requestedActions.at(-1), 'graphWatch');
      assert.equal(requests.at(-1).graphCursor, undefined);
      assert.equal(JSON.parse(element('graph-cursor').value).jobCursors[0].afterSequence, 7);
      const count = requests.length;
      element('graph-cursor').value = exact;
      await click('graph-watch');
      assert.equal(requests.length, count);
      assert.deepEqual(result().reasonCodes, ['graph_cursor_invalid']);
      break;
    }
    case 'graph-submit':
      await click('graph-prepare-browse', ticket('a'));
      await click('graph-submit', graphPage('a', 'graph-page'));
      assert.equal(requests.at(-1).graphKind, 'browse');
      assert.deepEqual(JSON.parse(element('graph-cursor').value), {sequence: 7});
      await checkCannotContinue();
      await click('folders', page('A'));
      await click('next-page', page('A'));
      checkStopped('continuation_token_repeated');
      break;
    case 'graph-pages':
    case 'graph-reset':
    case 'graph-error':
    case 'graph-cycle': {
      element('folder').value = 'folder1';
      element('folder').change();
      const context = {connectionId: 'first', locationKind: 'folder', locationRef: 'folder1'};
      await click('graph-prepare-browse', ticket('a'));
      assert.deepEqual(requests.at(-1), context);
      await click('graph-submit', graphPage('a', 'A'));
      assert.deepEqual(requests.at(-1), {graphKind: 'browse', connectionId: 'first',
        graphScopeId: 'scope', graphInvocationRef: 'a'.repeat(64)});
      assert.equal(element('graph-next-page').hidden, false);
      await checkCannotContinue();
      if (process.argv[2] === 'graph-reset') {
        element('connection').value = 'second';
        element('connection').change();
        const count = requests.length;
        await click('graph-next-page');
        await click('graph-submit');
        assert.equal(requests.length, count);
        assert.equal(element('graph-next-page').hidden, true);
        await click('graph-status', {isSuccess: false});
        assert.equal(requests.at(-1).connectionId, 'second');
        assert.equal(requests.at(-1).graphScopeId, undefined);
        break;
      }
      const count = requests.length;
      await click('graph-next-page', process.argv[2] === 'graph-error' ? new Error('offline') : ticket('b'));
      assert.equal(requests.length, count + 1);
      assert.equal(requestedActions.at(-1), 'graphPrepareBrowse');
      assert.deepEqual(requests.at(-1), {...context, continuationToken: 'A'});
      assert.equal(element('graph-next-page').hidden, true);
      await click('graph-next-page');
      assert.equal(requests.length, count + 1);
      if (process.argv[2] === 'graph-error') {
        await click('graph-submit');
        assert.equal(requests.length, count + 1);
        break;
      }
      assert.equal(element('graph-cursor').value, '');
      await click('graph-submit', graphPage('b', 'B'));
      assert.equal(requests.at(-1).graphInvocationRef, 'b'.repeat(64));
      await click('graph-next-page', ticket('c'));
      assert.deepEqual(requests.at(-1), {...context, continuationToken: 'B'});
      await click('graph-submit', graphPage('c', process.argv[2] === 'graph-cycle' ? 'A' : null));
      if (process.argv[2] === 'graph-cycle') checkStopped('continuation_token_repeated');
      else assert.equal(result().isSuccess, true);
      assert.equal(element('graph-next-page').hidden, true);
      await checkCannotContinue();
      break;
    }
    case 'invalid-json':
    case 'http-error':
    case 'invalid-token':
    case 'overlong-token':
    case 'conflicting-token':
    case 'missing-token': {
      const faults = {'invalid-token': page({}), 'overlong-token': page('x'.repeat(4097)),
        'conflicting-token': {...page('B'), nextPageToken: 'C'}, 'missing-token': {...page(null), hasMore: true}};
      await click('next-page', faults[process.argv[2]] || process.argv[2]);
      checkStopped('diagnostic_response_invalid');
      await checkCannotContinue();
      break;
    }
    case 'terminal-error':
      await click('next-page', {isSuccess: false, reasonCodes: ['cloud_external_media_access_denied'],
        retryable: true, retainedArtifact: {artifactId: 'invalid'}});
      assert.equal(element('artifact-id').value, '');
      assert.equal(element('next-page').hidden, true);
      await checkCannotContinue();
      break;
    case 'materialize-typed':
    case 'materialize-spoof': {
      const id = 'manual-id';
      element('artifact-id').value = id;
      const ack = {action:'materialize', isSuccess:true, reasonCodes:[], httpStatus:200, artifactId:id,
        contentSha256:'b'.repeat(64), sizeBytes:'9223372036854775807', materialized:true, openVerified:false};
      const valid = process.argv[2] === 'materialize-typed';
      if (!valid) Object.assign(ack, {artifactId:'other', relativeOutputPath:'private'});
      await click('materialize', ack);
      assert.equal(result().isSuccess, valid);
      assert.equal(element('artifact-id').value, id);
      assert.equal(element('iso-catalog').disabled, true);
      assert.ok(!element('result').textContent.includes('private'));
      if (valid) assert.match(element('status').textContent, /9223372036854775807 bytes/);
      await click('verify', {isSuccess:false, reasonCodes:['fixture']});
      assert.equal(requests.at(-1).artifactId, id);
      assert.ok(!requests.at(-1).retainedArtifactId);
      break;
    }
    case 'observation-status':
    case 'observation-watch': {
      const action = process.argv[2] === 'observation-status' ? 'graphStatus' : 'graphWatch';
      const observedArtifact = {artifactId:'observed-only', byteSize:13, contentHash:'b'.repeat(64)};
      const count = requests.length;
      ui.render(action, {isSuccess:true, observedArtifact});
      assert.match(element('status').textContent, /observation only/i);
      assert.equal(result().observedArtifact.artifactId, 'observed-only');
      assert.equal(element('artifact-id').value, '');
      assert.doesNotMatch(element('retained-artifact-status').textContent, /Bound artifact/);
      assert.equal(element('iso-catalog').disabled, true);
      assert.equal(element('iso-frame').disabled, true);
      ui.render('acquire', {isSuccess:true, retainedArtifactId:'existing-id'});
      const bound = element('retained-artifact-status').textContent;
      ui.render(action, {isSuccess:true, observedArtifact});
      assert.equal(element('artifact-id').value, 'existing-id');
      assert.equal(element('retained-artifact-status').textContent, bound);
      assert.equal(ui.retainedArtifactPayload().retainedArtifactId, 'existing-id');
      assert.equal(requests.length, count);
      break;
    }
    case 'graph-materialize':
    case 'graph-materialize-mismatch':
    case 'graph-frame':
    case 'graph-bad-digest':
    case 'graph-bad-size':
    case 'graph-catalog-extra':
    case 'graph-catalog-binding':
    case 'graph-frame-mismatch':
    case 'graph-frame-retry': {
      const id = 'graph-id';
      ui.render('graphWatch', {isSuccess:true, retainedArtifact:{artifactId:id, byteSize:13, contentHash:'b'.repeat(64)}});
      assert.equal(element('artifact-id').value, id);
      assert.equal(element('iso-catalog').disabled, true);
      assert.equal(element('iso-frame').disabled, true);
      const start = {state:'pending', readId:'9'.repeat(32)};
      const read = {action:'verifiedRead', isSuccess:true, reasonCodes:[], artifactId:id,
        sourceBinding:'graphContent', openVerified:false, diagnosticOnly:true, acquisitionRevisionVerified:false,
        revision:'9007199254740993', verifiedBytesRead:13, contentSha256:'b'.repeat(64)};
      element('access-purpose').value = 'drive-diagnostics.inspect';
      if (process.argv[2] === 'graph-bad-digest') read.contentSha256 = 'c'.repeat(64);
      if (process.argv[2] === 'graph-bad-size') read.verifiedBytesRead = 14;
      replies.push(start, {state:'closed', result:read});
      await element('verified-read').click();
      if (process.argv[2].startsWith('graph-bad-')) {
        assert.equal(result().isSuccess, false);
        assert.equal(element('iso-frame').disabled, true);
        assert.equal(element('iso-catalog').disabled, true);
        break;
      }
      assert.equal(result().sourceBinding, 'graphContent');
      assert.equal(element('iso-frame').disabled, true);
      element('confirm-iso').click();
      assert.equal(element('iso-catalog').disabled, false);
      assert.equal(element('iso-frame').disabled, false);
      if (process.argv[2].startsWith('graph-materialize')) {
        const valid = process.argv[2] === 'graph-materialize';
        await click('materialize', {action:'materialize', isSuccess:true, reasonCodes:[], httpStatus:200,
          artifactId:id, contentSha256:'b'.repeat(64), sizeBytes:valid ? '13' : '14', materialized:true, openVerified:false});
        assert.equal(result().isSuccess, valid);
        assert.equal(element('iso-frame').disabled, !valid);
        assert.equal(element('iso-catalog').disabled, !valid);
        assert.equal(element('artifact-id').value, id);
        break;
      }
      if (process.argv[2].startsWith('graph-catalog-')) {
        const response = {action:'dicomCatalog', isSuccess:true, reasonCodes:[], reportedMetadataComplete:true,
          inventoryEntryCount:2, memberCount:1, instanceCount:1, studyCount:1, openVerified:false,
          pixelsDecoded:false, displayVerified:false, diagnosticOnly:true, sourceBinding:'graphContent'};
        if (process.argv[2] === 'graph-catalog-extra') response.path = 'private-member';
        else response.sourceBinding = 'publicationRevision';
        replies.push(start, {state:'closed', result:response});
        await element('iso-catalog').click();
        assert.equal(result().isSuccess, false);
        assert.equal(element('iso-frame').disabled, true);
        assert.ok(!element('result').textContent.includes('private-member'));
        break;
      }
      if (process.argv[2] === 'graph-frame-retry') {
        replies.push(start, {state:'closed', result:{action:'verifiedRead', isSuccess:false,
          reasonCodes:['engine_verified_read_cancelled']}});
        await element('verified-read').click();
        assert.equal(element('iso-frame').disabled, true);
        assert.equal(element('iso-catalog').disabled, true);
        break;
      }
      const mismatch = process.argv[2] === 'graph-frame-mismatch';
      replies.push(start, {state:'closed', result:{action:'dicomFrame', isSuccess:true, reasonCodes:[],
        sourceBinding:mismatch ? 'publicationRevision' : 'graphContent', frameDeliveryVerified:true,
        diagnosticOnly:true, openVerified:false, displayVerified:false}});
      await element('iso-frame').click();
      assert.deepEqual(requests.at(-2), {connectionId:'first', retainedArtifactId:id});
      assert.equal(result().isSuccess, !mismatch);
      if (mismatch) assert.equal(element('iso-frame').disabled, true);
      else assert.equal(result().sourceBinding, 'graphContent');
      element('connection').change();
      assert.equal(element('iso-catalog').disabled, true);
      break;
    }
    case 'frame':
    case 'frame-late':
    case 'frame-cancel':
    case 'frame-invalid': {
      const count = requests.length;
      assert.equal(element('iso-frame').disabled, true);
      element('artifact-id').value = 'manual-id';
      await click('iso-frame');
      assert.equal(requests.length, count);
      ui.render('acquire', {isSuccess: true, retainedArtifactId: 'acquired-id'});
      element('confirm-iso').click();
      assert.equal(element('iso-frame').disabled, false);
      const stop = ['frame-cancel', 'frame-late'].includes(process.argv[2]);
      const handle = {readId: '8'.repeat(32)};
      replies.push({state: 'pending', ...handle});
      if (process.argv[2] === 'frame-cancel') replies.push({state: 'pending', bytesRead: 0, totalBytes: 0});
      if (stop) replies.push({state: 'stopping'});
      const resultData = stop ? {action:'dicomFrame', isSuccess:false, reasonCodes:['engine_verified_read_cancelled']} :
        process.argv[2] === 'frame-invalid' ? {isSuccess: true, pixels: 'private'} :
        {action: 'dicomFrame', isSuccess: true, reasonCodes: [], sourceBinding: 'publicationRevision',
         frameDeliveryVerified: true, diagnosticOnly: true, openVerified: false, displayVerified: false};
      if (process.argv[2] !== 'frame-late') replies.push({state: 'closed', result: resultData});
      const pending = element('iso-frame').click();
      if (process.argv[2] === 'frame-late') {
        element('connection').value = 'second';
        element('connection').change();
      } else if (process.argv[2] === 'frame-cancel') {
        await new Promise(resolve => setTimeout(resolve, 10));
        assert.equal(element('cancel-read').hidden, false);
        assert.equal(element('cancel-read').disabled, false);
        element('cancel-read').click();
      }
      await pending;
      assert.equal(requestedActions[count], 'dicomFrameBegin');
      assert.deepEqual(requests[count], {connectionId: 'first', retainedArtifactId: 'acquired-id'});
      assert.deepEqual(requests.at(-1), handle);
      const switched = process.argv[2] === 'frame-late';
      assert.equal(requestedActions.at(-1), switched ? 'verifiedReadCancel' : 'verifiedReadProgress');
      assert.equal(requestedActions.filter(x => x === 'verifiedReadCancel').length, stop ? 1 : 0);
      assert.equal(element('cancel-read').hidden, !switched);
      assert.ok(!element('result').textContent.includes(handle.readId));
      if (process.argv[2] === 'frame-cancel') {
        assert.deepEqual(result().reasonCodes, ['engine_verified_read_cancelled']);
      } else if (process.argv[2] === 'frame-late') {
        assert.equal(element('iso-frame').disabled, true);
        assert.equal(element('cancel-read').textContent, 'Check cleanup');
        assert.ok(!element('result').textContent.includes('frameDeliveryVerified'));
      } else if (process.argv[2] === 'frame-invalid') {
        assert.equal(result().isSuccess, false);
        assert.ok(!element('result').textContent.includes('private'));
      } else {
        assert.equal(result().frameDeliveryVerified, true);
        assert.match(element('status').textContent, /frame delivery/i);
        element('artifact-id').value = 'typed-id';
        element('artifact-id').input();
        assert.equal(element('iso-frame').disabled, true);
      }
      break;
    }
    case 'catalog':
    case 'catalog-cancel':
    case 'catalog-late':
    case 'catalog-manual': {
      const count = requests.length;
      assert.equal(element('iso-catalog').disabled, true);
      element('artifact-id').value = 'manual-id';
      await click('iso-catalog');
      assert.equal(requests.length, count);
      if (process.argv[2] === 'catalog-manual') break;
      ui.render('acquire', {isSuccess: true, retainedArtifactId: 'acquired-id'});
      element('confirm-iso').click();
      assert.equal(element('iso-catalog').disabled, false);
      const response = {action:'dicomCatalog', isSuccess:true, reasonCodes:[], reportedMetadataComplete:true,
        inventoryEntryCount:2, memberCount:2, instanceCount:2, studyCount:1, openVerified:false,
        pixelsDecoded:false, displayVerified:false, diagnosticOnly:true, sourceBinding:'publicationRevision'};
      const late = process.argv[2] === 'catalog-late';
      const cancel = process.argv[2] === 'catalog-cancel';
      const handle = {readId:'6'.repeat(32)};
      replies.push({state:'pending', ...handle});
      if (cancel) replies.push({state:'pending', bytesRead:10, totalBytes:100});
      if (late || cancel) replies.push({state:'stopping'});
      if (!late) replies.push({state:'closed', result:cancel ? {
        action:'dicomCatalog', isSuccess:false, reasonCodes:['engine_verified_read_cancelled']
      } : response});
      const pending = element('iso-catalog').click();
      if (late) {
        element('connection').value = 'second';
        element('connection').change();
      } else if (cancel) {
        await new Promise(resolve => setImmediate(resolve));
        assert.equal(element('read-progress').textContent, '10 of 100 bytes');
        assert.equal(element('cancel-read').hidden, false);
        assert.equal(element('cancel-read').disabled, false);
        element('cancel-read').click();
      }
      await pending;
      assert.equal(requestedActions[count], 'dicomCatalogBegin');
      assert.deepEqual(requests[count], {connectionId: 'first', retainedArtifactId: 'acquired-id'});
      assert.deepEqual(requestedActions.slice(count + 1), late ? ['verifiedReadCancel'] :
        cancel ? ['verifiedReadProgress', 'verifiedReadCancel', 'verifiedReadProgress'] : ['verifiedReadProgress']);
      for (const query of requests.slice(count + 1)) assert.deepEqual(query, handle);
      assert.ok(!element('result').textContent.includes(handle.readId));
      if (cancel) {
        assert.deepEqual(result().reasonCodes, ['engine_verified_read_cancelled']);
        assert.equal(element('iso-frame').disabled, true);
      } else if (late) {
        assert.equal(element('iso-catalog').disabled, true);
        assert.equal(element('cancel-read').textContent, 'Check cleanup');
        assert.ok(!element('result').textContent.includes('instanceCount'));
      } else {
        assert.equal(result().instanceCount, 2);
        assert.match(element('status').textContent, /metadata/i);
        element('artifact-id').value = 'typed-id';
        element('artifact-id').input();
        assert.equal(element('iso-catalog').disabled, true);
      }
      break;
    }
    case 'failed-acquire':
      replies.push({state:'pending', readId:'b'.repeat(32)}, {state:'closed', result:{
        action:'acquire', isSuccess:false, reasonCodes:['engine_response_invalid'],
        retainedArtifactId:'failed-artifact'}});
      await ui.run('acquire', {connectionId: 'first'});
      assert.equal(element('artifact-id').value, '');
      assert.ok(!element('result').textContent.includes('failed-artifact'));
      assert.equal(element('status').dataset.failed, 'true');
      break;
    case 'bound':
    case 'last':
      for (let index = 2; index <= 128; index++) {
        await click('next-page', page(String(index)));
        assert.equal(result().isSuccess, true);
      }
      await click('next-page', page(process.argv[2] === 'last' ? null : '129'));
      if (process.argv[2] === 'bound') checkStopped('continuation_history_limit');
      else assert.equal(result().isSuccess, true);
      assert.equal(element('next-page').hidden, true);
      await checkCannotContinue();
      break;
    default: assert.fail('unknown scenario');
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        app = Path(__file__).parents[2] / "src/drive-diagnostics/web/app.js"
        for scenario in scenarios:
            with self.subTest(scenario=scenario):
                result = subprocess.run(
                    ["node", "-e", script, str(app), scenario],
                    capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(0, result.returncode, result.stderr)

    def test_graph_observation_only_keeps_current_selection(self):
        self._run_browse_scenarios(("observation-status", "observation-watch"))

    def test_page_retry_boundary(self):
        self._run_browse_scenarios(("retry-engine", "retry-timeout", "retry-limit", "retry-refused"))

    def test_browse_page_lifetime(self):
        self._run_browse_scenarios(("repeat", "cycle", "retry", "expired", "reset", "late", "late-failure",
                         "folder-retry", "graph", "revoke", "bound", "last", "late-acquire",
                         "late-connections", "late-materialize", "late-graphStatus", "late-graphSubmitAcquire",
                         "stale-same-account", "graph-submit", "graph-watch-precision", "invalid-json", "http-error", "invalid-token",
                         "overlong-token", "conflicting-token", "missing-token", "terminal-error", "failed-acquire",
                         "catalog", "catalog-late", "catalog-cancel", "catalog-manual", "frame", "frame-late", "frame-invalid", "frame-cancel",
                         "materialize-typed", "materialize-spoof", "graph-materialize", "graph-materialize-mismatch",
                         "graph-frame", "graph-frame-mismatch", "graph-frame-retry",
                         "graph-bad-digest", "graph-bad-size", "graph-catalog-extra", "graph-catalog-binding",
                         "graph-pages", "graph-reset", "graph-error", "graph-cycle", "graph-edited",
                         "duplicate-prepare", "frame-browse-recovery", "frame-folder-recovery"))

    def test_browse_cursor_is_invalidated_when_view_changes(self):
        source = (Path(__file__).parents[2] / "src/drive-diagnostics/web/app.js").read_text(encoding="utf-8")
        page = (Path(__file__).parents[2] / "src/drive-diagnostics/web/index.html").read_text(encoding="utf-8")
        self.assertIn('byId("view").addEventListener("change", changeBrowseView)', source)
        self.assertIn('byId("folder").replaceChildren(new Option("Browse to load folders", ""))', source)
        self.assertIn('byId("open-folder").addEventListener("click", openSelectedFolder)', source)
        self.assertIn('id="open-folder"', page)
        self.assertIn('id="folder-back"', page)
        self.assertIn('id="folder-path"', page)
        self.assertIn('id="graph-next-page"', page)
        self.assertNotIn('id="files"', page)
        self.assertNotIn('shared-drive-folder', page)
        self._run_browse_scenarios(("retry-view-change",))
        self.assertIn('clearFiles({resetBrowse: false, clearArtifact: true})', source)
        self.assertIn('clearFiles({clearArtifact: true});', source)

    def test_cleanup_forgets_retained_proof_but_preserves_an_explicit_delete_target(self):
        script = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const elements = new Map();
function element(id) {
  if (!elements.has(id)) elements.set(id, {
    value:'', textContent:'', hidden:false, dataset:{}, addEventListener() {},
    replaceChildren() {}, removeAttribute(name) { delete this[name]; }
  });
  return elements.get(id);
}
let reply;
let edit;
const ctx = vm.createContext({
  document:{getElementById:element, querySelectorAll:()=>[]}, Option:function(){}, URL,
  async fetch(url) {
    if (url === '/session') return {ok:true, json:async()=>({csrf:'test'})};
    if (edit) element('artifact-id').value = edit;
    return {ok:true, json:async()=>reply};
  }
});
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), ctx);
(async () => {
  element('connection').value = 'conn-1';
  ctx.renderRetainedArtifact({artifactId:'artifact-1'});
  reply = {isSuccess:false};
  await ctx.runRetained('release');
  assert.equal(ctx.retainedArtifactPayload().retainedArtifactId, 'artifact-1');
  reply = {isSuccess:true};
  await ctx.runRetained('release');
  assert.equal(ctx.retainedArtifactPayload().retainedArtifactId, undefined);
  assert.equal(ctx.retainedArtifactPayload().artifactId, 'artifact-1');
  await ctx.runRetained('delete');
  assert.equal(ctx.retainedArtifactPayload(), null);
  ctx.renderRetainedArtifact({artifactId:'artifact-2'});
  edit = 'artifact-3';
  await ctx.runRetained('delete');
  assert.equal(element('artifact-id').value, 'artifact-3');
  assert.equal(ctx.retainedArtifactPayload().artifactId, 'artifact-3');
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        app = Path(__file__).parents[2] / "src/drive-diagnostics/web/app.js"
        result = subprocess.run(["node", "-e", script, str(app)], capture_output=True, text=True, timeout=10)
        self.assertEqual(0, result.returncode, result.stderr)

    def test_retained_actions_support_reload_reference_and_explicit_delete(self):
        source = (Path(__file__).parents[2] / "src/drive-diagnostics/web/app.js").read_text(encoding="utf-8")
        self.assertIn('if (retainedArtifact) return {retainedArtifactId: retainedArtifact};', source)
        self.assertIn('return {artifactId: explicit};', source)
        self.assertIn('runRetained("delete", {purpose, idempotencyKey});', source)
        self.assertIn('Permanently delete this retained artifact? This cannot be undone.', source)
        page = (Path(__file__).parents[2] / "src/drive-diagnostics/web/index.html").read_text(encoding="utf-8")
        self.assertIn('id="delete-purpose"', page)
        self.assertIn('id="delete-idempotency"', page)
        self.assertIn('id="delete"', page)
        self.assertIn("Engine checks access against the authenticated owner scope.", page)
        self.assertNotIn("selected connection and owner scope", page)

    def test_editing_artifact_reference_clears_remembered_binding(self):
        source = (Path(__file__).parents[2] / "src/drive-diagnostics/web/app.js").read_text(encoding="utf-8")
        self.assertIn('byId("artifact-id").addEventListener("input"', source)
        self.assertIn('retainedArtifact = null;', source)
        self.assertIn('retainedArtifactDetails = null;', source)
        self.assertIn('if (retainedArtifact && typed !== retainedArtifact)', source)

    def test_open_selected_folder_uses_current_engine_folder_binding(self):
        script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const elements = new Map();
const listeners = new Map();
const requests = [];
function element(id) {
  if (!elements.has(id)) elements.set(id, {
    value: '', hidden: false, href: '', textContent: '', children: [], dataset: {},
    addEventListener(type, callback) { listeners.set(`${id}:${type}`, callback); },
    add(child) { this.children.push(child); },
    append(...children) { this.children.push(...children); },
    replaceChildren(...children) { this.children = children; this.value = ''; },
    removeAttribute(name) { delete this[name]; },
  });
  return elements.get(id);
}
const context = vm.createContext({
  document: { getElementById: element, querySelectorAll: () => [] },
  Option: function(text, value) { this.text = text; this.value = value; },
  fetch: (url, options) => url === '/session'
    ? Promise.resolve({ok: true, json: async () => ({csrf: 'test'})})
    : (requests.push(JSON.parse(options.body)), Promise.resolve({ok: true, json: async () => ({isSuccess: false})})),
  URL,
});
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), context);
(async () => {
  const folderRef = 'cloud-selection:connection-1:folder-1';
  context.render('browse', {
    isSuccess: true,
    collections: [{collectionRef: folderRef, displayName: 'Shared study', kind: 'folder', driveId: 'drive-1'}],
    assets: [],
  });
  element('connection').value = 'connection-1';
  element('folder').value = folderRef;
  const graphPayload = context.graphBrowsePayload();
  assert.equal(graphPayload.connectionId, 'connection-1');
  assert.equal(graphPayload.locationKind, 'my_drive_root');
  assert.equal(graphPayload.locationRef, undefined);
  listeners.get('folder:change')();
  assert.equal(context.graphBrowsePayload().locationRef, folderRef);
  assert.equal(context.graphBrowsePayload().driveId, 'drive-1');
  assert.equal(requests.length, 0);
  await listeners.get('open-folder:click')();
  assert.equal(requests.length, 1);
  assert.equal(requests[0].action, 'browse');
  assert.deepEqual(requests[0].payload, {
    connectionId: 'connection-1',
    locationKind: 'folder',
    locationRef: folderRef,
    driveId: 'drive-1',
  });
  const driveRef = 'cloud-selection:connection-1:drive-1';
  context.render('browse', {
    isSuccess: true,
    collections: [{collectionRef: driveRef, displayName: 'Shared drive', kind: 'shared_drive', driveId: 'drive-1'}],
    assets: [],
  });
  element('folder').value = driveRef;
  await listeners.get('open-folder:click')();
  assert.equal(requests[1].payload.locationKind, 'shared_drive');
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        app = Path(__file__).parents[2] / "src/drive-diagnostics/web/app.js"
        result = subprocess.run(["node", "-e", script, str(app)], capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)

    def test_view_and_account_changes_clear_folder_binding_before_open(self):
        script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const elements = new Map();
const listeners = new Map();
const requests = [];
function element(id) {
  if (!elements.has(id)) elements.set(id, {
    value: '', hidden: false, href: '', textContent: '', children: [], dataset: {},
    addEventListener(type, callback) { listeners.set(`${id}:${type}`, callback); },
    add(child) { this.children.push(child); },
    append(...children) { this.children.push(...children); },
    replaceChildren(...children) { this.children = children; this.value = ''; },
    removeAttribute(name) { delete this[name]; },
  });
  return elements.get(id);
}
const context = vm.createContext({
  document: { getElementById: element, querySelectorAll: () => [] },
  Option: function(text, value) { this.text = text; this.value = value; },
  fetch: (url, options) => url === '/session'
    ? Promise.resolve({ok: true, json: async () => ({csrf: 'test'})})
    : (requests.push(JSON.parse(options.body)), Promise.resolve({ok: true, json: async () => ({isSuccess: false})})),
  URL,
});
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), context);
(async () => {
  const folderRef = 'cloud-selection:connection-1:folder-1';
  context.render('browse', {
    isSuccess: true,
    collections: [{collectionRef: folderRef, displayName: 'Shared study', driveId: 'drive-1'}],
    assets: [],
  });
  element('connection').value = 'connection-1';
  element('folder').value = folderRef;
  listeners.get('view:change')();
  assert.equal(element('folder').value, '');
  assert.equal(element('folder').children[0].text, 'Browse to load folders');
  element('folder').value = folderRef;
  await listeners.get('open-folder:click')();
  assert.equal(requests.length, 0);

  element('connection').value = 'connection-2';
  listeners.get('connection:change')();
  assert.equal(element('folder').value, '');
  assert.equal(element('assets').children.length, 0);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        app = Path(__file__).parents[2] / "src/drive-diagnostics/web/app.js"
        result = subprocess.run(["node", "-e", script, str(app)], capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)

    def test_asset_selection_allows_downloadable_binary_files_but_not_workspace_files(self):
        script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const elements = new Map();
function element(id) {
  if (!elements.has(id)) elements.set(id, {
    value: '', hidden: false, href: '', textContent: '', children: [], dataset: {},
    addEventListener() {}, add(child) { this.children.push(child); },
    append(...children) { this.children.push(...children); },
    replaceChildren(...children) { this.children = children; this.value = ''; },
    removeAttribute(name) { delete this[name]; },
  });
  return elements.get(id);
}
const context = vm.createContext({
  document: {
    getElementById: element,
    querySelectorAll: () => [],
    createElement: tag => ({
      tagName: tag,
      children: [],
      disabled: false,
      append(...children) { this.children.push(...children); },
      setAttribute(name, value) { this[name] = value; },
      addEventListener() {},
    }),
  },
  Option: function(text, value) { this.text = text; this.value = value; },
  fetch: url => url === '/session'
    ? Promise.resolve({ok: true, json: async () => ({csrf: 'test'})})
    : Promise.reject(new Error('unexpected request')),
  URL,
});
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), context);
context.renderAssets([
  {displayName: 'scan.bin', mimeType: 'application/octet-stream', canDownload: true},
  {displayName: 'native-slides', mimeType: 'application/vnd.google-apps.presentation', canDownload: true},
  {displayName: 'blocked.bin', mimeType: 'application/octet-stream', canDownload: false},
  {displayName: 'unknown.bin', mimeType: 'application/octet-stream'},
  {displayName: 'metadata-blocked.bin', mimeType: 'application/octet-stream', metadata: {driveCanDownload: 'false'}},
]);
const rows = element('assets').children;
assert.equal(rows.length, 5);
assert.equal(rows[0].children[0].children[0].disabled, false);
assert.equal(rows[1].children[0].children[0].disabled, true);
assert.equal(rows[2].children[0].children[0].disabled, true);
assert.equal(rows[3].children[0].children[0].disabled, false);
assert.equal(rows[4].children[0].children[0].disabled, true);
assert.equal(rows[0].children[4].textContent, 'Downloadable');
assert.equal(rows[1].children[4].textContent, 'Unavailable');
assert.equal(rows[2].children[4].textContent, 'Unavailable');
assert.equal(rows[3].children[4].textContent, 'Checked on acquisition');
assert.equal(rows[4].children[4].textContent, 'Unavailable');
"""
        app = Path(__file__).parents[2] / "src/drive-diagnostics/web/app.js"
        result = subprocess.run(["node", "-e", script, str(app)], capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)

    def test_canonical_cloud_selection_asset_id_is_used_by_direct_and_graph_acquire(self):
        script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const elements = new Map();
const listeners = new Map();
const requests = [];
function element(id) {
  if (!elements.has(id)) elements.set(id, {
    value: '', hidden: false, href: '', textContent: '', children: [], dataset: {},
    addEventListener(type, callback) { listeners.set(`${id}:${type}`, callback); },
    add(child) { this.children.push(child); },
    append(...children) { this.children.push(...children); },
    replaceChildren(...children) { this.children = children; this.value = ''; },
    removeAttribute(name) { delete this[name]; },
  });
  return elements.get(id);
}
function node(tag) {
  return {
    tagName: tag, children: [], disabled: false,
    addEventListener(type, callback) { listeners.set(`${tag}:${type}`, callback); this.listener = callback; },
    setAttribute(name, value) { this[name] = value; },
    append(...children) { this.children.push(...children); },
  };
}
const context = vm.createContext({
  document: {
    getElementById: element,
    querySelectorAll: () => [],
    createElement: node,
  },
  Option: function(text, value) { this.text = text; this.value = value; },
  async fetch(url, options) {
    if (url === '/session') return {ok:true, json:async () => ({csrf:'test'})};
    const request = JSON.parse(options.body);
    if (request.action === 'verifiedReadProgress') {
      assert.deepEqual(request.payload, {readId:'b'.repeat(32)});
      return {ok:true, json:async () => ({state:'closed', result:{
        action:'acquire', isSuccess:false, reasonCodes:['unknown_selection_reference']}})};
    }
    requests.push(request);
    return {ok:true, json:async () => request.action === 'acquireBegin'
      ? {state:'pending', readId:'b'.repeat(32)} : request.action === 'graphPrepareAcquire'
      ? {isSuccess:true, scopeId:'scope', invocationRef:'a'.repeat(64)} : {isSuccess:false}};
  },
  URL, AbortSignal, setTimeout,
});
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), context);
(async () => {
  const cloudSelection = 'cloud-selection:connection-1:asset-1';
  element('connection').value = 'connection-1';
  context.renderAssets([{assetId: cloudSelection, displayName: 'study.dcm', mimeType: 'application/dicom'},
    {assetId: 'cloud-selection:connection-1:asset-2', displayName: 'second.iso'}]);
  const choose = element('assets').children[0].children[0].children[0];
  choose.listener();
  element('maximum-bytes').value = '1073741824';
  element('maximum-duration').value = '3600';
  element('publication-role').value = 'source';
  for (const action of ['acquire', 'graph-prepare-acquire']) {
    await listeners.get(action + ':click')();
    assert.equal(requests.length, 0, 'blank acquisition must stay local');
    for (const name of ['artifact ID', 'file name', 'retention policy', 'idempotency key']) {
      assert.ok(element('acquisition-hint').textContent.toLowerCase().includes(name.toLowerCase()), name);
    }
  }
  const complete = {'artifact-id':'fixture-1', 'publication-file-name':'one.dcm',
    'publication-retention-policy':'policy:test', 'publication-idempotency':'attempt-1'};
  for (const [id, value] of Object.entries(complete)) element(id).value = value;
  for (const [id, bad] of [['artifact-id','bad/path'], ['maximum-bytes','9007199254740992'],
      ['maximum-duration','3601'], ['publication-role','  '], ['publication-idempotency','   ']]) {
    const previous = element(id).value;
    element(id).value = bad;
    await listeners.get('acquire:click')();
    assert.equal(requests.length, 0);
    element(id).value = previous;
  }
  await listeners.get('acquire:click')();
  await listeners.get('graph-prepare-acquire:click')();
  assert.equal(requests[0].action, 'acquireBegin');
  assert.equal(requests[1].action, 'graphPrepareAcquire');
  assert.equal(requests[0].payload.selectionRef, cloudSelection);
  assert.equal(requests[1].payload.selectionRef, cloudSelection);

  // A different selection or publication intent must never silently
  // dispatch the request prepared for the original file.
  const submit = listeners.get('graph-submit:click');
  const refused = async () => {
    await submit();
    assert.equal(requests.length, 2);
    assert.deepEqual(JSON.parse(element('result').textContent).reasonCodes, ['graph_binding_mismatch']);
  };
  element('assets').children.at(-1).children[0].children[0].listener();
  await refused();
  choose.listener();
  for (const id of ['artifact-id', 'maximum-bytes', 'maximum-duration',
                    'publication-consent-purposes', 'publication-retention-policy', 'publication-idempotency']) {
    const previous = element(id).value;
    element(id).value = '42';
    await refused();
    element(id).value = previous;
  }
  await submit();
  assert.equal(requests.length, 3);
  assert.equal(requests[2].action, 'graphSubmitAcquire');
  assert.deepEqual(Object.keys(requests[2].payload).sort(),
    ['connectionId', 'graphInvocationRef', 'graphKind', 'graphScopeId']);

  element('assets').replaceChildren();
  context.renderAssets([{assetId: 'provider-file-id', displayName: 'raw.bin', mimeType: 'application/octet-stream'}]);
  element('assets').children[0].children[0].children[0].listener();
  await listeners.get('acquire:click')();
  assert.equal(requests.length, 3, 'provider file IDs cannot start acquisition');
  assert.match(element('acquisition-hint').textContent, /select.*file/i);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        app = Path(__file__).parents[2] / "src/drive-diagnostics/web/app.js"
        result = subprocess.run(["node", "-e", script, str(app)], capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)

    def test_iso_tools_follow_the_acquired_source_not_the_current_selection(self):
        script = r"""
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const elements = new Map(), requests = [], replies = [];
function node() {
  return {value:'', hidden:false, disabled:false, children:[], textContent:'', dataset:{},
    addEventListener(type, callback) {this[type] = callback;}, setAttribute() {}, removeAttribute() {},
    append(...children) {this.children.push(...children);}, add(child) {this.children.push(child);},
    replaceChildren(...children) {this.children = children; this.value = '';}};
}
function el(id) {
  if (!elements.has(id)) elements.set(id, node());
  return elements.get(id);
}
const ctx = vm.createContext({
  document:{getElementById:el, createElement:node, querySelectorAll:sel => sel === 'button, select'
    ? ['iso-catalog','iso-frame','confirm-iso'].map(el)
    : sel.includes('publication-') ? [el('publication-idempotency')] : []},
  URL, AbortSignal, setTimeout, Option:function() {},
  async fetch(url, options) {
    if (url === '/session') return {ok:true, json:async () => ({csrf:'test', readBusy:false})};
    requests.push(JSON.parse(options.body));
    const reply = replies.shift();
    if (reply instanceof Error) throw reply;
    return {ok:true, json:async () => reply};
  }
});
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), ctx);
const controls = enabled => {
  for (const id of ['iso-frame', 'iso-catalog']) assert.equal(el(id).disabled, !enabled, id);
};
const id = 'fixture-artifact', sha = 'b'.repeat(64);
const pending = {state:'pending', readId:'7'.repeat(32)};
const closed = result => ({state:'closed', result:{isSuccess:true, reasonCodes:[], ...result}});
const ticket = {isSuccess:true, scopeId:'scope', invocationRef:'a'.repeat(64)};
async function acquire() {
  replies.push(pending, closed({action:'acquire', retainedArtifactId:id, byteSize:13, contentSha256:sha}));
  await el('acquire').click();
  assert.equal(JSON.parse(el('result').textContent).isSuccess, true);
}
async function read(binding) {
  replies.push(pending, closed({action:'verifiedRead', artifactId:id, sourceBinding:binding,
    openVerified:false, diagnosticOnly:true, acquisitionRevisionVerified:binding === 'publicationRevision',
    revision:'9007199254740993', verifiedBytesRead:13, contentSha256:sha}));
  await el('verified-read').click();
  assert.equal(JSON.parse(el('result').textContent).sourceBinding, binding);
}
(async () => {
  await new Promise(resolve => setImmediate(resolve));
  const scenario = process.argv[2];
  el('connection').value = 'first';
  el('maximum-bytes').value = '100';
  el('artifact-id').value = id;
  el('publication-file-name').value = 'misleading.iso';
  el('publication-role').value = 'source';
  el('publication-retention-policy').value = 'policy:test';
  el('publication-idempotency').value = 'attempt-1';
  el('maximum-duration').value = '3600';
  const assets = [
    {displayName:'misleading.iso', mimeType:' Application/DICOM ; transfer-syntax=1'},
    {displayName:'image.DCM', mimeType:'application/octet-stream'},
    {displayName:'disc.ISO', mimeType:'application/octet-stream'},
    {displayName:'unnamed', mimeType:'application/x-iso9660-image'},
    {displayName:'binary', mimeType:'application/octet-stream'}
  ];
  ctx.renderAssets(assets.map((asset,i) => ({...asset, selectionRef:'selection-'+i})));
  const choose = i => el('assets').children[i].children[0].children[0].change();
  const graph = scenario.startsWith('graph-');
  const which = {'direct-dicom':0, 'direct-extension':1, 'direct-iso':2, 'direct-mime':3,
    'direct-unknown':4, 'graph-dicom':1, 'graph-iso':2, 'graph-other-ticket':2,
    'graph-saved-watch':1, 'direct-late-catalog':2, 'direct-uncertain':4,
    'switch-acquire':2, 'switch-frame':2, 'switch-folder':2, 'switch-recovery':2, 'switch-closed':2,
    'switch-settings':2,
    'failed-verify':2, 'failed-catalog':2, 'failed-frame':2, 'failed-read':2,
    'failed-digest':2, 'failed-mode':2, 'rejected-change':2, 'rejected-denial':2, 'ambiguous':2,
    'graph-rejection':2, 'graph-unbound':2, 'binding-browse':2, 'binding-acquire':2,
    'binding-conflict':2, 'binding-graph-conflict':2, 'binding-assets-conflict':2}[scenario];
  choose(which);
  if (scenario.startsWith('binding-')) {
    const graphConflict = scenario === 'binding-graph-conflict';
    replies.push(ticket);
    await el(graphConflict ? 'graph-prepare-browse' : 'graph-prepare-acquire').click();
    vm.runInContext("folderRecords.set('previous', {collectionId:'previous', kind:'folder'}); " +
      "browseContext={connectionId:'first',locationKind:'folder',locationRef:'previous'}; " +
      "folderTrail.push({location:browseContext}); continuationToken='old'; pageReceipt='old';", ctx);
    el('folder').value = 'previous';
    if (scenario.endsWith('-conflict')) {
      const action = graphConflict ? 'graphSubmitBrowse' : scenario === 'binding-assets-conflict' ? 'assets' : 'browse';
      replies.push({action, isSuccess:false, listingRetired:true, reasonCodes:['browse_handle_conflict']});
      if (graphConflict) {
        await el('graph-submit').click();
        assert.equal(requests.at(-1).action, action);
        assert.equal(requests.at(-1).payload.connectionId, 'first');
      } else {
        await ctx.run(action, {connectionId:'first'});
      }
    } else if (scenario === 'binding-browse') {
      replies.push({action:'browse', isSuccess:false, connectionChanged:true, reasonCodes:['cloud_browse_connection_changed']});
      await ctx.run('browse', {connectionId:'first'});
    } else {
      replies.push(pending, closed({action:'acquire', isSuccess:false, connectionChanged:true,
        reasonCodes:['cloud_download_connection_changed']}));
      await el('acquire').click();
    }
    assert.equal(ctx.selectedSelectionRef(), '');
    assert.equal(el('assets').children.length, 0);
    assert.equal(el('folder').value, '');
    assert.equal(el('connection').value, 'first');
    assert.equal(vm.runInContext('preparedGraph', ctx), null);
    // A submitted job remains available for status checks. An unsent ticket is retired.
    assert.equal(el('graph-invocation-ref').value, graphConflict ? ticket.invocationRef : '');
    assert.equal(vm.runInContext('graphBrowsePage', ctx), null);
    assert.equal(el('graph-next-page').hidden, true);
    assert.equal(vm.runInContext('folderRecords.size + folderTrail.length', ctx), 0);
    assert.equal(vm.runInContext('continuationToken || pageReceipt || browseContext', ctx), null);
    assert.match(el('status').textContent, scenario.endsWith('-conflict')
      ? /file and a folder.*browse again/i : /connection changed.*browse again/i);
    return;
  }
  if (scenario === 'graph-rejection' || scenario === 'graph-unbound') {
    replies.push(ticket);
    await el('graph-prepare-acquire').click();
    replies.push({action:'graphSubmitAcquire', isSuccess:false, reasonCodes:['cloud_external_media_access_denied'],
      ...(scenario === 'graph-rejection' ? {selectionRejected:true} : {})});
    await el('graph-submit').click();
    assert.equal(requests.length, 2);
    assert.equal(el('graph-scope-id').value, ticket.scopeId);
    assert.equal(el('graph-invocation-ref').value, ticket.invocationRef);
    assert.equal(ctx.selectedSelectionRef(), scenario === 'graph-rejection' ? '' : 'selection-2');
    if (scenario === 'graph-rejection') assert.match(el('status').textContent, /browse again/i);
    assert.ok(!('selectionRef' in requests[1].payload));
    return;
  }
  if (scenario.startsWith('rejected-') || scenario === 'ambiguous') {
    replies.push(ticket);
    await el('graph-prepare-acquire').click();
    const reason = scenario === 'ambiguous' ? 'cloud_external_media_operation_failed'
      : scenario === 'rejected-change' ? 'cloud_download_source_changed_since_selection' : 'cloud_external_media_access_denied';
    replies.push(pending, closed({action:'acquire', isSuccess:false, reasonCodes:[reason]}));
    await el('acquire').click();
    controls(false);
    assert.equal(requests.length, 3);
    if (scenario === 'ambiguous') {
      assert.equal(ctx.selectedSelectionRef(), 'selection-2');
      assert.match(el('status').textContent, /Check.*Engine.*before retrying/);
      assert.ok(vm.runInContext('preparedGraph', ctx));
      return;
    }
    assert.equal(ctx.selectedSelectionRef(), '');
    assert.match(el('status').textContent, scenario === 'rejected-change' ? /changed/i : /access/i);
    assert.match(el('status').textContent, /browse again/i);
    assert.equal(vm.runInContext('preparedGraph', ctx), null);
    assert.equal(el('assets').children[which].children[0].children.length, 0);
    await el('graph-submit').click();
    await el('acquire').click();
    assert.equal(requests.length, 3);
    choose(1);
    assert.equal(ctx.selectedSelectionRef(), 'selection-1');
    replies.push(ticket);
    await el('graph-prepare-acquire').click();
    assert.equal(requests.at(-1).payload.selectionRef, 'selection-1');
    return;
  }
  if (scenario.startsWith('switch-')) {
    const frame = scenario === 'switch-frame';
    if (frame) {
      await acquire();
      await read('publicationRevision');
      controls(true);
    }
    const start = requests.length;
    if (scenario === 'switch-closed') {
      let finish;
      replies.push(pending, new Promise(resolve => {finish = resolve;}));
      const operation = el('acquire').click();
      await new Promise(resolve => setImmediate(resolve));
      assert.equal(requests.at(-1).action, 'verifiedReadProgress');
      choose(1);
      choose(which);
      finish(closed({action:'acquire', retainedArtifactId:id, byteSize:13, contentSha256:sha}));
      await operation;
      assert.equal(el('result').textContent, 'No current result.');
      assert.equal(requests.length, start + 2, 'A closed worker must not be cancelled');
      assert.equal(el('cancel-read').hidden, true);
      controls(false);
      return;
    }
    if (scenario === 'switch-recovery' || scenario === 'switch-settings') {
      replies.push(pending, ...Array.from({length:3}, () => new Error('offline')));
      await el('acquire').click();
      assert.equal(el('cancel-read').textContent, 'Check wait status');
      if (scenario === 'switch-settings') {
        const key = el('publication-idempotency');
        for (const value of ['changed', 'attempt-1']) {
          key.value = value;
          key.input?.();
        }
      } else {
        choose(1);
        choose(which);
      }
      assert.doesNotMatch(el('status').textContent, /Choose Check wait status/);
      assert.deepEqual(requests.slice(start).map(x => x.action),
        ['acquireBegin', ...Array(3).fill('verifiedReadProgress')]);
    } else {
      let finish;
      replies.push(new Promise(resolve => {finish = resolve;}), {state:'stopping'});
      const operation = el(frame ? 'iso-frame' : 'acquire').click();
      if (scenario === 'switch-folder') el('folder').change();
      else {
        choose(1);
        choose(which); // Returning to the same file cannot restore an invalidated request.
      }
      finish(pending);
      await operation;
      assert.deepEqual(requests.slice(start).map(x => x.action),
        [frame ? 'dicomFrameBegin' : 'acquireBegin', 'verifiedReadCancel']);
      assert.deepEqual(requests.at(-1).payload, {readId:pending.readId});
    }
    controls(false);
    assert.equal(el('cancel-read').textContent, 'Check cleanup');
    const count = requests.length;
    await el('acquire').click();
    assert.equal(requests.length, count);
    await el('cancel-read').click();
    assert.equal(requests.length, count, 'Cleanup must not poll the discarded ticket');
    assert.equal(el('cancel-read').hidden, true);
    assert.doesNotMatch(el('result').textContent, /frameDeliveryVerified|retainedArtifactId/);
    return;
  }
  if (graph) {
    replies.push(ticket);
    await el('graph-prepare-acquire').click();
    replies.push({...ticket, retainedArtifact:{artifactId:id}});
    await el('graph-submit').click();
    controls(false);
    // Reconciliation belongs to the submitted file even if the selected row changed.
    choose(which === 2 ? 0 : 2);
    const recovery = scenario === 'graph-other-ticket' ? {...ticket, invocationRef:'c'.repeat(64)} : ticket;
    el('graph-invocation-ref').value = recovery.invocationRef;
    const retainedArtifact = {artifactId:id, contentHash:sha, byteSize:13};
    if (scenario === 'graph-saved-watch') {
      // With neither recovery field present the bridge uses its saved ticket.
      el('graph-invocation-ref').value = el('graph-scope-id').value = '';
      replies.push({isSuccess:true, graphInvocationRef:ticket.invocationRef, retainedArtifact});
      el('graph-watch').click();
    } else {
      replies.push({...recovery, retainedArtifact});
      el('graph-status').click();
    }
    await new Promise(resolve => setImmediate(resolve));
    controls(false);
    await read('graphContent');
  } else {
    await acquire();
    await read('publicationRevision');
  }
  assert.equal(requests[0].payload.selectionRef, 'selection-'+which);
  assert.equal(replies.length, 0);
  if (scenario.startsWith('failed-')) {
    controls(true);
    const changed = {isSuccess:false, reasonCodes:['engine_verified_read_source_changed']};
    if (scenario === 'failed-verify') {
      replies.push(changed);
      await el('verify').click();
    } else if (scenario === 'failed-catalog') {
      replies.push(pending, closed({action:'dicomCatalog', isSuccess:false, reasonCodes:['catalog_read_refused']}));
      await el('iso-catalog').click();
    } else if (scenario === 'failed-frame') {
      replies.push(pending, closed({action:'dicomFrame', isSuccess:false, reasonCodes:['engine_verified_read_cancelled']}));
      await el('iso-frame').click();
    } else {
      const mode = scenario === 'failed-mode' ? 'graphContent' : 'publicationRevision';
      const invalid = scenario === 'failed-read' ? changed : {
        artifactId:id, sourceBinding:mode, openVerified:false, diagnosticOnly:true,
        acquisitionRevisionVerified:mode === 'publicationRevision', revision:'9007199254740993',
        verifiedBytesRead:13, contentSha256:scenario === 'failed-digest' ? 'c'.repeat(64) : sha
      };
      replies.push(pending, closed({action:'verifiedRead', ...invalid}));
      await el('verified-read').click();
    }
    controls(false);
    assert.equal(JSON.parse(el('result').textContent).isSuccess, false);
    const before = requests.length;
    el('confirm-iso').click();
    await el('iso-catalog').click();
    assert.equal(requests.length, before);
    await read('publicationRevision');
    controls(true);
    return;
  }
  if (scenario === 'direct-late-catalog') {
    let resolve;
    replies.push(new Promise(done => {resolve = done;}), {state:'stopping'});
    const catalog = el('iso-catalog').click();
    choose(1);
    resolve(pending);
    await catalog;
    assert.deepEqual(requests.at(-1), {action:'verifiedReadCancel', payload:{readId:pending.readId}});
    assert.equal(el('result').textContent, 'No current result.');
    controls(false);
    return;
  }
  if (scenario === 'direct-uncertain') {
    // Stand in for an unresolved original read without opening a second ticket.
    vm.runInContext('checkStoppedRead = {action:"verifiedRead", resume() {}}; syncCatalogButton()', ctx);
    assert.equal(el('confirm-iso').disabled, true);
    el('confirm-iso').click();
    vm.runInContext('checkStoppedRead = null; syncCatalogButton()', ctx);
    controls(false);
    assert.equal(el('confirm-iso').disabled, false);
    return;
  }
  const count = requests.length;
  if (scenario === 'direct-unknown' || scenario === 'graph-other-ticket') {
    controls(false);
    assert.equal(el('confirm-iso').hidden, false);
    el('confirm-iso').click();
    controls(true);
  } else if (which <= 1) {
    controls(false);
    assert.equal(el('confirm-iso').hidden, true);
    assert.match(el('iso-hint').textContent, /standalone DICOM/i);
    assert.doesNotMatch(el('status').textContent, /can now check ISO/i);
    el('confirm-iso').click();
    await el('iso-frame').click();
    await el('iso-catalog').click();
    controls(false);
  } else {
    controls(true);
    assert.equal(el('confirm-iso').hidden, true);
    if (!graph) {
      choose(1);
      controls(false);
    }
  }
  assert.equal(requests.length, count);
  el('artifact-id').value = 'manual';
  el('artifact-id').input();
  el('artifact-id').value = id;
  el('artifact-id').input();
  el('confirm-iso').click();
  controls(false);
  assert.equal(el('confirm-iso').hidden, true);
  el('connection').value = 'other';
  el('connection').change();
  assert.doesNotMatch(el('iso-hint').textContent, /standalone DICOM/i);
  controls(false);
})().catch(error => {console.error(error); process.exitCode = 1;});
"""
        app = Path(__file__).parents[2] / "src/drive-diagnostics/web/app.js"
        for scenario in ("direct-dicom", "direct-extension", "direct-iso", "direct-mime",
                         "direct-unknown", "graph-dicom", "graph-iso", "graph-other-ticket",
                         "graph-saved-watch", "direct-late-catalog", "direct-uncertain",
                         "switch-acquire", "switch-frame", "switch-folder", "switch-recovery", "switch-closed",
                         "switch-settings",
                         "failed-verify", "failed-catalog", "failed-frame", "failed-read",
                         "failed-digest", "failed-mode", "rejected-change", "rejected-denial", "ambiguous",
                         "graph-rejection", "graph-unbound", "binding-browse", "binding-acquire",
                         "binding-conflict", "binding-graph-conflict", "binding-assets-conflict"):
            with self.subTest(scenario=scenario):
                result = subprocess.run(["node", "-e", script, str(app), scenario],
                                        capture_output=True, text=True, timeout=10)
                self.assertEqual(0, result.returncode, result.stderr)

    def test_pending_graph_acquire_allows_one_frozen_cancel_without_stale_render(self):
        script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const elements = new Map(), listeners = new Map(), requests = [];
let submitResolve, cancelResolve;
function element(id) {
  if (!elements.has(id)) elements.set(id, {
    value: '', hidden: false, href: '', textContent: '', children: [], dataset: {}, disabled: false,
    addEventListener(type, callback) { listeners.set(`${id}:${type}`, callback); },
    add(child) { this.children.push(child); }, append(...children) { this.children.push(...children); },
    replaceChildren(...children) { this.children = children; this.value = ''; },
    removeAttribute(name) { delete this[name]; },
  });
  return elements.get(id);
}
function response(value) { return {ok: true, json: async () => value}; }
const context = vm.createContext({
  document: {getElementById: element, querySelectorAll: () => []},
  Option: function(text, value) { this.text = text; this.value = value; }, URL,
  AbortSignal: {timeout: () => ({})},
  fetch: (url, options) => {
    if (url === '/session') return Promise.resolve(response({csrf: 'test'}));
    const request = JSON.parse(options.body); requests.push(request);
    if (request.action === 'graphSubmitAcquire') return new Promise(resolve => { submitResolve = resolve; });
    if (request.action === 'graphCancel') return new Promise(resolve => { cancelResolve = resolve; });
    if (request.action === 'graphStatus') return Promise.resolve(response({isSuccess:true, action:'graphStatus'}));
    return Promise.resolve(response({isSuccess: false, reasonCodes: ['unexpected_request']}));
  },
});
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), context);
(async () => {
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(vm.runInContext('csrf', context), 'test');
  const ticket = {connectionId: 'connection-1', graphKind: 'acquire', graphScopeId: 'scope:original', graphInvocationRef: 'a'.repeat(64)};
  element('connection').value = ticket.connectionId;
  const preparedPayload = context.graphAcquirePayload();
  context.render('graphPrepareAcquire', {isSuccess: true, scopeId: ticket.graphScopeId, invocationRef: ticket.graphInvocationRef}, null, preparedPayload);
  const submitPromise = listeners.get('graph-submit:click')();
  await Promise.resolve();
  assert.equal(requests.length, 1);
  assert.equal(requests[0].action, 'graphSubmitAcquire');
  listeners.get('graph-cancel:click')();
  assert.equal(requests.length, 1, 'an invalid pending key must not dispatch or overwrite the result');
  assert.match(element('graph-cancel-status').textContent, /valid cancellation/);
  element('graph-cancel-idempotency').value = 'cancel-001';
  element('graph-scope-id').value = 'scope:changed-by-user';
  listeners.get('graph-cancel:click')();
  listeners.get('graph-cancel:click')();
  await Promise.resolve();
  assert.equal(requests.length, 2, 'duplicate clicks must not send a second cancel');
  assert.equal(element('graph-cancel').disabled, true);
  assert.equal(requests[1].action, 'graphCancel');
  assert.deepEqual(requests[1].payload, {
    connectionId: 'connection-1', graphKind: 'acquire', graphScopeId: 'scope:original',
    graphInvocationRef: 'a'.repeat(64), idempotencyKey: 'cancel-001'
  });
  element('connection').value = 'connection-2';
  listeners.get('connection:change')();
  const accountChanged = element('graph-cancel-status').textContent;
  const resultBeforeStaleSubmit = element('result').textContent;
  cancelResolve(response({isSuccess: true, operation: 'cancel'}));
  await Promise.resolve(); await Promise.resolve();
  assert.equal(element('graph-cancel-status').textContent, accountChanged, 'late cancel must not render after account switch');
  submitResolve(response({isSuccess: true, scopeId: 'scope:original', invocationRef: 'a'.repeat(64)}));
  await submitPromise;
  assert.equal(element('result').textContent, resultBeforeStaleSubmit, 'stale submit must not render');
  assert.match(element('graph-cancel-status').textContent, /account changed/);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        app = Path(__file__).parents[2] / "src/drive-diagnostics/web/app.js"
        result = subprocess.run(["node", "-e", script, str(app)], capture_output=True, text=True, timeout=10)
        self.assertEqual(0, result.returncode, result.stderr)

    def test_pending_cancel_blocks_successful_submit_until_reconciliation(self):
        script = r"""
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const elements = new Map(), listeners = new Map();
let submitResolve, cancelResolve;
function element(id) {
  if (!elements.has(id)) elements.set(id, {value:'', hidden:false, href:'', textContent:'', children:[], dataset:{}, disabled:false,
    addEventListener(type, callback) { listeners.set(`${id}:${type}`, callback); },
    add(child) { this.children.push(child); }, append(...children) { this.children.push(...children); },
    replaceChildren(...children) { this.children = children; this.value = ''; }, removeAttribute(name) { delete this[name]; }});
  return elements.get(id);
}
function response(value) { return {ok:true, json:async () => value}; }
const requests = [];
const context = vm.createContext({
  document:{getElementById:element, querySelectorAll:() => []},
  Option:function(text, value) { this.text=text; this.value=value; }, URL,
  AbortSignal:{timeout:() => ({})},
  fetch:(url, options) => {
    if (url === '/session') return Promise.resolve(response({csrf:'test'}));
    const request = JSON.parse(options.body); requests.push(request);
    if (request.action === 'graphSubmitAcquire') return new Promise(resolve => { submitResolve = resolve; });
    if (request.action === 'graphCancel') return new Promise(resolve => { cancelResolve = resolve; });
    return Promise.resolve(response({isSuccess:false, reasonCodes:['unexpected_request']}));
  }
});
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), context);
(async () => {
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(vm.runInContext('csrf', context), 'test');
  element('connection').value = 'connection-1';
  const payload = context.graphAcquirePayload();
  context.render('graphPrepareAcquire', {isSuccess:true, scopeId:'scope:original', invocationRef:'a'.repeat(64)}, null, payload);
  const submitPromise = listeners.get('graph-submit:click')();
  await Promise.resolve();
  element('graph-cancel-idempotency').value = 'cancel-002';
  listeners.get('graph-cancel:click')();
  await Promise.resolve();
  element('graph-kind').value = 'browse';
  element('graph-scope-id').value = 'scope:edited';
  element('graph-invocation-ref').value = 'edited';
  element('graph-cursor').value = '{"edited":true}';
  submitResolve(response({isSuccess:true, action:'graphSubmitAcquire', scopeId:'scope:original', invocationRef:'a'.repeat(64)}));
  await submitPromise;
  const result = JSON.parse(element('result').textContent);
  assert.equal(result.isSuccess, false);
  assert.deepEqual(result.reasonCodes, ['graph_reconciliation_required']);
  assert.match(element('status').textContent, /Reconcile graph status or watch/);
  assert.equal(element('graph-scope-id').value, 'scope:original');
  assert.equal(element('graph-invocation-ref').value, 'a'.repeat(64));
  assert.equal(element('graph-kind').value, 'acquire');
  assert.equal(element('graph-cursor').value, '');
  const beforeDuplicateCancel = requests.length;
  listeners.get('graph-cancel:click')();
  assert.equal(requests.length, beforeDuplicateCancel, 'cancel stays disabled until reconciliation');
  cancelResolve(response({isSuccess:true, operation:'cancel'}));
  await Promise.resolve(); await Promise.resolve();
  assert.match(element('graph-cancel-status').textContent, /Cancellation is unresolved/);
  assert.equal(requests.filter(item => item.action === 'graphCancel').length, 1);
  context.invalidateBrowseContext();
  context.syncPendingGraphCancelButton();
  assert.equal(element('graph-cancel').disabled, true, 'changing the view cannot reconcile an acquisition');
  const ticket = context.graphRecoveryPayload().payload;
  context.render('graphStatus', {isSuccess:true}, null, {...ticket, graphKind:'browse'});
  context.syncPendingGraphCancelButton();
  assert.equal(element('graph-cancel').disabled, true, 'browse status cannot reconcile acquisition');
  context.render('graphStatus', {isSuccess:true}, null, ticket);
  context.syncPendingGraphCancelButton();
  assert.equal(element('graph-cancel').disabled, false);
  assert.equal(element('graph-cancel-status').textContent, '');
  context.render('graphPrepareAcquire', {isSuccess:true, scopeId:'scope:new', invocationRef:'f'.repeat(64)}, null, context.graphAcquirePayload());
  const nextSubmit = listeners.get('graph-submit:click')();
  await Promise.resolve();
  submitResolve(response({isSuccess:true, action:'graphSubmitAcquire'}));
  await nextSubmit;
  assert.equal(element('graph-cancel-status').textContent, '', 'ordinary submission clears the in-flight hint');
  assert.equal(element('graph-cancel').disabled, false);
})().catch(error => { console.error(error); process.exitCode=1; });
"""
        app = Path(__file__).parents[2] / "src/drive-diagnostics/web/app.js"
        result = subprocess.run(["node", "-e", script, str(app)], capture_output=True, text=True, timeout=10)
        self.assertEqual(0, result.returncode, result.stderr)

    def test_pending_cancel_timeout_keeps_reconciliation_required(self):
        script = r"""
const assert=require('node:assert/strict'), fs=require('node:fs'), vm=require('node:vm');
const elements=new Map(), listeners=new Map(); let submitResolve;
function element(id){if(!elements.has(id))elements.set(id,{value:'',hidden:false,textContent:'',children:[],dataset:{},disabled:false,
  addEventListener(type,callback){listeners.set(`${id}:${type}`,callback);},add(child){this.children.push(child);},append(...c){this.children.push(...c);},
  replaceChildren(...c){this.children=c;this.value='';},removeAttribute(name){delete this[name];}});return elements.get(id);}
function response(value){return {ok:true,json:async()=>value};}
let cancelSignal;
const context=vm.createContext({document:{getElementById:element,querySelectorAll:()=>[]},Option:function(t,v){this.text=t;this.value=v;},URL,
  AbortSignal:{timeout:()=>({timeoutMarker:true})},fetch:(url,options)=>{if(url==='/session')return Promise.resolve(response({csrf:'test'}));
    const request=JSON.parse(options.body); if(request.action==='graphSubmitAcquire')return new Promise(resolve=>{submitResolve=resolve;});
    if(request.action==='graphCancel'){cancelSignal=options.signal;return Promise.reject(new Error('timeout'));}
    return Promise.resolve(response({isSuccess:false,reasonCodes:['unexpected_request']}));}});
vm.runInContext(fs.readFileSync(process.argv[1],'utf8'),context);
(async()=>{
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(vm.runInContext('csrf', context), 'test');
  element('connection').value='connection-1';const payload=context.graphAcquirePayload();
  context.render('graphPrepareAcquire',{isSuccess:true,scopeId:'scope:timeout',invocationRef:'b'.repeat(64)},null,payload);
  const submitPromise=listeners.get('graph-submit:click')();await Promise.resolve();element('graph-cancel-idempotency').value='cancel-timeout';listeners.get('graph-cancel:click')();
  // Let the rejected cancellation reach its handler before settling submission.
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(cancelSignal.timeoutMarker,true);assert.match(element('graph-cancel-status').textContent,/response was unavailable/);assert.equal(element('graph-cancel').disabled,true);
  submitResolve(response({isSuccess:true,action:'graphSubmitAcquire'}));await submitPromise;
  context.render('graphPrepareAcquire',{isSuccess:true,scopeId:'scope:next',invocationRef:'d'.repeat(64)},null,payload);
  context.syncPendingGraphCancelButton();
  assert.equal(element('graph-cancel').disabled,false,'new acquisition has a separate ticket');
  assert.equal(element('graph-cancel-status').textContent,'');
})().catch(error=>{console.error(error);process.exitCode=1;});
"""
        app = Path(__file__).parents[2] / "src/drive-diagnostics/web/app.js"
        result = subprocess.run(["node", "-e", script, str(app)], capture_output=True, text=True, timeout=10)
        self.assertEqual(0, result.returncode, result.stderr)

    def test_revoke_clears_connection_scoped_state_only_after_success(self):
        script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const elements = new Map();
function element(id) {
  if (!elements.has(id)) elements.set(id, {
    value: '', hidden: false, href: '', textContent: '', children: [], dataset: {},
    addEventListener() {}, add(child) { this.children.push(child); },
    replaceChildren(...children) { this.children = children; this.value = ''; },
    removeAttribute(name) { delete this[name]; },
  });
  return elements.get(id);
}
const context = vm.createContext({
  document: { getElementById: element, querySelectorAll: () => [] },
  Option: function(text, value) { this.text = text; this.value = value; },
  fetch: url => url === '/session'
    ? Promise.resolve({ok: true, json: async () => ({csrf: 'test'})})
    : Promise.reject(new Error('unexpected request')),
  URL,
});
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), context);
function seed() {
  element('connection').value = 'connection-1';
  element('folder').value = 'folder-1';
  element('folder').children = ['folder'];
  element('assets').children = ['asset'];
  element('selection').textContent = 'scan.bin';
  element('artifact-id').value = 'artifact-1';
  element('graph-scope-id').value = 'scope-1';
  element('graph-invocation-ref').value = 'invocation-1';
  element('graph-cursor').value = '{"scope":"scope-1"}';
  element('retained-artifact-status').textContent = 'Bound artifact: artifact-1';
}
seed();
context.render('revoke', {isSuccess: false, reasonCodes: ['revoke_failed']});
assert.equal(element('connection').value, 'connection-1');
assert.equal(element('folder').value, 'folder-1');
assert.equal(element('artifact-id').value, 'artifact-1');
assert.equal(element('graph-scope-id').value, 'scope-1');
assert.equal(element('assets').children.length, 1);
seed();
context.render('revoke', {isSuccess: true});
assert.equal(element('connection').value, '');
assert.equal(element('folder').value, '');
assert.equal(element('artifact-id').value, '');
assert.equal(element('graph-scope-id').value, '');
assert.equal(element('graph-invocation-ref').value, '');
assert.equal(element('graph-cursor').value, '');
assert.equal(element('assets').children.length, 0);
assert.equal(element('selection').textContent, 'Select one downloadable file.');
assert.match(element('retained-artifact-status').textContent, /No retained artifact/);
"""
        app = Path(__file__).parents[2] / "src/drive-diagnostics/web/app.js"
        result = subprocess.run(["node", "-e", script, str(app)], capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)

    def test_browser_verified_read_progress_cancel_and_late_result(self):
        script = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const elements = new Map();
function element(id) {
  if (!elements.has(id)) elements.set(id, {
    value: '', textContent: '', hidden: false, disabled: false, dataset: {},
    defaultValue: id === 'access-purpose' ? 'drive-diagnostics.inspect' : '',
    addEventListener(name, callback) { this[name] = callback; },
    replaceChildren() { this.value = ''; }, removeAttribute(name) { delete this[name]; }
  });
  return elements.get(id);
}
const ticket = '1'.repeat(32);
const calls = [];
const scripts = [];
const sessions = [{csrf:'test', readBusy:false}];
const ctx = vm.createContext({
  document: {getElementById: element, querySelectorAll: sel => sel.includes("button") ? [...elements.values()] : []},
  Option: function() {}, URL, AbortSignal, setTimeout, clearTimeout,
  async fetch(url, options) {
    if (url === '/session') {
      assert.equal(options.body, undefined);
      const reply = sessions.shift();
      if (reply instanceof Error) throw reply;
      return {ok:true, json:async () => reply};
    }
    const {action, payload} = JSON.parse(options.body);
    assert.equal(url, '/action');
    assert.equal(options.headers['X-Drive-CSRF'], 'test');
    if (['inspect', 'verify', 'materialize'].includes(action)) {
      calls.push(action);
      return {ok:false, status:409, json:async () => ({isSuccess:false, reasonCodes:['engine_read_in_progress']})};
    }
    if (action === 'graphPrepareBrowse') {
      assert.equal(payload.connectionId, 'owner-A');
      calls.push(action);
      return {ok:true, status:200, json:async () => ({isSuccess:true,scopeId:"scope-1",invocationRef:"a".repeat(64)})};
    }
    if (action === 'graphSubmitBrowse') {
      assert.deepEqual(payload,{graphKind:'browse',connectionId:'owner-A',graphScopeId:'scope-1',graphInvocationRef:'a'.repeat(64)});
      calls.push(action);
      if (calls.blocked) {
        return {ok:false, status:409, json:async () => ({isSuccess:false,reasonCodes:['engine_read_in_progress']})};
      }
      return {ok:true, status:200, json:async () => ({
        isSuccess:true, scopeId:'scope-1', invocationRef:'a'.repeat(64),
        graphOutput:{kind:'browse',connectionId:'owner-A'}, assets:[], collections:[], hasMore:false
      })};
    }
    if (!['verifiedReadBegin', 'acquireBegin'].includes(action)) assert.deepEqual(payload, {readId:ticket});
    calls.push(action);
    const next = scripts.shift();
    assert.ok(next);
    if (next === 'unknown-ticket') return {ok:false, status:404, json:async () =>
      ({isSuccess:false, reasonCodes:['verified_read_unknown']})};
    return {ok:true, json: async () => next()};
  }
});
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), ctx);
const start = () => ({state:'pending', readId:ticket});
const wait = () => new Promise(r => setTimeout(r, 5));
const terminal = result => ({state:'closed', result:{action:'verifiedRead', ...result}});
const success = () => terminal({isSuccess:true, openVerified:false, diagnosticOnly:true, reasonCodes:[], sourceBinding:"inspectionOnly", acquisitionRevisionVerified:false, revision:"9007199254740993", contentSha256:"a".repeat(64), verifiedBytesRead:42});
async function check() {
  await wait();
  element('artifact-id').value = 'sample';
  element('connection').value = 'owner-A';
  const cancel = element('cancel-read');
  assert.equal(cancel.hidden, true);
  const acquisition = {connectionId:'owner-A', selectionRef:'chosen', artifactId:'sample',
    maximumBytes:'1000', maximumDurationSeconds:'3600'};
  const receipt = {action:'acquire', isSuccess:true, reasonCodes:[], retainedArtifactId:'sample',
    contentSha256:'e'.repeat(64), byteSize:42};
  scripts.push(start, () => ({state:'pending', bytesRead:0, totalBytes:0}),
    () => ({state:'stopping'}),
    () => terminal({action:'acquire', isSuccess:false, reasonCodes:['engine_request_interrupted']}));
  const acquiring = ctx.run('acquire', acquisition);
  for (let i=0; i<120 && cancel.hidden; i++) await wait();
  assert.equal(cancel.textContent, 'Cancel download request');
  assert.equal(cancel.disabled, false);
  assert.match(element('read-progress').textContent, /Waiting for Engine/);
  cancel.click();
  assert.match(element('read-progress').textContent, /Cancelling download request/);
  await acquiring;
  assert.deepEqual(calls.splice(0), ['acquireBegin','verifiedReadProgress','verifiedReadCancel','verifiedReadProgress']);
  assert.match(element('status').textContent, /Check.*Engine.*before retrying/);
  assert.equal(element('iso-frame').disabled, true);
  for (const change of [{retainedArtifactId:'other'}, {byteSize:1001}, {contentSha256:'bad'},
                        {selectionRef:'hidden'}, {reasonCodes:['request_failed']}]) {
    scripts.push(start, () => terminal({...receipt, ...change}));
    await ctx.run('acquire', acquisition);
    assert.equal(element('status').dataset.failed, 'true');
    assert.equal(element('iso-frame').disabled, true);
    assert.ok(!element('result').textContent.includes('hidden'));
    assert.deepEqual(calls.splice(0), ['acquireBegin','verifiedReadProgress']);
  }
  const lostPoll = () => { throw new Error('lost'); };
  scripts.push(start, lostPoll, 'unknown-ticket');
  await ctx.run('acquire', acquisition);
  assert.deepEqual(calls.splice(0), ['acquireBegin','verifiedReadProgress','verifiedReadProgress']);
  assert.equal(cancel.textContent, 'Check cleanup');
  assert.match(element('status').textContent, /Check.*Engine.*before retrying/);
  await ctx.run('acquire', acquisition);
  assert.deepEqual(calls, []);
  sessions.push({csrf:'test',readBusy:true});
  await cancel.click();
  assert.equal(cancel.hidden, false);
  await ctx.run('acquire', acquisition);
  assert.deepEqual(calls, []);
  sessions.push({csrf:'test',readBusy:false});
  await cancel.click();
  assert.equal(cancel.hidden, true);
  scripts.push(start, lostPoll, lostPoll, lostPoll);
  await ctx.run('acquire', acquisition);
  assert.equal(cancel.textContent, 'Check wait status');
  element('publication-idempotency').value = 'different-attempt';
  await cancel.click();
  assert.deepEqual(calls.splice(0), ['acquireBegin', ...Array(3).fill('verifiedReadProgress')]);
  assert.equal(cancel.textContent, 'Check cleanup');
  sessions.push({csrf:'test',readBusy:false});
  await cancel.click();
  assert.equal(element('iso-frame').disabled, true);
  element('publication-idempotency').value = '';
  scripts.push(start, lostPoll, lostPoll, lostPoll);
  await ctx.run('acquire', acquisition);
  assert.deepEqual(calls.splice(0), ['acquireBegin', ...Array(3).fill('verifiedReadProgress')]);
  assert.equal(cancel.textContent, 'Check wait status');
  assert.equal(element('iso-frame').disabled, true);
  await ctx.run('acquire', acquisition);
  assert.deepEqual(calls, []);
  scripts.push(() => terminal(receipt));
  await cancel.click();
  assert.deepEqual(calls.splice(0), ['verifiedReadProgress']);
  assert.equal(element('status').dataset.failed, 'false');
  assert.equal(element('iso-frame').disabled, true);
  element('confirm-iso').click();
  assert.equal(element('iso-frame').disabled, false);
  assert.ok(!element('result').textContent.includes(ticket));
  element('connection').change();
  element('artifact-id').value = 'sample';
  element('connection').value = 'owner-A';
  scripts.push(start, () => ({state:'pending',bytesRead:4,totalBytes:42}),
               () => ({state:'stopping'}),
               () => terminal({isSuccess:false,reasonCodes:['engine_verified_read_cancelled']}));
  const task = element('verified-read').click();
  for (let i=0; i<150 && !element('read-progress').textContent.includes('4 of 42'); i++) await wait();
  assert.match(element('read-progress').textContent, /4 of 42/);
  assert.equal(cancel.hidden, false);
  assert.equal(cancel.disabled, false);
  assert.equal(element('verified-read').disabled, true);
  cancel.click();
  cancel.click();
  await task;
  assert.deepEqual(calls.splice(0), ['verifiedReadBegin','verifiedReadProgress','verifiedReadCancel','verifiedReadProgress']);
  assert.equal(cancel.hidden, true);
  assert.equal(element('verified-read').disabled, false);
  assert.equal(element('status').dataset.failed, 'true');
  assert.match(element('result').textContent, /engine_verified_read_cancelled/);
  scripts.push(start, success);
  await element('verified-read').click();
  assert.equal(element('status').dataset.failed, 'false');
  assert.match(element('status').textContent, /42 bytes/);
  assert.ok(!element('result').textContent.includes(ticket));
  assert.match(element('result').textContent, /9007199254740993/);
  for (const changed of [{revision:9007199254740992}, {openVerified:true}, {diagnosticOnly:false},
                          {sourceBinding:"publicationRevision"}, {acquisitionRevisionVerified:true},
                          {revision:"9223372036854775808"}, {reasonCodes:["unsuccessful"]},
                          {contentSha256:"invalid"}, {verifiedBytesRead:0}]) {
    scripts.push(start, () => terminal({...success().result, ...changed}));
    await element('verified-read').click();
    assert.equal(element('status').dataset.failed, 'true', JSON.stringify(changed));
  }
  for (const field of ["artifact-id","access-purpose"]) {
    scripts.push(start, () => {
      element(field).value = 'updated';
      element(field).input();
      return success();
    });
    await element('verified-read').click();
    assert.equal(element('result').textContent, 'No current result.');
    assert.equal(element('read-progress').textContent, '');
    assert.equal(cancel.hidden, true);
  }
  scripts.push(start, () => ({state:'pending',bytesRead:44,totalBytes:42}), () => ({state:'stopping'}));
  await element('verified-read').click();
  assert.equal(element('status').dataset.failed, 'true');
  assert.equal(calls.at(-1), 'verifiedReadCancel');
  sessions.push({csrf:'test',readBusy:false});
  await cancel.click();
  // A lost poll can be recovered only through the original ticket.
  calls.length = 0;
  const lost = () => { throw new Error("lost"); };
  scripts.push(start, lost, () => ({state:"stopping"}), lost, lost);
  await element('verified-read').click();
  assert.equal(element('status').dataset.failed, 'true');
  assert.match(element('result').textContent, /verified_read_closure_unconfirmed/);
  assert.equal(cancel.hidden, false);
  assert.equal(cancel.textContent, "Check read status");
  assert.ok(!element('result').textContent.includes(ticket));
  // The bridge can forget the previous result on the next ordinary command.
  const pendingActionsCount = calls.length;
  for (const id of ['inspect', 'verify', 'materialize', 'verified-read']) {
    if (!element(id).disabled) await element(id).click();
    assert.equal(calls.length, pendingActionsCount, id + ' must wait for the original read');
    assert.equal(cancel.hidden, false);
    assert.equal(cancel.disabled, false);
    assert.equal(cancel.textContent, 'Check read status', id + ' must leave same-source ticket available');
    assert.ok(!element('result').textContent.includes(ticket));
  }
  scripts.push(() => ({state:"stopping"}), () => terminal({isSuccess:false,reasonCodes:["verified_read_expired"]}));
  await cancel.click();
  assert.equal(calls.filter(c => c === "verifiedReadBegin").length, 1);
  assert.equal(calls.filter(c => c === "verifiedReadCancel").length, 1);
  assert.equal(cancel.hidden, true);
  assert.match(element('result').textContent, /verified_read_expired/);
  // A lost stop acknowledgement is not authority to issue another stop
  // when someone later asks only to observe the original ticket.
  calls.length = 0;
  scripts.push(start, lost, lost, lost);
  await element('verified-read').click();
  assert.equal(cancel.textContent, "Check read status");
  assert.equal(calls.filter(c => c === "verifiedReadCancel").length, 1);
  const beforeStatus = calls.length;
  scripts.push(lost, () => terminal({isSuccess:false,reasonCodes:["verified_read_expired"]}));
  await cancel.click();
  assert.deepEqual(calls.slice(beforeStatus), ["verifiedReadProgress", "verifiedReadProgress"]);
  assert.match(element('result').textContent, /verified_read_expired/);
  scripts.push(start, lost, () => ({state:"stopping"}), lost, lost);
  await element('verified-read').click();
  assert.equal(cancel.hidden, false);
  element("artifact-id").input();
  assert.equal(cancel.textContent, "Check cleanup");
  assert.equal(cancel.hidden, false);
  const n = calls.length;
  sessions.push({csrf:'test', readBusy:false});
  await cancel.click();
  assert.equal(calls.length, n);
  assert.equal(cancel.hidden, true);
  scripts.push(start, () => {
    element('connection').value='owner-B';
    element('connection').change();
    return success();
  });
  await element('verified-read').click();
  assert.equal(element('result').textContent, 'No current result.');
  assert.equal(element('read-progress').textContent, '');
  assert.equal(cancel.hidden, true);

  // Waiting for the read must preserve an unsubmitted graph and its original ticket.
  element('connection').value = 'owner-A';
  element('connection').change();
  element('artifact-id').value = 'sample';
  element('artifact-id').input();
  calls.length = 0;
  await element('graph-prepare-browse').click();
  assert.equal(element('graph-scope-id').value, 'scope-1');
  scripts.push(start, lost, () => ({state:"stopping"}), lost, lost);
  await element('verified-read').click();
  assert.match(element('result').textContent, /verified_read_closure_unconfirmed/);
  const pendingCalls = calls.slice();
  calls.blocked = true;
  if (!element('graph-submit').disabled) await element('graph-submit').click();
  assert.deepEqual(calls.slice(), pendingCalls, 'Do not submit a graph while a read may still be stopping');
  assert.equal(cancel.hidden, false);
  assert.equal(cancel.disabled, false);
  scripts.push(() => terminal({isSuccess:false, reasonCodes:['verified_read_expired']}));
  await cancel.click();
  assert.match(element('result').textContent, /verified_read_expired/);
  assert.deepEqual(calls.slice(pendingCalls.length), ['verifiedReadProgress']);
  delete calls.blocked;
  assert.equal(element('graph-submit').disabled, false);
  await element('graph-submit').click();
  assert.deepEqual(calls.slice(pendingCalls.length), ['verifiedReadProgress', 'graphSubmitBrowse'],
                   'Waiting for closure must preserve the original prepared graph');
  assert.equal(JSON.parse(element('result').textContent).isSuccess, true);
  assert.equal(calls.filter(c => c === 'verifiedReadBegin').length, 1);
  assert.equal(calls.filter(c => c === 'verifiedReadCancel').length, 1);
  assert.equal(scripts.length,0);
  element('connection').value = 'owner-B';
  element('connection').change();
  // Lose the stop reply while switching accounts. Never poll the old ticket
  // for a terminal result, reissue the stop, or replay the new user's action.
  element('artifact-id').value = 'previous';
  calls.length = 0;
  scripts.push(start, () => {
    element('connection').value='owner-C';
    element('connection').change();
    return {state:'pending', bytesRead:1, totalBytes:42};
  }, lost);
  await element('verified-read').click();
  assert.deepEqual(calls, ['verifiedReadBegin','verifiedReadProgress','verifiedReadCancel']);
  assert.equal(element('result').textContent, 'No current result.');
  assert.equal(element('artifact-id').value, '');
  assert.equal(cancel.textContent, 'Check cleanup');
  assert.equal(cancel.disabled, false);
  assert.match(element('read-progress').textContent, /cleanup/i);
  for (const state of [{csrf:'test',readBusy:true}, new Error('offline'),
                       {csrf:null,readBusy:false}, {csrf:'test'}, {csrf:'test',readBusy:0}]) {
    sessions.push(state);
    await cancel.click();
    assert.equal(element('verified-read').disabled, true);
    assert.equal(cancel.hidden, false);
    assert.equal(cancel.disabled, false);
    await ctx.run('connections');
    assert.equal(calls.length, 3);
  }
  sessions.push({csrf:'test', readBusy:false});
  await cancel.click();
  assert.equal(calls.length, 3);
  assert.equal(element('verified-read').disabled, false);
  assert.equal(cancel.hidden, true);
  assert.equal(element('read-progress').textContent, '');
  assert.equal(element('result').textContent, 'No current result.');
  // A lost begin reply leaves no recoverable ticket. A reload can observe
  // the busy worker without requesting the previous account's result.
  element('artifact-id').value = 'fresh';
  scripts.push(lost);
  await element('verified-read').click();
  assert.equal(cancel.textContent, 'Check cleanup');
  assert.equal(element('verified-read').disabled, true);
  assert.equal(calls.length, 4);
  sessions.push({csrf:'test', readBusy:true});
  const reloaded = vm.createContext({document:ctx.document, Option:ctx.Option, fetch:ctx.fetch, URL, AbortSignal, setTimeout});
  vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), reloaded);
  await wait();
  assert.equal(cancel.hidden, false);
  assert.equal(cancel.textContent, 'Check cleanup');
  await reloaded.run('connections');
  assert.equal(calls.length, 4);
  sessions.push({csrf:'test', readBusy:false});
  await cancel.click();
  assert.equal(element('verified-read').disabled, false);
  assert.equal(cancel.hidden, true);
  assert.equal(calls.length, 4);
  assert.equal(sessions.length, 0);
  assert.equal(scripts.length,0);
}
check().catch(error => { console.error(error); process.exitCode = 1; });
"""
        app = Path(__file__).parents[2] / "src/drive-diagnostics/web/app.js"
        result = subprocess.run(["node", "-e", script, str(app)], capture_output=True, text=True, timeout=10)
        self.assertEqual(0, result.returncode, result.stderr)
