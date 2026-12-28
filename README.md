<div align="center">

# LocalReader Plus

**Offline EPUB & PDF reader powered by [Kokoro-82M](https://huggingface.co/hexgrad/Kokoro-82M) local TTS.**

![Python](https://img.shields.io/badge/Python-3.10--3.14-3776AB?logo=python&logoColor=white)
![Offline](https://img.shields.io/badge/100%25-Local%20%26%20Offline-2ea44f)
![Platform](https://img.shields.io/badge/Platform-Windows%20%7C%20Linux%20%7C%20macOS-555)

<br>

<img src="docs/images/image1.png" alt="LocalReader Plus" width="70%">

</div>

---

## Highlights

- **Local Neural TTS** — Runs Kokoro ONNX (`kokoro.onnx` FP32) locally on CPU (near real-time) or NVIDIA GPU (CUDA).
- **100% Private & Offline** — No accounts, no cloud, no telemetry. Internet is only used to install dependencies or download voice models. Source EPUB/PDF files are strictly read-only *(DRM-free files required)*.
- **Audio Export** — Export a single chapter, a start-to-end range, or separate per-chapter files (WAV / MP3).
- **Flexible Playback** — Customizable punctuation, header, image, and scene pauses, voice blending, search.

---

## Installation

> **Python support:** 3.10–3.13 (tested on Windows). Python 3.14 also runs.

### Windows — Installer `.exe` (Recommended)

1. Download and run the **LocalReader Plus** `.exe` installer.
2. It automatically installs `uv` (if missing), sets up the virtual environment, and installs all dependencies.
3. On the **ONNX Engine Configuration** step, choose:
   - **CPU Version (Standard)** *(Recommended)* — runs Kokoro on CPU out of the box.
   - **GPU Version (NVIDIA)** — uses `onnxruntime-gpu` for CUDA acceleration.
   - Optionally create the `engine_setup.CMD` shortcut to switch between CPU and GPU later.

> Prefer a manual install, standard `.venv`, or global Python setup? See [`INSTALL.txt`](https://github.com/curium-rp/LocalReader-Plus/blob/main/INSTALL.txt).

### macOS — Installer Script (Recommended)

> **Note:** macOS has not been tested on physical hardware yet — minor issues may occur. See [`install.sh`](https://github.com/curium-rp/LocalReader-Plus/blob/main/install.sh) for details, or use the manual `uv` setup below.

```bash
curl -fsSL https://raw.githubusercontent.com/curium-rp/LocalReader-Plus/main/install.sh | sh
```

### macOS & Linux — Manual (`uv`)

> **Note:** Linux has only been tested in VMware/WSL and macOS has not been tested on physical hardware yet — minor issues may occur. See [`INSTALL.txt`](https://github.com/curium-rp/LocalReader-Plus/blob/main/INSTALL.txt) for standard `.venv` instructions.

**1. Install system media & GUI dependencies**

- **macOS (Homebrew):**
  ```bash
  brew install ffmpeg
  ```
- **Linux (Debian / Ubuntu):**
  ```bash
  sudo apt update && sudo apt install -y build-essential gcc pkg-config libgirepository1.0-dev libcairo2-dev python3-dev gir1.2-gtk-3.0 gir1.2-webkit2-4.1 ffmpeg libavcodec-extra libsndfile1
  ```

**2. Install `uv`**

```bash
# Linux & macOS
curl -LsSf https://astral.sh/uv/install.sh | sh

# macOS (Homebrew alternative)
brew install uv
```

**3. Set up and run** (from `LocalReader-Plus/dist/`)

```bash
uv venv --python 3.12
uv pip install -r requirements.txt
uv run main.py
```


> **Linux note:** If `PyGObject` fails to build, run `uv pip install --no-cache pycairo PyGObject pywebview[gtk]`, then re-run `uv pip install -r requirements.txt`.

<details>
<summary><strong>Optional: Manual NVIDIA GPU Setup (Windows)</strong></summary>

<br>

Open a terminal in `LocalReader-Plus/dist` (or your installed `LocalReader Plus` folder; if installed via `.exe`, you can also use the `engine_setup.CMD` shortcut).

**Option 1 — Bundled CUDA & cuDNN DLLs (Easiest)**
```powershell
uv pip install onnxruntime-gpu[cuda,cudnn]
uv run main.py
```

**Option 2 — System CUDA & cuDNN**
1. Install [CUDA Toolkit 12.x](https://developer.nvidia.com/cuda-12-8-0-download-archive) and [cuDNN 9.x](https://developer.nvidia.com/cudnn-downloads). *(Use Custom Install if needed to avoid overwriting the NVIDIA App; if you install to a non-default path, update the path in `main.py`.)*
2. Install `onnxruntime-gpu` and launch:
   ```powershell
   uv pip install onnxruntime-gpu
   uv run main.py
   ```

When `Active Hardware Linked` shows **`CUDA`**, GPU acceleration is active. See [ONNX Runtime Execution Providers](https://onnxruntime.ai/docs/execution-providers/) for details.

</details>

<details>
<summary><strong>Uninstalling</strong></summary>

<br>

- **Windows (`.exe`):** Uninstall **LocalReader Plus** from Windows *Settings → Installed apps*.
- **macOS (`install.sh`):**
  ```bash
  curl -fsSL https://raw.githubusercontent.com/curium-rp/LocalReader-Plus/main/install.sh | sh -s -- --uninstall
  ```
- **Manual install:** Delete the `LocalReader-Plus` folder (including `dist/.venv`).
- **Remove `uv` (optional):** Follow the uninstallation steps at [docs.astral.sh/uv](https://docs.astral.sh/uv/getting-started/installation/).

</details>

---

## App Size & Storage Estimates

| Component | Estimated Size | Notes |
| :--- | :---: | :--- |
| **App Source & UI** | ~20 MB | Python backend + vanilla JS frontend |
| **Python Environment** | ~800 MB | ONNX Runtime, FastAPI, PyMuPDF, etc. *(no PyTorch)* |
| **TTS Model (FP32)** | ~309 MB | `kokoro.onnx` — highest quality *(Recommended)* |
| **TTS Model (INT8)** | ~87 MB | Quantized lightweight model |
| **Voice Pack** | ~30 MB | Shared acoustic voice data |
| **FFmpeg** *(Optional)* | ~100 MB | Downloaded on-demand for MP3 export |
| **NVIDIA GPU DLLs** *(Optional)* | ~2.37 GB | Via `onnxruntime-gpu[cuda,cudnn]` *(or ~6–7.5 GB for full system CUDA 12 + cuDNN 9)* |
| **Document Cache** | Varies | Slightly larger than the original EPUB/PDF |
| **Exported Audio** | Varies | ~1 MB/min (MP3) · ~2.7 MB/min (WAV) |

**Base install total** *(App + Python env + Voice Pack, excluding optional GPU/FFmpeg/exports)*:
- **FP32 (Recommended):** ~1.15 GB
- **INT8:** ~920 MB
- **Both models:** ~1.23 GB

---

## Keyboard Shortcuts

| Key | Media Key | Action |
| :--- | :--- | :--- |
| `Space` | Play / Pause | Play or pause playback |
| `←` | Previous Track | Previous sentence |
| `→` | Next Track | Next sentence |
| `Ctrl+F` / `Cmd+F` | — | Open search |
| `Esc` | — | Close search |

---

## Dependencies & Open-Source Acknowledgements

### Backend & Core (`dist/requirements.txt`)

| Library | License | Role |
| :--- | :--- | :--- |
| **[FastAPI](https://fastapi.tiangolo.com/)** & **[Uvicorn](https://www.uvicorn.org/)** | MIT / BSD | Local backend API & ASGI server |
| **[pywebview](https://pywebview.flowrl.com/)** | BSD | Native desktop window shell |
| **[Kokoro-ONNX](https://github.com/thewh1teagle/kokoro-onnx)** & **[Kokoro-82M](https://huggingface.co/hexgrad/Kokoro-82M)** | MIT / Apache-2.0 | Local neural TTS engine & model |
| **[ONNX Runtime](https://onnxruntime.ai/)** | MIT | CPU & CUDA model inference |
| **[PyMuPDF](https://pymupdf.readthedocs.io/)** | AGPL-3.0 | PDF text and image extraction |
| **[Selectolax](https://github.com/rushter/selectolax)** | MIT | Fast HTML sanitization & TOC parsing |
| **[NumPy](https://numpy.org/)**, **[soundfile](https://python-soundfile.readthedocs.io/)**, **[pydub](https://github.com/jiaaro/pydub)** | BSD / MIT | Audio synthesis and processing |
| **[num2words](https://github.com/savoirfairelinux/num2words)** | LGPL-2.1 | Number-to-speech normalization |
| **[Pydantic](https://docs.pydantic.dev/)**, **[Requests](https://requests.readthedocs.io/)**, **[huggingface_hub](https://huggingface.co/docs/huggingface_hub/)**, **python-multipart** | MIT / Apache-2.0 | Validation, HTTP & model downloads |
| **[FFmpeg](https://ffmpeg.org/)** *(Optional)* | GPL / LGPL | On-demand MP3 audio export |

### Jp Support 

| Library | License | Role |
| :--- | :--- | :--- |
| **[Fugashi](https://github.com/polm/fugashi)** & **unidic-lite** | MIT | Japanese morphological analysis |
| **[jaconv](https://github.com/ikegami-yukino/jaconv)** | MIT | Japanese/Chinese character width normalization |
| **[jamdict](https://github.com/neocl/jamdict)** | MIT | Japanese dictionary lookups |

### Frontend

- **Vanilla JavaScript**, **[Tailwind CSS](https://tailwindcss.com/)** (MIT), and **[Lucide Icons](https://lucide.dev/)** (ISC).

> *This project uses open-source libraries under MIT, BSD, ISC, Apache-2.0, LGPL, GPL, and AGPL licenses.*

---

<div align="center">
  <strong>Enjoy listening!</strong>
</div>
