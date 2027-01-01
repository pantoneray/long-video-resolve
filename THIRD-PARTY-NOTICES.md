# Third-Party Notices

This repository (`v1.0.4`) bundles or references the following third-party components.

## 1. `@ffmpeg/core` (WebAssembly FFmpeg Core)

- **Installed location**: `long-video-fine-edit-headless/assets/core/` (`ffmpeg-core.js`, `ffmpeg-core.wasm`, `package.json`)
- **Distribution**: JS and Wasm are fetched separately from the official npm package or verified offline copy.
- **Version**: `0.12.10`
- **License**: **GPL-2.0-or-later** (see `long-video-fine-edit-headless/assets/core/package.json`)
- **Upstream Project**:
  - ffmpeg.wasm: <https://github.com/ffmpegwasm/ffmpeg.wasm>
  - FFmpeg: <https://ffmpeg.org/>
- **Purpose**: Deterministic local WebAssembly rasterization backend for built-in flying titles (`scripts/raster.cjs`).

## 2. Font Assets & Separate Font Resource Pack

- **Bundled License & Manifest Metadata**: `long-video-fine-edit-headless/vendor/long-video-resolve-fine-edit/assets/fonts/licenses/` and `manifest.json`.
  - Open-source fonts referenced in the manifest include Noto Sans / Noto Serif families (**SIL Open Font License 1.1**) and DejaVu / Liberation families (see `licenses/`).
- **Proprietary System Fonts Excluded from Public Repository**:
  - To respect third-party font redistribution licenses (Microsoft, Apple, Monotype, etc.), the 24 binary font files under `vendor/long-video-resolve-fine-edit/assets/fonts/payload/` (~109 MB) are **not committed** to this public repository.
  - Only their SHA-256 checksums are pinned in `long-video-fine-edit-headless/PACKAGE.json`.
  - Users install the matching font resource pack separately from an authorized distribution using:
    ```bash
    python3 -X utf8 tools/install.py --font-resources "path/to/authorized-fonts.zip"
    ```

## 3. Runtime Python & CLI Dependencies

Installed separately via `pip` / system package managers (not vendored in this repository):
- `FFmpeg` / `FFprobe` (with `libass` / `libx264` / `ffv1` / `aac`)
- `Node.js >= 18`
- Python 3.12 packages listed in `requirements.txt` (`numpy`, `Pillow`, `fonttools`, `scenedetect`, `faster-whisper`, `opencv-python-headless`, `onnxruntime`, `sherpa-onnx`, `huggingface-hub`, `OpenTimelineIO`, `zstandard`).

## 4. Supplemental title fonts in the v1.0.4 release ZIP

The separate `long-video-title-fonts-ur-bn-v1.0.4.zip` attachment includes unmodified Noto Sans Arabic and Noto Sans Bengali variable fonts. Copyright 2022 The Noto Project Authors. The SIL Open Font License 1.1 accompanies each family under `release-fonts/ur/OFL.txt` and `release-fonts/bn/OFL.txt`. These files are separate from the private font kit.
