// Admin backend access. All URLs are relative so the page works behind
// HA ingress (served at <ingress-base>/admin, APIs at <ingress-base>/api/...).

async function request(method, url, body) {
  const options = { method, headers: {} };
  if (body !== undefined) {
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  const response = await fetch(url, options);
  if (!response.ok) {
    let detail = `HTTP ${response.status}`;
    try {
      const payload = await response.json();
      if (typeof payload.detail === "string") detail = payload.detail;
    } catch {
      // keep the generic message
    }
    // The status lets a caller tell e.g. "already running" (409) apart.
    const error = new Error(detail);
    error.status = response.status;
    throw error;
  }
  return response.json();
}

export function getSettings() {
  return request("GET", "api/admin/settings");
}

export function saveSettings(eveningBoundary, defaultView, screensaverDefault) {
  return request("PUT", "api/admin/settings", {
    evening_boundary: eveningBoundary,
    default_view: defaultView,
    screensaver_default: screensaverDefault,
  });
}

export function savePowerDevices(devices) {
  return request("PUT", "api/admin/settings/power", { devices });
}

export function saveGoogleCredentials(clientId, clientSecret) {
  return request("PUT", "api/admin/settings/google", {
    client_id: clientId,
    client_secret: clientSecret,
  });
}

export function getSources() {
  return request("GET", "api/admin/sources");
}

export function createSource(source) {
  return request("POST", "api/admin/sources", source);
}

export function patchSource(sourceId, changes) {
  return request("PATCH", `api/admin/sources/${sourceId}`, changes);
}

export function deleteSource(sourceId) {
  return request("DELETE", `api/admin/sources/${sourceId}`);
}

export function probeCaldav(url, username, appPassword) {
  return request("POST", "api/admin/caldav/calendars", {
    url,
    username,
    app_password: appPassword,
  });
}

export function googleAuthUrl() {
  return request("POST", "api/admin/google/auth-url");
}

export function googleConnect(code) {
  return request("POST", "api/admin/google/connect", { code });
}

export function googleContactsAuthUrl() {
  return request("POST", "api/admin/google/contacts-auth-url");
}

export function googleContactsConnect(code) {
  return request("POST", "api/admin/google/contacts-connect", { code });
}

export function deleteGooglePending(flowId) {
  return request("DELETE", `api/admin/google/pending/${encodeURIComponent(flowId)}`);
}

export function getFeed() {
  return request("GET", "api/admin/feed");
}

export function rotateFeed() {
  return request("POST", "api/admin/feed/rotate");
}

export function saveFeedHost(host) {
  return request("PUT", "api/admin/feed/host", { host });
}

export function triggerSync() {
  return request("POST", "api/sync");
}

export function getChangelog() {
  return request("GET", "api/admin/changelog");
}

export function getBusySync() {
  return request("GET", "api/admin/busy-sync");
}

export function saveBusySync(enabled, sourceIds) {
  return request("PUT", "api/admin/busy-sync", {
    enabled,
    source_ids: sourceIds,
  });
}

export function getMirrorSync() {
  return request("GET", "api/admin/mirror-sync");
}

export function saveMirrorSync(enabled, sourceIds, targetSourceId) {
  return request("PUT", "api/admin/mirror-sync", {
    enabled,
    source_ids: sourceIds,
    target_source_id: targetSourceId,
  });
}

// Remove every mirrored copy from the current target calendar and stop the
// mirror. The backend only queues the work; the next sync run does it.
export function cleanupMirrorSync() {
  return request("POST", "api/admin/mirror-sync/cleanup");
}

export function getBirthdaySync() {
  return request("GET", "api/admin/birthday-sync");
}

export function saveBirthdaySync(enabled, sourceIds, googleEnabled, caldavTargetId) {
  return request("PUT", "api/admin/birthday-sync", {
    enabled,
    source_ids: sourceIds,
    google_enabled: googleEnabled,
    caldav_target_source_id: caldavTargetId,
  });
}

export function busyWriteAuthUrl() {
  return request("POST", "api/admin/google/write-auth-url");
}

export function busyWriteConnect(code) {
  return request("POST", "api/admin/google/write-connect", { code });
}

export function disconnectBusyWrite() {
  return request("DELETE", "api/admin/google/write-token");
}

export function getSlideshow() {
  return request("GET", "api/admin/slideshow");
}

// `videos` ("on"/"off") is optional: omitted, the backend leaves the current
// value untouched, so the folder buttons and the video switch save
// independently of each other.
export function saveSlideshowDirs(dirs, videos) {
  const body = { dirs };
  if (videos !== undefined) body.videos = videos;
  return request("PUT", "api/admin/slideshow", body);
}

// Photos flagged for deletion at the kiosk, waiting for a final decision.
export function getPendingDeletes() {
  return request("GET", "api/admin/slideshow/pending-deletes");
}

// Irreversible: unlinks the file through Home Assistant's media API.
export function deletePendingPhoto(photoId) {
  return request(
    "POST",
    `api/admin/slideshow/pending-deletes/${encodeURIComponent(photoId)}/delete`,
  );
}

// Withdraw the request — the photo re-enters the rotation, nothing is lost.
export function keepPendingPhoto(photoId) {
  return request("DELETE", `api/admin/slideshow/pending-deletes/${encodeURIComponent(photoId)}`);
}

export function rescanSlideshow() {
  return request("POST", "api/admin/slideshow/rescan");
}

export function listMediaDirs(path) {
  const query = new URLSearchParams({ path: path ?? "" });
  return request("GET", `api/admin/slideshow/dirs?${query}`);
}

// Darts tip game (admin-gated). PUT fields are all optional; an api_key is
// only ever sent, never returned (the payload carries api_key_set instead).
export function getDarts() {
  return request("GET", "api/admin/darts");
}

export function saveDarts(fields) {
  return request("PUT", "api/admin/darts", fields);
}

export function runDarts() {
  return request("POST", "api/admin/darts/run");
}

export function testDartsPush() {
  return request("POST", "api/admin/darts/test-push");
}
