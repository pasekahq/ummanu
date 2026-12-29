
// While a turn runs or a message is queued, poll this session's JSON. When the turn count, the last
// turn's state or the queue changes, read this same page again and swap its changing blocks in place.
// Nothing reloads: the composer, what is typed in it, its selection and its focus are never touched.
const SESSION = '__SESSION__';
const BLOCKS = __BLOCKS__;
const status = document.getElementById('po-status');
const draft = document.getElementById('po-text');
// Enter sends through the form's own submit path, Shift+Enter keeps the newline. A form goes out once:
// a refusal renders a fresh page, and an in-place update after the turn it started lets it send again.
const form = document.getElementById('po-send');
// The send button sits in the composer's control row, outside the form it submits through `form=`,
// so it is looked up by that association and not only inside the form.
const button = document.querySelector('button[form="po-send"]');
let submitted = false;
// Images picked or pasted and not yet stored, whether a send waits for them, and why one was lost.
let uploading = 0;
let held = false;
let lost = '';
// The size of the form as the browser will encode it, where a line break is two characters.
function encodedSize() {
  const fields = new URLSearchParams();
  for (const [name, value] of new FormData(form)) fields.append(name, value.replace(/\r?\n/g, '\r\n'));
  return fields.toString().length;
}
if (form) {
  form.addEventListener('submit', (event) => {
    if (submitted) { event.preventDefault(); return; }
    if (uploading) {
      event.preventDefault();
      held = true;
      say('the message is sent when the image is uploaded');
      return;
    }
    const size = encodedSize();
    const most = Number(form.dataset.maxBytes);
    if (size > most) {
      event.preventDefault();
      say('not sent: the message takes ' + size + ' bytes as a form and at most ' + most + ' are accepted; shorten it or send it in parts');
      return;
    }
    submitted = true;
    if (button) button.disabled = true;
  });
}
if (form && draft) {
  draft.addEventListener('keydown', (event) => {
    if (event.key !== 'Enter' || event.shiftKey || event.ctrlKey || event.altKey || event.metaKey) return;
    if (event.isComposing || event.keyCode === 229) return;
    event.preventDefault();
    if (submitted || (!draft.value.trim() && !attachedCount() && !uploading)) return;
    form.requestSubmit();
  });
}
// A waiting send is for the message as it stood: changing it takes the send back.
function release() {
  if (!held) return;
  held = false;
  say('the message changed and was not sent; send it again when it is ready');
}
if (draft) draft.addEventListener('input', release);
function say(text) { if (status) status.textContent = text; }
// A picked or pasted image is uploaded at once; the service answers its stored name, and the form sends
// that name beside the text. Only the name travels with the message, never the bytes.
const attached = document.getElementById('po-attached');
const picker = document.getElementById('po-image');
function attachedCount() { return attached ? attached.querySelectorAll('input[name="attachment"]').length : 0; }
// The image's list item stands there from the start of its upload.
async function attach(file) {
  const item = document.createElement('li');
  const stop = new AbortController();
  const remove = document.createElement('button');
  remove.type = 'button'; remove.className = 'quiet'; remove.textContent = 'remove';
  remove.addEventListener('click', () => { stop.abort(); item.remove(); release(); });
  const started = 'uploading ' + (file.name || 'image') + '...';
  item.append(started, remove);
  attached.append(item);
  say(started);
  let answer;
  try {
    const response = await fetch('/po/sessions/' + encodeURIComponent(SESSION) + '/attachments', {
      method: 'POST', body: file, headers: { 'Content-Type': file.type }, signal: stop.signal,
    });
    answer = await response.json();
    if (stop.signal.aborted) return;
    if (!response.ok) { item.remove(); lost = 'the image was not attached: ' + ((answer.error && answer.error.message) || response.status); return; }
  } catch (error) { if (stop.signal.aborted) return; item.remove(); lost = 'the image was not attached: ' + ((error && error.message) || 'network error'); return; }
  if (attached.querySelector('input[value="' + answer.name + '"]')) { item.remove(); say('this image is already attached'); return; }
  const source = '/po/sessions/' + encodeURIComponent(SESSION) + '/attachments/' + encodeURIComponent(answer.name);
  const field = document.createElement('input');
  field.type = 'hidden'; field.name = 'attachment'; field.value = answer.name;
  const image = document.createElement('img');
  image.className = 'po-thumb'; image.src = source; image.alt = 'attached image';
  item.replaceChildren(field, image, remove);
  say('image attached');
}
// A send asked for meanwhile goes out after the last upload, unless an image was lost: then the owner decides.
async function attachAll(files) {
  if (!attached) return;
  const images = files.filter((file) => file.type.startsWith('image/'));
  uploading += images.length;
  for (const file of images) {
    await attach(file);
    uploading -= 1;
  }
  if (uploading) return;
  const waited = held;
  const reason = lost;
  held = false;
  lost = '';
  if (reason) say(reason + (waited ? '; the message was not sent' : ''));
  else if (waited) form.requestSubmit();
}
if (picker) {
  picker.addEventListener('change', async () => {
    await attachAll([...picker.files]);
    picker.value = '';
  });
}
if (draft) {
  draft.addEventListener('paste', async (event) => {
    const files = [...((event.clipboardData && event.clipboardData.files) || [])].filter((file) => file.type.startsWith('image/'));
    if (!files.length) return;
    event.preventDefault();
    await attachAll(files);
  });
}
// The polling baseline is what a page shows, carried by its #po-turn-state: the turn count, the last
// turn's state, the queue length and whether a turn runs. Null when the page does not carry it whole.
function shown(page) {
  const element = page.getElementById('po-turn-state');
  if (!element) return null;
  const data = element.dataset;
  const turns = Number(data.turns);
  const queued = Number(data.queued);
  if (data.turns === undefined || data.queued === undefined || data.last === undefined) return null;
  if (!Number.isInteger(turns) || !Number.isInteger(queued)) return null;
  if (data.running !== 'true' && data.running !== 'false') return null;
  return { turns: turns, last: data.last, queued: queued, running: data.running === 'true' };
}
// Read this page again and put its fresh blocks where the old ones are. Answers the baseline the
// swapped-in page shows, or the reason it could not, and then the page is left exactly as it was.
async function swapBlocks() {
  let fresh;
  try {
    const response = await fetch(window.location.pathname, { cache: 'no-store' });
    if (!response.ok) return { failed: String(response.status) };
    fresh = new DOMParser().parseFromString(await response.text(), 'text/html');
  } catch (error) { return { failed: (error && error.message) || 'network error' }; }
  const pairs = BLOCKS.map((id) => [document.getElementById(id), fresh.getElementById(id), id]);
  const missing = pairs.find(([here, there]) => !here || !there);
  if (missing) return { failed: 'the page has no #' + missing[2] };
  const state = shown(fresh);
  if (!state) return { failed: 'the page does not say its turn state' };
  for (const [here, there] of pairs) here.outerHTML = there.outerHTML;
  return { state: state };
}
function waitingText(running) {
  return running
    ? 'the turn is running; this page updates when it ends'
    : 'the message is queued; this page updates when its turn starts';
}
// The JSON is only the cheap change detector. Whether to keep polling, and against what, is decided by
// the page on screen alone: a turn that started between the JSON read and the page read is shown
// running by the page, and is followed to its end.
let seen = shown(document);
if (seen && (seen.running || seen.queued > 0)) {
  say(waitingText(seen.running));
  let busy = false;
  const timer = window.setInterval(async () => {
    if (busy) return;
    busy = true;
    try {
      let doc;
      try {
        const response = await fetch('/po/api/sessions/' + encodeURIComponent(SESSION) + '?cards=0', { cache: 'no-store' });
        if (!response.ok) { say('could not refresh (' + response.status + ')'); return; }
        doc = await response.json();
      } catch (error) { say('could not refresh (' + ((error && error.message) || 'network error') + ')'); return; }
      const changed = (doc.turns || []).length !== seen.turns
        || (doc.last_turn ? doc.last_turn.state : '') !== seen.last
        || (doc.queued || []).length !== seen.queued
        || Boolean(doc.running) !== seen.running;
      if (!changed) return;
      const swapped = await swapBlocks();
      // A failed read leaves the old baseline, so the next tick sees the same change and tries again.
      if (swapped.failed) { say('could not refresh the answer (' + swapped.failed + ')'); return; }
      seen = swapped.state;
      // The turn a send started is over or under way, so the composer sends the next message again.
      submitted = false;
      if (button) button.disabled = false;
      if (seen.running || seen.queued > 0) { say('the page is up to date; ' + waitingText(seen.running)); return; }
      window.clearInterval(timer);
      say('the answer arrived');
    } catch (error) {
      say('could not refresh the answer (' + ((error && error.message) || 'unexpected error') + ')');
    } finally {
      busy = false;
    }
  }, 3000);
}
