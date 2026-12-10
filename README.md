# Lossless FLAC & MP3 Desktop Music Player

A lightweight, dark-mode desktop audio player built in Python with **Flet**, **Mutagen**, and **Pygame-CE**.

## Features
- **Lossless & Compressed Playback:** Supports `.flac` (16-bit/24-bit Hi-Res) and `.mp3` files with real-time audio spec badges.
- **Embedded Album Art:** Extracts cover artwork directly from FLAC pictures and MP3 ID3 `APIC` frames.
- **Synced Lyrics Viewer (`.lrc`):** Parses local `.lrc` files with smooth highlighting and auto-scrolling, plus optional online lookup via `syncedlyrics`.
- **Library Management:** Instant search by title, artist, or album, persistent favorites, shuffle/repeat modes, keyboard shortcuts, and compact mini-player mode.

## Quick Start
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python main.py
```
