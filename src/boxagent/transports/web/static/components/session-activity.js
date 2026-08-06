// <session-activity> — 当前 chat 的运行状态、停止动作与 queued 消息。
(function () {
  "use strict";

  const VALID_STATES = new Set([
    "idle", "pending", "stopped", "loading", "unknown", "offline",
  ]);

  class SessionActivity extends HTMLElement {
    connectedCallback() {
      if (this._built) return;
      this._built = true;

      const status = document.createElement("div");
      status.className = "session-activity-status";

      this._stateLabel = document.createElement("strong");
      this._stateLabel.className = "session-activity-state";

      this._stopButton = document.createElement("button");
      this._stopButton.className = "session-activity-stop hidden";
      this._stopButton.type = "button";
      this._stopButton.textContent = "STOP";
      this._stopButton.setAttribute("aria-label", "Stop current turn");
      this._stopButton.onclick = async () => {
        if (this._stopButton.disabled || typeof this.onStop !== "function") return;
        this._stopInFlight = true;
        this._stopButton.disabled = true;
        try {
          await this.onStop();
        } finally {
          this._stopInFlight = false;
          this._stopButton.disabled = this.dataset.state !== "pending";
        }
      };

      this._retryButton = document.createElement("button");
      this._retryButton.className = "session-activity-retry hidden";
      this._retryButton.type = "button";
      this._retryButton.textContent = "RETRY";
      this._retryButton.setAttribute("aria-label", "Retry session activity status");
      this._retryButton.onclick = async () => {
        if (this._retryButton.disabled || typeof this.onRetry !== "function") return;
        this._retryButton.disabled = true;
        try {
          await this.onRetry();
        } finally {
          this._retryButton.disabled = false;
        }
      };

      status.append(this._stateLabel, this._stopButton, this._retryButton);

      this._queue = document.createElement("div");
      this._queue.className = "session-activity-queue hidden";
      this._queueLabel = document.createElement("span");
      this._queueLabel.className = "session-activity-queue-label";
      this._queueList = document.createElement("ol");
      this._queueList.className = "session-activity-queue-list";
      this._queue.append(this._queueLabel, this._queueList);

      this.append(status, this._queue);
      this.setActivity({ state: "idle", queued_messages: [] });
    }

    setActivity(activity) {
      if (!this._built) this.connectedCallback();
      const requestedState = String(activity?.state || "unknown").toLowerCase();
      const state = VALID_STATES.has(requestedState) ? requestedState : "unknown";
      const queuedMessages = Array.isArray(activity?.queued_messages)
        ? activity.queued_messages.map((message) => String(message))
        : [];

      this.dataset.state = state;
      this._stateLabel.textContent = state === "pending" ? "WORKING" : state.toUpperCase();
      this._stopButton.classList.toggle("hidden", state !== "pending");
      this._stopButton.disabled = state !== "pending" || this._stopInFlight === true;
      const canRetry = state === "unknown" || state === "offline";
      this._retryButton.classList.toggle("hidden", !canRetry);

      this._queueList.textContent = "";
      for (const message of queuedMessages) {
        const item = document.createElement("li");
        item.textContent = message;
        this._queueList.appendChild(item);
      }
      this._queueLabel.textContent = `QUEUE · ${queuedMessages.length}`;
      this._queue.classList.toggle("hidden", queuedMessages.length === 0);
    }
  }

  customElements.define("session-activity", SessionActivity);
  window.SessionActivity = SessionActivity;
})();
