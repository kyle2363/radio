import test from "node:test";
import assert from "node:assert/strict";
import { promoteOrder } from "../src/hooks/queueOrder.js";
import { focusedControlOwnsKey } from "../src/hooks/shortcutTarget.js";

test("Play now moves the song to the front, and the first song needs no reorder", () => {
  const queue = [{ song_id: 1 }, { song_id: null }, { song_id: 2 }, { song_id: 3 }];
  assert.deepEqual(promoteOrder(queue, 3), [3, 1, 2]);
  assert.equal(promoteOrder(queue, 1), null);
  assert.equal(promoteOrder(queue, 9), undefined);
});

const el = (tagName, attrs = {}, group = null) => ({
  tagName,
  isContentEditable: false,
  getAttribute: (name) => attrs[name] ?? null,
  closest: () => group,
});

test("focused controls keep their own keys", () => {
  assert.equal(focusedControlOwnsKey(el("INPUT"), "n"), true);
  assert.equal(focusedControlOwnsKey(el("SELECT"), "ArrowDown"), true);
  assert.equal(focusedControlOwnsKey(el("BUTTON"), " "), true);
  assert.equal(focusedControlOwnsKey(el("DIV", { role: "slider" }), "ArrowLeft"), true);
  assert.equal(focusedControlOwnsKey(el("BUTTON", {}, {}), "ArrowRight"), true); // inside a radiogroup/menu
});

test("global shortcuts still work elsewhere", () => {
  assert.equal(focusedControlOwnsKey(el("BODY"), " "), false);
  assert.equal(focusedControlOwnsKey(el("BUTTON"), "ArrowUp"), false);
  assert.equal(focusedControlOwnsKey(el("BUTTON"), "n"), false);
  assert.equal(focusedControlOwnsKey(null, " "), false);
});
