"use strict";
const { test } = require("node:test");
const assert = require("node:assert");
const { makeRoot, SessionActivity } = require("./load");

function mount() {
  const root = makeRoot();
  const activity = document.createElement("session-activity");
  root.appendChild(activity);
  return activity;
}

function queueItems(activity) {
  return activity._all().filter((element) => element.localName === "li");
}

test("SessionActivity shows only a state dot and IDLE initially", () => {
  const activity = mount();
  assert.equal(activity._stateLabel.textContent, "IDLE");
  assert.equal(activity.querySelector(".session-activity-prefix"), null);
  assert.ok(activity._stateLabel.classList.contains("session-activity-state"));
  assert.ok(activity._stopButton.classList.contains("hidden"));
  assert.ok(activity._queue.classList.contains("hidden"));
});

test("SessionActivity renders WORKING queue texts fully, safely, and in order", () => {
  const activity = mount();
  activity.setActivity({
    state: "pending",
    queued_messages: [
      "first full queued message",
      "<img src=x onerror=alert(1)> second full queued message",
    ],
  });

  assert.equal(activity._stateLabel.textContent, "WORKING");
  assert.ok(!activity._stopButton.classList.contains("hidden"));
  assert.ok(!activity._queue.classList.contains("hidden"));
  assert.equal(activity._queueLabel.textContent, "QUEUE · 2");
  const items = queueItems(activity);
  assert.deepEqual(items.map((item) => item.textContent), [
    "first full queued message",
    "<img src=x onerror=alert(1)> second full queued message",
  ]);
  assert.deepEqual(items.map((item) => item.innerHTML), [
    "first full queued message",
    "&lt;img src=x onerror=alert(1)&gt; second full queued message",
  ]);
  assert.ok(items.every((item) => item.childElementCount === 0));
  assert.ok(items.every((item) => item.querySelector("img") === null));
});


test("SessionActivity shows non-authoritative states with STOP disabled and retry", async () => {
  const activity = mount();
  let retries = 0;
  activity.onRetry = async () => { retries += 1; };

  activity.setActivity({ state: "loading", queued_messages: [] });
  assert.equal(activity._stateLabel.textContent, "LOADING");
  assert.ok(activity._stopButton.classList.contains("hidden"));
  assert.ok(activity._retryButton.classList.contains("hidden"));

  activity.setActivity({ state: "offline", queued_messages: [] });
  assert.equal(activity._stateLabel.textContent, "OFFLINE");
  assert.ok(activity._stopButton.classList.contains("hidden"));
  assert.ok(!activity._retryButton.classList.contains("hidden"));
  await activity._retryButton.onclick();
  assert.equal(retries, 1);

  activity.setActivity({ state: "unknown", queued_messages: [] });
  assert.equal(activity._stateLabel.textContent, "UNKNOWN");
  assert.ok(activity._stopButton.classList.contains("hidden"));
});

test("SessionActivity shows STOPPED without a stop button and clears queue", () => {
  const activity = mount();
  activity.setActivity({ state: "pending", queued_messages: ["queued"] });
  activity.setActivity({ state: "stopped", queued_messages: [] });

  assert.equal(activity._stateLabel.textContent, "STOPPED");
  assert.ok(activity._stopButton.classList.contains("hidden"));
  assert.ok(activity._queue.classList.contains("hidden"));
  assert.equal(queueItems(activity).length, 0);
});

test("SessionActivity STOP invokes one async callback while disabled", async () => {
  const activity = mount();
  let calls = 0;
  let release;
  activity.onStop = () => new Promise((resolve) => {
    calls += 1;
    release = resolve;
  });
  activity.setActivity({ state: "pending", queued_messages: [] });

  const first = activity._stopButton.onclick();
  const second = activity._stopButton.onclick();
  assert.equal(calls, 1);
  assert.equal(activity._stopButton.disabled, true);

  activity.setActivity({ state: "pending", queued_messages: ["follow-up"] });
  assert.equal(activity._stopButton.disabled, true);
  const third = activity._stopButton.onclick();
  assert.equal(calls, 1);

  release();
  await Promise.all([first, second, third]);
  assert.equal(activity._stopButton.disabled, false);
});
