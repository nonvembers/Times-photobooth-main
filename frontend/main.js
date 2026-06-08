/**
 * Times. Photobooth — Electron main process
 * Opens fullscreen kiosk window on the 10" touch display.
 * Communicates with Python Flask backend on localhost:5000.
 */

const { app, BrowserWindow, ipcMain, screen } = require("electron");
const path = require("path");
const fs   = require("fs");
const { spawn } = require("child_process");
const http = require('http');

const isDev = process.argv.includes("--dev");
// main.js lives in frontend/ — project root is one level up
const ROOT_DIR = path.join(__dirname, "..");

// Pi touchscreen flags — must be set before app is ready
app.commandLine.appendSwitch("touch-events", "enabled");        // synthesise click from touch
app.commandLine.appendSwitch("disable-pinch");                   // no two-finger zoom
app.commandLine.appendSwitch("overscroll-history-navigation", "0"); // no swipe-back gesture
const BACKEND_URL = "http://127.0.0.1:5001";

let mainWindow = null;
let backendProcess = null;

// ── Start Python backend in a visible terminal window ─────────────────────────
function startBackend() {
  const venvPython = path.join(ROOT_DIR, "venv", "bin", "python");
  const sysPython  = process.platform === "win32" ? "python" : "python3";
  const pythonExe  = fs.existsSync(venvPython) ? venvPython : sysPython;
  const backendDir = path.join(ROOT_DIR, "backend");
  const appPy      = path.join(backendDir, "app.py");

  if (process.platform === "darwin") {
    const script = [
      "#!/bin/bash",
      `cd '${backendDir}'`,
      "clear",
      "echo '============================================='",
      "echo '  Times. Photobooth — Python Backend'",
      "echo '============================================='",
      `'${pythonExe}' '${appPy}'`,
      "echo",
      "read -p 'Backend stopped. Press Enter to close.'",
    ].join("\n");
    const scriptPath = "/tmp/photobooth-backend.sh";
    fs.writeFileSync(scriptPath, script, { mode: 0o755 });
    backendProcess = spawn("open", ["-a", "Terminal", scriptPath]);

  } else {
    // ---------------------------------------------------------
    // DYNAMIC OS CHECK: Seamless switching between Windows & Pi
    // ---------------------------------------------------------
    if (process.platform === "win32") {
      console.log("=== Windows Dev Environment Detected ===");
      console.log("[Electron] Skipping Linux terminal spawn. Remember to run Python backend manually!");
    } else {
      console.log("=== Linux/Pi Environment Detected ===");
      const innerCmd = [
        `cd '${backendDir}'`,
        "clear",
        "echo '============================================='",
        "echo '   Times. Photobooth — Python Backend'",
        "echo '============================================='",
        `'${pythonExe}' '${appPy}'`,
        "echo",
        "read -p 'Backend stopped. Press Enter to close.'",
      ].join(" && ");

      backendProcess = spawn("lxterminal", [
        "--title=Photobooth Backend",
        `--command=bash -c "${innerCmd}"`,
      ]);

      backendProcess.on("error", () => {
        // lxterminal not found — fall back to xterm
        backendProcess = spawn("xterm", [
          "-title", "Photobooth Backend",
          "-e", `bash -c "${innerCmd}"`,
        ]);
      });
    }
  }
}

// ── Create the kiosk window ───────────────────────────────────────────────────
function createWindow() {
  const { width, height } = screen.getPrimaryDisplay().workAreaSize;

  // Dev: start at a comfortable desktop size; Pi: fill the display
  const winWidth  = isDev ? Math.min(1280, width)  : width;
  const winHeight = isDev ? Math.min(820,  height) : height;

  mainWindow = new BrowserWindow({
    width:       winWidth,
    height:      winHeight,
    minWidth:    480,
    minHeight:   640,
    fullscreen:  !isDev,           // true fullscreen on Pi
    kiosk:       !isDev,           // locks OS on Pi, off on desktop
    frame:       true,             // always show title bar / window chrome
    resizable:   true,             // always resizable
    alwaysOnTop: !isDev,
    webPreferences: {
      preload:          path.join(__dirname, "preload.js"),
      contextIsolation: true,
      nodeIntegration:  false,
      webSecurity:      true,
    },
    backgroundColor: "#F5F0E8",
    show: false,
  });

  // Load the main UI (index.html is in the same dir as main.js)
  mainWindow.loadFile(path.join(__dirname, "index.html"));

  mainWindow.once("ready-to-show", () => {
    mainWindow.show();
    if (isDev) {
      mainWindow.webContents.openDevTools({ mode: "detach" });
    }
  });

  // Prevent navigation away from the app
  mainWindow.webContents.on("will-navigate", (event, url) => {
    if (!url.startsWith("file://")) {
      event.preventDefault();
    }
  });

  // In kiosk mode: disable right-click context menu
  mainWindow.webContents.on("context-menu", (e) => e.preventDefault());

  mainWindow.on("closed", () => {
    mainWindow = null;
  });
}

// ── IPC handlers (renderer → main) ───────────────────────────────────────────

// Config relay — renderer can ask for backend URL
ipcMain.handle("get-config", () => ({
  backendUrl: BACKEND_URL,
  isDev,
}));

// Quit app (admin only)
ipcMain.on("quit-app", () => {
  app.isQuitting = true;
  app.quit();
});

// Restart app
ipcMain.on("restart-app", () => {
  app.relaunch();
  app.exit(0);
});

// Fullscreen toggle (works in dev and on Pi when not in kiosk)
ipcMain.handle("toggle-fullscreen", () => {
  if (mainWindow) {
    const next = !mainWindow.isFullScreen();
    mainWindow.setFullScreen(next);
    return next;
  }
  return false;
});

// Query current fullscreen state
ipcMain.handle("is-fullscreen", () => mainWindow ? mainWindow.isFullScreen() : false);

// ── Wait for backend — silent. Window will not open until this resolves. ──────
function waitForBackend(maxRetries = 300, delay = 1000) {
  return new Promise((resolve) => {
    const attempt = (n) => {
      const req = http.get(`${BACKEND_URL}/api/health`, (res) => {
        res.resume();
        if (res.statusCode === 200) resolve();
        else retry(n);
      });
      req.on("error", () => retry(n));
      req.setTimeout(2000, () => { req.destroy(); retry(n); });
    };

    const retry = (n) => {
      if (n <= 0) { resolve(); return; }
      setTimeout(() => attempt(n - 1), delay);
    };

    attempt(maxRetries);
  });
}

// ── App lifecycle ─────────────────────────────────────────────────────────────
app.whenReady().then(async () => {
  if (isDev) {
    startBackend();
  }

  await waitForBackend(300, 1000);

  createWindow();

  app.on("activate", () => {
    if (BrowserWindow.getAllWindows().length === 0) createWindow();
  });
});

app.on("window-all-closed", () => {
  if (process.platform !== "darwin") app.quit();
});

app.on("before-quit", () => {
  app.isQuitting = true;
  if (backendProcess) {
    backendProcess.kill("SIGTERM");
  }
});

// Keyboard handling
app.on("web-contents-created", (_, contents) => {
  contents.on("before-input-event", (event, input) => {
    if (input.type !== "keyDown") return;

    // F11 — toggle fullscreen in dev; blocked in kiosk (kiosk handles it natively)
    if (input.key === "F11" && isDev) {
      event.preventDefault();
      if (mainWindow) mainWindow.setFullScreen(!mainWindow.isFullScreen());
      return;
    }

    if (!isDev) {
      // Block dangerous shortcuts in kiosk mode on Pi
      const blocked = [
        input.key === "F5",
        input.key === "F11",
        input.key === "F12",
        (input.control && input.key === "r"),
        (input.control && input.key === "w"),
        (input.control && input.key === "q"),
        (input.alt && input.key === "F4"),
      ];
      if (blocked.some(Boolean)) event.preventDefault();
    }
  });
});
