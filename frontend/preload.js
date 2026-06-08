/**
 * Electron preload — exposes a safe API bridge to the renderer process.
 * The renderer (HTML/JS) talks to the backend via window.booth.*
 */

const { contextBridge, ipcRenderer } = require("electron");

const BACKEND = "http://127.0.0.1:5001";

// ── Helper: fetch wrapper for the Python backend ───────────────────────────────
async function api(method, endpoint, body = null, isBlob = false) {
  const opts = {
    method,
    headers: body ? { "Content-Type": "application/json" } : {},
  };
  if (body) opts.body = JSON.stringify(body);

  const res = await fetch(BACKEND + endpoint, opts);
  if (isBlob) return res.blob();
  const json = await res.json();
  return json;
}

// ── Expose to renderer ────────────────────────────────────────────────────────
contextBridge.exposeInMainWorld("booth", {

  // Config
  getConfig: () => ipcRenderer.invoke("get-config"),

  // Session
  startSession:   (name)         => api("POST", "/api/session/start",       { name }),
  setFrame:       (frame_type)   => api("POST", "/api/session/set_frame",   { frame_type }),
  setTemplate:    (template_id)  => api("POST", "/api/session/set_template",{ template_id }),
  setCopies:      (copies)       => api("POST", "/api/session/set_copies",  { copies }),
  getState:       ()             => api("GET",  "/api/session/state"),

  // Camera — returns image URLs (served by Flask)
  previewUrl:     () => `${BACKEND}/api/camera/preview?t=${Date.now()}`,
  capturePhoto:   (shot_index)   => api("POST", "/api/camera/capture", { shot_index }),
  getPhotoUrl:    (index)        => `${BACKEND}/api/camera/photo/${index}?t=${Date.now()}`,
  scanSlip:       ()             => api("GET",  "/api/camera/slip_scan"),

  // Templates
  listTemplates:     ()              => api("GET",  "/api/templates"),
  templateThumbUrl:  (id)           => `${BACKEND}/api/templates/${id}/preview`,

  // Compose + print
  compose:           ()              => api("POST", "/api/compose"),
  composedPreviewUrl:()             => `${BACKEND}/api/composed_preview?t=${Date.now()}`,
  print:             ()              => api("POST", "/api/print"),

  // Health
  health:            ()             => api("GET",  "/api/health"),

  // Admin
  verifyPin:         (pin)          => api("POST", "/api/admin/verify_pin",      { pin }),
  getStats:          ()             => api("GET",  "/api/admin/stats"),
  getLogs:           (limit = 50)   => api("GET",  `/api/admin/logs?limit=${limit}`),
  getSettings:       ()             => api("GET",  "/api/admin/settings"),
  updateSettings:    (data)         => api("POST", "/api/admin/settings",        data),
  toggleTemplate:    (id)           => api("POST", `/api/admin/template/${id}/toggle`),
  deleteTemplate:    (id)           => api("DELETE",`/api/admin/template/${id}`),

  // Upload template (multipart form)
  uploadTemplate: async (file, name) => {
    const form = new FormData();
    form.append("file", file);
    form.append("name", name);
    const res = await fetch(`${BACKEND}/api/admin/upload_template`, {
      method: "POST",
      body: form,
    });
    return res.json();
  },

  // App control
  quitApp:          () => ipcRenderer.send("quit-app"),
  restartApp:       () => ipcRenderer.send("restart-app"),
  toggleFullscreen: () => ipcRenderer.invoke("toggle-fullscreen"),
  isFullscreen:     () => ipcRenderer.invoke("is-fullscreen"),

  // Utility
  backendUrl: BACKEND,
});
