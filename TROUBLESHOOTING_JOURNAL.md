# TeLeRobot Troubleshooting Journal

Living document of issues encountered during TeLeRobot development,
their root causes, and resolutions. Some entries describe ongoing
limitations; others describe bugs that have been fixed.

---

## 1. Second camera bridge process exits early

**Symptom:** Windows detects both cameras, roles are assigned, but the second bridge process exits immediately:
```
Starting bridge for 'workspace' -> Windows camera index 1 on port 8767...
  FAILED bridge for 'workspace' (index 1, port 8767): bridge process exited early
```

**Workaround:** Relaunch. The second camera usually works on the next attempt. Lowering resolution/FPS may help.

**Likely cause:** USB controller bandwidth or OpenCV MSMF backend failing to open the second camera on the first try. The bridge process starts but `cv2.VideoCapture` fails internally.

---

## 2. Terminal scroll lock — cannot scroll to newest line

**Symptom:** The launcher terminal begins scrolling upward and the scrollbar sticks. New log lines appear but the view doesn't follow.

**Workaround:** Click inside the terminal, press End key, or use the scrollbar manually. Restarting the launcher also clears it.

**Likely cause:** CustomTkinter CTkTextbox scroll behavior with rapid insertions. The `last_line_is_progress` optimization may interfere with auto-scroll.

---

## 3. Dataset parquet file corruption after crash/E-STOP

**Symptom:**
```
ArrowInvalid: Could not open Parquet input source: Parquet magic bytes not found in footer.
```
Or silent empty dataset directories that LeRobot can't open.

**Workaround:** Delete the dataset directory from WSL:
```
wsl bash -c "rm -rf ~/.cache/huggingface/lerobot/local/<repo_id>"
```
Then relaunch with a clean dataset or a new repo_id.

**Likely cause:** E-STOP or crash kills the streaming video encoder mid-write, leaving truncated parquet files.

---

## 4. LeRobot tries to access HuggingFace Hub for local datasets (401 error)

**Symptom:**
```
RepositoryNotFoundError: 401 Client Error.
Repository Not Found for url: https://huggingface.co/api/datasets/local/...
```

**Likely cause:** LeRobot finds a `meta/info.json` in the dataset directory (from partial creation) but no parquet files. It falls back to trying Hub. The empty/partial directory needs to be deleted.

---

## 5. WebRTC camera failures on launch

**Symptom:**
```
⚠️ WebRTC camera failed: right_wrist
⚠️ WebRTC camera failed: overhead
```

**Likely cause:** Browser or Quest WebRTC ICE negotiation issue. Usually resolves on reload or reconnect. Local PC browser is more prone to this than the Quest.

---

## 6. USB Controller Resources Exceeded

**Symptom:** Windows dialog: "The controller does not have enough resources for this device."

**Workaround:** Use different USB ports (different controllers), reduce camera resolution/FPS, or use fewer cameras.

**Likely cause:** Multiple high-bandwidth cameras on the same USB controller exceed its bandwidth.

---

## 7. Browser cache prevents new JS from loading

**Symptom:** New features or fixes work on the PC launcher but not in the VR/Quest browser. The old behavior persists.

**Workaround:** Bump the `?v=` cache-buster query string on the script tag in `index.html`. Force-reload the Quest browser page.

**Likely cause:** The Quest browser aggressively caches JS files. Without cache-buster bumps, stale cached versions are served indefinitely.

---

## 8. runtime_settings.yaml overwritten by VR defaults

**Symptom:** Manually editing `runtime_settings.yaml` to "Slow" gets reset to "Normal" when the VR sends any runtime settings message.

**Likely cause:** The WebSocket server auto-inserted defaults for missing fields, and cli.py wrote them back to the file, overwriting manual edits. Fixed by making the VR path only include fields explicitly sent by the client.

**Status: ✅ Resolved** — VR path now only writes fields explicitly sent by the client.

---

## 9. Bridge cameras work but direct WSL mode is unreliable

**Symptom:** Cameras detected via usbipd → WSL but fail during `get_observation()` or `read_latest()`. "Direct WSL multi-camera path is unreliable" is a known issue.

**Workaround:** Always use Windows Camera Bridge mode.

---

## 10. config.yaml dataset section writes to wrong repo_id

**Symptom:** The launcher writes `repo_id: "my_org/telerobot_data"` (default) instead of the user's intended dataset. LeRobot tries to access it on HuggingFace Hub and gets a 401 error.

**Workaround:** Always check the Training Data tab in the launcher and set the correct repo_id before launching. Use `local/...` prefix for local-only datasets.
