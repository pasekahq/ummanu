"""The request ids a card page sends with its action forms, as a real browser runs them."""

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


class ActionRequestTests(unittest.TestCase):
    def test_a_retry_keeps_its_request_id_and_other_content_gets_a_new_one(self) -> None:
        chrome = browser.require_browser()
        page = PreviewApp().handle("GET", f"/tasks/{fixtures.REWORKED}").body.decode("utf-8")
        lost, retried, other = browser.measure(chrome, page, PROBE, (1440,))[1440]
        self.assertEqual([lost["body"], retried["body"], other["body"]], ["first", "first", "second"])
        self.assertEqual(retried["request_id"], lost["request_id"])
        self.assertNotEqual(other["request_id"], lost["request_id"])
