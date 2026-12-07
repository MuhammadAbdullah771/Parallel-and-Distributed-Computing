# LANShare — LAN-Based File, Folder & Data Transfer
**Assignment 02 · Python · PySide6 · Socket programming**

Send files, whole folders, or typed text directly from one PC to another over an **Ethernet cable (or any LAN)** — no USB drive, no internet, **no manual IP setup**. One app, two modes: **Sender** and **Receiver**, with live progress and speed.

## Features
| Requirement | How LANShare does it |
|---|---|
| Fast file & folder send | Streams 1 MB chunks over TCP with 4 MB socket buffers; folders keep their full structure, including empty sub-folders |
| Detect connected PCs | Receiver announces itself by UDP broadcast every second; the sender lists detected PCs automatically |
| Works without IP configuration | Over a bare cable, Windows/macOS/Linux self-assign `169.254.x.x` addresses; discovery finds the peer anyway. (You may also type an IP manually.) |
| Real-time speed | Progress bar, speed in MB/s and Mbps (1.5 s moving average), data moved and time left, on **both** sender and receiver |
| Correct file size & path | Sizes announced up front; each file is verified with SHA-256 and moved into place only when intact; the folder tree is reproduced exactly |
| Error handling | Receiver offline / cable unplugged, mid-transfer disconnect (partial files deleted), not enough disk space (refused before sending), cancel button, checksum mismatch, port already in use |
| Safety | Paths from the network are validated (`..`, absolute paths and drive letters rejected); existing files are never overwritten (`name (1)`) |
| Data transfer | Type text into the Sender and it arrives as a `.txt` file |

## Install (both PCs)
1. Install **Python 3.9+** from python.org (tick *Add Python to PATH*).
2. In this folder:
   ```
   pip install -r requirements.txt
   ```
   (Mac/Linux: `pip3`, `python3`.)

## Connect the PCs
Plug an Ethernet cable between the two PCs. That's it — no IP settings required.
- Both PCs need the Ethernet adapter enabled. Wi-Fi may stay on; for a cable-only test, you can turn it off so traffic is certain to use the cable.
- Windows: set the new network to **Private** when asked, and click **Allow** if the firewall asks about Python (ports used: TCP 5002, UDP 5003). Manual rule (admin Command Prompt):
  ```
  netsh advfirewall firewall add rule name="LANShare" dir=in action=allow protocol=TCP localport=5002
  netsh advfirewall firewall add rule name="LANShare discovery" dir=in action=allow protocol=UDP localport=5003
  ```
- Cable link-local addresses take ~20–60 s to appear after plugging in. If detection doesn't work, run `ipconfig` on the receiver and type its IPv4 address into the Sender.

## Use
1. **Receiving PC:** `python app.py` → **Receiver** tab → choose a save folder → **Start Receiving**. It shows "Listening" and its IP address.
2. **Sending PC:** `python app.py` → **Sender** tab → the receiver appears in the list (select it) → **Add Files…** / **Add Folder…** (and/or type text) → **Start Direct Transfer**.
3. Watch progress and speed on both sides. Files appear in the save folder (**Open folder** button).

No GUI? `python core.py receive` on one PC and `python core.py send <receiver-ip> <file-or-folder> ...` on the other.

## Build a standalone `.exe` (PyInstaller)
Windows: double-click `build_exe.bat` → `dist\LANShare.exe`. Copy that single file to both PCs; Python is not needed to run it.

## Suggested experiments (record results for your report)
| Experiment | How |
|---|---|
| Large folder | Send a folder of several GB; note time and average speed |
| Speed vs file type | One 1 GB file vs 10,000 small files (small files are slower — per-file overhead) |
| Multi-file transfer | Select several files + a folder + text in one go |
| Without IP configuration | Cable only, Wi-Fi off, default adapter settings |
| Error cases | Unplug the cable mid-transfer; fill the receiver disk; start two receivers |

| Link | Realistic speed |
|---|---|
| 100 Mbps Ethernet | ~11 MB/s |
| Gigabit Ethernet | ~100–115 MB/s (disk speed may limit) |
| Wi-Fi | 10–50 MB/s |

Fill in your measurements: `| Test | Size | Time | Avg speed |` …

## Screenshots
Add yours here: `docs/sender.png`, `docs/receiver.png`, `docs/progress.png`.

## Files
- `app.py` — PySide6 GUI (Sender & Receiver tabs)
- `core.py` — protocol, discovery, sender, receiver (also a CLI)
- `build_exe.bat` / `build_exe.sh` — PyInstaller build

## Protocol (summary)
TCP 5002: JSON header (file list, sizes, folders) → receiver accepts/refuses (disk space) → each file as raw bytes + SHA-256 → receiver confirms. UDP 5003: receiver beacon `{app, name, port}`. Details in the docstring of `core.py`.

## Limitations
Traffic is not encrypted (intended for a private cable/LAN); one transfer is streamed at a time per sender; interrupted transfers restart from the beginning (no resume).
