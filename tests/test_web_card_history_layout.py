"""The card history laid out by a real browser at a desktop and a phone width.

The page is the preview's reworked card: a `card.reworked` step holds its own long reason, the
reviewer's verdict and the observer's decision, and both nested texts have a toggle of their own.
"""

from __future__ import annotations

import os
import unittest
from typing import Any
from unittest import mock

from scripts import web_preview_fixtures as fixtures
from scripts.web_preview import PreviewApp
from tests.support import browser

DESKTOP, PHONE = 1440, 390

#: Chrome lays out in fractions of a pixel.
SLACK = 1.0

#: Walks the entry through its states by clicking what is drawn at each control's centre.
PROBE = """
const round = (value) => Math.round(value * 100) / 100;
const rect = (node) => {
  const box = node.getBoundingClientRect();
  return {left: round(box.left), right: round(box.right), top: round(box.top), bottom: round(box.bottom)};
};
const inner = (node) => {
  const box = node.getBoundingClientRect(), css = getComputedStyle(node);
  return {left: round(box.left + parseFloat(css.borderLeftWidth) + parseFloat(css.paddingLeft)),
          right: round(box.right - parseFloat(css.borderRightWidth) - parseFloat(css.paddingRight))};
};
const drawnAt = (node) => {
  const box = node.getBoundingClientRect();
  return document.elementFromPoint((box.left + box.right) / 2, (box.top + box.bottom) / 2);
};
const press = (node) => {
  const hit = drawnAt(node);
  if (!hit || !node.contains(hit)) throw new Error('covered control: ' + node.outerHTML.slice(0, 200));
  hit.click();
};
const longestLine = (body) => {
  const range = document.createRange();
  let right = 0;
  for (const node of body.querySelectorAll('p, li')) {
    range.selectNodeContents(node);
    for (const line of range.getClientRects()) right = Math.max(right, line.right);
  }
  return round(right);
};
const text = (block) => {
  const body = block.querySelector('.ev-body'), toggle = block.querySelector('.more-toggle');
  return {
    frame: rect(body), room: inner(block.parentElement), content: inner(body), longestLine: longestLine(body),
    hidden: body.scrollHeight - body.clientHeight, clips: getComputedStyle(body).overflowY !== 'visible',
    sideways: body.scrollWidth - body.clientWidth,
    toggle: toggle && {...rect(toggle), says: toggle.innerText.trim(), reachable: toggle.contains(drawnAt(toggle))},
  };
};
const spilled = (panel) => {
  const room = panel.getBoundingClientRect();
  return Array.from(panel.querySelectorAll('ol.feed *'))
    .filter((node) => node.getClientRects().length && !node.closest('.more') && !node.closest('pre code'))
    .filter((node) => { const box = node.getBoundingClientRect(); return box.left < room.left - 1 || box.right > room.right + 1; })
    .map((node) => node.tagName + '.' + node.className);
};
const state = (entry) => {
  const panel = entry.closest('.tab-panel'), step = entry.querySelector('details'), head = entry.querySelector('summary, .ev-head');
  const drawn = (selector) => Array.from(entry.querySelectorAll(selector)).filter((node) => node.getClientRects().length && drawnParent(node));
  return {
    overflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
    spilled: spilled(panel),
    entries: Array.from(panel.querySelectorAll('ol.feed > li')).map(rect),
    entry: rect(entry), head: rect(head),
    open: step && step.open, marker: step && getComputedStyle(head, '::before').content,
    pieces: [head, ...drawn('.detail > .why, .record > .who, .ev-body, .more-toggle')].map((node) => ({what: node.className || node.tagName, ...rect(node)})),
    texts: drawn('.ev-text').map(text),
  };
};
const drawnParent = (node) => { const step = node.closest('details'); return !step || step.open || node.closest('summary'); };
const tab = (label) => press(Array.from(document.querySelectorAll('.tab-bar label')).find((node) => node.innerText.startsWith(label)));
const toggles = (entry) => Array.from(entry.querySelectorAll('.more-toggle'));

const seen = {viewport: innerWidth, timeline: {}, raw: {}};
tab('Timeline');
const step = Array.from(document.querySelectorAll('ol.timeline > li')).find((node) => node.textContent.includes('card.reworked'));
const summary = step.querySelector('summary');
const look = (name) => { seen.timeline[name] = state(step); };
look('first');
press(summary); look('closed');
press(summary); look('reopened');
press(toggles(step)[1]); look('decision');
press(toggles(step)[0]); look('both');
press(summary); press(summary); look('both reopened');
toggles(step).forEach(press); look('last');

tab('Raw events');
const event = Array.from(document.querySelectorAll('ol.events > li')).find((node) => node.textContent.includes('Rework acme-api-228'));
seen.raw.first = state(event);
press(toggles(event)[0]); seen.raw.open = state(event);
press(toggles(event)[0]); seen.raw.last = state(event);
return seen;
"""


class CardHistoryLayoutTests(unittest.TestCase):
    seen: dict[int, Any]

    @classmethod
    def setUpClass(cls) -> None:
        chrome = browser.require_browser()
        page = PreviewApp().handle("GET", f"/tasks/{fixtures.REWORKED}").body.decode("utf-8")
        cls.seen = browser.measure(chrome, page, PROBE, (DESKTOP, PHONE))

    def states(self) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        """Every measured state of both feeds at both widths, with the subtest parameters naming it."""
        return [
            ({"width": width, "feed": feed, "state": name}, state)
            for width, seen in self.seen.items()
            for feed in ("timeline", "raw")
            for name, state in seen[feed].items()
        ]

    def test_the_page_is_laid_out_at_the_asked_widths(self) -> None:
        self.assertEqual(
            {width: seen["viewport"] for width, seen in self.seen.items()}, {DESKTOP: DESKTOP, PHONE: PHONE}
        )

    def test_no_state_overflows_the_page_or_its_panel(self) -> None:
        for named, state in self.states():
            with self.subTest(**named):
                self.assertLessEqual(state["overflow"], 0)
                self.assertEqual(state["spilled"], [])

    def test_no_state_draws_one_piece_over_another(self) -> None:
        for named, state in self.states():
            with self.subTest(**named):
                for column in (state["pieces"], state["entries"]):
                    for above, below in zip(column, column[1:], strict=False):
                        self.assertGreaterEqual(below["top"], above["bottom"] - SLACK, (above, below))
                self.assertLessEqual(state["pieces"][-1]["bottom"], state["entry"]["bottom"] + SLACK)
                self.assertTrue(all(text["clips"] or text["hidden"] <= 0 for text in state["texts"]))

    def test_every_text_fills_the_width_its_nesting_leaves(self) -> None:
        for named, state in self.states():
            with self.subTest(**named):
                for text in state["texts"]:
                    self.assertAlmostEqual(text["frame"]["left"], text["room"]["left"], delta=SLACK)
                    self.assertAlmostEqual(text["frame"]["right"], text["room"]["right"], delta=SLACK)
                    self.assertAlmostEqual(text["frame"]["right"], state["head"]["right"], delta=8)
                    self.assertLessEqual(text["frame"]["left"] - state["entry"]["left"], 24)
                    self.assertLessEqual(text["sideways"], 0)
                    room = text["content"]["right"] - text["content"]["left"]
                    self.assertGreater(text["longestLine"] - text["content"]["left"], room * 0.85)

    def test_a_toggle_opens_only_its_own_text_and_says_what_it_does(self) -> None:
        for width, seen in self.seen.items():
            timeline = seen["timeline"]
            for name, expected in (
                ("first", ["Show more", "Show more"]),
                ("reopened", ["Show more", "Show more"]),
                ("decision", ["Show more", "Show less"]),
                ("both", ["Show less", "Show less"]),
                ("both reopened", ["Show less", "Show less"]),
                ("last", ["Show more", "Show more"]),
            ):
                with self.subTest(width=width, state=name):
                    reason, *nested = timeline[name]["texts"]
                    self.assertIsNone(reason["toggle"])
                    self.assertLessEqual(reason["hidden"], 0)
                    self.assertEqual([text["toggle"]["says"] for text in nested], expected)
                    self.assertTrue(all(text["toggle"]["reachable"] for text in nested))
                    self.assertEqual(
                        [text["hidden"] <= 0 for text in nested], [says == "Show less" for says in expected]
                    )
            with self.subTest(width=width, feed="raw"):
                texts = [seen["raw"][name]["texts"][0] for name in ("first", "open", "last")]
                self.assertEqual(
                    [text["toggle"]["says"] for text in texts], ["Show more", "Show less", "Show more"]
                )
                self.assertEqual([text["hidden"] <= 0 for text in texts], [False, True, False])

    def test_a_toggle_stands_by_its_own_text(self) -> None:
        for width, seen in self.seen.items():
            for name in ("first", "both"):
                with self.subTest(width=width, state=name):
                    _reason, verdict, decision = seen["timeline"][name]["texts"]
                    to_own = verdict["toggle"]["top"] - verdict["frame"]["bottom"]
                    to_next = decision["frame"]["top"] - verdict["toggle"]["bottom"]
                    self.assertLess(to_own, to_next / 2)

    def test_the_step_closes_over_its_texts_and_marks_its_state(self) -> None:
        for width, seen in self.seen.items():
            timeline = seen["timeline"]
            with self.subTest(width=width):
                self.assertFalse(timeline["closed"]["open"])
                self.assertEqual(timeline["closed"]["texts"], [])
                self.assertNotEqual(timeline["closed"]["marker"], timeline["first"]["marker"])
                self.assertEqual(timeline["reopened"], timeline["first"])
                self.assertEqual(timeline["both reopened"], timeline["both"])
                self.assertEqual(timeline["last"], timeline["first"])
                self.assertEqual(seen["raw"]["last"], seen["raw"]["first"])
                for text in timeline["first"]["texts"]:
                    self.assertGreater(text["frame"]["left"], timeline["first"]["head"]["left"] + 8)


class BrowserRequirementTests(unittest.TestCase):
    def test_a_missing_browser_skips_locally_and_fails_in_ci(self) -> None:
        with (
            mock.patch.object(browser, "BROWSERS", ()),
            mock.patch.object(browser, "MAC_CHROME", "/nonexistent"),
        ):
            with mock.patch.dict(os.environ, {"GITHUB_ACTIONS": ""}), self.assertRaises(unittest.SkipTest):
                browser.require_browser()
            with mock.patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}), self.assertRaises(RuntimeError):
                browser.require_browser()


if __name__ == "__main__":
    unittest.main()
