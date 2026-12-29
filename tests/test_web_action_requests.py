"""What the page scripts send, hold back and say, as a real browser runs them."""

from __future__ import annotations

import unittest

from scripts import web_preview_fixtures as fixtures
from scripts.web_preview import PreviewApp
from tests.support import browser

#: Submits three comments whose answers are all lost and returns the bodies that were sent.
PROBE = """
const sent = [];
window.fetch = (url, options) => { sent.push(JSON.parse(options.body)); return new Promise(() => {}); };
const form = document.querySelector('form.act[data-kind="comment"]');
for (const text of ['first', 'first', 'second']) {
  form.elements.body.value = text;
  form.requestSubmit();
}
return sent;
"""


#: Submits one form whose connection fails and returns what the page says where the form is.
FAILED_PROBE = """
window.confirm = () => true;
window.fetch = () => Promise.reject(new TypeError('Failed to fetch'));
const form = document.querySelector('FORM');
for (const field of form.elements) if (field.type !== 'submit') field.value = 'text';
form.requestSubmit();
await new Promise((done) => setTimeout(done));
return document.querySelector('FEEDBACK').textContent;
"""

#: Asks the one reload rule about an edited title, an attached image and an untouched page. The last
#: answer reloads the frame, whose name survives, so the page read again returns what was seen.
RELOAD_PROBE = """
if (window.name) return JSON.parse(window.name);
const title = document.querySelector('#po-title input');
const served = title.value;
title.value = 'typed';
const seen = [window.ummanuReloadWhenIdle()];
title.value = served;
document.getElementById('po-attached').append(document.createElement('li'));
seen.push(window.ummanuReloadWhenIdle());
document.getElementById('po-attached').replaceChildren();
window.name = JSON.stringify([...seen, 'reloaded']);
window.ummanuReloadWhenIdle();
return [...seen, 'not reloaded'];
"""

#: Records what the composer submits, and answers image uploads by hand.
COMPOSER = """
const form = document.getElementById('po-send');
const draft = document.getElementById('po-text');
const status = () => document.getElementById('po-status').textContent;
const settle = () => new Promise((done) => setTimeout(done));
const sent = [];
form.addEventListener('submit', (event) => {
  if (!event.defaultPrevented) sent.push([...new FormData(form)].filter(([name]) => name !== 'request_id'));
  event.preventDefault();
});
const uploads = [];
window.fetch = (url) => new Promise((resolve, reject) => {
  if (url.endsWith('/attachments')) uploads.push({
    store: (name) => resolve({ok: true, json: async () => ({name: name})}), fail: () => reject(new TypeError('no network')),
  });
});
const enter = () => draft.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', cancelable: true}));
const paste = (...names) => {
  const clipboardData = new DataTransfer();
  for (const name of names) clipboardData.items.add(new File(['x'], name, {type: 'image/png'}));
  draft.dispatchEvent(new ClipboardEvent('paste', {clipboardData, cancelable: true}));
};
"""

UPLOAD_PROBE = (
    COMPOSER
    + """
draft.value = 'look';
paste('lost.png', 'kept.png');
enter();
uploads[0].fail();
await settle();
uploads[1].store('kept.png');
await settle();
const afterLoss = {sent: sent.length, status: status()};
paste('late.png');
enter();
enter();
draft.dispatchEvent(new Event('input'));
uploads[2].store('changed.png');
await settle();
const changed = {sent: sent.length, status: status()};
document.querySelector('#po-attached li:last-child button').click();
paste('stuck.png');
document.querySelector('#po-attached li:last-child button').click();
uploads[3].fail();
await settle();
paste('late.png');
enter();
enter();
const during = {sent: sent.length, status: status()};
uploads[4].store('late.png');
await settle();
return {afterLoss, changed, during, sent};
"""
)

LONG_PROBE = (
    COMPOSER
    + """
draft.value = 'я'.repeat(100000);
enter();
const refused = {sent: sent.length, status: status(), kept: draft.value.length};
draft.value = 'я'.repeat(20000);
enter();
return {refused, sent: sent.length};
"""
)


def _page(path: str) -> str:
    return PreviewApp().handle("GET", path).body.decode("utf-8")


class ActionRequestTests(unittest.TestCase):
    def test_a_retry_keeps_its_request_id_and_other_content_gets_a_new_one(self) -> None:
        chrome = browser.require_browser()
        page = _page(f"/tasks/{fixtures.REWORKED}")
        lost, retried, other = browser.measure(chrome, page, PROBE, (1440,))[1440]
        self.assertEqual([lost["body"], retried["body"], other["body"]], ["first", "first", "second"])
        self.assertEqual(retried["request_id"], lost["request_id"])
        self.assertNotEqual(other["request_id"], lost["request_id"])

    def test_a_failed_connection_says_that_the_outcome_is_unknown(self) -> None:
        chrome = browser.require_browser()
        for path, form, feedback in (
            (f"/tasks/{fixtures.REWORKED}", 'form.act[data-kind="comment"]', 'form.act[data-kind="comment"] .feedback'),
            ("/", "form.pause", "#pause-feedback"),
        ):
            with self.subTest(path=path):
                probe = FAILED_PROBE.replace("FORM", form).replace("FEEDBACK", feedback)
                said = browser.measure(chrome, _page(path), probe, (1440,))[1440]
                self.assertIn("not known whether this was done", said)


class ComposerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.chrome = browser.require_browser()
        self.page = _page(f"/po/sessions/{fixtures.PO_SESSIONS[0]['session_id']}")

    def probe(self, script: str):
        return browser.measure(self.chrome, self.page, script, (1440,))[1440]

    def test_a_titled_session_reloads_unless_something_unsent_is_on_it(self) -> None:
        self.assertEqual(self.probe(RELOAD_PROBE), [False, False, "reloaded"])

    def test_a_send_during_an_upload_goes_out_once_with_the_image_and_not_without_a_lost_one(self) -> None:
        answer = self.probe(UPLOAD_PROBE)
        self.assertEqual(answer["afterLoss"]["sent"], 0)
        self.assertIn("the message was not sent", answer["afterLoss"]["status"])
        self.assertEqual(answer["changed"]["sent"], 0)
        self.assertEqual(answer["during"]["sent"], 0)
        self.assertIn("when the image is uploaded", answer["during"]["status"])
        self.assertEqual(
            answer["sent"], [[["text", "look"], ["attachment", "kept.png"], ["attachment", "late.png"]]]
        )

    def test_a_message_too_long_for_its_route_stays_on_the_page(self) -> None:
        answer = self.probe(LONG_PROBE)
        self.assertEqual((answer["refused"]["sent"], answer["refused"]["kept"]), (0, 100_000))
        self.assertIn("not sent", answer["refused"]["status"])
        self.assertEqual(answer["sent"], 1)
