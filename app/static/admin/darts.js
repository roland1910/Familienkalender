// Admin section "Darts-Tippspiel": the Kicktipp group, the Home Assistant
// push service, the on/off switch of the Claude analysis and the Anthropic
// API key, plus "analyse now" and "send a test push".
//
// The API key is WRITE-ONLY: the backend only reports whether one is
// stored (api_key_set), the field is never prefilled, its placeholder says
// "gespeichert"/"nicht gesetzt", and Speichern sends a key only when one
// was typed — an empty field means "keep the stored key", never "clear it".
// Removing it is its own two-tap action. Backend texts go into the DOM via
// textContent only.

import * as api from "./api.js";
import { byId, showMessage } from "./dom.js";

let currentEnabled = false;
// Whether "Key entfernen" is armed (waiting for the confirming tap).
let clearArmed = false;

/** PUT body for Speichern (pure): the key only when something was typed. */
export function buildSavePayload({ group, notifyService, apiKey }) {
  const payload = {
    group: String(group ?? "").trim(),
    notify_service: String(notifyService ?? "").trim(),
  };
  const key = typeof apiKey === "string" ? apiKey.trim() : "";
  if (key !== "") payload.api_key = key;
  return payload;
}

/** Placeholder of the key field — tells whether a key exists, never which. */
export function keyPlaceholder(apiKeySet) {
  return apiKeySet ? "gespeichert" : "nicht gesetzt";
}

export function toggleButtonLabel(enabled) {
  return enabled ? "Analyse ist AN – ausschalten" : "Analyse ist AUS – einschalten";
}

export function clearKeyButtonLabel(armed) {
  return armed ? "Key wirklich entfernen? Zum Bestätigen erneut tippen" : "Key entfernen";
}

/** Status line (pure). `locale`/`timeZone` are injectable for tests. */
export function formatStatus(status, { locale = "de-DE", timeZone } = {}) {
  if (!status?.last_run) return "Noch nie gelaufen.";
  const when = new Date(status.last_run).toLocaleString(locale, timeZone ? { timeZone } : {});
  const counts = `${status.matches ?? 0} Spiele, ${status.tipped ?? 0} getippt.`;
  if (status.error) return `Letzter Lauf ${when}: Fehler – ${status.error} (${counts})`;
  return `Letzter Lauf ${when}: ${counts}`;
}

function renderToggle(enabled) {
  const button = byId("btn-darts-toggle");
  button.textContent = toggleButtonLabel(enabled);
  button.classList.toggle("busy-toggle-on", enabled);
  button.setAttribute("aria-pressed", String(enabled));
}

function renderClearButton(armed, keySet) {
  clearArmed = armed;
  const button = byId("btn-darts-clear-key");
  button.textContent = clearKeyButtonLabel(armed);
  button.classList.toggle("danger", armed);
  button.hidden = !keySet;
}

function render(data) {
  currentEnabled = Boolean(data.enabled);
  byId("darts-group").value = data.group ?? "";
  byId("darts-notify").value = data.notify_service ?? "";
  const key = byId("darts-api-key");
  key.value = "";
  key.placeholder = keyPlaceholder(Boolean(data.api_key_set));
  renderToggle(currentEnabled);
  renderClearButton(false, Boolean(data.api_key_set));
  showMessage(byId("darts-status"), formatStatus(data.status), Boolean(data.status?.error));
}

export async function loadDarts() {
  // Errors stay in this section: the analysis is an extra and must never
  // put a red line over the whole admin page.
  try {
    render(await api.getDarts());
  } catch (error) {
    showMessage(byId("darts-message"), error.message, true);
  }
}

async function act(action, success) {
  const message = byId("darts-message");
  showMessage(message, "");
  try {
    await action();
    if (success) showMessage(message, success);
  } catch (error) {
    showMessage(message, error.message, true);
  }
}

export function initDarts() {
  byId("btn-darts-save").addEventListener("click", () =>
    act(async () => {
      const payload = buildSavePayload({
        group: byId("darts-group").value,
        notifyService: byId("darts-notify").value,
        apiKey: byId("darts-api-key").value,
      });
      render(await api.saveDarts(payload));
    }, "Einstellungen gespeichert."),
  );

  byId("btn-darts-toggle").addEventListener("click", () => {
    const next = !currentEnabled;
    act(
      async () => render(await api.saveDarts({ enabled: next })),
      next ? "Analyse eingeschaltet." : "Analyse ausgeschaltet.",
    );
  });

  byId("btn-darts-clear-key").addEventListener("click", () => {
    showMessage(byId("darts-message"), "");
    // First tap only arms: without a key the analysis stops working.
    if (!clearArmed) {
      renderClearButton(true, true);
      return;
    }
    act(async () => {
      try {
        render(await api.saveDarts({ clear_api_key: true }));
      } catch (error) {
        renderClearButton(false, true);
        throw error;
      }
    }, "API-Key entfernt.");
  });

  byId("btn-darts-run").addEventListener("click", () =>
    act(async () => {
      try {
        await api.runDarts();
      } catch (error) {
        if (error.status === 409) throw new Error("Die Analyse läuft bereits.");
        throw error;
      }
    }, "Analyse gestartet. Das Ergebnis erscheint in ein paar Minuten."),
  );

  byId("btn-darts-test-push").addEventListener("click", () =>
    act(() => api.testDartsPush(), "Test-Push gesendet."),
  );
}
